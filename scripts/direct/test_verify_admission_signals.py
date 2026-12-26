"""Stop a real doc call during a memory wait or a service outage."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import unittest

from scripts.build_queue.admission_records import process_start_time
from scripts.build_queue.admission_test_support import caller_admission, only_admitted
from scripts.build_queue import admission_protocol as wire
from scripts.direct.verify_doc_test_support import PrivateVerifyDocFixture
from scripts.direct.verify_mac_offload_test_support import processes_carrying, reap
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.process_supervisor import launch as launch_process
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


# Hold the wait until TERM so Verify cannot resume between the marker and the signal.
ROUTING_WAIT = '''import os, signal, sys
from pathlib import Path

if "BUILDLOG_ROUTING_WAIT" not in os.environ:
    os.execv(os.environ["TEST_REAL_SLEEP"], sys.argv)
Path(os.environ["TEST_WAIT_READY"]).touch()
signal.pause()
'''

PLACEMENT_WAIT = '''import os, signal, sys
from pathlib import Path

episode = Path(os.environ["TEST_WAIT_EPISODE"])
if not episode.exists() or episode.read_text() != sys.argv[2]:
    raise SystemExit(0)
Path(os.environ["TEST_WAIT_READY"]).touch()
signal.pause()
'''


class VerifyAdmissionSignalsTests(PrivateVerifyDocFixture):
    def test_nested_verify_refuses_before_a_token_or_admission_wait(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        start = process_start_time(os.getpid())
        assert start is not None
        outer = admission.request(owner=wire.Owner(os.getpid(), start))
        with admission.loop_turn():
            grant = only_admitted(admission.server.handle_request(outer))
        self.environment["BUILDLOG_RESERVED_STEP"] = (
            f"{grant.reservation}\t{outer.owner.pid}\t{admission.state_dir.resolve()}")
        result = self.verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f"{grant.reservation} (pid {outer.owner.pid})", result.stderr)
        self.assertNotIn("waiting for", result.stdout + result.stderr)
        self.assertEqual(self.cargo_calls() if self.events.exists() else [], [])

    def test_sigterm_ends_admission_and_reaps_the_doc_step(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        _ = admission.occupy_host()
        episode = self.root / "memory-wait-episode"

        def observed_wait(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.Wait):
                _ = episode.write_text(reply.episode)
            return reply

        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                marker = f"TEST_ADMISSION_SIGNAL_CASE={self.root}:{unavailable}"
                ready = self.root / f"admission-ready-{unavailable}"
                environment = {**self.environment, "TEST_ADMISSION_SIGNAL_CASE": marker.split("=", 1)[1],
                    "TEST_WAIT_READY": str(ready)}
                if unavailable:
                    environment["ADMISSION_SOCKET"] = str(admission.socket_dir / "absent.sock")
                    real_sleep = shutil.which("sleep")
                    assert real_sleep is not None
                    environment["TEST_REAL_SLEEP"] = real_sleep
                    self.executable(self.root / "bin/sleep", ROUTING_WAIT)
                else:
                    # The server filters the reply before Verify resumes and starts the release check.
                    admission.server.reply_filter = observed_wait
                    release = self.root / "placement-wait.py"
                    self.executable(release, PLACEMENT_WAIT)
                    environment.update(VERIFY_LOCAL_RELEASE_WAIT_SCRIPT=str(release), TEST_WAIT_EPISODE=str(episode))
                    _ = Path(environment["BUILDLOG_MEMINFO"]).write_text(
                        "MemTotal: 67108864 kB\nMemAvailable: 0 kB\n")
                self.addCleanup(reap, marker)
                process = self.enterContext(launch_process(["bash", str(self.verify_script), "doc"], cwd=self.repo,
                                           env=environment, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True))
                wait_until(ready.exists, self.root, processes=(process,))
                process.terminate()
                try:
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                except subprocess.TimeoutExpired:
                    self.fail("The doc step did not exit after SIGTERM during admission.")
                self.assertEqual(process.returncode, 143, output + errors)
                self.assertEqual(processes_carrying(marker) - {process.session_id}, set())
                self.assertEqual(list((self.root / "slots").glob("*")), [])
                with admission.loop_turn():
                    self.assertFalse(any(request.owner.pid == process.pid
                                         for request in admission.server.placement_requests.values()))
                self.assertEqual(self.cargo_calls() if self.events.exists() else [], [])
                self.assertNotEqual(process.pid, os.getpid())


if __name__ == "__main__":
    _ = unittest.main()

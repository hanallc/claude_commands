"""Trial for List 6621, not for main: SIGTERM with no trap at each exec gap; the next Verify start must leave no child and no folder."""

import json
from pathlib import Path
import signal
import unittest
from typing import cast

from scripts.direct.test_verify_wait_recovery import STOP_AT_HANDOFF
from scripts.direct.verify_step_routes_test_support import VerifyStepRoutesFixture
from scripts.lib.process_start import Started, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

HOOK = STOP_AT_HANDOFF.replace('kill -KILL "$$"', '''sleep 90 >/dev/null 2>&1 &
trap - INT TERM HUP; kill -TERM "$$"''')
assert HOOK.count("kill -TERM") == 2


def alive(pid: str, start: str) -> bool:
    value = process_start(int(pid)) if pid else None
    return isinstance(value, Started) and value.start == start


class GapTrial(VerifyStepRoutesFixture):
    def check(self, side: str, kind: str, target: str, extra: dict[str, str]) -> None:
        fixture = self.fixture
        (Path(fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        fixture.environment.update({"UNIT_RUN_DIR": str(fixture.board), "UNIT_TEAM_ROLE": "test"})
        self.prepare_repository()
        hook = fixture.root / "stop.sh"
        _ = hook.write_text(HOOK)
        observed = fixture.root / "stopped-wait"
        process = fixture.start_verify("check", "sample", "--target", target, extra={
            "BASH_ENV": str(hook), "TEST_GAP_KIND": kind, "TEST_GAP_SIDE": side,
            "TEST_GAP_RECORD": str(observed), "TEST_GAP_PHASE": "0", **extra})
        try:
            status = process.wait(timeout=TEST_HANG_GUARD_SECS)
            record = Path(observed.read_text().strip())
            wait = cast(dict[str, str], json.loads(record.read_text()))
            folder = Path(wait["folder"])
            print(f"\n{side} {kind}: exit={status} child_alive={alive(wait['job'], wait['job_start'])} "
                  + f"folder={folder.exists()} record={record.exists()}", flush=True)
            self.assertEqual(status, -signal.SIGTERM)
            self.assertTrue(folder.exists() and record.exists())
            if kind == "placement-release":
                # The sleep keeps the start gate open, so the child still lives when the next call starts.
                self.assertTrue(alive(wait["job"], wait["job_start"]))
            result = self.run_verify("check", "sample", "--target", "natedev")
            print(f"next start: exit={result.returncode} child_alive={alive(wait['job'], wait['job_start'])} "
                  + f"folder={folder.exists()} record={record.exists()}", flush=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(alive(wait["job"], wait["job_start"]) or folder.exists() or record.exists())
        finally:
            fixture.stop_verify(process)

    def test_wait_step(self) -> None:
        self.check("wait", "local-step", "natedev", {})

    def test_resume_step(self) -> None:
        self.check("resume", "local-step", "natedev", {})

    def test_wait_queue(self) -> None:
        self.check("wait", "placement-release", "mac",
                   {"TEST_RUNNER_BUSY_UNTIL": str(self.fixture.runner_state / "not-free")})


if __name__ == "__main__":
    _ = unittest.main()

"""Real verify step routing: restart."""
from __future__ import annotations

import os
from pathlib import Path
import signal
from typing import override
import unittest

from scripts.direct.verify_step_routes_test_support import VerifyStepRoutesFixture


class VerifyStepRoutesTests(VerifyStepRoutesFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.fixture.root / "build_targets.conf"
        _ = config.write_text(config.read_text().replace("targets=mac,natedev", "targets=natedev,mac"))

    def test_stopped_local_check_is_routed_again(self) -> None:
        holders = Path(self.fixture.environment["BUILD_HOLD_DIR"])
        (holders / "other").unlink()
        original = (self.fixture.bin_directory / "cargo").read_text()
        stub = original.replace('arguments = sys.argv[1:]', '''arguments = sys.argv[1:]
if arguments[:1] == ["check"]:
    import sys
    with open(Path.home() / ".claude/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
    from scripts.direct.step_row_test_support import read_step_row
    record = read_step_row(os.environ["BUILDLOG_CALL_ID"])
    (Path(os.environ["PACKAGE_ROOT"]) / "compiling-state").write_text(record["state"])
    (Path(os.environ["BUILD_HOLD_DIR"]) / "other").write_text("new hold")
    raise SystemExit(143)
''')
        _ = (self.fixture.bin_directory / "cargo").write_text(stub)
        result = self.run_verify("check", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("hold stopped this step", result.stderr)
        self.assertEqual((self.fixture.root / "compiling-state").read_text(), "on_natedev")
        self.assertEqual(len(self.mac_rows()), 1)
        self.assert_removed()

    def test_recorded_stop_after_release_runs_the_local_step_again(self) -> None:
        holders = Path(self.fixture.environment["BUILD_HOLD_DIR"])
        (holders / "other").unlink()
        cargo = self.fixture.bin_directory / "cargo"
        source = cargo.read_text().replace('arguments = sys.argv[1:]', '''arguments = sys.argv[1:]
if arguments[:1] == ["check"]:
    import socket
    first = Path(os.environ["PACKAGE_ROOT"]) / "first-check"
    if not first.exists():
        first.write_text("stopped")
        proc = Path("/proc")
        start = (proc / str(os.getpid()) / "stat").read_text().rsplit(")", 1)[1].split()[19]
        log = Path(os.environ["BUILDLOG_DIR"]) / socket.gethostname().split(".")[0]
        log.mkdir(parents=True, exist_ok=True)
        (log / "hold-builds-test.jsonl").write_text(json.dumps(dict(
            kind="hold_build", action="stopped", call_id=os.environ["BUILDLOG_CALL_ID"],
            boot_id=(proc / "sys/kernel/random/boot_id").read_text().strip(),
            pid=os.getpid(), proc_start=start, id="stopped-check")) + "\\n")
        raise SystemExit(143)
''')
        _ = cargo.write_text(source)
        result = self.run_verify("check", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("hold stopped this step", result.stderr)
        self.assertEqual(self.mac_rows(), [])
        self.assertEqual(len([event for event in self.fixture.cargo_events() if event["args"][:1] == ["check"]]), 1)
        self.assert_removed()

    def test_hold_stop_of_the_run_log_writes_no_pass(self) -> None:
        # The hold stop also ends the run-log readers. The retry's next write
        # then gets SIGPIPE while the last command status is 0.
        self.fixture.environment["TEST_MAC_ALLOWED"] = "0"
        self.fixture.environment["UNIT_RUN_DIR"] = str(self.fixture.board)
        readers = self.fixture.root / "run-log-readers"
        readers.mkdir()
        tee = self.fixture.bin_directory / "tee"
        self.fixture.environment.update({
            "TEST_RUN_LOG_READERS": str(readers),
            "TEST_REAL_TEE": str(tee.parent / tee.readlink()),
            "TEST_VERIFY_PARENT": str(os.getpid()),
        })
        self.fixture.write_executable(tee, r"""#!/bin/sh
if [ "${1:-}" = -i ] && [ "${2:-}" = -a ]; then
    printf '%s\n' "$3" > "$TEST_RUN_LOG_READERS/$$"
fi
exec "$TEST_REAL_TEE" "$@"
""")
        holders = Path(self.fixture.environment["BUILD_HOLD_DIR"])
        (holders / "other").unlink()
        cargo = self.fixture.bin_directory / "cargo"
        source = cargo.read_text().replace('arguments = sys.argv[1:]', '''arguments = sys.argv[1:]
first = Path(os.environ["PACKAGE_ROOT"]) / "first-nextest"
if arguments[:2] == ["nextest", "--version"] and first.exists():
    from contextlib import ExitStack
    import select
    import signal

    def parent(pid: int) -> int:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])

    verify = int(os.environ["BUILDLOG_CALL_ID"].split("-")[1])
    # The test launched verify through a guardian, which leads the verify session.
    guardian = parent(verify)
    if parent(guardian) != int(os.environ["TEST_VERIFY_PARENT"]) or os.getsid(verify) != guardian:
        raise AssertionError("the test does not own the verify process")
    run_log = Path(os.environ["UNIT_RUN_DIR"]) / "verify_cache" / f"run.{verify}.log"
    readers = Path(os.environ["TEST_RUN_LOG_READERS"])
    tee = Path(os.environ["TEST_REAL_TEE"]).resolve()
    with ExitStack() as cleanup:
        descriptors = []
        for entry in readers.iterdir():
            if entry.read_text().strip() != str(run_log):
                continue
            pid = int(entry.name)
            descriptor = os.pidfd_open(pid)
            cleanup.callback(os.close, descriptor)
            ancestor = parent(pid)
            while ancestor > 1 and ancestor != verify:
                ancestor = parent(ancestor)
            if ancestor != verify or Path(f"/proc/{pid}/exe").readlink() != tee:
                raise AssertionError(f"verify does not own a tee at PID {pid}")
            descriptors.append(descriptor)
        if len(descriptors) != 2:
            raise AssertionError("verify did not start two run-log readers")
        for descriptor in descriptors:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        for descriptor in descriptors:
            select.select([descriptor], [], [])
    (readers / "stopped").touch()
if arguments[:2] == ["nextest", "run"] and not first.exists():
    import socket
    first.write_text("stopped")
    proc = Path("/proc")
    start = (proc / str(os.getpid()) / "stat").read_text().rsplit(")", 1)[1].split()[19]
    log = Path(os.environ["BUILDLOG_DIR"]) / socket.gethostname().split(".")[0]
    log.mkdir(parents=True, exist_ok=True)
    (log / "hold-builds-test.jsonl").write_text(json.dumps(dict(
        kind="hold_build", action="stopped", call_id=os.environ["BUILDLOG_CALL_ID"],
        boot_id=(proc / "sys/kernel/random/boot_id").read_text().strip(),
        pid=os.getpid(), proc_start=start, id="stopped-nextest")) + "\\n")
    raise SystemExit(143)
''')
        _ = cargo.write_text(source)
        result = self.run_verify("test", "sample")
        self.assertTrue((readers / "stopped").exists(), result.stdout + result.stderr)
        self.assertEqual(result.returncode, -signal.SIGPIPE, result.stdout + result.stderr)
        self.assertEqual(self.fixture.saved_results(), [], result.stdout + result.stderr)
        self.assertEqual(self.fixture.last_call()["outcome"], "interrupted")
        self.assert_removed()

if __name__ == "__main__":
    _ = unittest.main()

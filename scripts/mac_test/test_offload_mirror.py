"""Test offload mirror."""
from __future__ import annotations
import os
import select
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from typing import cast
from unittest import mock
from scripts.mac_test import offload_folder_record
from scripts.lib import build_folders
from scripts.lib.build_copies_test_support import FixedRegistrationKillPoint
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test.offload_command_test_support import MacCommandFixture, RUN_SUBPROCESS, START_SUBPROCESS


class OffloadCommandTests(MacCommandFixture):
    def test_real_fixed_holder_releases_after_copy_test_and_fetch(self) -> None:
        self.install_real_fixed_folder_transport()
        self.config["mac_budget_gib.hana"] = "0.00005"
        self.sync_config()

        result = self.command(runner_options=("--fetch", "report"), call_id="fixed-holder")

        self.assertEqual(result.returncode, 0, result.stdout)
        checkout = Path((self.stub_directory / "checkout-path").read_text())
        self.assertEqual((checkout / "source.txt").read_bytes(), (self.repository / "source.txt").read_bytes())
        self.assertEqual((self.state_directory / "fetched/fixed-holder/report/result.txt").read_text(),
                         "fixture result\n")
        self.assertFalse((checkout / "target/debug/deps/old-build").exists(), result.stdout)
        self.assertEqual((checkout / "target/debug/deps/recent-build").read_text(), "recent")
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())
        dispatch = Path(self.environment["HOME"]) / ".local/state/mac-test/dispatch-fences"
        self.assertEqual(list(dispatch.rglob("*.folder")), [])

    def test_fetch_refuses_a_size_after_the_status_receipt(self) -> None:
        for reply in ("rc=0\nfetch_kib=12", "fetch_kib=12\rrc=0"):
            with self.subTest(reply=reply):
                self.fixture["fetch_answer"] = reply
                self.sync_fixture()

                result = self.command(runner_options=("--fetch", "report"))

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("fetch=failed", self.result_path.read_text().splitlines())
                self.assertFalse((self.state_directory / "fetched/call-17").exists())

        self.fixture["fetch_answer"] = "fetch_kib=12\r\nrc=0\r"
        self.sync_fixture()
        result = self.command(runner_options=("--fetch", "report"), call_id="fetch-crlf")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fetch=fetched", self.result_path.read_text().splitlines())
        self.assertEqual((self.state_directory / "fetched/fetch-crlf/report/shot.png").read_text(), "image bytes")

    def test_mirror_launch_refusal_keeps_an_unrelated_checkout_process_alive(self) -> None:
        self.check_mirror_launch_refusal(open_file=False)

    def test_mirror_launch_process_refusal_stays_busy_when_clearance_finds_work(self) -> None:
        self.check_mirror_launch_refusal(open_file=True)

    def test_offload_refuses_a_registration_killed_after_the_start_mark_before_rsync(self) -> None:
        self.assert_offload_refuses_killed_registration(FixedRegistrationKillPoint.BEFORE_GIT)

    def test_offload_refuses_a_registration_killed_during_rescue_before_rsync(self) -> None:
        self.assert_offload_refuses_killed_registration(FixedRegistrationKillPoint.DURING_RESCUE)

    def test_delayed_post_fetch_cleanup_cannot_remove_the_next_build_output(self) -> None:
        self.install_real_fixed_folder_transport(delay_cleanup=True)
        self.fixture["cleanup_lines"] = ["leftovers=1", "rc=0"]
        self.sync_fixture()
        result = self.command(runner_options=("--fetch", "report"))
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stdout)
        self.assertEqual((self.state_directory / "fetched/call-17/report/result.txt").read_text(), "fixture result\n")
        delayed = (self.stub_directory / "post-fetch-command").read_text()
        dispatch = Path(self.environment["HOME"]) / ".local/state/mac-test/dispatch-fences"
        record, = dispatch.rglob("*.folder")
        with mock.patch.dict(os.environ, self.environment, clear=True):
            saved = offload_folder_record.SavedOffloadFolder(record)
            old_checkout = offload_folder_record.read_fixed_folder_record(saved).path
            offload_folder_record.clear_fixed_folder_record(saved)
            with build_folders.fixed_repository_build_folder(old_checkout.parent.name, machine="mac",
                                                             unit="next-run") as checkout:
                self.assertEqual(checkout, old_checkout)
                next_output = checkout / "target/next-build"
                next_output.parent.mkdir(exist_ok=True)
                _ = next_output.write_text("new build")
                environment = {**self.environment,
                               "PATH": str(self.stub_directory / "cleanup-bin") + os.pathsep + self.environment["PATH"]}
                replay = RUN_SUBPROCESS(["/bin/bash", "-c", delayed], cwd=self.root, env=environment,
                                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(replay.returncode, os.EX_TEMPFAIL, replay.stdout + replay.stderr)
                self.assertEqual(next_output.read_text(), "new build")

    def test_post_fetch_mirror_refusal_keeps_an_unrelated_checkout_process_alive(self) -> None:
        self.install_real_fixed_folder_transport()
        self.set_leftover_answer("remaining")
        ssh = self.bin_directory / "ssh"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address = cast(tuple[str, int], listener.getsockname())
            listener.listen()
            listener.settimeout(TEST_HANG_GUARD_SECS)
            branch = 'if "sweep.sweep_workspace" in command and "~/.claude/scripts/lint/lint " not in command:\n'
            stub = ssh.read_text()
            self.assertIn(branch, stub)
            gate = (
                branch
                + "    import socket\n"
                + f"    with socket.create_connection({address!r}, timeout={TEST_HANG_GUARD_SECS}) as barrier:\n"
                + "        assert barrier.recv(1) == b'+'\n"
            )
            self.write_executable(ssh, stub.replace(branch, gate, 1))
            run = self.start_command(runner_options=("--fetch", "report"), direct_placement=True)
            readable, _, _ = select.select([listener, run.status_descriptor], [], [], TEST_HANG_GUARD_SECS)
            if listener not in readable:
                output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.fail(f"The runner did not reach post-fetch mirror-use.\n{output}")
            ready = listener.accept()[0]
            with ready:
                checkout = Path((self.stub_directory / "checkout-path").read_text())
                with START_SUBPROCESS([sys.executable, "-c", "import sys; sys.stdin.read(1)"],
                                      stdin=subprocess.PIPE, cwd=checkout, text=True) as outsider:
                    assert outsider.stdin is not None
                    try:
                        ready.sendall(b"+")
                        output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertIn("mirror process check", output)
                        self.assertEqual(run.returncode, 0, output)
                        values = dict(line.split("=", 1) for line in self.result_path.read_text().splitlines())
                        self.assertEqual((values["mac"], values["reason"]), ("passed", ""))
                        self.assertEqual((self.state_directory / "fetched/call-signal/report/result.txt").read_text(),
                                         "fixture result\n")
                        self.assertIsNone(outsider.poll())
                        self.assertTrue(self.claim_file.exists())
                        checks = self.leftover_events()
                        self.assertTrue(checks, output)
                        for event in checks:
                            self.assertNotIn('kill "$leftover_pid"', event["args"][-1])
                            self.assertNotIn('kill -9 "$leftover_pid"', event["args"][-1])
                    finally:
                        outsider.stdin.close()


if __name__ == "__main__":
    _ = unittest.main()

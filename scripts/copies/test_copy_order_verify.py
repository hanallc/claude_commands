"""A copy run waits for memory before it holds a numbered copy."""
from __future__ import annotations

from pathlib import Path
from textwrap import dedent
from typing import cast
from unittest import mock
import json
import os
import select
import signal
import socket
import unittest

from scripts.build_queue import admission_protocol as wire
from scripts.copies import copies
from scripts.copies.copies_test_support import copy_folders
from scripts.copies.copy_order_test_support import CHECKOUT, CopyOrderFixture
from scripts.direct.verify_mac_offload_test_support import reap
from scripts.direct.verify_machine_pin_test_support import machine_pin
from scripts.direct.wait_for_test_state import wait_for_pid
from scripts.lib import build_folders
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_pressure_reading


class CopyOrderTests(CopyOrderFixture):
    def test_cargo_keeps_the_folder_after_its_launcher_dies(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        marker = f"NUMBERED_COPY_TEST_ROOT={self.root}"
        environment["NUMBERED_COPY_TEST_ROOT"] = str(self.root)
        self.addCleanup(reap, marker)
        endpoint = self.queue.socket_dir / "cargo-lock.sock"
        cargo = tools.bin_directory / "cargo"
        pause = dedent(fr'''
            if arguments[:2] == ["nextest", "run"]:
                from socket import AF_UNIX, SOCK_STREAM, socket
                launcher = os.getppid()
                if os.environ["TEST_COPY_STOP"] == "copies TERM":
                    child = os.fork()
                    if child:
                        os.waitpid(child, 0)
                        raise SystemExit(0)
                    os.setsid()
                with socket(AF_UNIX, SOCK_STREAM) as ready:
                    ready.connect({str(endpoint)!r})
                    ready.sendall(f"{{launcher}}\t{{os.getpid()}}\t{{Path.cwd()}}\n".encode())
                    ready.recv(1)
            ''').strip()
        _ = cargo.write_text(cargo.read_text().replace('if arguments[:2] == ["nextest", "run"]:', pause))
        tree = copies.git(tools.root, "rev-parse", "HEAD^{tree}").decode().strip()
        verify_command = ("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "test", "sample")
        environment.update(machine_pin(("--local", "fixture"))[1])
        with (mock.patch.dict(os.environ, environment),
              socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener):
            listener.bind(str(endpoint))
            listener.listen(1)
            listener.settimeout(TEST_HANG_GUARD_SECS)
            for stop in ("launcher SIGKILL", "copies TERM"):
                with self.subTest(stop=stop):
                    first_request = len(self.requests)
                    with mock.patch.dict(os.environ, {"TEST_COPY_STOP": stop}):
                        process = self.start(verify_command)
                    with listener.accept()[0] as connection:
                        connection.settimeout(TEST_HANG_GUARD_SECS)
                        with connection.makefile("r") as data:
                            launcher, cargo_pid, folder = data.readline().rstrip("\n").split("\t", 2)
                        pid, cargo = int(launcher), int(cargo_pid)
                        cargo_exit = os.pidfd_open(cargo)
                        self.addCleanup(os.close, cargo_exit)
                        launcher_exit = open_descendant_pidfd(pid)
                        self.addCleanup(os.close, launcher_exit)
                        checkout = Path(folder)
                        self.assertEqual(build_folders.build_folder_state(checkout), "held")
                        if stop == "launcher SIGKILL":
                            request = next(request for request in self.requests[first_request:]
                                           if isinstance(request, wire.PlacementRequest))
                            arguments = (Path("/proc") / launcher / "cmdline").read_text().split("\0")
                            hold = arguments.index("hold")
                            self.assertEqual(Path(arguments[hold - 1]).name, "copies.py")
                            self.assertEqual(arguments[hold:hold + 8], [
                                "hold", "--repo", request.constraints.repository, "--tree", tree,
                                "--step", "test", "--",
                            ])
                            lease = cast(dict[str, object], json.loads(build_folders.lease_path(checkout).read_text()))
                            self.assertEqual(lease["pid"], pid)
                            signal.pidfd_send_signal(launcher_exit, signal.SIGKILL)
                            self.assertTrue(select.select([launcher_exit], [], [], 30)[0])
                            self.assertEqual(build_folders.build_folder_state(checkout), "held")
                            connection.sendall(b"x")
                        else:
                            process.terminate()
                            self.assertTrue(select.select([launcher_exit], [], [], 30)[0],
                                            "copies did not stop the compiling step")
                            self.assertFalse(select.select([cargo_exit], [], [], 0)[0])
                            self.assertEqual(build_folders.build_folder_state(checkout), "held")
                            connection.sendall(b"x")
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    # A TERM to copies stops its command, frees the copy and exits 143 (List 1010).
                    expected = 137 if stop == "launcher SIGKILL" else copies.TERMINATED_EXIT
                    self.assertEqual(process.returncode, expected, output + errors)
                    self.assertTrue(select.select([cargo_exit], [], [], TEST_HANG_GUARD_SECS)[0])
                    self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_direct_verify_waits_in_a_snapshot_and_builds_in_a_numbered_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        started, release = self.pause_cargo_check(tools)
        self.queue.hold_starts()
        with mock.patch.dict(os.environ, {**environment, "COPY_ORDER_CHECK": str(started)}):
            process = self.start(("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "check", "sample"))
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS))
        request = next(request for request in self.requests if isinstance(request, wire.PlacementRequest))
        snapshot = Path(request.constraints.repository)
        self.assertEqual(snapshot.name, "source")
        self.assertEqual(build_folders.build_folder_state(snapshot.parent), "held")
        self.assertEqual(copy_folders(self.copy_root), [])

        write_pressure_reading(self.queue.readings.pressure_path)
        self.queue.server.wake_loop()
        cargo = wait_for_pid(started, processes=(process,))
        checkout = (Path("/proc") / str(cargo) / "cwd").resolve(strict=True)
        self.assertEqual(checkout, self.copy_root / "verify/copy-order/1")
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        release.touch()
        self.finish(process)
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertFalse(snapshot.exists())

    def test_shell_wrapped_verify_doc_publishes_from_its_only_numbered_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        cargo = tools.bin_directory / "cargo"
        stub = dedent(r"""
            if arguments[:1] == ["doc"]:
                target = Path(os.environ["CARGO_TARGET_DIR"])
                assert target == Path.cwd() / "target"
                assert len(list(Path.cwd().parent.glob("*.lease.json"))) == 1
                output = target / "doc/sample/index.html"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(f"doc from {Path.cwd()}\n")
                raise SystemExit(0)
            """).lstrip("\n")
        heading = 'if arguments[:2] == ["nextest", "--version"]:'
        program = cargo.read_text()
        self.assertIn(heading, program)
        _ = cargo.write_text(program.replace(heading, stub + heading, 1))

        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        asset = "target/doc/sample/index.html"
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", "-c", 'exec bash "$1" doc sample', "verify-doc", verify),
                                 "--publish", asset)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        published = [line.removeprefix("published: ").rsplit(" ", 1)[0]
                     for line in output.splitlines() if line.startswith("published: ")]
        self.assertEqual(len(published), 1, output + errors)
        checkout = self.copy_root / "verify/copy-order/1"
        self.assertEqual(Path(published[0]).read_text(), f"doc from {checkout}\n")
        self.assertEqual((checkout / asset).read_bytes(), Path(published[0]).read_bytes())
        self.assertEqual(list(self.copy_root.glob("*/*/*.lease.json")), [build_folders.lease_path(checkout)])
        self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_shell_wrapped_verify_doc_refuses_edits_outside_the_index(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        environment["UNIT_DETACHED_RUN"] = "1"
        environment.update(machine_pin(("--local", "fixture"))[1])
        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        command = 'printf "edited\\n" > "$2" && exec bash "$1" doc sample'
        for edited in ("src/lib.rs", "src/untracked.rs"):
            with self.subTest(edited=edited), mock.patch.dict(os.environ, environment):
                process = self.start(("bash", "-c", command, "verify-doc", verify, edited))
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 2, output + errors)
                self.assertEqual(errors.splitlines(), [
                    "verify.sh: the prepared copy has edits outside the index. Stage or commit them first.",
                ])
                self.assertFalse(tools.cargo_events())
                self.assertFalse(self.requests)

    def test_shell_wrapped_verify_doc_builds_after_apply_uncommitted(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        environment["UNIT_DETACHED_RUN"] = "1"
        environment.update(machine_pin(("--local", "fixture"))[1])
        applied = "pub fn applied() {}\n"
        _ = (tools.root / "src/lib.rs").write_text(applied)
        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        command = 'touch target/ignored && exec bash "$1" doc sample'
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", "-c", command, "verify-doc", verify),
                                 "--apply-uncommitted", str(tools.root))
        self.finish(process)

        checkout = self.copy_root / "verify/copy-order/1"
        self.assertEqual(copies.git(checkout, "show", ":src/lib.rs").decode(), applied)
        self.assertTrue((checkout / "target/ignored").is_file())
        self.assertEqual(sum(event["args"][:1] == ["doc"] for event in tools.cargo_events()), 1)
        self.assertEqual(list(self.copy_root.glob("*/*/*.lease.json")), [build_folders.lease_path(checkout)])

    def test_shell_wrapped_verify_doc_refuses_an_assume_unchanged_edit(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        environment["UNIT_DETACHED_RUN"] = "1"
        environment.update(machine_pin(("--local", "fixture"))[1])
        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        command = ('git update-index --assume-unchanged -- src/lib.rs && '
                   + 'printf "edited\\n" > src/lib.rs && exec bash "$1" doc sample')
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", "-c", command, "verify-doc", verify))
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 2, output + errors)
        self.assertEqual(errors.splitlines(), [
            "verify.sh: the prepared copy has edits outside the index. Stage or commit them first.",
        ])
        self.assertFalse(tools.cargo_events())
        self.assertFalse(self.requests)

    def test_shell_wrapped_verify_doc_records_no_pass_if_cargo_edits_the_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        environment["UNIT_DETACHED_RUN"] = "1"
        environment.update(machine_pin(("--local", "fixture"))[1])
        cargo = tools.bin_directory / "cargo"
        heading = 'if arguments[:2] == ["nextest", "--version"]:'
        program = cargo.read_text()
        self.assertIn(heading, program)
        edit = dedent("""
            if arguments[:1] == ["doc"]:
                Path("src/lib.rs").write_text("pub fn edited_during_doc() {}\\n")
                raise SystemExit(0)
            """).lstrip("\n")
        _ = cargo.write_text(program.replace(heading, edit + heading, 1))

        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", "-c", 'exec bash "$1" doc sample', "verify-doc", verify))
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 77, output + errors)
        self.assertIn("verify.sh: the prepared copy changed during the build. No doc pass was recorded.",
                      errors.splitlines())
        self.assertEqual(sum(event["args"][:1] == ["doc"] for event in tools.cargo_events()), 1)
        records = Path(environment["HOME"]) / ".local/state/verify/doc_pass"
        self.assertFalse(list(records.glob("*.json")))

    def test_older_commit_admits_a_package_absent_from_the_current_checkout(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        started, release = self.pause_cargo_check(tools)
        environment["COPY_ORDER_CHECK"] = str(started)
        _ = copies.git(tools.root, "tag", "with-package")
        _ = (tools.root / "Cargo.toml").write_text('[workspace]\nmembers = []\n')
        _ = copies.git(tools.root, "add", "Cargo.toml")
        _ = copies.git(tools.root, "commit", "-qm", "Remove the package")
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "check", "sample"),
                "--commit", "with-package")
        cargo = wait_for_pid(started, processes=(process,))
        checkout = (Path("/proc") / str(cargo) / "cwd").resolve(strict=True)
        self.assertIn('name = "sample"', (checkout / "Cargo.toml").read_text())
        requests = [request for request in self.requests if isinstance(request, wire.PlacementRequest)]
        self.assertTrue(requests)
        self.assertEqual(requests[0].constraints.package, "sample")
        release.touch()
        self.finish(process)


if __name__ == "__main__":
    _ = unittest.main()

"""Offload routing and command arguments."""

from __future__ import annotations


from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from contextlib import ExitStack, chdir, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import fields, replace
import io
from pathlib import Path
from types import SimpleNamespace
from typing import IO, TYPE_CHECKING, cast, final, override
from unittest import mock
from scripts.build_queue import execution_identity
from scripts.build_targets import build_targets
from scripts.direct import verify_mac_offload_test_support
from scripts.direct.wait_for_test_state import wait_for_file
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lint import prebuild
from scripts.lint.memory_test_support import (UNREACHABLE_WAIT_FIXTURE, UNREACHABLE_WAIT_FIXTURE_SECONDS,
                                              mac_on_configuration, write_config_fixture,
                                              write_config_fault, commit_config_fixture)

from scripts.mac_test import (claim_state, eligibility, fix_return, floor_claims, linux_runner, mac_queue_run, mac_queue_worker,
                               mac_test, mac_transport, nextest_log, offload)
from scripts.build_queue import admission_client, admission_protocol as wire, admission_records, placement, queue_snapshot
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission
from scripts.build_hold.owning_session import NoOwningSession
from scripts.build_hold import override_guard
from scripts.buildlog import repository as buildlog_repository
if TYPE_CHECKING:
    from scripts.lib import copy_record, nix_env, scratch
    from scripts.build_targets import target_config
    from scripts.buildlog import sync as buildlog_sync, health as buildlog_health, record as buildlog_record, store as buildlog_store
else:
    from scripts.lib import copy_record, nix_env, scratch
    from scripts.build_targets import target_config
    from scripts.buildlog import sync as buildlog_sync
    from scripts.buildlog import health as buildlog_health
    from scripts.buildlog import record as buildlog_record
    from scripts.buildlog import store as buildlog_store
from scripts.lib import build_folders, conf, conf_reads, free_space, process_group, session_folder
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_copies_test_support import FixedRegistrationKillPoint, fixed_registration_snapshot, kill_fixed_registration
from scripts.lib.checkout_test_support import copy_runtime, write_stdlib_tool
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.helper_tree_test_support import FIXTURE_OWNER, verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.production.cli_fixture import invoke_cli
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.copies import copies
from scripts.copies.copies_test_support import activate_fixture_receive, copies_environment
from scripts.mac_test.offload_test_commands import install_nextest_log_writer
from scripts.mac_test.offload_test_support import (
    CLAIM_STUB, CommandEvent, OffloadCommandFixture, FILTER, FIXED_FOLDER_HOLDER, FIXTURE_MIRROR_ROOT,
    HANA, HANA_COMMAND_PATTERN, hold_fixture_offload_folder, split_mac_run_command, write_mac_target_registry,
)
from scripts.mac_test.test_floor_sweep import install_floor_sweep_stub
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

RUN_SUBPROCESS = subprocess.run
START_SUBPROCESS = subprocess.Popen


class GeneratedSourceTests(unittest.TestCase):
    def test_no_envrc_source_requires_generated_source_outside_trusted_roots(self) -> None:
        for live_session in (False, True):
            with self.subTest(live_session=live_session), tempfile.TemporaryDirectory() as session_temporary:
                sessions = Path(session_temporary) / "sessions"
                other_worker = sessions / "other-worker"
                (other_worker / "proof").mkdir(parents=True)
                sentinel = other_worker / "proof/source.txt"
                _ = sentinel.write_text("another worker's source\n")
                session_folder.write_record(other_worker, {"owner": "offload-fixture", "session_id": "offload-fixture"})
                with session_folder.root_lock(sessions):
                    session_folder.link(sessions, "offload-fixture", other_worker)
                before = sorted(path.relative_to(sessions) for path in sessions.rglob("*"))
                with mock.patch.dict(os.environ, {
                    "SESSION_TEMP_ROOT": str(sessions if live_session else sessions / "absent"),
                    "CODEX_THREAD_ID": "offload-fixture",
                }):
                    self.assertEqual(session_folder.caller_folder(), other_worker if live_session else None)
                    with tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        with mock.patch.dict(os.environ, {
                            "SCRATCH_ROOT": str(root / "scratch"),
                            "SCRATCH_HOLDS": str(root / "holds.json"),
                            "SESSION_TEMP_ROOT": str(root / "absent-session"),
                        }):
                            folder = scratch.new('gate:offload-generated-source', 'proof')
                            self.assertTrue(folder.is_relative_to(root), str(folder))
                            self.assertIsNone(nix_env.nearest_envrc(folder))
                            self.assertFalse(offload.trusted_linux_source(folder))
                            _ = scratch.update_record(folder, lambda record: {
                                **(record.fields if isinstance(record, copy_record.Registered) else {}), 'generated_source': True})
                            self.assertTrue(offload.trusted_linux_source(folder))
                            _ = (folder / '.envrc').write_text('use flake\n')
                            with mock.patch.object(nix_env, 'ensure', return_value=nix_env.Refused('not approved')):
                                self.assertFalse(offload.trusted_linux_source(folder))
                    self.assertFalse(folder.exists())
                self.assertEqual(sorted(path.relative_to(sessions) for path in sessions.rglob("*")), before)
                self.assertEqual(sentinel.read_text(), "another worker's source\n")


class LintVerbTests(unittest.TestCase):
    def test_prebuild_refuses_the_mirror_descriptor_environment_variable(self) -> None:
        name = floor_claims.MIRROR_LEASE_FDS
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "Cargo.toml"
            _ = manifest.write_text(f'''[workspace.metadata.dev.prebuild.fixture-artifact]
target = "wasm32-unknown-unknown"
env = "{name}"
for = ["fixture"]
''')
            stderr = io.StringIO()
            with mock.patch.object(prebuild, "build", return_value=1) as build, \
                 mock.patch.object(os, "execvp") as nextest, redirect_stderr(stderr):
                status = prebuild.main(["--manifest", str(manifest), "--", "cargo", "nextest", "run", "-p", "fixture"])
            self.assertEqual(status, 2, stderr.getvalue())
            self.assertEqual(stderr.getvalue(), f"prebuild: {manifest}: workspace.metadata.dev.prebuild.fixture-artifact"
                             + f".env: the runner sets {name}.\n")
            build.assert_not_called()
            nextest.assert_not_called()

    def test_build_reports_the_cargo_target_directory_after_success(self) -> None:
        lint = Path(__file__).resolve().parents[1] / "lint" / "lint"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            invoke = root / ".claude/scripts/lint/invoke.sh"
            invoke.parent.mkdir(parents=True)
            _ = invoke.write_text('run() { "$@"; }\n')
            cargo = root / "cargo"
            output = str(root / "cargo output")
            _ = cargo.write_text(f'#!{sys.executable}\nimport json, sys\n'
                + 'if sys.argv[1:] == ["build", "--workspace", "--bins"]:\n    raise SystemExit(0)\n'
                + 'assert sys.argv[1:] == ["metadata", "--no-deps", "--format-version", "1"]\n'
                + f'print(json.dumps({{"target_directory": {output!r}}}))\n')
            cargo.chmod(0o755)
            environment = {**os.environ, "HOME": str(root), "PATH": str(root) + os.pathsep + os.environ["PATH"]}
            result = subprocess.run(["bash", str(lint), "build", "--workspace", "--bins"],
                cwd=root, env=environment, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "build_target_directory=" + output + "\n")

    def test_build_metadata_receives_the_manifest_path_outside_the_workspace(self) -> None:
        for equals in (False, True):
            with self.subTest(equals=equals):
                self.check_build_metadata_option("--manifest-path", equals=equals)

    def test_build_metadata_uses_the_requested_target_directory(self) -> None:
        for equals in (False, True):
            for relative in (False, True):
                with self.subTest(equals=equals, relative=relative):
                    self.check_build_metadata_option("--target-dir", equals=equals, relative=relative)

    def check_build_metadata_option(self, option: str, *, equals: bool, relative: bool = False) -> None:
        lint = Path(__file__).resolve().parents[1] / "lint" / "lint"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            invoke = root / ".claude/scripts/lint/invoke.sh"
            invoke.parent.mkdir(parents=True)
            _ = invoke.write_text('run() { "$@"; }\n')
            workspace = root / "other workspace"
            workspace.mkdir()
            manifest = workspace / "Cargo.toml"
            _ = manifest.write_text('[workspace]\nmembers = []\n')
            output = workspace / "target"
            value = str(manifest)
            if option == "--target-dir":
                value = "relative output" if relative else str(root / "cargo output")
                output = (root / value).resolve()
            arguments = [f"{option}={value}"] if equals else [option, value]
            metadata_arguments = arguments if option == "--manifest-path" else []
            calls = root / "calls"
            cargo = root / "cargo"
            _ = cargo.write_text(
                f'#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n'
                + f'with Path({str(calls)!r}).open("a") as calls:\n'
                + '    calls.write(json.dumps({"args": sys.argv[1:], "target_dir": os.environ.get("CARGO_TARGET_DIR")}) + "\\n")\n'
                + 'if sys.argv[1] == "metadata":\n'
                + f'    output = Path(os.environ.get("CARGO_TARGET_DIR", {str(workspace / "target")!r})).resolve()\n'
                + '    print(json.dumps({"target_directory": str(output)}))\n')
            cargo.chmod(0o755)
            environment = {**os.environ, "HOME": str(root), "PATH": str(root) + os.pathsep + os.environ["PATH"]}
            _ = environment.pop("CARGO_TARGET_DIR", None)
            result = subprocess.run(["bash", str(lint), "build", "--workspace", *arguments],
                cwd=root, env=environment, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), [
                json.dumps({"args": ["build", "--workspace", *arguments], "target_dir": None}),
                json.dumps({"args": ["metadata", "--no-deps", "--format-version", "1", *metadata_arguments],
                            "target_dir": value if option == "--target-dir" else None}),
            ])
            self.assertEqual(result.stdout, "build_target_directory=" + str(output) + "\n")

    def test_check_and_mend_check_use_the_public_lint_command_without_rewrites(self) -> None:
        lint = Path(__file__).resolve().parents[1] / "lint" / "lint"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            invoke = root / ".claude/scripts/lint/invoke.sh"
            invoke.parent.mkdir(parents=True)
            _ = invoke.write_text(
                'run() { printf "%s\\n" "$@"; }\n'
                + 'invoke_mend() { printf "%s\\n" mend "$@"; }\n')
            environment = {**os.environ, "HOME": str(root), "BUILDLOG_DIR": str(root / "buildlog")}
            for verb, expected in (("check", ["cargo", "check", "--workspace", "--all-features"]),
                                   ("mend-check", ["mend", "--fail-on-warn", "--workspace", "--all-features"])):
                with self.subTest(verb=verb):
                    answer = subprocess.run(["bash", str(lint), verb, "--workspace", "--all-features"],
                                            env=environment, cwd=root, capture_output=True, text=True, check=False)
                    self.assertEqual(answer.returncode, 0, answer.stderr)
                    self.assertEqual(answer.stdout.splitlines(), expected)

    def check_scope_start(self, *, symlink: bool) -> None:
        scripts = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lint_dir = root / ".claude/scripts/lint"
            lint_dir.mkdir(parents=True)
            for name in ("lint", "scope.py"):
                _ = shutil.copy2(scripts / "lint" / name, lint_dir / name)
            library = lint_dir.parent / "lib"
            library.mkdir()
            _ = shutil.copy2(scripts / "lib/py", library / "py")
            _ = (lint_dir / "invoke.sh").write_text(
                'run() { printf "%s\\n" "$@"; }\n'
                + 'invoke_clippy() { printf "%s\\n" cargo clippy "$@"; }\n'
                + 'invoke_mend() { printf "%s\\n" cargo mend "$@"; }\n')
            workspace = root / "workspace"
            workspace.mkdir()
            _ = (workspace / "Cargo.toml").write_text('[workspace]\nmembers=["one", "two"]\n')
            for name in ("one", "two"):
                member = workspace / name
                (member / "src").mkdir(parents=True)
                _ = (member / "Cargo.toml").write_text(
                    f'[package]\nname="{name}"\nversion="0.1.0"\n')
                _ = (member / "src/lib.rs").write_text("")
            front = root / "bin"
            front.mkdir()
            metadata = {
                "packages": [{"name": name, "id": name,
                              "manifest_path": str(workspace / name / "Cargo.toml")}
                             for name in ("one", "two")],
                "workspace_members": ["one", "two"],
            }
            cargo = front / "cargo"
            _ = cargo.write_text(
                '#!/bin/sh\n[ "$1" = metadata ] || exit 99\n'
                + "printf '%s\\n' " + shlex.quote(json.dumps(metadata)) + "\n")
            cargo.chmod(0o755)
            seed_interpreter_cache(root / "cache")
            environment = {**os.environ, "HOME": str(root), "XDG_CACHE_HOME": str(root / "cache"),
                           "PATH": str(front) + os.pathsep + os.environ["PATH"]}
            _ = environment.pop("CLAUDE_PYTHON", None)
            if symlink:
                command = front / "lint"
                command.symlink_to(lint_dir / "lint")
                cwd = workspace
            else:
                command = Path("lint")
                cwd = lint_dir
            for verb, expected in (
                ("check", ["cargo", "check", "--workspace"]),
                ("clippy", ["cargo", "clippy", "--workspace", "--all-targets"]),
                ("mend", ["cargo", "mend", "--workspace"]),
            ):
                with self.subTest(verb=verb):
                    manifest = ["--manifest-path", str(workspace / "Cargo.toml")]
                    answer = subprocess.run(
                        ["bash", str(command), verb, *manifest], env=environment, cwd=cwd,
                        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(answer.returncode, 0, answer.stderr)
                    self.assertEqual(answer.stdout.splitlines(), [*expected, *manifest])

    def test_lint_symlink_in_another_folder_keeps_workspace_scope(self) -> None:
        self.check_scope_start(symlink=True)

    def test_lint_filename_in_its_folder_keeps_workspace_scope(self) -> None:
        self.check_scope_start(symlink=False)


@contextmanager
def fixture_ssh_process(stdout: bytes, stderr: bytes, status: int) -> Generator[mock.Mock]:
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        _ = output.write(stdout)
        _ = errors.write(stderr)
        _ = output.seek(0)
        _ = errors.seek(0)
        yield mock.Mock(stdout=output, stderr=errors, wait=mock.Mock(return_value=status),
                        poll=mock.Mock(return_value=status))


class RunnerCompletionTests(unittest.TestCase):
    def test_capture_stops_the_child_on_an_exception_before_registration(self) -> None:
        command = [sys.executable, "-c", "import signal; signal.pause()"]
        for group, registration in ((False, "RunningProcess"), (True, "RunningProcessGroup")):
            with (self.subTest(group=group), START_SUBPROCESS(command, start_new_session=group) as child,
                  ExitStack() as launch):
                controller = offload.ProcessController()
                if group:
                    _ = launch.enter_context(controller.own_captures())
                try:
                    with (mock.patch.object(subprocess, "Popen", return_value=child),
                          mock.patch.object(offload, registration, side_effect=KeyboardInterrupt) as register,
                          mock.patch.object(process_group, "send_process_group",
                                            wraps=process_group.send_process_group) as kill_group):
                        with self.assertRaises(KeyboardInterrupt):
                            _ = controller.capture(command)
                        register.assert_called_once_with(child)
                        self.assertEqual(child.returncode, -signal.SIGKILL)
                        if group:
                            kill_group.assert_called_once_with(child.pid, signal.SIGKILL)
                        else:
                            kill_group.assert_not_called()
                        self.assertIs(controller.active, offload.IDLE_PROCESS)
                finally:
                    child.kill()

    def test_missing_stdout_preserves_the_published_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "result"
            request = offload.OffloadRequest(root, "hana", "call", offload.ResultFile(path), (),
                                             owner="verify", holder_session="fixture",
                                             fetch=offload.FetchFolder("output"))
            result = offload.PassedOnMac(1, offload.Fetched(root / "fetched", 12))
            controller = offload.ProcessController()
            with mock.patch.object(sys, "stdout", None):
                status = offload.publish_offload_result(controller, request, result)
                offload.report_offload_completion(controller, request, result, 0)
                offload.flush_cli_output()
            self.assertEqual(status, 0)
            self.assertIn("fetch=fetched", path.read_text().splitlines())

    def test_missing_stderr_preserves_the_published_result_and_continues_recording(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "result"
            request = offload.OffloadRequest(root, "hana", "call", offload.ResultFile(path), (),
                                             owner="verify", holder_session="fixture")
            result = offload.PassedOnMac(1)
            controller = offload.ProcessController()
            with (mock.patch.object(sys, "stderr", None),
                  redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(offload, "report_placement_result", side_effect=OSError),
                  mock.patch.object(offload, "persist_attempt") as attempt):
                status = offload.publish_offload_result(controller, request, result)
                offload.report_offload_completion(controller, request, result, 0)
                offload.flush_cli_output()
            self.assertEqual(status, 0)
            self.assertIn("mac=passed", path.read_text().splitlines())
            self.assertEqual(output.getvalue(), "")
            attempt.assert_called_once()

    def test_broken_output_pipe_does_not_change_the_process_exit_status(self) -> None:
        program = (
            "from scripts.mac_test.offload import flush_cli_output\n"
            "print('Mac summary')\n"
            "flush_cli_output()\n"
            "raise SystemExit(7)\n"
        )
        reader, writer = os.pipe()
        os.close(reader)
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
        with os.fdopen(writer, "wb") as pipe:
            result = subprocess.run([sys.executable, "-c", program], stdout=pipe, stderr=subprocess.PIPE,
                                    cwd=Path(__file__).resolve().parents[2], env=environment, text=True,
                                    check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_trim_line_after_the_leftover_time_is_kept_until_the_trim_deadline(self) -> None:
        script = ("echo mac_exit=0; sleep 0.5; "
                  "echo 'mac_trim=status=0 elapsed_seconds=1 over_budget=no size_kib=1 budget_gib=1 detail='; "
                  "echo mac_cleanup=kept")
        with redirect_stdout(io.StringIO()) as streamed:
            kept = offload.ProcessController().stream_mac_run(["/bin/sh", "-c", script],
                                                              offload.CleanupAfterVerdict(30))
        self.assertIsInstance(kept, offload.ReportedMacStatus)
        if isinstance(kept, offload.ReportedMacStatus):
            self.assertEqual(kept.cleanup, offload.CleanupKept())
        self.assertIn("mac_trim=status=0", streamed.getvalue())
        with redirect_stdout(io.StringIO()) as streamed:
            cut = offload.ProcessController().stream_mac_run(["/bin/sh", "-c", script], offload.CleanupAfterVerdict(0.1))
        self.assertIsInstance(cut, offload.ReportedMacStatus)
        if isinstance(cut, offload.ReportedMacStatus):
            self.assertEqual(cut.cleanup, offload.CleanupStreamTimedOut(0.1))
        self.assertNotIn("mac_trim=", streamed.getvalue())

    def test_missing_completion_reports_the_runner_exit_without_claiming_link_loss(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            answer = offload.ProcessController().stream_mac_run([
                "/bin/sh", "-c", "echo admission-wait-ended; exit 143",
            ])
        self.assertIsInstance(answer, offload.MissingMacStatus)
        if not isinstance(answer, offload.MissingMacStatus):
            self.fail("The runner did not send a completion marker")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result"
            target = target_config.SshTarget("linux", "linux", Path(directory) / "linux.conf")
            with redirect_stdout(output), mock.patch.object(target_config, "read_targets", return_value=(target,)):
                status = offload.write_result(offload.LostMacRun(1, answer.detail), offload.ResultFile(path), target="linux")
            self.assertEqual(status, 75)
            self.assertIn("reason=runner exited with status 143 without a final status\n", path.read_text())
        self.assertIn("the linux runner exited with status 143 without a final status", output.getvalue())
        self.assertNotIn("link", output.getvalue())
        self.assertNotIn("running on natedev instead", output.getvalue())

        wire = "admission-wait-ended café\r\n"
        controller = offload.ProcessController()
        with (fixture_ssh_process(wire.encode(), b"", 143) as process,
              mock.patch.object(subprocess, "Popen", return_value=process),
              redirect_stdout(io.StringIO()) as streamed):
            answer = controller.stream_mac_run(["ssh", "fixture", "run"])
        self.assertEqual(answer, offload.MissingMacStatus(
            "runner exited with status 143 without a final status"))
        self.assertEqual(streamed.getvalue(), wire.replace("\r\n", "\n"))
        self.assertEqual(controller.attempt_evidence.traffic.transfers, [{
            "operation": "ssh_run", "sent_bytes": 3,
            "received_bytes": len(wire.encode("utf-8")), "complete": True,
        }])

        for reply in (b"mac_exit=0\r", b"mac_exit=0\r\r\n"):
            with (self.subTest(reply=reply), fixture_ssh_process(reply, b"", 0) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
                self.assertIsInstance(
                    offload.ProcessController().stream_mac_run(["ssh", "fixture", "run"]), offload.MissingMacStatus)
        with (fixture_ssh_process(b"mac_exit=0", b"", 0) as process,
              mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
            self.assertEqual(
                offload.ProcessController().stream_mac_run(["ssh", "fixture", "run"]), offload.ReportedMacStatus(0))


    def test_mac_keepalive_reports_the_first_missed_answer(self) -> None:
        diagnostic = b"Timeout, server fixture-mac not responding.\n"
        with (fixture_ssh_process(b"", diagnostic, 255) as process,
              mock.patch.object(subprocess, "Popen", return_value=process),
              mock.patch.object(time, "time", return_value=1600.0),
              mock.patch.object(time, "monotonic", return_value=650.0), redirect_stdout(io.StringIO())):
            status = offload.ProcessController().stream_mac_run(["ssh", "fixture-mac", "run"])
        self.assertEqual(status, offload.MacSshDisconnected(1600.0, 650.0, True))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configured = target_config.SshTarget("mac", "macos", root / "target.conf")
            config = eligibility.OffloadConfig(True, eligibility.SshConnectionSettings("fixture-mac", 1, 1, 600),
                                               1, 1, 1, "1", {})
            result_file = offload.ResultFile(root / "result")
            request = offload.OffloadRequest(root, "hana", "call", result_file, (),
                                             owner="verify", holder_session="fixture")
            controller = offload.ProcessController()
            hold_fixture_offload_folder(self, root / "build/hana/mac")
            with (
                mock.patch.dict(os.environ, copies_environment(root)),
                mock.patch.object(eligibility, "configured_ssh_target", return_value=configured),
                mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(100, "fixture-mac")),
                mock.patch.object(offload, "ensure_mac_disk_floor"),
                mock.patch.object(offload, "copy_tree_with_key",
                                  return_value=offload.CopiedTree(offload.KnownTreeKey("tree"))),
                mock.patch.object(offload, "remote_test_command", return_value="fixture step"),
                mock.patch.object(controller, "stream_mac_run", return_value=status),
                mock.patch.object(offload, "save_lost_native_fence", return_value=True) as save,
                mock.patch.object(time, "monotonic", return_value=650.0),
                mock.patch.object(time, "sleep") as pause,
                mock.patch.object(offload, "settle_pending_start") as settle,
                mock.patch.object(subprocess, "run", side_effect=AssertionError("Unexpected external command")),
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Unexpected external command")),
                redirect_stdout(io.StringIO()),
            ):
                result = offload.claimed_run(controller, config, request, eligibility.KnownRepository("hana"), 50.0)
                self.assertEqual(offload.publish_offload_result(controller, request, result), 75)
            self.assertEqual(result, offload.MacRunOutage(600.0, outage_since=1000.0))
            self.assertIn("outage=MAC_STATUS_MISSING\noutage_since=1000.0\n", result_file.path.read_text())
            save.assert_called_once_with(controller, request.target)
            pause.assert_not_called()
            settle.assert_not_called()

    def test_mac_verdict_beats_ssh_disconnect(self) -> None:
        with (fixture_ssh_process(b"mac_exit=42\n", b"Timeout, server fixture-mac not responding.\n", 255) as process,
              mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
            result = offload.ProcessController().stream_mac_run(["ssh", "fixture-mac", "run"])
        self.assertEqual(result, offload.ReportedMacStatus(42))

    def test_bad_verdict_and_local_ssh_errors_do_not_report_an_outage(self) -> None:
        diagnostic = b"Timeout, server fixture-mac not responding.\n"
        for stdout, stderr in ((b"mac_exit=invalid\n", diagnostic), (b"mac_exit=256\n", diagnostic),
                               (b"", b"ssh: Bad configuration option\n"),
                               (b"", b"user@fixture-mac: Permission denied (publickey).\n")):
            with (self.subTest(stdout=stdout, stderr=stderr), fixture_ssh_process(stdout, stderr, 255) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
                result = offload.ProcessController().stream_mac_run(["ssh", "fixture-mac", "run"])
                self.assertIsInstance(result, offload.MissingMacStatus)
        with mock.patch.object(subprocess, "Popen", side_effect=FileNotFoundError):
            result = offload.ProcessController().stream_mac_run(["ssh", "fixture-mac", "run"])
        self.assertEqual(result, offload.MISSING_MAC_STATUS)

    def test_native_verdict_precedes_malformed_payload_and_ssh_errors(self) -> None:
        controller = offload.ProcessController()
        controller.native_verdict = offload.NativeMacVerdictChannel(Path("fixture-fence"), "fixture-attempt")
        prefix = controller.native_verdict.prefix.encode()
        bad_config = b"/fixture/ssh_config: line 2: Bad configuration option: bad\n"
        transport = b"client_loop: send disconnect: Broken pipe\n"
        for output, errors, expected in (
            (prefix + b"mac_ex", transport, offload.MalformedMacVerdict()),
            (prefix.rstrip(), transport, offload.MalformedMacVerdict()),
            (prefix.rstrip() + b"\tmac_exit=0\n", transport, offload.MalformedMacVerdict()),
            (prefix + b"mac_exit=4", transport, offload.MalformedMacVerdict()),
            (prefix + b"mac_ex", transport + bad_config, offload.MalformedMacVerdict()),
            (prefix + b"mac_exit=42\n" + prefix + b"mac_ex", transport + bad_config, offload.ReportedMacStatus(42)),
            (b"", transport + bad_config, offload.MacSshLocalError(bad_config.decode().strip())),
        ):
            with (self.subTest(output=output, errors=errors),
                  fixture_ssh_process(output, errors, 255) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
                self.assertEqual(controller.stream_mac_run(["ssh", "fixture", "run"]), expected)

    def test_later_invalid_legacy_status_resets_the_result(self) -> None:
        for output, expected in (
            (b"mac_exit=0\nmac_exit=256\n", offload.MissingMacStatus("runner exited with status 0 without a final status")),
            (b"mac_exit=0\nmac_exit=bad\n", offload.MissingMacStatus("runner exited with status 0 without a final status")),
            (b"mac_exit=256\nmac_exit=4", offload.ReportedMacStatus(4)),
        ):
            with (self.subTest(output=output), fixture_ssh_process(output, b"", 0) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO())):
                self.assertEqual(offload.ProcessController().stream_mac_run(["ssh", "fixture", "run"]), expected)

    def test_ssh_config_errors_and_runner_output_do_not_prove_transport_loss(self) -> None:
        errors = b"/fixture/ssh_config: line 2: Bad configuration option: bad\n"
        for stdout, stderr, expected in (
            (b"", errors, offload.MissingMacStatus("runner exited with status 255 without a final status")),
            (b"mac_exit=42\n", errors, offload.ReportedMacStatus(42)),
            (b"Timeout, server fixture-mac not responding.\n", b"",
             offload.MissingMacStatus("runner exited with status 255 without a final status")),
            (b"", b"", offload.MissingMacStatus("runner exited with status 255 without a final status")),
            (b"mac_exit=", b"client_loop: send disconnect: Broken pipe\n",
             offload.MacSshDisconnected(1600.0, 650.0, False)),
        ):
            with (self.subTest(stdout=stdout, stderr=stderr), fixture_ssh_process(stdout, stderr, 255) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process),
                  mock.patch.object(time, "time", return_value=1600.0),
                  mock.patch.object(time, "monotonic", return_value=650.0), redirect_stdout(io.StringIO())):
                self.assertEqual(offload.ProcessController().stream_mac_run(["ssh", "fixture-mac", "run"]), expected)

    def test_native_runner_log_does_not_supply_an_attempt_verdict(self) -> None:
        controller = offload.ProcessController()
        controller.native_verdict = offload.NativeMacVerdictChannel(Path("fixture-fence"), "fixture-attempt")
        prefix = controller.native_verdict.prefix.encode()
        transport = b"client_loop: send disconnect: Broken pipe\n"
        for output in (b"mac_exit=0\n", b"dispatch_mac_verdict=another-attempt mac_exit=0\n"):
            with (self.subTest(output=output), fixture_ssh_process(output, transport, 255) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as log):
                answer = controller.stream_mac_run(["ssh", "fixture", "run"])
            self.assertIsInstance(answer, offload.MacSshDisconnected)
            self.assertIn(output.decode(), log.getvalue())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            channel = controller.native_verdict
            reporter = subprocess.run([
                sys.executable, "-B", "-c", offload.MAC_VERDICT_REPORTER, str(channel.fence), channel.key,
                "nextest", "4096", "1024", sys.executable, "-c", "print('mac_exit=0'); raise SystemExit(42)",
            ], env={**os.environ, "HOME": str(root)}, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertIn(b"mac_exit=0\n", reporter.stdout)
            self.assertTrue(reporter.stdout.endswith(prefix + b"mac_exit=42\nmac_exit=42\n"))
            self.assertEqual((root / "fixture-fence.verdict").read_bytes(), prefix + b"mac_exit=42\n")
        with (fixture_ssh_process(reporter.stdout, transport, 255) as process,
              mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as log):
            self.assertEqual(controller.stream_mac_run(["ssh", "fixture", "run"]), offload.ReportedMacStatus(42))
        self.assertNotIn("mac_exit=42", log.getvalue())

    def test_busy_removal_before_ssh_disconnect_leaves_start_pending(self) -> None:
        controller = offload.ProcessController()
        controller.native_verdict = offload.NativeMacVerdictChannel(Path("fixture-fence"), "fixture-attempt")
        key = "a" * 32
        controller.mirror_launch_refusal_key = key
        record = (floor_claims.MIRROR_REFUSAL_RESULT + key + ' {"session": "claim-holder"}\n').encode()
        transport = b"client_loop: send disconnect: Broken pipe\n"
        for refusal, extra in (
            (b'held by session claim-holder (gate tests)', b""),
            (b'held by repository claim {"session": "claim-holder", "what": "gate tests"}', b""),
            (b'held by session claim-holder', b""),
            (b'held by a live claim', b""),
            (b'held by session claim-holder', record),
        ):
            output = b"test running\ncopies: /mirror/hana: busy; " + refusal + b"\n"
            with (self.subTest(refusal=refusal, record=extra), fixture_ssh_process(output + extra, transport, 255) as process,
                  mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as log):
                answer = controller.stream_mac_run(["ssh", "fixture", "run"])
                self.assertIsInstance(controller.pending, offload.PendingStartOperation)
                self.assertIsInstance(controller.attempt_evidence.execution, execution_identity.ExecutionEvidenceUnavailable)
                self.assertIsInstance(answer, offload.MacSshDisconnected)
                self.assertIn(output.decode(), log.getvalue())
                self.assertNotIn(floor_claims.MIRROR_REFUSAL_RESULT, log.getvalue())

    def test_capture_timeout_closes_the_pipes_before_reaping(self) -> None:
        arguments = ["ssh", "fixture", "true"]
        controller = offload.ProcessController()
        with io.BytesIO() as stdout, io.BytesIO() as stderr:
            def reap() -> int:
                self.assertTrue(stdout.closed)
                self.assertTrue(stderr.closed)
                return -9

            communicate = mock.Mock(side_effect=[subprocess.TimeoutExpired(arguments, 1, b"partial"), (b"partial", b"")])
            wait = mock.Mock(side_effect=reap)
            process = mock.Mock(stdout=stdout, stderr=stderr, communicate=communicate, wait=wait)
            with mock.patch.object(subprocess, "Popen", return_value=process):
                result = controller.capture(arguments, offload.CommandTimeLimit(1))
            self.assertIsInstance(result, offload.CommandTimedOut)
            communicate.assert_called_once_with(timeout=1)
            wait.assert_called_once_with()
            self.assertFalse(controller.attempt_evidence.traffic.transfers[0]["complete"])

    def test_release_deadline_stops_the_helpers_ssh_child(self) -> None:
        ssh = """
import socket
import sys

with socket.socket(fileno=int(sys.argv[1])) as peer:
    peer.sendall(b"+")
    peer.recv(1)
"""
        helper = """
import subprocess
import sys

fd = int(sys.argv[1])
subprocess.run([sys.executable, "-I", "-S", "-c", sys.argv[2], str(fd)], pass_fds=(fd,), check=True)
"""
        controller = offload.ProcessController()
        identity = claim_state.ClaimIdentity("fixture-claim", "fixture-episode", "fixture-attempt")
        controller.claim_identity = identity
        reader, sender = socket.socketpair()
        with reader, sender:
            reader.settimeout(TEST_HANG_GUARD_SECS)

            def start(arguments: Sequence[str], *, stdin: int | None = None, stdout: int, stderr: int,
                      start_new_session: bool = False, env: Mapping[str, str] | None = None,
                      pass_fds: tuple[int, ...] = (),
                      ) -> subprocess.Popen[bytes]:
                self.assertEqual(arguments[2], "release")
                self.assertEqual(pass_fds, ())
                descriptor = sender.fileno()
                process = START_SUBPROCESS([sys.executable, "-I", "-S", "-c", helper, str(descriptor), ssh],
                                            stdin=stdin, stdout=stdout, stderr=stderr, pass_fds=(descriptor,),
                                            start_new_session=start_new_session, env=env)
                sender.close()
                try:
                    self.assertEqual(reader.recv(1), b"+")
                except BaseException:
                    process.kill()
                    _ = process.wait()
                    raise
                return process

            with mock.patch.object(subprocess, "Popen", side_effect=start):
                result = offload.release_claim(controller, deadline=offload.CommandTimeLimit(1))

            self.assertIsInstance(result, offload.ClaimReleaseUnconfirmed)
            self.assertEqual(controller.claim_identity, identity)
            reader.settimeout(1)
            try:
                self.assertEqual(reader.recv(1), b"")
            except TimeoutError:
                self.fail("The SSH child survived the claim release deadline")

    def test_split_utf8_tail_preserves_status_and_counts_raw_bytes(self) -> None:
        wire = b"mac_test: tail fragment: \xa9\nmac_exit=42\nmac_cleanup=kept\n"
        controller = offload.ProcessController()
        with (fixture_ssh_process(wire, b"", 0) as process,
              mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as output):
            result = controller.stream_mac_run(["ssh", "fixture", "run"])
        self.assertEqual(result, offload.ReportedMacStatus(42, offload.CleanupKept()))
        self.assertEqual(output.getvalue(), "mac_test: tail fragment: \ufffd\n")
        self.assertEqual(controller.attempt_evidence.traffic.transfers, [{
            "operation": "ssh_run", "sent_bytes": 3,
            "received_bytes": len(wire), "complete": True,
        }])


class CompletedRunSyncTests(unittest.TestCase):
    def test_finished_runs_exchange_after_release_and_preserve_results(self) -> None:
        for status in (0, 42):
            for fails in (False, True):
                with self.subTest(status=status, fails=fails), tempfile.TemporaryDirectory() as directory:
                    self.check_finished_run(Path(directory), "mac", status, fails)

    def check_finished_run(self, root: Path, target: str, status: int, fails: bool) -> None:
        configured = target_config.SshTarget(target, "linux" if target == "linux" else "macos", root / "target.conf")
        config = eligibility.OffloadConfig(True, eligibility.SshConnectionSettings("linux-build", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS), 1, 1, 1, "1", {})
        request = offload.OffloadRequest(root, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify", target=target, holder_session="fixture-session")
        controller = offload.ProcessController()
        # A claimed run holds the exact claim that it releases.
        controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        output = io.StringIO()

        def release(_controller: offload.ProcessController, _target: str) -> None:
            self.assertEqual(exchange.call_count, 0)

        def exchange_records(*_args: object) -> int:
            released.assert_called_once_with(controller, target)
            if fails:
                raise OSError("fixture exchange failure")
            return 0

        with (
            mock.patch.dict(os.environ, copies_environment(root)),
            mock.patch.object(eligibility, "configured_ssh_target", return_value=configured),
            mock.patch.object(offload, "expected_linux_parity", return_value={}),
            mock.patch.object(offload, "copy_tracked_scripts", return_value=True),
            mock.patch.object(offload, "copy_tree_with_key", return_value=offload.CopiedTree(offload.KnownTreeKey("tree"))),
            mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(100, "linux-build")),
            mock.patch.object(offload, "remote_test_command", return_value="fixture step"),
            mock.patch.object(controller, "stream_mac_run", return_value=offload.ReportedMacStatus(status, offload.CleanupKept())),
            mock.patch.object(offload, "release_claim", side_effect=release) as released,
            mock.patch.object(time, "monotonic", return_value=5),
            mock.patch.object(buildlog_store, "root", return_value=root),
            mock.patch.object(buildlog_store, "host_name", return_value="natedev"),
            mock.patch.object(buildlog_sync, "configured_peers", return_value=(buildlog_sync.SyncPeer("linux", "linux-build"),)),
            mock.patch.object(buildlog_record, "target_hosts", return_value=("linux-build",)),
            mock.patch.object(buildlog_record, "sync_config", return_value={
                "sync.connect_timeout_s": "3", "sync.reach_timeout_s": "7", "sync.rsync_timeout_s": "11"}),
            mock.patch.object(buildlog_health, "write_snapshot"),
            mock.patch.object(buildlog_sync, "sync_peer", side_effect=exchange_records) as exchange,
            mock.patch.object(subprocess, "run", side_effect=AssertionError("No external command expected")),
            mock.patch.object(subprocess, "Popen", side_effect=AssertionError("No child process expected")),
            redirect_stdout(output),
        ):
            folder = offload.HeldOffloadFolder(root / "build/hana/mac")
            token = offload.offload_fixed_folder.set(folder)
            try:
                result = offload.claimed_run(controller, config, request, eligibility.KnownRepository("hana"), 1)
                self.assertIs(controller.fixed_clearance, offload.FixedOffloadClearance.PERMITTED)
                released.assert_not_called()
            finally:
                offload.offload_fixed_folder.reset(token)
            _ = offload.finish_offload_claim(controller, target)
        expected = offload.PassedOnMac(4) if status == 0 else offload.FailedOnMac(status, 4)
        self.assertEqual(result, expected)
        released.assert_called_once_with(controller, target)
        if target == "linux":
            self.assertEqual(exchange.call_args.args[0], buildlog_sync.SyncPeer("linux", "linux-build"))
            self.assertEqual(exchange.call_args.args[-2:], (7, 11))
            self.assertEqual(output.getvalue().count("exchange failed"), int(fails))


class OffloadSettingsTests(unittest.TestCase):
    root: Path = Path()
    settings: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = self.root / "mac_test.conf"
        _ = write_config_fixture(self.settings,
            "host=mac\nmirror_root=~/.local/state/mac-test/test-mirror\n"
            + "linux_only.cargo-liner=\nmac_budget_gib=24\nconnect_timeout_s=6\n"
            + "probe_timeout_s=15\nleftover_timeout_s=10\nunreachable_backoff_s=300\nfree_floor_gib=100\n")
        _ = write_config_fixture(self.root / "build_targets.conf", "platform.mac=macos\nunreachable_wait_seconds=45\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **copies_environment(self.root, configuration=self.settings.parent),
            "MAC_TEST_CONFIG": str(self.settings),
            "MAC_TEST_STATE_DIR": str(self.root / "state"),
        })))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.root))
        _ = self.enterContext(mock.patch("subprocess.run", side_effect=AssertionError("No external command expected")))
        _ = self.enterContext(mock.patch("subprocess.Popen", side_effect=AssertionError("No external command expected")))

    def test_mac_summary_write_failure_preserves_the_published_result(self) -> None:
        def place(request: offload.OffloadRequest, *_arguments: object) -> offload.OffloadRequest:
            return request

        for options, outcome, prefix, field in (
            (("--fetch", "output"), offload.PassedOnMac(1, offload.Fetched(self.root / "fetched", 12)),
             "mac_test: fetched", "fetch=fetched"),
            (("--verb", "mend-fix"), offload.PassedOnMac(1, fix=fix_return.FixNone()),
             "mac_test: the Mac fix pass passed", "fix=none"),
        ):
            with self.subTest(options=options):
                path = self.root / (field.partition("=")[0] + ".result")
                argv = ["offload", "run", "--repo-root", str(self.root), "--call-id", "call",
                        "--result", str(path), *options]
                file_at_summary: list[str] = []

                def write_output(message: str) -> int:
                    if message.startswith(prefix):
                        file_at_summary.append(path.read_text())
                        raise BrokenPipeError("The fixture cannot print the Mac summary")
                    return len(message)

                with (mock.patch.object(sys, "argv", argv),
                      redirect_stdout(io.StringIO()),
                      mock.patch.object(sys.stdout, "write", side_effect=write_output),
                      mock.patch.object(override_guard, "refuse_overrides"),
                      mock.patch.object(copies, "source_owner", return_value="fixture"),
                      mock.patch.object(offload, "holder_session", return_value="fixture"),
                      mock.patch.object(offload, "restore_ignored_interrupt_default"),
                      mock.patch.object(offload, "submit_direct_placement", side_effect=place),
                      mock.patch.object(offload, "run_offload", return_value=outcome),
                      mock.patch.object(offload, "report_placement_result") as placement_report,
                      mock.patch.object(offload, "persist_attempt") as attempt_record):
                    status = offload.main()
                self.assertEqual(status, 0)
                result = path.read_text()
                self.assertEqual(file_at_summary, [result])
                self.assertEqual(result.splitlines()[:2], ["mac=passed", "reason="])
                self.assertIn(field, result.splitlines())
                placement_report.assert_called_once()
                attempt_record.assert_called_once()

    def test_after_verdict_time_adds_the_trim_time_only_to_runs_that_trim(self) -> None:
        _ = write_config_fixture(self.settings, "leftover_timeout_s=10\nfloor_sweep_timeout_s=180\n", template="mac_test")
        config = eligibility.read_config(self.settings)
        request = offload.OffloadRequest(self.root, "hana", "fixture-call", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        self.assertEqual(offload.after_verdict_seconds(config, request), 190)
        self.assertEqual(offload.after_verdict_seconds(config, replace(request, fetch=offload.FetchFolder("target/shots"))),
                         10)
        for words in (("--target-dir", "out"), ("--target-dir=out",)):
            with self.subTest(words=words):
                self.assertEqual(offload.after_verdict_seconds(config, replace(request, nextest_words=words)), 10)

    def test_mac_command_sends_repository_identity_only_when_nonempty(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        config = eligibility.read_config(self.settings)
        request = offload.OffloadRequest(self.root, "hana", "fixture-call", offload.NO_RESULT_FILE, (), owner="verify", holder_session="fixture-session")
        for key in ("https://example.com/team/hana", "git-root:/source with spaces/hana", ""):
            with self.subTest(key=key):
                words = shlex.split(offload.remote_test_command(
                    config, request, eligibility.KnownRepository("hana"), history_key=key,
                ))
                assignments = [word for word in words if word.startswith("BUILDLOG_REPO_IDENTITY=")]
                self.assertEqual(assignments, [f"BUILDLOG_REPO_IDENTITY={key}"] if key else [])

    def test_ssh_target_state_path_needs_no_registry(self) -> None:
        with mock.patch.object(target_config, "read_targets", side_effect=AssertionError("No registry read expected")):
            self.assertEqual(eligibility.ssh_target_state_directory("linux"), self.root / ".local/state/build-targets/linux")
            self.assertEqual(eligibility.ssh_target_state_directory("mac"), self.root / "state")
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(self.root / "build-targets")}):
                self.assertEqual(eligibility.ssh_target_state_directory("linux"), self.root / "build-targets/linux")
                self.assertEqual(eligibility.ssh_target_state_directory("mac"), self.root / "state")
            with mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": "~/private-targets", "HOME": str(self.root)}):
                self.assertEqual(eligibility.ssh_target_state_directory("linux"), self.root / "private-targets/linux")

    def test_ssh_target_state_path_refuses_invalid_names(self) -> None:
        for target in (".", "..", "../linux", "/tmp/linux", "linux/other"):
            with self.subTest(target=target), self.assertRaises(target_config.ConfigError):
                _ = eligibility.ssh_target_state_directory(target)

    def test_explicit_settings_path_controls_every_offload_field(self) -> None:
        _ = write_config_fixture(self.settings, "mirror_busy_backoff_s=37\n", template="mac_test")
        for filename, budget_key in (("other-mac.conf", "mac_budget_gib"),
                                     ("linux.conf", "target_budget_gib")):
            with self.subTest(settings=filename):
                settings = self.root / filename
                _ = write_config_fixture(settings, "host=other-mac\nconnect_timeout_s=2\nprobe_timeout_s=3\n"
                    + f"unreachable_backoff_s=4\nfree_floor_gib=5\n{budget_key}=6\n"
                    + "mac_budget_gib.hana=7\nlinux_only.hana=local-package\nmirror_busy_backoff_s=91\n", template="mac_test")
                config = eligibility.read_config(settings)
                self.assertTrue(config.enabled)
                self.assertEqual(config.host, "other-mac")
                self.assertEqual(config.connect_timeout_s, 2.0)
                self.assertEqual(config.probe_timeout_s, 3.0)
                self.assertEqual(config.unreachable_backoff_s, 4.0)
                self.assertEqual(config.free_floor_gib, 5.0)
                self.assertEqual(config.default_target_budget_gib, "6")
                self.assertEqual(config.values["mac_budget_gib.hana"], "7")
                self.assertEqual(config.values["linux_only.hana"], "local-package")
                self.assertEqual(config.mirror_busy_backoff_s, 37)

    def test_explicit_mac_settings_cannot_bypass_the_nextest_summary_limit(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        request = offload.OffloadRequest(self.root, "hana", "log-limit", offload.NO_RESULT_FILE, (),
                                        owner="verify", holder_session="fixture-session")
        ceiling = conf.read(nextest_log.DEFAULT_SETTINGS).whole(nextest_log.SUMMARY_BYTES)
        larger = ceiling + 1
        source = self.settings.read_text()
        summary = (rf"^(?:{re.escape(conf_reads.SHIFT_MARK)}[^\n]*\n)?"
                   + rf"# whole: [^\n]*\n{nextest_log.SUMMARY_BYTES}=[^\n]*$")
        for limit in ("", f"# whole: 1..{larger}\n"):
            with self.subTest(limit=limit):
                settings = self.root / "summary-limit.conf"
                contents, replacements = re.subn(summary, f"{limit}{nextest_log.SUMMARY_BYTES}={larger}",
                                                 source, flags=re.MULTILINE)
                self.assertEqual(replacements, 1)
                _ = settings.write_text(contents)
                config = eligibility.read_config(settings)
                error = f"Summary limit must be at most {ceiling}" if limit else nextest_log.SUMMARY_BYTES
                with (mock.patch.object(subprocess, "run", RUN_SUBPROCESS),
                      mock.patch.object(subprocess, "Popen", START_SUBPROCESS),
                      self.assertRaisesRegex(conf.Unusable, error)):
                    _ = offload.remote_test_command(config, request, HANA)

    def test_explicit_mac_settings_use_host_only_nextest_limits(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        host = conf.local_host_key_name()
        source = self.settings.read_text()
        for key, value in ((nextest_log.TAIL_BYTES, 36), (nextest_log.SUMMARY_BYTES, 52)):
            source = re.sub(rf"^{key}=\d+$", f"{key}.{host}={value}", source, flags=re.MULTILINE)
        _ = self.settings.write_text(source)
        config = eligibility.read_config(self.settings)
        request = offload.OffloadRequest(self.root, "hana", "log-limit", offload.NO_RESULT_FILE, (),
                                        owner="verify", holder_session="fixture-session")
        with mock.patch.object(subprocess, "run", RUN_SUBPROCESS), mock.patch.object(subprocess, "Popen", START_SUBPROCESS):
            self.assertIn(" run 36 52 ", offload.remote_test_command(config, request, HANA))

    def test_sender_normalizes_multiline_tool_versions_before_parity(self) -> None:
        versions = {"rustc": " rustc fixture \n", "nextest":
            " cargo-nextest 0.9.143  \n release: 0.9.143\n commit: abc\n date: today\n host: linux \n",
            "mend": " mend fixture \n", "git": "fixture-commit\n"}
        controller = offload.ProcessController()

        def capture(arguments: Sequence[str],
                    deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT) -> offload.CapturedCommandResult:
            del deadline
            name = "nextest" if arguments[:2] == ["cargo", "nextest"] else "mend" if arguments[0] == "cargo" else arguments[0]
            return offload.CommandOutput(0, versions[name], "")

        with mock.patch.object(controller, "capture", side_effect=capture):
            expected = offload.expected_linux_parity(controller, eligibility.read_config(self.settings))

        self.assertNotIsInstance(expected, offload.UnavailableToolParity)
        if isinstance(expected, offload.UnavailableToolParity):
            self.fail("The sender must read all fixture versions")
        self.assertEqual(expected["nextest"],
            "cargo-nextest 0.9.143 release: 0.9.143 commit: abc date: today host: linux")
        self.assertEqual((expected["rustc"], expected["mend"], expected["scripts_commit"]),
                         ("rustc fixture", "mend fixture", "fixture-commit"))

    def test_no_argument_config_reader_uses_the_file_values(self) -> None:
        config = eligibility.read_config()
        self.assertEqual(config, eligibility.read_config(self.settings))
        self.assertTrue(config.enabled)
        self.assertEqual(config.free_floor_gib, 100)
        self.assertEqual(config.host, "mac")

    def test_no_argument_config_reader_uses_conf_dir(self) -> None:
        _ = write_config_fixture(self.settings, "host=environment-mac\nprobe_timeout_s=7\n", template="mac_test")
        config = eligibility.read_config()
        self.assertEqual(config.host, "environment-mac")
        self.assertEqual(config.probe_timeout_s, 7)
        self.assertEqual(config.connect_timeout_s, 6)

    @mock.patch("subprocess.run", new=RUN_SUBPROCESS)
    @mock.patch("subprocess.Popen", new=START_SUBPROCESS)
    def test_path_reader_recovers_invalid_numbers_from_its_history(self) -> None:
        commit_config_fixture(self.settings)
        _ = write_config_fault(self.settings,
            "connect_timeout_s=bad\nprobe_timeout_s=0\nunreachable_backoff_s=-1\nfree_floor_gib=nan\n")
        warning = io.StringIO()
        with redirect_stderr(warning):
            config = eligibility.read_config(self.settings)
        self.assertEqual(
            (config.connect_timeout_s, config.probe_timeout_s, config.unreachable_backoff_s, config.free_floor_gib),
            (6.0, 15.0, 300.0, 100.0),
        )
        self.assertIn("connect_timeout_s", warning.getvalue())
        self.assertIn("free_floor_gib", warning.getvalue())
        # An explicit new file with no good revision cannot recover.
        unknown = self.root / "uncommitted.conf"
        _ = unknown.write_text("")
        with redirect_stderr(io.StringIO()), self.assertRaises(conf.Unusable):
            _ = eligibility.read_config(unknown)

    def test_ssh_keepalive_count_follows_the_unreachable_wait(self) -> None:
        for wait, count in ((45, 3), (50, 4), (600, 40)):
            with self.subTest(wait=wait):
                _ = write_config_fixture(self.root / "build_targets.conf",
                                         f"platform.mac=macos\nunreachable_wait_seconds={wait}\n")
                options = offload.ssh_options(eligibility.read_config(self.settings).connection)
                self.assertEqual(options[-4:], ["-o", "ServerAliveInterval=15", "-o", f"ServerAliveCountMax={count}"])

    def test_reachability_probe_runs_only_a_read_only_remote_command(self) -> None:
        _ = write_config_fixture(self.settings, "host=other-mac\nconnect_timeout_s=2\nprobe_timeout_s=3\n", template="mac_test")
        config = eligibility.read_config(self.settings)
        controller = offload.ProcessController()
        calls: list[tuple[list[str], offload.CommandDeadline]] = []

        def capture(
            arguments: list[str],
            deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT,
        ) -> offload.CapturedCommandResult:
            calls.append((arguments, deadline))
            return offload.CommandOutput(0, "", "")

        with mock.patch.object(controller, "capture", side_effect=capture):
            self.assertEqual(offload.probe_reachability(controller, config), offload.ReachableHost())
        self.assertEqual(len(calls), 1)
        arguments, deadline = calls[0]
        self.assertEqual(arguments[:-1], [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "other-mac",
        ])
        self.assertEqual(arguments[-1], "true")
        self.assertNotRegex(arguments[-1], r"\b(?:mkdir|touch|tee|rm|mv|cp)\b|[>]")
        self.assertEqual(deadline, offload.CommandTimeLimit(3.0))
        self.assertFalse((self.root / "state").exists())

    def test_failed_reachability_command_reports_unreachable(self) -> None:
        config = eligibility.read_config(self.settings)
        failures: tuple[offload.CapturedCommandResult, ...] = (
            offload.CommandOutput(255, "", "connection refused"),
            offload.CommandOutput(1, "", "remote command failed"),
            offload.COMMAND_TIMED_OUT,
            offload.COMMAND_COULD_NOT_START,
        )
        for failure in failures:
            with self.subTest(result=type(failure).__name__):
                controller = offload.ProcessController()
                with mock.patch.object(controller, "capture", return_value=failure):
                    result = offload.probe_reachability(controller, config)
                self.assertIsInstance(result, offload.UnreachableHost)
                if isinstance(result, offload.UnreachableHost):
                    self.assertTrue(result.reason)

    def test_resource_probe_needs_no_process_count_and_ignores_legacy_counts(self) -> None:
        wire = "free_gib=120\nhost=Mac\nrc=0\n"
        expected = offload.ProbeSnapshot(120.0, "Mac")
        self.assertEqual(offload.parse_probe(wire), expected)
        self.assertEqual(offload.parse_probe("procs=12\n" + wire), expected)
        self.assertEqual(offload.parse_probe("procs=unreadable\n" + wire), expected)
        self.assertNotIn("processes", {field.name for field in fields(expected)})
        script = offload.probe_script(eligibility.KnownRepository("hana"))
        self.assertNotIn("pgrep", script)
        self.assertNotIn("procs", script)

    def test_leftover_check_requires_count_and_printed_success_on_the_named_host(self) -> None:
        config = eligibility.read_config(self.settings)
        for answer, expected in (("leftovers=0\nrc=0\n", offload.LeftoversEnded()),
                                 ("leftovers=4\nrc=0\n", offload.LeftoversRemain(4))):
            with self.subTest(answer=answer):
                response = subprocess.CompletedProcess(["ssh"], 0, answer, "")
                with mock.patch.object(subprocess, "run", return_value=response) as run:
                    self.assertEqual(offload.check_leftovers(config.connection, "kept-host", HANA), expected)
                arguments = cast(list[str], run.call_args.args[0])
                self.assertEqual(arguments[:-1], ["ssh", *offload.ssh_options(config.connection), "kept-host"])
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
                self.assertIn('uid=$(id -u) || return 1', arguments[-1])
                self.assertIn('pgrep -u "$uid" -f "$mirror_command_pattern"', arguments[-1])
                self.assertIn(f"mirror_command_pattern={shlex.quote(HANA_COMMAND_PATTERN)}\n", arguments[-1])
        for answer in ("leftovers=0\n", "rc=0\n", "leftovers=-1\nrc=0\n", "leftovers=bad\nrc=0\n"):
            with self.subTest(answer=answer):
                response = subprocess.CompletedProcess(["ssh"], 0, answer, "")
                with mock.patch.object(subprocess, "run", return_value=response):
                    result = offload.check_leftovers(config.connection, "kept-host", HANA)
                self.assertIsInstance(result, offload.LeftoverCheckFailed)
                if isinstance(result, offload.LeftoverCheckFailed):
                    self.assertIn("answer could not be read", result.reason)

    def test_leftover_check_reports_timeout_start_failure_and_ssh_error(self) -> None:
        config = eligibility.read_config(self.settings)
        for error, expected in ((subprocess.TimeoutExpired("ssh", 10), "timed out after 10"),
                                (FileNotFoundError("ssh missing"), "could not start")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(subprocess, "run", side_effect=error):
                    result = offload.check_leftovers(config.connection, "kept-host", HANA)
                self.assertIsInstance(result, offload.LeftoverCheckFailed)
                if isinstance(result, offload.LeftoverCheckFailed):
                    self.assertIn(expected, result.reason)
                    self.assertIn("10", result.reason)
        response = subprocess.CompletedProcess(["ssh"], 255, "", "connection\n refused\tby host")
        with mock.patch.object(subprocess, "run", return_value=response):
            result = offload.check_leftovers(config.connection, "kept-host", HANA)
        self.assertIsInstance(result, offload.LeftoverCheckFailed)
        if isinstance(result, offload.LeftoverCheckFailed):
            self.assertEqual(result.reason, "connection refused by host")

    @mock.patch("subprocess.run", new=RUN_SUBPROCESS)
    @mock.patch("subprocess.Popen", new=START_SUBPROCESS)
    def test_leftover_check_uses_configured_timeout_and_reports_it(self) -> None:
        _ = write_config_fixture(self.settings, "leftover_timeout_s=0.125\n", template="mac_test")
        config = eligibility.read_config(self.settings)
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 0.125)) as run:
            result = offload.check_leftovers(config.connection, "kept-host", HANA)
        self.assertEqual(run.call_args.kwargs["timeout"], 0.125)
        self.assertEqual(result, offload.LeftoverCheckFailed("SSH leftover check timed out after 0.125 s"))
        self.settings.unlink()
        _ = write_config_fixture(self.settings, "leftover_timeout_s=10\n")
        commit_config_fixture(self.settings)
        for value in ("bad", "0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                _ = write_config_fixture(self.settings, f"leftover_timeout_s={value}\n", template="mac_test")
                warning = io.StringIO()
                with redirect_stderr(warning):
                    self.assertEqual(eligibility.read_config(self.settings).leftover_timeout_s, 10)
                self.assertIn("leftover_timeout_s", warning.getvalue())

    def test_probe_mirror_lease_stays_under_the_temporary_root(self) -> None:
        request = offload.OffloadRequest(self.root, "hana", "probe-start", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        mirror = offload.request_mirror(eligibility.read_config(self.settings), request, eligibility.KnownRepository("hana"))
        self.assertTrue(copies.remote_lease_path(mirror).is_relative_to(self.root))

    def test_probe_that_cannot_start_reports_its_limit_through_run(self) -> None:
        from scripts.build_queue import admission_protocol as wire, placement
        from scripts.build_queue.admission_test_support import AdmissionFixture
        from scripts.build_queue import admission_records as records, admission_service
        from scripts.build_hold.owning_session import NoOwningSession

        _ = write_config_fixture(self.settings, "linux_only.hana=\nprobe_timeout_s=2.5\n", template="mac_test")
        with mock.patch.object(admission_service, "loaded_git_revision", return_value="fixture"):
            fixture = self.enterContext(AdmissionFixture(root=self.root))
        start = records.process_start_time(os.getpid())
        assert start is not None
        local = fixture.request(owner=wire.Owner(os.getpid(), start))
        target = placement.PlacementDestination("mac", "mac", "mac", claim_state.RepositoryScope("hana"))
        constraints = placement.PlacementConstraints(execution_identity.SourceKeyUnavailable("the fixture has no tree key"),
            ("cargo", "nextest", "run"), str(self.root), "hana", NoOwningSession(),
            (placement.PlacementCandidate(target),), placement.PinnedHost("mac"))
        request = wire.PlacementRequest(local.episode,
            placement.SubmittingOwner(fixture.server.host, local.owner.pid, local.owner.start_time),
            local.since, local.profile, constraints, identity=local.identity, code_version=local.code_version)
        fixture.server.publish_host_evidence(placement.FreshHostEvidence(
            fixture.server.host_evidence_key(request, target), fixture.clock.now(), "", placement.AllowedHost()))
        assigned, = fixture.server.handle_request(request)
        self.assertIsInstance(assigned, wire.Assignment)
        assignment_file = self.root / "probe.assignment"
        _ = assignment_file.write_text(wire.encode_reply(assigned))
        _ = self.enterContext(fixture.serving())
        destination = self.root / "result"
        responses = [offload.COMMAND_COULD_NOT_START, offload.CommandOutput(0, "", "")]
        history_key = "https://fixture.invalid/hana"
        mirror = claim_state.ResolvedMacMirror(history_key, "hana", "hana.json", "hana", str(self.root))
        saved = mirror.claim_repository(history_key=claim_state.KnownMacHistoryKey(history_key))
        checkout = self.root / "mac"
        checkout.mkdir()
        holder = """
import json
import sys

print("build_folder=" + json.dumps(sys.argv[1]), flush=True)
if sys.stdin.read(1) != "+":
    sys.exit(1)
print("build_folder_confirmed", flush=True)
if sys.stdin.read(1) != "\\n":
    sys.exit(1)
print("build_folder_cleared", flush=True)
"""

        def start_holder(arguments: Sequence[str], *, stdin: int, stdout: int, stderr: int | IO[bytes],
                         text: bool) -> subprocess.Popen[bytes]:
            self.assertEqual(arguments[0], "ssh")
            self.assertEqual(shlex.split(arguments[-1])[2:5], ["hold-offload-folder", "mac", "hana"])
            self.assertFalse(text)
            return START_SUBPROCESS([sys.executable, "-I", "-S", "-c", holder, str(checkout)],
                                    cwd=self.root, stdin=stdin, stdout=stdout, stderr=stderr)

        def complete_claim(controller: offload.ProcessController, arguments: Sequence[str],
                           attempt: offload.LocalClaimAttempt) -> None:
            claim = claim_state.ClaimIdentity(
                arguments[arguments.index("--claim-id") + 1], arguments[arguments.index("--episode") + 1],
                arguments[arguments.index("--attempt") + 1])
            controller.claim_identity = claim
            controller.mac_repository = saved
            attempt.answer = offload.FreshMacClaim()

        with mock.patch.object(sys, "argv", ["offload.py", "run", "--repo-root", str(self.root),
                                             "--package", "hana", "--call-id", "probe-start", "--result", str(destination),
                                             "--assignment-file", str(assignment_file)]), \
             mock.patch.object(claim_state, "mac_repository_identity", return_value=mirror), \
             mock.patch.object(buildlog_repository, "repository_key", return_value=history_key), \
             mock.patch.object(offload.ProcessController, "complete_claim", autospec=True, side_effect=complete_claim), \
             mock.patch.object(subprocess, "Popen", side_effect=start_holder) as start_process, \
             mock.patch.object(offload.ProcessController, "capture", side_effect=responses) as capture, \
             redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(offload.main(), 75)
        self.assertEqual(output.getvalue(), "mac_test: not running on the Mac (unreachable)\n")
        self.assertRegex(errors.getvalue(), r"^mac_test: could not reach the Mac: .*could not start.*2\.5.*\n$")
        start_process.assert_called_once()
        self.assertEqual(capture.call_count, 2)
        arguments, deadline = cast(tuple[list[str], offload.CommandDeadline], capture.call_args_list[0].args)
        directory_check, = (line for line in arguments[-1].splitlines() if line.startswith("test -d "))
        self.assertEqual(shlex.split(directory_check), ["test", "-d", str(checkout), "||", "exit", "1"])
        self.assertNotIn(str(checkout), arguments[-1])
        self.assertEqual(deadline, offload.CommandTimeLimit(2.5))
        self.assertEqual(destination.read_text().splitlines()[:2], ["mac=declined", "reason=unreachable"])
        self.assertTrue((self.root / "state" / "unreachable_until").exists())

    def test_fixture_settings_send_every_cargo_liner_member_to_the_mac(self) -> None:
        config = eligibility.read_config(self.settings)
        self.assertEqual(config.values["linux_only.cargo-liner"], "")
        self.assertEqual(config.default_target_budget_gib, "24")
        self.assertNotIn("mac_budget_gib.cargo-liner", config.values)
        offload.write_backoff(time.time() + 60)
        expected = {"cargo-port": "backoff", "cargo-tile": "backoff", "tui_pane": "backoff", "cargo-berth": "backoff"}
        for package, reason in expected.items():
            with self.subTest(package=package):
                request = offload.OffloadRequest(self.root, package, "cargo-liner", offload.NO_RESULT_FILE, (), owner="verify", holder_session="fixture-session")
                repository_key = "https://fixture.invalid/cargo-liner"
                mirror = claim_state.ResolvedMacMirror(
                    repository_key, "cargo-liner", "cargo-liner.json", "cargo-liner", str(self.root))
                with mock.patch.object(claim_state, "mac_repository_identity", return_value=mirror), \
                        mock.patch.object(buildlog_repository, "repository_key", return_value=repository_key):
                    result = offload.run_offload(offload.ProcessController(), config, request, time.monotonic())
                self.assertEqual(result.reason if isinstance(result, offload.DeclinedMacRun) else result, reason)


@final
class MacPlacementWaitTests(unittest.TestCase):
    def test_a_mac_copy_waits_for_the_mac_while_its_local_parent_holds_memory(self) -> None:
        with AdmissionFixture() as fixture:
            owner = fixture.fixture_owner(4094003, "35916506")
            run = wire.RunIdentity(owner.pid, owner.start_time)
            parent = fixture.request(need=14912008192, owner=owner,
                                     since=fixture.clock.now() - 3600, run=run)
            grant, = fixture.server.handle_request(parent)
            assert isinstance(grant, wire.Admitted)

            child = fixture.fixture_owner(3682121, "36172697")
            mac = placement.PlacementDestination("mac", "mac", "fixture-mac", claim_state.RepositoryScope("hana"))
            constraints = placement.PlacementConstraints(execution_identity.SourceKeyKnown("fixture-tree"),
                ("cargo", "nextest", "run"), str(fixture.root), "hana", NoOwningSession(),
                (placement.PlacementCandidate(mac),), placement.PinnedHost("mac"))
            request = wire.PlacementRequest("mac-copy", placement.SubmittingOwner(
                fixture.server.host, child.pid, child.start_time), fixture.clock.now() - 3100,
                parent.profile, constraints, identity=parent.identity, run=run,
                purpose=placement.SpeculativeCopy(parent.episode, parent.since))
            key = fixture.server.host_evidence_key(request, mac)
            busy = placement.FreshHostEvidence(key, fixture.clock.now(), "", placement.TemporaryExclusion("busy"))
            fixture.server.publish_host_evidence(busy)

            reply, = fixture.server.handle_request(request)
            assert isinstance(reply, wire.PlacementWait)
            self.assertEqual(reply.wait, wire.PlacementResourceWait("mac", "busy"))
            snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
            assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
            self.assertEqual([row["pid"] for _, row in snapshot.inputs.ordered], [])
            self.assertEqual([row["pid"] for row in snapshot.inputs.reservations], [owner.pid])
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            self.assertEqual(view.reading.view.waiting, ())

            fixture.allow_next_start()
            younger = fixture.request(owner=fixture.fixture_owner(1855215, "36200000"))
            self.assertIsInstance(fixture.server.handle_request(younger)[0], wire.Admitted)
            self.assertNotIn(request.episode, fixture.server.reservations)

            fixture.server.publish_host_evidence(replace(busy, observed_at=fixture.clock.now(),
                                                         eligibility=placement.AllowedHost()))
            assigned, = fixture.server.handle_request(request)
            assert isinstance(assigned, wire.Assignment)
            self.assertEqual(assigned.assignment.destination, mac)
            self.assertEqual(fixture.server.reservations[parent.episode].reservation_id, grant.reservation)
            self.assertNotIn(request.episode, fixture.server.reservations)
            snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
            assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
            self.assertEqual(snapshot.inputs.ordered, [])


@final
class BusyHolderTests(unittest.TestCase):
    def test_mirror_busy_refusal_reads_only_the_structured_repository_job(self) -> None:
        key = "e" * 32
        prefix = f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} "
        for what in ("mirror lease", "mirror process check", 'test (workspace); retry "quoted"'):
            with self.subTest(what=what):
                holder = json.dumps({"session": "claim-holder", "what": what})
                self.assertEqual(offload.mirror_busy_refusal(prefix + holder, key),
                                 offload.MirrorBusyRefusal(offload.KnownMacJob(f"session claim-holder ({what})")))
                self.assertEqual(offload.mirror_busy_refusal(prefix + holder, "f" * 32), offload.NoMirrorBusyRefusal())

    def test_mirror_busy_refusal_reads_the_repository_claim_holder(self) -> None:
        key = "e" * 32
        detail = "copies: /mirror/hana: busy; held by session claim-holder (test (workspace); retry)"
        self.assertTrue(offload.legacy_mirror_busy_line(detail))
        self.assertEqual(offload.mirror_busy_refusal(detail, key), offload.NoMirrorBusyRefusal())
        holder = json.dumps({"session": "claim-holder", "what": "test (workspace); retry"})
        self.assertEqual(offload.mirror_busy_refusal(f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} {holder}", key),
                         offload.MirrorBusyRefusal(offload.KnownMacJob("session claim-holder (test (workspace); retry)")))

    def test_mirror_busy_refusal_reads_a_live_claim_without_a_holder(self) -> None:
        key = "e" * 32
        line = floor_claims.MIRROR_REFUSAL_RESULT + key + ' {"session": ""}'
        self.assertEqual(offload.mirror_busy_refusal(line, key), offload.MirrorBusyRefusal(offload.UnreadableMacHolder()))

    def test_claim_reply_preserves_other_output_and_decodes_only_known_checks(self) -> None:
        output = "claim child output\n"
        unknown = "cannot adopt the Mac claim: unknown check\n"
        cases = (
            (12, "state", "", offload.NoWaitClaimCheck),
            (11, "busy", "cannot adopt the Mac claim: scope\n", claim_state.WaitClaimCheck.SCOPE),
        )
        for status, reason, diagnostic, check in cases:
            with self.subTest(status=status):
                result = offload.read_claim_answer(offload.CommandOutput(status, output, diagnostic + unknown))
                self.assertIsInstance(result, offload.MacClaimChildRefusal)
                assert isinstance(result, offload.MacClaimChildRefusal)
                self.assertEqual((result.status, result.reason), (status, reason))
                self.assertEqual((result.stdout, result.stderr), (output, unknown))
                if isinstance(check, claim_state.WaitClaimCheck):
                    self.assertIs(result.check, check)
                else:
                    self.assertIsInstance(result.check, check)

    def test_busy_claim_line_keeps_the_job_and_kept_claim_description(self) -> None:
        for what in ("cargo nextest -p hana", "leftovers of cargo test on prior-mac", "job since last week"):
            with self.subTest(what=what):
                self.assertEqual(offload.claim_holder(f"busy: {what} since 13:05\n"), offload.KnownMacJob(what))

    def test_busy_claim_without_the_expected_line_has_unreadable_holder(self) -> None:
        for line in ("", "busy", "busy: task", "busy: task since yesterday", "busy: task since 13:05\nextra"):
            with self.subTest(line=line):
                self.assertIsInstance(offload.claim_holder(line), offload.UnreadableMacHolder)

    def test_only_busy_results_write_the_holder_line(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "result"
            for holder, expected in ((offload.KnownMacJob("render checks"), "render checks"),
                                     (offload.LostRunLeftovers(), "leftovers"),
                                     (offload.UnreadableMacHolder(), "unreadable")):
                with self.subTest(holder=expected), redirect_stdout(io.StringIO()):
                    self.assertEqual(offload.write_result(offload.BusyMacDecline(holder, 0.25), offload.ResultFile(path)), 75)
                    self.assertIn(f"holder={expected}\n", path.read_text())
            with redirect_stdout(io.StringIO()):
                _ = offload.write_result(offload.PassedOnMac(0.5), offload.ResultFile(path))
            self.assertNotIn("holder=", path.read_text())


@final
class VerifyMirrorWaitTests(verify_mac_offload_test_support.VerifyMacOffloadFixture):
    def install_remote_origin(self) -> None:
        git = self.bin_directory / "git"
        origin = """if [[ "$*" == *' config --includes --null --show-scope --get-regexp '* ]]; then
    printf 'local\\0%s\\n%s\\0' remote.origin.url 'https://fixture.invalid/case.git'
    exit 0
fi
"""
        script = git.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + origin, 1)
        self.write_executable(git, script)

    def local_after_kept_claim(self, *, give_back_failure: bool, reserve_before_route: bool
                               ) -> tuple[subprocess.CompletedProcess[str], claim_state.RunRecord, Path]:
        assignment = self.assigned_remote("mac", "nextest")
        path = Path(self.environment["MAC_TEST_STATE_DIR"]) / "run.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        previous: claim_state.RemoteJobClaim = {
            "pid": 1073741824, "proc_start": "gone", "what": "older tests", "worktree": str(self.root),
            "since": datetime.now(timezone.utc).isoformat(), "remote_host": "fixture-mac",
            "claim_id": "kept-claim", "episode": "kept-episode", "attempt": "kept-attempt", "submitting_session": "",
        }
        mac_test.write_json(path, previous)
        result = self.call_mac_functions(r'''
trap ':' EXIT
check_routing_hold() { return 0; }
collect_routing_wait() { :; }
release_token() { :; }
try_reserved_target() {
    printf 'Mac attempt took over the claim\n'
    grep -Eq "\"pid\":[[:space:]]*$$," "$TEST_CLAIM_PATH" || return 96
    LAST_TARGET_REASON=busy
}
placement_once() {
    if [[ "${PLACEMENT_PROVIDER:-}" == "" && "$TEST_RESERVE_FIRST" == 0 ]]; then
        PLACEMENT_PROVIDER=ssh
        PLACEMENT_ASSIGNMENT_FILE=$TEST_ASSIGNMENT
        STEP_ASSIGNED_TARGET=mac STEP_ASSIGNED_PLATFORM=macos
    else
        if [[ "$TEST_RESERVE_FIRST" == 0 && -e "$HOLD_WAIT_DIR/ssh-reservation.identity" ]]; then
            printf 'The next placement still has the reservation\n'
            return 97
        fi
        PLACEMENT_PROVIDER=local
        STEP_ASSIGNED_TARGET=natedev STEP_ASSIGNED_PLATFORM=linux
    fi
}
take_local_placement() {
    printf 'Local work starts\n'
    cat "$TEST_CLAIM_PATH"
}
if [[ "$TEST_GIVE_BACK_FAILURE" == 1 ]]; then
    MAC_TEST_SCRIPT=$TEST_REFUSE_GIVE_BACK
fi
if [[ "$TEST_RESERVE_FIRST" == 1 ]]; then
    status=0
    verify_helper "$BUILD_TARGETS_SCRIPT" reserve --assignment-file "$TEST_ASSIGNMENT" --pid $$ \
        --repo-root "$PACKAGE_ROOT" --package sample --kind test --reservation-file "$HOLD_WAIT_DIR/ssh-reservation" \
        --claim-identity-file "$HOLD_WAIT_DIR/ssh-reservation.identity" || status=$?
    printf 'Reserve status: %s\n' "$status"
    [[ "$status" == 13 ]]
fi
route_test
''', extra={"TEST_ASSIGNMENT": str(assignment),
            "TEST_CLAIM_PATH": str(path), "TEST_RESERVE_FIRST": str(int(reserve_before_route)),
            "TEST_GIVE_BACK_FAILURE": str(int(give_back_failure)),
            "TEST_REFUSE_GIVE_BACK": str(self.root / "refuse-give-back.py")})
        given = claim_state.read_run(path)
        assert not isinstance(given, claim_state.NoRun)
        self.assertEqual(claim_state.claim_identity(given), claim_state.claim_identity(previous))
        return result, given, self.runner_state / "hold"

    def test_verify_returns_the_kept_claim_before_continuing_locally(self) -> None:
        result, given, hold = self.local_after_kept_claim(give_back_failure=False, reserve_before_route=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _, marker, printed = result.stdout.partition("Local work starts\n")
        self.assertTrue(marker, result.stdout)
        at_start = cast(dict[str, object], json.loads(printed))
        self.assertEqual((at_start["pid"], at_start["proc_start"]), (1073741824, "gone"))
        self.assertEqual((given["pid"], given["proc_start"]), (1073741824, "gone"))
        self.assertFalse((hold / "ssh-reservation.identity").exists())

    def test_verify_refuses_local_work_when_give_back_fails(self) -> None:
        _ = (self.root / "refuse-give-back.py").write_text(
            "import sys\nprint('state unreadable: fixture', file=sys.stderr)\nraise SystemExit(12)\n")
        result, given, hold = self.local_after_kept_claim(give_back_failure=True, reserve_before_route=True)
        self.assertNotIn("Local work starts", result.stdout)
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        self.assertNotEqual(given["pid"], 1073741824)
        self.assertTrue((hold / "ssh-reservation").exists())
        self.assertTrue((hold / "ssh-reservation.identity").exists())

    def test_verify_refuses_the_mirror_descriptor_environment_variable(self) -> None:
        name = "COPIES_MIRROR_LEASE_FDS"
        result = self.verify("test", "sample", "--mac", "fixture", "--env", name, extra={name: ""})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"verify.sh: --env {name}: the runner sets it, "
                         + "or it changes what Cargo builds; it is not forwarded.\n")
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])

    def test_unreadable_history_ends_verify_without_a_retry(self) -> None:
        git = self.bin_directory / "git"
        source = git.read_text().replace("#!/bin/bash\n",
            '#!/bin/bash\nif [[ " $* " == *" rev-list "* ]]; then exit 1; fi\n', 1)
        self.write_executable(git, source)
        result = self.verify("test", "sample", "--filter", "alpha", "--no-cache",
                             extra={"VERIFY_MAC_RUNNER": str(offload.__file__)})
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 15, output)
        self.assertEqual(output.count("history_key_unavailable"), 1, output)
        self.assertEqual(self.local_runs(), [])

    def test_verify_waits_and_names_the_busy_mirror_processes(self) -> None:
        _ = self.routing_fixture()
        self.install_remote_origin()
        holder = "mirror processes: pid 314 cargo (cwd, mapped file); pid 315 rustc (written file)"
        self.environment["TEST_FREE_NOW_FREE"] = "1"
        process = self.start_routing(arguments=("--mac", "fixture"), holder=holder)

        _ = (self.runner_state / "mac-free").write_text("free\n")
        _ = (self.runner_state / "continue-sleep").write_text("continue\n")
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("verify.sh: the Mac is busy.", result.stderr)
        self.assertEqual(result.stderr.count(f"verify.sh: Mac holder: {holder}.\n"), 1)
        self.assertEqual(len(self.runner_events()), 2)
        self.assertEqual(self.local_runs(), [])

    def test_real_mirror_refusal_leaves_verify_waiting_and_keeps_the_claim(self) -> None:
        _ = self.routing_fixture()
        self.install_remote_origin()
        detail = "pid 314 cargo (written file)"
        refusal = json.dumps({"check": "mirror process check", "processes": detail})
        self.write_executable(self.bin_directory / "rsync", f'''
import re
import sys
key = re.search({floor_claims.MIRROR_REFUSAL_KEY + '=([0-9a-f]{32})'!r}, ' '.join(sys.argv[1:]))
assert key is not None, sys.argv
print({floor_claims.MIRROR_REFUSAL_RESULT!r} + key[1] + ' ' + {refusal!r}, file=sys.stderr)
sys.exit(12)
''')
        checkout = self.home / "build/case/mac"
        self.write_executable(self.bin_directory / "fixed-folder-holder", f'''
import sys
print("build_folder=" + {json.dumps(str(checkout))!r}, flush=True)
assert sys.stdin.read(1) == "+"
print("build_folder_confirmed", flush=True)
assert sys.stdin.read(1) == "\\n"
''')
        self.write_executable(self.runner, f'''
import json
import os
from pathlib import Path
import sys
with (Path(os.environ["TEST_RUNNER_STATE"]) / "runner-events.jsonl").open("a") as events:
    print(json.dumps({{"args": sys.argv[1:]}}), file=events)
entry = {str(Path(offload.__file__).resolve())!r}
os.execv(sys.executable, [sys.executable, entry, *sys.argv[1:]])
''')
        state = Path(self.environment["MAC_TEST_STATE_DIR"])
        self.environment["TEST_FREE_NOW_FREE"] = "1"
        process = self.start_routing(arguments=("--mac", "fixture"))
        paths = claim_state.StatePaths(state, "mac", platform="macos")
        kept, = claim_state.read_claims(paths)
        pending = claim_state.claim_pending_start(paths, kept.path, kept.record)
        self.assertEqual(pending.read_text(), offload.MIRROR_OBSERVATION_ONLY)
        process.send_signal(signal.SIGTERM)
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        self.assertIn("verify.sh: the Mac is busy.", result.stderr)
        self.assertIn(f"verify.sh: Mac holder: mirror processes: {detail}.\n", result.stderr)
        self.assertTrue(kept.path.exists())
        self.assertTrue(pending.exists())

    def test_provider_wait_preserves_the_mirror_process_holder(self) -> None:
        result = self.call_mac_functions('''
STEP_RECORD_SCRIPT="$TEST_REAL_DIRECT/step_record.py"
buildlog_memory_event 'provider {"target":"mac","what":"nextest sample"}'
printf '%s\\n' "$BUILDLOG_MAC_HOLDER"
BUILDLOG_MAC_HOLDER='mirror processes: pid 314 cargo (written file)'
buildlog_memory_event 'provider {"target":"mac","what":"nextest sample (kept for cleanup)"}'
printf '%s\\n' "$BUILDLOG_MAC_HOLDER"
buildlog_memory_event 'provider {"target":"mac","what":"nextest other-repository"}'
printf '%s\\n' "$BUILDLOG_MAC_HOLDER"
BUILDLOG_MAC_HOLDER='mirror processes: pid 314 cargo (written file)'
buildlog_memory_event 'provider {"target":"mac","what":"nextest other-repository (kept for cleanup)"}'
printf '%s\\n' "$BUILDLOG_MAC_HOLDER"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "nextest sample", "mirror processes: pid 314 cargo (written file)",
            "nextest other-repository", "nextest other-repository (kept for cleanup)",
        ])


class VerifyClaimCleanupTests(unittest.TestCase):
    def run_cleanup_shell(self, root: Path, body: str, *names: str) -> subprocess.CompletedProcess[str]:
        hold = root / "hold"
        hold.mkdir()
        _ = (hold / "ssh-reservation").write_text("mac\tsettings\n")
        _ = (hold / "ssh-reservation.identity").write_text("claim\tepisode\tattempt\tsession\n")
        setup = r'''
HOLD_WAIT_DIR=$1/hold CACHE_DIR=$1/cache
MAC_TEST_SCRIPT=mac_test.py
verify_helper() {
    case "$2" in
        give-back)
            if [[ "${GIVE_BACK_RETRY:-0}" == 1 ]]; then return 0; fi
            printf 'fixture give-back failed\n' >&2
            return 12 ;;
        release-wait) : ;;
        finish-wait) printf 'Closed wait %s\n' "$6" ;;
        *) printf 'Unexpected helper %s\n' "$*" >&2; return 98 ;;
    esac
}
note_event() { printf 'Call %s status %s\n' "$1" "$6"; }
'''
        functions = shell_functions(verify_mac_offload_test_support.VERIFY, "release_wait_claim", *names)
        return subprocess.run(["bash", "-c", "set -euo pipefail\n" + functions + setup + body, "fixture", str(root)],
                              env=verify_test_environment(), capture_output=True, text=True, check=False,
                              timeout=TEST_HANG_GUARD_SECS)

    def test_give_back_failure_in_a_step_writes_no_lint_verdict(self) -> None:
        for retry_succeeds in (False, True):
            with self.subTest(retry_succeeds=retry_succeeds):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                (root / "cache").mkdir()
                taplo = r'''
cd "$1"
git init --quiet --template=
printf 'value = 1\n' > tracked.toml
git add -- tracked.toml
run() { release_wait_claim; }
workspace_taplo --check || EXIT_STATUS=$?
'''
                if retry_succeeds:
                    taplo = r'''
ln -s "$HOLD_WAIT_DIR/missing/failed" "$HOLD_WAIT_DIR/claim-give-back-failed"
''' + taplo + r'''
GIVE_BACK_RETRY=1 release_wait_claim
printf 'Exit retry succeeded\n'
'''
                result = self.run_cleanup_shell(root, r'''
CMD=lint RUN_STARTED=$SECONDS EXIT_STATUS=0 BUILD_TARGETS_SCRIPT=build_targets.py
CLIPPY_FIX_LIMIT_REACHED=0 PLACEMENT_FAILED=0 LINT_FIX_INCOMPLETE=0
LINT_LOADED_CODE_KEY=fixture VERIFY_PACKAGE="" COMMAND_ARGS=()
build_seconds() { printf '0\n'; }
lint_code_key() { printf 'fixture\n'; }
tree_key() { printf '%s\n' "$VERDICT_KEY"; }
user_clock() { printf 'fixture time\n'; }
''' + taplo + r'''
[[ "$EXIT_STATUS" == 12 ]]
for outcome in error completed; do
    VERDICT_KEY=$outcome RUN_LOG=$CACHE_DIR/run.log
    printf 'fixture log\n' > "$RUN_LOG"
    finish_run "$outcome"
done
''', "workspace_taplo", "finish_run", "lint_failure_is_the_tree", "cache_record")
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("fixture give-back failed", result.stderr)
                if retry_succeeds:
                    self.assertIn("Exit retry succeeded", result.stdout)
                self.assertEqual(sorted(path.name for path in (root / "cache").iterdir()), [], output)

    def test_give_back_failure_closes_waits_and_records_the_exit_status(self) -> None:
        source = verify_mac_offload_test_support.VERIFY.read_text()
        early_trap = re.search(r"(?ms)^trap 'hold_status=.*?^' EXIT$", source)
        assert early_trap is not None
        setup = r'''
PHASE_WAIT_RECORDER=progress_history.py PHASE_WAIT_SESSION=fixture
printf 'fixture-wait\n' > "$HOLD_WAIT_DIR/phase-wait.fixture"
mkdir "$HOLD_WAIT_DIR/wait-lint"
: > "$HOLD_WAIT_DIR/wait-lint/seconds"
: > "$HOLD_WAIT_DIR/.temporary"
TOKEN_WAIT_ENTRY=$1/token-wait
: > "$TOKEN_WAIT_ENTRY"
interrupt_hold_wait() { :; }
collect_hold_wait() { :; }
remove_step_record() { printf 'Removed step\n'; }
finish_verify_run() { printf 'Verify status %s\n' "$1"; }
finish_verify_script_pin() { :; }
'''
        main_exit = r'''
EXIT_STATUS=0 TREE_CHANGED_STATUS=125 RUN_LOG="" RUN_STARTED=$SECONDS
STEP_RECORD_ACTIVE=0 ACTIVITY_ACTIVE=0 PLACEMENT_OUTCOME=""
stop_tree_watch() { :; }
remove_tree_watch() { :; }
lint_copy_drop() { :; }
stop_copy_watch() { :; }
finish_hana_gpu_cost() { :; }
apply_placement_outcome() { :; }
release_token() { printf 'Released token\n'; }
verify_cleanup completed
finish_verify_run "$EXIT_STATUS"
exit "$EXIT_STATUS"
'''
        for exit_body in (early_trap.group() + "\nexit 0\n", main_exit):
            with self.subTest(main_exit=exit_body == main_exit):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                result = self.run_cleanup_shell(root, setup + exit_body, "verify_cleanup", "finish_run",
                                                "finish_hold_wait", "phase_wait_finish_all")
                self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
                self.assertIn("Closed wait fixture-wait", result.stdout)
                self.assertIn("Removed step", result.stdout)
                self.assertIn("Verify status 12", result.stdout)
                if exit_body == main_exit:
                    self.assertIn("Released token", result.stdout)
                    self.assertIn("Call failed status 12", result.stdout)
                self.assertFalse((root / "token-wait").exists())
                hold = root / "hold"
                self.assertEqual(sorted(path.name for path in hold.iterdir()),
                                 ["ssh-reservation", "ssh-reservation.identity"])
                self.assertEqual((hold / "ssh-reservation").read_text(), "mac\tsettings\n")
                self.assertEqual((hold / "ssh-reservation.identity").read_text(), "claim\tepisode\tattempt\tsession\n")


class FixedFolderRouteTests(unittest.TestCase):
    root: Path = Path()
    checkout: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = self.root / "home"
        home.mkdir()
        self.environment = {**os.environ, **copies_environment(self.root), "HOME": str(home), "CONF_DIR": str(self.root),
                            "TMPDIR": str(self.root), "GIT_CONFIG_GLOBAL": os.devnull,
                            "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        _ = write_config_fixture(self.root / "build_folders.conf",
                                 "roots.build=~/build\nroots.build.natedev=~/build\n"
                                 + f"roots.gate={home / 'gate.fixture'}\n")
        _ = write_config_fixture(self.root / "copies.conf")
        _ = write_config_fixture(self.root / "mac_test.conf", "leftover_timeout_s=1\n")
        # The fixture runs the Mac entry point on Linux.
        _ = (self.root / "machines.conf").write_text("aliases=mac\nmac.platform=linux\nmac.hosts=fixture\n")
        write_mac_target_registry(self.root, "mac_test.conf")
        selectors = self.root / "selectors"
        selectors.mkdir()
        write_stdlib_tool(selectors / "pgrep", "raise SystemExit(1)\n")
        write_stdlib_tool(selectors / "lsof", "raise SystemExit(0)\n")
        self.environment["PATH"] = str(selectors) + os.pathsep + self.environment["PATH"]
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment, clear=True)))
        self.checkout = home / "build/hana/mac"

    def test_mac_coordinator_uses_configured_mirror_root(self) -> None:
        settings = self.root / "mac_test.conf"
        config = eligibility.read_config(settings)
        request = offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture")
        token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(self.checkout))
        self.addCleanup(offload.offload_fixed_folder.reset, token)

        for root in ("coordinator-mirrors", "state/other-mirrors"):
            with self.subTest(root=root):
                _ = write_config_fixture(settings, f"mirror_root=~/{root}\n")
                coordinator = offload.request_mirror(config, request, HANA)
                transfer = offload.request_remote_folder(config, request, HANA)
                self.assertEqual(coordinator.path, f"{root}/hana")
                self.assertEqual(transfer.path, str(self.checkout))

    def test_fixed_holder_reserves_the_checkout_before_the_legacy_lease(self) -> None:
        names = build_folders.path_change_names((self.checkout,))
        self.assertEqual(len(names), 1)
        hold = build_folders.hold_publication_names

        @contextmanager
        def independent_hold(changes: Sequence[build_folders.PublicationName], *,
                             extend: bool = False) -> Generator[build_folders.PublicationHold]:
            with hold(changes, extend=extend, borrow=False) as acquired:
                yield acquired

        with (hold(names),
              mock.patch.object(build_folders, "hold_publication_names", independent_hold),
              mock.patch("scripts.agents.remote.this_machine", return_value="mac"),
              mock.patch.object(build_folders, "fixed_repository_build_folder") as legacy,
              self.assertRaises(build_folders.PublicationNameHeld)):
            _ = mac_queue_worker.hold_offload_folder("mac", "hana", "demo", Path("attempt.folder"))
        legacy.assert_not_called()

    def test_fetch_checks_the_partial_name_before_creating_the_destination(self) -> None:
        state = self.checkout.parent / "fetch-state"
        partial = state / "fetched" / "call.partial"
        names = build_folders.path_change_names((partial,))
        self.assertEqual(len(names), 1)
        hold = build_folders.hold_publication_names

        @contextmanager
        def independent_hold(changes: Sequence[build_folders.PublicationName], *,
                             extend: bool = False) -> Generator[build_folders.PublicationHold]:
            with hold(changes, extend=extend, borrow=False) as acquired:
                yield acquired

        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture", fetch=offload.FetchFolder("target"))
        with (hold(names),
              mock.patch.object(eligibility, "state_directory", return_value=state),
              mock.patch.object(build_folders, "hold_publication_names", independent_hold),
              mock.patch.object(offload.ProcessController, "capture") as capture):
            result = offload.fetch_folder(offload.ProcessController(), config, request, eligibility.KnownRepository("hana"))
        self.assertIsInstance(result, offload.FetchFailed)
        capture.assert_not_called()
        self.assertFalse(state.exists())

    def test_mirror_use_takes_the_fetch_prefix_before_the_lease(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        tree = self.checkout
        tree.mkdir(parents=True)
        fetch = tree / "report"
        _ = fetch.write_text("report")
        args = copies.parse_copy_arguments(["mirror-use", "--path", str(tree), "--owner", "verify",
                                            "--repository", "hana", "--session", "fixture",
                                            "--clear-fetch=report", "--", "true"])
        legacy = copies.local_mirror_lease

        @contextmanager
        def check_order(*args: object, **_kwargs: object) -> Generator[None]:
            require_prefix_before_legacy(fetch)
            self.assertEqual(args[0], tree)
            with legacy(tree, "fixture", ignore_system_processes=True, hold_tree=False):
                yield

        with mock.patch.object(copies, "local_mirror_lease", check_order):
            self.assertEqual(copies.mirror_run(args), 0)
        self.assertFalse(fetch.exists())

    def test_fixed_clearance_holds_the_prefix_before_the_legacy_lease_and_fence(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        state = Path("state/order.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = Path.home() / state
        lease = build_folders.fixed_folder_cleanup_lease
        fence = offload.retire_fixed_offload_fence

        @contextmanager
        def check_lease(path: Path, saved: Path) -> Generator[build_folders.HeldFixedFolderCleanup | build_folders.FixedFolderKeepAbsent]:
            require_prefix_before_legacy(path)
            with lease(path, saved) as held:
                yield held

        @contextmanager
        def check_fence(path: Path) -> Generator[None]:
            require_prefix_before_legacy(self.checkout)
            with fence(path):
                yield

        with (mock.patch.object(build_folders, "fixed_folder_cleanup_lease", check_lease),
              mock.patch.object(offload, "retire_fixed_offload_fence", check_fence),
              mock.patch.object(offload, "check_fixed_folder_clearance")):
            offload.clear_fixed_folder_record(offload.SavedOffloadFolder(record))
        self.assertFalse(record.exists())
        self.assertFalse(record.with_suffix(".lock").exists())

    def test_restart_settlement_clears_a_saved_fixed_folder_under_one_lease(self) -> None:
        self.check_restart_settlement(native_mac=False)

    def test_native_restart_settlement_scans_only_the_saved_checkout_within_the_deadline(self) -> None:
        self.check_restart_settlement(native_mac=True)

    def check_restart_settlement(self, *, native_mac: bool) -> None:
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        controller = offload.ProcessController()
        controller.claim_identity = identity
        boot = claim_state.MacAttemptBoot("11111111-1111-1111-1111-111111111111",
                                          "22222222-2222-2222-2222-222222222222")
        controller.mac_restart = offload.MacAttemptRestarted(boot, offload.MissingMacStatus("restart"), 1)
        state = offload.fixed_folder_record(identity, "mac", controller.claim_scope_key).path
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = Path.home() / state
        marker = build_folders.copy_keep_file(self.checkout)
        shim = Path.home() / ".claude/scripts/lib/py"
        shim.parent.mkdir(parents=True)
        scan = self.root / "fixed-scan"
        write_stdlib_tool(shim, f"""
import fcntl, os, sys
from pathlib import Path
sys.path.insert(0, {str(Path(offload.__file__).resolve().parents[2])!r})
os.environ["VERIFY_PY_ENTRY"] = {str(Path(offload.__file__).resolve())!r}
from scripts.mac_test import offload
def scan(checkout, *, timeout):
    assert 0 < timeout <= 8, timeout
    with checkout.with_suffix(".lock").open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            Path({str(scan)!r}).touch()
            return offload.LeftoversEnded()
        raise AssertionError("the cleanup lease is required")
offload._scan_fixed_folder_clearance = scan
if {native_mac!r}:
    sys.platform = "darwin"
program = sys.argv[2]
sys.argv = ["-c", *sys.argv[3:]]
exec(program)
""")
        selectors = self.root / "selectors"
        machine_id_line = f'"IOPlatformUUID" = "{boot.machine_id}"'
        write_stdlib_tool(selectors / "ioreg", f"print({machine_id_line!r})\n")
        write_stdlib_tool(selectors / "sysctl", f"print({boot.session_uuid!r})\n")
        request = offload.OffloadRequest(self.root, "hana", "restart", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture")
        _ = write_config_fixture(self.root / "mac_test.conf", "leftover_timeout_s=8\n")
        config = eligibility.read_config(self.root / "mac_test.conf")

        def run_settlement(settings: eligibility.SshConnectionSettings, _host: str, command: str,
                           _target: str) -> offload.LeftoverObservation:
            run = subprocess.run(["sh", "-c", command], capture_output=True, text=True,
                                 timeout=settings.leftover_timeout_s, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)
            return offload.LeftoverObservation(offload.parse_leftover_check(run.stdout), run.stdout)

        with (mock.patch.object(offload, "read_leftovers", run_settlement),
              mock.patch.object(offload, "mirror_selector_script", return_value=(
                  "select_leftovers() { return 9; }" if native_mac else "select_leftovers() { :; }"))):
            self.assertIsInstance(offload.settle_restarted_mac(
                controller, config, request, eligibility.KnownRepository("hana")), offload.LeftoversEnded)
        self.assertTrue(scan.exists())
        self.assertFalse(marker.exists())
        self.assertFalse(record.exists())
        self.assertFalse(record.with_suffix(".lock").exists())

    def test_missing_saved_checkout_has_a_named_clearance_state(self) -> None:
        record = offload.SavedOffloadFolder(self.root / "missing.folder")
        with offload.hold_saved_folder_names(record) as folder:
            self.assertIsInstance(folder, offload.MissingSavedCheckout)
            offload.clear_saved_folder(record, folder)
        self.assertFalse(record.path.exists())


    def test_remote_fetch_cleanup_holds_an_external_mirror_path(self) -> None:
        _ = write_config_fixture(self.root / "mac_test.conf", "mirror_root=~/fetch-mirrors\n")
        mirror_root = Path.home() / "fetch-mirrors"
        tree = mirror_root / "checkout"
        tree.mkdir(parents=True)
        fetch = tree / "report"
        _ = fetch.write_text("keep")
        name = build_folders.PublicationName(mirror_root, fetch)
        with copies.local_mirror_lease(tree, "fetch", hold_tree=False), chdir(tree):
            descriptors = ",".join(map(str, copies.COMMAND_LOCKS.get()))
            with mock.patch.dict(os.environ, {floor_claims.MIRROR_LEASE_FDS: descriptors}):
                with (build_folders.hold_publication_names((name,), extend=True),
                      build_folders.independent_publications(),
                      self.assertRaises(build_folders.PublicationNameHeld)):
                    copies.clear_mirror_fetch_folder(fetch.name)
                self.assertEqual(fetch.read_text(), "keep")
                copies.clear_mirror_fetch_folder(fetch.name)
        self.assertFalse(fetch.exists())

    def test_fetch_keeps_a_replacement_partial_folder(self) -> None:
        state = self.checkout.parent / "fetch-state"
        fetched = state / "fetched"
        partial = fetched / "call.partial"
        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture", fetch=offload.FetchFolder("target"))
        repository = eligibility.KnownRepository("hana")

        def replace_partial(arguments: Sequence[str], *, pass_fds: tuple[int, ...] = (),
                            directory_fd: int | None = None) -> offload.CommandOutput:
            self.assertTrue((partial / "target").is_dir())
            original = partial.with_suffix(".original")
            _ = partial.rename(original)
            (partial / "target").mkdir(parents=True)
            _ = (partial / "replacement").write_text("keep")
            if directory_fd is not None:
                self.assertEqual(arguments[-1], "./")
                descriptor = directory_fd
            else:
                self.assertEqual(Path(arguments[-1]).resolve(), original / "target")
                descriptor = pass_fds[0]
            self.assertTrue(os.path.samestat(os.fstat(descriptor), (original / "target").stat()))
            copied = os.open("copied", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=descriptor)
            os.close(copied)
            return offload.CommandOutput(0, "", "")

        with (mock.patch.object(eligibility, "state_directory", return_value=state),
              mock.patch.object(offload, "remote_mirror", return_value=str(self.checkout)),
              mock.patch.object(mac_transport, "run_mac_command",
                                return_value=mac_transport.MacCommandExited(0, "", "", "fetch_kib=1\n")),
              mock.patch.object(offload.ProcessController, "capture", side_effect=replace_partial),
              redirect_stderr(io.StringIO()) as errors):
            result = offload.fetch_folder(offload.ProcessController(), config, request, repository)
        self.assertIsInstance(result, offload.FetchFailed)
        self.assertIn("the partial folder changed", errors.getvalue())
        self.assertEqual((partial / "replacement").read_text(), "keep")
        self.assertFalse((partial / "target" / "copied").exists())
        self.assertFalse((fetched / "call").exists())

    def test_fetch_removes_expired_folder_before_delivering_stop(self) -> None:
        state = self.checkout.parent / "fetch-state"
        fetched = state / "fetched"
        expired = fetched / "expired"
        expired.mkdir(parents=True)
        _ = (expired / "report").write_text("old")
        os.utime(expired, (0, 0))
        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "call", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture", fetch=offload.FetchFolder("target"))
        controller = offload.ProcessController()
        rmdir = os.rmdir

        def stop_before_rmdir(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                              dir_fd: int | None = None) -> None:
            if (os.fsdecode(path) == expired.name and dir_fd is not None
                    and os.path.samestat(os.fstat(dir_fd), fetched.stat())):
                signal.raise_signal(signal.SIGTERM)
            rmdir(path, dir_fd=dir_fd)

        with (mock.patch.object(eligibility, "state_directory", return_value=state),
              mock.patch.object(os, "rmdir", side_effect=stop_before_rmdir),
              offload.interrupt_handlers(controller), self.assertRaises(offload.OffloadInterrupted) as stopped):
            _ = offload.fetch_folder(controller, config, request, eligibility.KnownRepository("hana"))
        self.assertEqual(stopped.exception.signal_number, signal.SIGTERM)
        self.assertFalse(expired.exists())

    def test_launch_refusal_requires_a_complete_held_reply_and_holder_exit(self) -> None:
        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "refusal", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        repository = eligibility.KnownRepository("hana")
        initial = ("build_folder=" + json.dumps(str(self.checkout)) + "\nbuild_folder_confirmed\n").encode()
        held = b'build_folder_held="an outside process holds the folder"\n'
        timeout = subprocess.TimeoutExpired("ssh", config.leftover_timeout_s)
        for reply, status, eligible in (
            (held, 0, True),
            (held, os.EX_TEMPFAIL, True),
            (b"", 0, False),
            (held.rstrip(b"\n"), 0, False),
            (b'build_folder_held="invalid\n', 0, False),
            (b"build_folder_held={}\n", 0, False),
            (b'build_folder_held=""\n', 0, False),
            (b'build_folder_held="  "\n', 0, False),
            (b"", 143, False),
            (b"", 137, False),
            (held, 1, True),
            (held, 143, True),
            (held, 137, True),
            (held, -signal.SIGKILL, True),
            (held, 255, True),
            (held, timeout, False),
        ):
            with self.subTest(reply=reply, status=status):
                controller = offload.ProcessController()
                controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                read_descriptor, write_descriptor = os.pipe()
                with os.fdopen(read_descriptor, "rb") as output:
                    with os.fdopen(write_descriptor, "wb") as writer:
                        _ = writer.write(initial + reply)
                    wait = mock.Mock(side_effect=[status, 0] if status is timeout else [status])
                    kill = mock.Mock()
                    holder = SimpleNamespace(stdin=io.BytesIO(), stdout=output, wait=wait, kill=kill)
                    with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(holder)),
                          mock.patch.object(copies, "record_remote_holder"),
                          mock.patch.object(copies, "unregister_remote"),
                          offload.remote_fixed_folder(controller, config, request, repository)):
                        controller.fixed_clearance = offload.FixedOffloadClearance.LAUNCH_REFUSED
                if eligible:
                    self.assertIs(controller.fixed_clearance,
                                  offload.FixedOffloadClearance.RETAINED_AFTER_LAUNCH_REFUSAL)
                    self.assertIsInstance(controller.pending, offload.SettledDispatchOperations)
                else:
                    self.assertIs(controller.fixed_clearance, offload.FixedOffloadClearance.LAUNCH_REFUSED)
                    self.assertIsInstance(controller.pending, offload.PendingStartOperation)
                    self.assertEqual(controller.attempt_evidence.cleanup, "unconfirmed")
                if status is timeout:
                    kill.assert_called_once_with()
                else:
                    kill.assert_not_called()

    def test_lost_offload_recovers_the_recorded_folder_without_allocating(self) -> None:
        state = Path("state/claim.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = Path.home() / state
        self.assertEqual(offload.read_fixed_folder_record(offload.SavedOffloadFolder(record)).path, self.checkout)
        self.assertEqual(build_folders.build_folder_state(self.checkout), "kept")
        with self.assertRaises(BlockingIOError):
            with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="other"):
                self.fail("The retained folder accepted a second run.")
        _ = write_config_fixture(self.root / "build_folders.conf", "roots.build=~/other\nroots.build.natedev=~/other\n")
        saved = offload.SavedOffloadFolder(record)
        if sys.platform == "linux":
            tools = self.root / "cleanup-tools"
            tools.mkdir()
            for name in ("sh", "awk"):
                tool = shutil.which(name)
                assert tool is not None
                (tools / name).symlink_to(tool)
            data = self.checkout / "open-data"
            _ = data.write_text("held data")
            with mock.patch.dict(os.environ, {"PATH": str(tools)}):
                with data.open(), self.assertRaisesRegex(BlockingIOError, "a process has a checkout file open"):
                    offload.clear_fixed_folder_record(saved)
                self.assertTrue(record.exists())
                self.assertEqual(build_folders.copy_keep_file(self.checkout).read_text().strip(), str(record))
                offload.clear_fixed_folder_record(saved)
        else:
            offload.clear_fixed_folder_record(saved)
        self.assertFalse(record.exists())
        self.assertEqual(build_folders.build_folder_state(self.checkout), "free")
        self.assertFalse((Path.home() / "other").exists())

    def test_new_holder_recovers_a_dead_attempt_from_a_different_scope(self) -> None:
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")
        old_state = offload.fixed_folder_record(identity, "mac", "old-scope").path
        new_state = offload.fixed_folder_record(
            claim_state.ClaimIdentity("new", "episode", "attempt"), "mac", "new-scope").path
        record = Path.home() / old_state
        marker = build_folders.copy_keep_file(self.checkout)
        fence = record.with_suffix(".lock")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", old_state), 1)
        warm = self.checkout / "warm"
        _ = warm.write_text("build output")

        for lock in (self.checkout.with_suffix(".lock"), fence):
            with self.subTest(lock=lock), lock.open("r") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (self.assertRaises(BlockingIOError),
                      mock.patch.object(offload, "fixed_folder_selector_script") as selector):
                    _ = mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state)
                selector.assert_not_called()
                self.assertEqual(marker.read_text().strip(), str(record))
                self.assertTrue(record.exists())

        with (mock.patch.object(offload, "fixed_folder_selector_script",
                                return_value="select_leftovers() { echo 1; }"),
              self.assertRaises(BlockingIOError)):
            _ = mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state)
        self.assertTrue(fence.exists())
        self.assertTrue(record.exists())
        self.assertTrue(marker.exists())

        with (mock.patch.object(offload, "fixed_folder_selector_script", return_value="select_leftovers() { :; }"),
              mock.patch.object(sys, "stdin", io.StringIO("+\n")), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state), 0)
        self.assertEqual(output.getvalue().splitlines()[-1], "build_folder_cleared")
        self.assertFalse(record.exists())
        self.assertFalse(fence.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(warm.read_text(), "build output")

    def test_linux_clearance_checks_readable_processes(self) -> None:
        self.checkout.mkdir(parents=True)
        proc = self.root / "proc"
        process = proc / "200"
        descriptors = process / "fd"
        boot = proc / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        _ = boot.write_text("fixture-boot\n")
        marker = self.checkout / ".linux-run.json"
        fd = descriptors / "4"
        owner = os.getuid()
        read_text = Path.read_text
        read_bytes = Path.read_bytes
        read_dir = Path.iterdir
        read_link = os.readlink
        unresolved = linux_runner.SLOT_PROCESSES_UNRESOLVED
        skipped_one = "Linux clearance scan skipped 1 processes"
        skipped_none = "Linux clearance scan skipped 0 processes"
        incomplete = "process 200 has an incomplete file inventory"
        for uid, unreadable, error_code, expected, detail in (
            (owner, "fd", errno.EACCES, 0, skipped_one),
            (owner + 1, "fd", errno.EPERM, 0, skipped_one),
            (owner, "status", errno.EPERM, 0, skipped_one),
            (owner + 1, "status", errno.EACCES, 0, skipped_one),
            *((owner, field, code, 0, skipped_one)
              for field in ("stat", "cmdline", "environ", "cwd", "link")
              for code in (errno.EACCES, errno.EPERM)),
            (owner, "token-then-denied-cwd", errno.EACCES, 0, skipped_one),
            (owner, "denied-cmdline-and-cwd", errno.EPERM, 0, skipped_one),
            (owner, "exited-during-fd-list", errno.ESRCH, 0, skipped_one),
            (owner, "exited-during-fd-list", errno.ENOENT, 0, skipped_one),
            (owner, "fd", errno.ESRCH, unresolved, incomplete),
            (owner, "exited-during-environ", errno.ESRCH, 0, skipped_one),
            (owner, "exited-during-environ", errno.ENOENT, 0, skipped_one),
            (owner, "environ", errno.ESRCH, unresolved, incomplete),
            (owner, "cwd", errno.ENOENT, unresolved, incomplete),
            (owner, "link", errno.ENOENT, 0, skipped_none),
            (owner, "exiting-cwd", errno.ENOENT, 0, skipped_one),
            (owner, "link", errno.ESRCH, unresolved, incomplete),
            (owner, "link", errno.EIO, 1, os.strerror(errno.EIO)),
            (owner + 1, "open-file", 0, unresolved, "a process has a checkout file open"),
            (owner, "fd", errno.EIO, 1, os.strerror(errno.EIO)),
            (owner, "environ", errno.EIO, 1, os.strerror(errno.EIO)),
            (owner, "proc", errno.EACCES, 1, os.strerror(errno.EACCES)),
            (owner, "proc", errno.ENOENT, 1, os.strerror(errno.ENOENT)),
        ):
            with self.subTest(uid=uid, unreadable=unreadable, error_code=error_code):
                if process.exists():
                    shutil.rmtree(process)
                descriptors.mkdir(parents=True)
                fd.symlink_to(self.checkout / "output" if unreadable == "open-file" else self.root / "output")
                # Field 9 holds the kernel flags; 4 marks a process that has started to exit.
                flags = "4" if unreadable.startswith("exiting-") else "0"
                fields = ["S", "1", "200", "0", "0", "0", flags, *(["0"] * 12), "230"]
                _ = (process / "stat").write_text("200 (fixture) " + " ".join(fields) + "\n")
                _ = marker.write_text(json.dumps({"pid": 100, "process_group": 100, "start_time": 189,
                                                  "token": "old", "boot_id": "fixture-boot"}))
                _ = (process / "status").write_text(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
                _ = (process / "cmdline").write_bytes(b"fixture\0")
                owns_slot = unreadable == "token-then-denied-cwd"
                _ = (process / "environ").write_bytes(b"BUILD_TARGET_RUN_TOKEN=old\0" if owns_slot else b"")
                cwd = process / "cwd"
                cwd.symlink_to(self.root / "deleted-directory")
                link_reads = 0

                def read_error(path: Path) -> OSError:
                    return OSError(error_code, os.strerror(error_code), path)

                def read(path: Path) -> str:
                    if path.parent == process and path.name == unreadable:
                        raise read_error(path)
                    return read_text(path)

                def read_evidence(path: Path) -> bytes:
                    if path == process / "environ" and unreadable == "exited-during-environ":
                        shutil.rmtree(process)
                        raise read_error(path)
                    if path.parent == process and (path.name == unreadable
                            or path.name == "cmdline" and unreadable == "denied-cmdline-and-cwd"):
                        raise read_error(path)
                    return read_bytes(path)

                def iterdir(path: Path) -> Iterator[Path]:
                    if unreadable == "exited-during-fd-list" and path == descriptors:
                        shutil.rmtree(process)
                        raise read_error(path)
                    if (unreadable == "fd" and path == descriptors) or (unreadable == "proc" and path == proc):
                        raise read_error(path)
                    return read_dir(path)

                def readlink(path: Path) -> str:
                    nonlocal link_reads
                    if path == cwd and unreadable in ("cwd", "exiting-cwd", "token-then-denied-cwd", "denied-cmdline-and-cwd"):
                        raise read_error(path)
                    if path == fd:
                        link_reads += 1
                        if unreadable == "link":
                            raise read_error(path)
                    return read_link(path)

                with (mock.patch.object(Path, "read_text", read),
                      mock.patch.object(Path, "read_bytes", read_evidence),
                      mock.patch.object(Path, "iterdir", iterdir),
                      mock.patch.object(os, "readlink", readlink),
                      mock.patch.object(linux_runner, "PROC_ROOT", proc),
                      redirect_stderr(io.StringIO()) as diagnostics,
                      redirect_stdout(io.StringIO()) as selected):
                    self.assertEqual(linux_runner.print_slot_processes(
                        self.checkout, include_open_files=True), expected, diagnostics.getvalue())
                self.assertIn(detail, diagnostics.getvalue())
                self.assertEqual(selected.getvalue(), "200\n" if owns_slot else "")
                self.assertEqual(marker.exists(), expected != 0 or owns_slot)
                if unreadable == "link":
                    # A closed descriptor gets one read and no retry.
                    self.assertEqual(link_reads, 1)

    def test_mac_open_file_scan_skips_name_lookups(self) -> None:
        # Host and port name lookups made the Mac clearance scan pass its time limit.
        script = offload.mac_mirror_selector_script(eligibility.KnownRepository("hana"),
                                                    offload.RecordedOffloadCheckout(self.checkout),
                                                    include_open_files=True)
        self.assertIn('file_records=$(lsof -n -P -a -u "$uid" -Fpn) || return 1', script)

    def test_mac_clearance_uses_kernel_executable_for_open_file_holders(self) -> None:
        _ = self.enterContext(mock.patch.object(offload, "HOST_PLATFORM", "darwin"))
        tools = self.root / "selectors"
        indexer = "/System/Library/Frameworks/CoreServices.framework/Support/mdworker_shared"
        normal = "/Users/fixture/.cargo/bin/cargo-nextest"
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")

        def clear_record(record: Path) -> None:
            write_stdlib_tool(tools / "lsof", "raise SystemExit(0)\n")
            write_stdlib_tool(tools / "pgrep", "raise SystemExit(1)\n")
            offload.clear_fixed_folder_record(offload.SavedOffloadFolder(record))

        for case, paths, probe_error, command_match, held in (
            ("indexer", {71: indexer}, None, False, False),
            ("mixed", {71: indexer, 72: normal}, None, False, True),
            ("lookup-refused", {73: errno.EACCES}, PermissionError(), False, True),
            ("missing-path", {74: errno.ENOENT}, None, False, True),
            ("missing-text-vnode", {75: errno.ESRCH}, None, False, True),
            ("probe-failed", {76: errno.ENOENT}, OSError(errno.EIO, "probe failed"), False, True),
            ("gone", {77: errno.ESRCH, 78: errno.ENOENT}, ProcessLookupError(), False, False),
            ("command-match", {71: indexer}, None, True, True),
        ):
            with self.subTest(case=case), ExitStack() as cleanup:
                state = offload.fixed_folder_record(identity, "mac", case).path
                record = Path.home() / state
                with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
                    self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
                _ = cleanup.callback(clear_record, record)
                records = "".join(f"p{pid}\nftxt\nn/System/Library/dyld\n"
                                  + (f"ftxt\nn{path}\n" if isinstance(path, str) else "")
                                  + f"f3\nn{self.checkout}/source.rs\n" for pid, path in paths.items())
                write_stdlib_tool(tools / "lsof", f"print({records!r}, end='')\n")
                write_stdlib_tool(tools / "pgrep", "print(71)\n" if command_match else "raise SystemExit(1)\n")

                def executable(pid: int) -> str:
                    path = paths[pid]
                    if isinstance(path, int):
                        raise OSError(path, os.strerror(path))
                    return path

                read_executable = mock.Mock(side_effect=executable)
                probe = mock.Mock(return_value=None, side_effect=probe_error)
                with (mock.patch.object(offload, "MacProcessExecutable", return_value=read_executable),
                      mock.patch.object(os, "kill", probe)):
                    if held:
                        with self.assertRaisesRegex(BlockingIOError, "the checkout can still have work"):
                            offload.check_fixed_folder_clearance(self.checkout)
                        with self.assertRaisesRegex(BlockingIOError, "the saved attempt can still have work"):
                            _ = offload.recover_idle_fixed_offload_folder(self.checkout, "mac")
                    else:
                        offload.check_fixed_folder_clearance(self.checkout)
                        self.assertTrue(offload.recover_idle_fixed_offload_folder(self.checkout, "mac"))
                if command_match:
                    read_executable.assert_not_called()
                else:
                    self.assertEqual(read_executable.call_args_list, [mock.call(pid) for pid in paths] * 2)
                self.assertEqual(probe.call_args_list, [mock.call(pid, 0) for pid, path in paths.items()
                                                       if isinstance(path, int)] * 2)
                self.assertEqual(record.exists(), held)
                self.assertEqual(build_folders.copy_keep_file(self.checkout).exists(), held)

    def test_stale_fixed_folder_keeps_a_checkout_with_an_open_file(self) -> None:
        _ = self.enterContext(mock.patch.object(offload, "HOST_PLATFORM", "darwin"))
        write_mac_target_registry(self.root, "mac_test.conf")
        marker = build_folders.copy_keep_file(self.checkout)
        data = self.checkout / "open-data"
        tools = self.root / "bin"
        tools.mkdir()
        write_stdlib_tool(tools / "pgrep", "raise SystemExit(1)\n")
        path = str(tools) + os.pathsep + os.environ["PATH"]
        for case, contents in (
            ("open-file", f'if "-d" not in sys.argv:\n    print({f"p{os.getpid()}\nf3\nn{data}"!r})\n'),
            ("warning", 'print("lsof: incomplete process inventory", file=sys.stderr)\n'),
            ("partial", 'print("p812\\nf3\\nn/outside")\nraise SystemExit(1)\n'),
        ):
            with self.subTest(case=case):
                identity = claim_state.ClaimIdentity("old", "episode", "attempt")
                state = offload.fixed_folder_record(identity, "mac", case).path
                record = Path.home() / state
                with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
                    self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
                _ = data.write_text("held data")
                write_stdlib_tool(tools / "lsof", "import sys\n" + contents)
                with data.open(), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaisesRegex(BlockingIOError, "saved attempt can still have work"):
                        _ = offload.recover_idle_fixed_offload_folder(self.checkout, "mac")
                    self.assertTrue(record.with_suffix(".lock").exists())
                    self.assertEqual(marker.read_text().strip(), str(record))
                    self.assertTrue(record.exists())
                offload.clear_fixed_folder_record(offload.SavedOffloadFolder(record))

    def test_holder_checks_open_files_before_acknowledging_clearance(self) -> None:
        _ = self.enterContext(mock.patch.object(offload, "HOST_PLATFORM", "darwin"))
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("sh", "id", "awk"):
            tool = shutil.which(name)
            assert tool is not None
            (tools / name).symlink_to(tool)
        (tools / "pgrep").symlink_to(self.root / "selectors/pgrep")
        for open_file, warning, missing_tool in (
            (True, "", False), (False, "", False), (False, "lsof: incomplete process inventory", False),
            (False, "", True),
        ):
            with self.subTest(open_file=open_file, warning=warning, missing_tool=missing_tool), ExitStack() as files:
                blocked = open_file or bool(warning) or missing_tool
                identity = claim_state.ClaimIdentity("old", "episode", "attempt")
                state = offload.fixed_folder_record(identity, "mac", f"completion-{open_file}").path
                record = Path.home() / state
                marker = build_folders.copy_keep_file(self.checkout)
                data = self.checkout / "open-data"
                trace = self.root / "open-file"
                write_stdlib_tool(self.root / "selectors/lsof", f'''
import fcntl
from pathlib import Path
import sys
if "-d" in sys.argv:
    sys.exit("the clearance scan must inspect open files")
for lock in ({str(self.checkout.with_suffix(".lock"))!r}, {str(record.with_suffix(".lock"))!r}):
    with open(lock) as locked:
        try:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        sys.exit("the clearance scan must hold both locks")
if Path({str(trace)!r}).exists():
    print({f"p{os.getpid()}\nf3\nn{data}"!r})
if warning := {warning!r}:
    print(warning, file=sys.stderr)
''')
                handshake = io.StringIO("+\n")

                def read(length: int) -> str:
                    answer = handshake.read(length)
                    if answer == "\n" and open_file:
                        _ = data.write_text("held data")
                        _ = files.enter_context(data.open())
                        trace.touch()
                    return answer

                with mock.patch.object(sys.stdin, "read", side_effect=read), redirect_stdout(io.StringIO()) as output:
                    if missing_tool:
                        _ = cast(object, files.enter_context(mock.patch.dict(os.environ, {"PATH": str(tools)})))
                    if blocked:
                        reason = "the checkout scan requires lsof" if missing_tool else warning or "the checkout can still have work"
                        with self.assertRaisesRegex(BlockingIOError, reason):
                            _ = mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state)
                    else:
                        self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 0)
                self.assertEqual("build_folder_cleared\n" in output.getvalue(), not blocked)
                self.assertEqual(record.exists(), blocked)
                self.assertEqual(record.with_suffix(".lock").exists(), blocked)
                self.assertEqual(marker.exists(), blocked)
                if blocked:
                    files.close()
                    trace.unlink(missing_ok=True)
                    write_stdlib_tool(self.root / "selectors/lsof", "raise SystemExit(0)\n")
                    offload.clear_fixed_folder_record(offload.SavedOffloadFolder(record))

    def test_stale_fixed_folder_stops_scan_children_at_the_deadline(self) -> None:
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")
        state = offload.fixed_folder_record(identity, "mac", "slow-scan").path
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        started = self.root / "scan-pid"
        tool = self.root / "slow-scan"
        write_stdlib_tool(tool, f'''
import os
from pathlib import Path
import time
Path({str(started)!r}).write_text(str(os.getpid()))
time.sleep(2)
''')
        selector = f"select_leftovers() {{ {shlex.quote(str(tool))}; }}"
        with mock.patch.object(offload, "fixed_folder_selector_script", return_value=selector):
            with self.assertRaisesRegex(BlockingIOError, "saved attempt scan timed out"):
                _ = offload.recover_idle_fixed_offload_folder(self.checkout, "mac")
        pid = int(started.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        record = Path.home() / state
        self.assertTrue(record.exists())
        self.assertTrue(build_folders.copy_keep_file(self.checkout).exists())
        for path in (self.checkout.with_suffix(".lock"), record.with_suffix(".lock")):
            with path.open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_offload_recovery_waits_for_delayed_folder_registration(self) -> None:
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        state = offload.fixed_folder_record(identity, "mac", "run").path
        record = Path.home() / state
        marker = build_folders.copy_keep_file(self.checkout)
        settle = offload.start_fence_command(identity, "mac", settle=True)
        observations: list[str] = []

        def observe_recovery() -> str:
            return RUN_SUBPROCESS(["sh", "-c", settle], cwd=self.root, check=True,
                                  capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS).stdout

        def delayed_write(path: Path, value: str, *, new_file_mode: int | None = None) -> None:
            if path == record:
                self.assertFalse(marker.exists())
                observations.append(observe_recovery())
            write_text_atomic(path, value, new_file_mode=new_file_mode)

        with (mock.patch.object(mac_queue_worker, "write_text_atomic", side_effect=delayed_write),
              mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO())):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)

        key = offload.pending_start_key(identity)
        self.assertEqual(observations, [f"dispatch_start_pending={key}\n"])
        self.assertEqual(observe_recovery(), f"dispatch_start_settled={key}\n")
        offload.clear_fixed_folder_record(offload.SavedOffloadFolder(record))
        self.assertFalse(record.exists())
        self.assertFalse(marker.exists())

    def test_smoke_recovery_removes_an_interrupted_bundle_retirement(self) -> None:
        episode = "d" * 32
        record = mac_queue_worker.smoke_folder_record(episode)
        uploads = self.root / "uploads"
        uploads.mkdir()
        alias = self.root / "upload-alias"
        alias.symlink_to(uploads, target_is_directory=True)
        _ = write_config_fixture(self.root / "production.conf", f"mac_run_bundle={alias / 'smoke.bundle'}\n")
        upload = alias / f"smoke.bundle.{episode}" / "smoke.bundle"
        upload.parent.mkdir()
        _ = upload.write_text("fixture bundle")
        launch = self.root / "launch"
        launch.touch()
        keep = build_folders.copy_keep_file(self.checkout)
        token = mac_queue_worker.smoke_launch_token(self.checkout, episode)
        with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="demo") as checkout:
            self.assertEqual(checkout, self.checkout)
            write_text_atomic(record, json.dumps({"checkout": str(checkout), "launch": str(launch), "bundle": str(upload)}))
            write_text_atomic(keep, str(record) + "\n")
            token.touch()

        installed = self.root / "installed/scripts"
        (installed / "production").mkdir(parents=True)
        _ = shutil.copy2(Path(mac_queue_worker.__file__).resolve().parents[1] / "production/mac_run.sh",
                         installed / "production/mac_run.sh")
        (installed / "lib").mkdir()
        proof = installed / "lib/py"
        _ = proof.write_text('#!/bin/sh\n[ "$2" = stop-checkout ] && [ "$3" = "$FIXTURE_CHECKOUT" ] || exit 4\n'
                             + 'printf "%s\\n" "hana-instances: checkout clear"\n')
        proof.chmod(0o755)

        def stop_before_removal(*, repair_access: bool) -> None:
            self.assertFalse(repair_access)
            os.kill(os.getpid(), signal.SIGKILL)

        def interrupted_cleanup() -> int:
            with mock.patch.object(build_folders.CheckedRemovalTree, "remove", side_effect=stop_before_removal):
                mac_queue_worker.clear_smoke_bundle(upload, episode)
            return 0

        with mock.patch.dict(os.environ, {"TMPDIR": str(alias)}), ForkChildren() as children:
            result = children.start(interrupted_cleanup).result()
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)

        intent = uploads / f".{upload.parent.name}.smoke-removal.json"
        lock = uploads / (upload.parent.name + ".lock")
        self.assertFalse(upload.parent.exists())
        self.assertTrue(record.is_file())
        self.assertTrue(intent.is_file())
        self.assertTrue(lock.is_file())
        self.assertTrue(keep.is_file())
        [staged] = [path for path in uploads.glob(".removing-*") if path.is_dir()]
        self.assertEqual((staged / upload.name).read_text(), "fixture bundle")

        with (mock.patch.object(mac_queue_worker, "__file__", str(installed / "mac_test/mac_queue_worker.py")),
              mock.patch.dict(os.environ, {"FIXTURE_CHECKOUT": str(self.checkout), "TMPDIR": str(alias)})):
            self.assertEqual(mac_queue_worker.recover_smoke_folder(episode), 0)
        self.assertFalse(record.exists())
        self.assertFalse(intent.exists())
        self.assertFalse(lock.exists())
        self.assertFalse(keep.exists())
        self.assertFalse(token.exists())
        self.assertFalse(launch.exists())
        self.assertFalse(any(uploads.glob(".removing-*")))

    def test_delayed_offload_recovery_cannot_scan_the_next_build(self) -> None:
        state = Path("state/claim.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = offload.SavedOffloadFolder(Path.home() / state)
        read_record = offload.read_fixed_folder_record
        selector = offload.fixed_folder_selector_script

        with ExitStack() as next_run:
            def delayed_read(saved: offload.SavedOffloadFolder) -> offload.RecordedOffloadCheckout:
                folder = read_record(saved)
                with (mock.patch.object(offload, "read_fixed_folder_record", read_record),
                      mock.patch.object(offload, "fixed_folder_selector_script", selector)):
                    offload.clear_fixed_folder_record(saved)
                checkout = next_run.enter_context(
                    build_folders.fixed_repository_build_folder("hana", machine="mac", unit="next-run"))
                self.assertEqual(checkout, folder.path)
                return folder

            with (mock.patch.object(offload, "read_fixed_folder_record", side_effect=delayed_read),
                  mock.patch.object(offload, "fixed_folder_selector_script", wraps=selector) as select):
                with self.assertRaises(BlockingIOError):
                    _ = offload.recover_fixed_offload_folder(record, "", recovery=offload.SavedFolderRecovery.CLEAR)
            select.assert_not_called()
            self.assertFalse(record.path.exists())

    def test_offload_recovery_holds_the_folder_through_the_scan(self) -> None:
        state = Path("state/claim.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = offload.SavedOffloadFolder(Path.home() / state)
        existing = set(build_folders.held_build_folder_descriptors())

        def selector(*_args: object, **_kwargs: object) -> str:
            descriptor, = set(build_folders.held_build_folder_descriptors()) - existing
            with self.assertRaises(BlockingIOError):
                offload.clear_fixed_folder_record(record)
            self.assertTrue(record.path.exists())
            return f"test -e /dev/fd/{descriptor} || exit 1\nselect_leftovers() {{ :; }}"

        checks = "printf 'leftovers=0\\nrc=0\\n'\n"
        with mock.patch.object(offload, "fixed_folder_selector_script", side_effect=selector), redirect_stdout(io.StringIO()) as output:
            status = offload.recover_fixed_offload_folder(record, checks, recovery=offload.SavedFolderRecovery.CLEAR)
            self.assertEqual(status, 0)
        self.assertEqual(output.getvalue(), "leftovers=0\nrc=0\n")
        self.assertFalse(record.path.exists())
        self.assertEqual(build_folders.build_folder_state(self.checkout), "free")

    def test_smoke_recovery_cannot_leave_a_late_keep_file(self) -> None:
        source = self.root / "source"
        _ = RUN_SUBPROCESS(["git", "init", "-q", str(source)], check=True)
        _ = RUN_SUBPROCESS(["git", "-C", str(source), "remote", "add", "origin",
                            "https://example.invalid/team/hana.git"], check=True)
        episode = "c" * 32
        record = mac_queue_worker.smoke_folder_record(episode)
        marker = build_folders.copy_keep_file(self.checkout)
        runner = Path(mac_queue_run.__file__).resolve()
        self.assertEqual(mac_queue_worker.recover_smoke_folder(episode), 0)

        with START_SUBPROCESS([sys.executable, str(runner), "smoke-folder", str(source), "demo",
                               "unused", "", "", str(self.root / "launch"), "--", "true"],
                              env={**self.environment, "MAC_PLACEMENT": episode + "/attempt"},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            assert child.stdin is not None and child.stdout is not None
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            try:
                with closing(offload.bounded_output_lines(child.stdout, lambda: deadline - time.monotonic())) as lines:
                    self.assertEqual(next(lines, (offload.RunStream.RUNNER, b"")),
                                     (offload.RunStream.RUNNER, f"mac_smoke_register={episode}\n".encode()))
                self.assertTrue(record.exists())
                self.assertFalse(marker.exists())
                with self.assertRaises(BlockingIOError):
                    _ = mac_queue_worker.recover_smoke_folder(episode)
                child.stdin.close()
                self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), 4)
            finally:
                child.stdin.close()
                if child.poll() is None:
                    child.kill()

        self.assertFalse(record.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(build_folders.build_folder_state(self.checkout), "free")

    def test_smoke_holds_the_fixed_checkout_through_shutdown(self) -> None:
        source = self.root / "source"
        _ = RUN_SUBPROCESS(["git", "init", "-q", str(source)], check=True)
        _ = RUN_SUBPROCESS(["git", "-C", str(source), "remote", "add", "origin",
                            "https://example.invalid/team/hana.git"], check=True)
        incoming = self.root / "incoming"
        _ = RUN_SUBPROCESS(["git", "init", "-q", str(incoming)], check=True)
        _ = (incoming / "source-file").write_text("fixed source\n")
        _ = RUN_SUBPROCESS(["git", "-C", str(incoming), "add", "source-file"], check=True)
        _ = RUN_SUBPROCESS(["git", "-C", str(incoming), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture",
                            "--no-gpg-sign"], check=True)
        commit = subprocess.check_output(["git", "-C", str(incoming), "rev-parse", "HEAD"], text=True).strip()
        ref = subprocess.check_output(["git", "-C", str(incoming), "symbolic-ref", "HEAD"], text=True).strip()
        source_bundle = self.root / "source bundle"
        episode = "a" * 32
        upload_root = self.root / "uploads"
        upload_root.mkdir()
        upload_alias = self.root / "upload-alias"
        upload_alias.symlink_to(upload_root, target_is_directory=True)
        bundle = upload_alias / f"remote bundle.{episode}" / "remote bundle"
        _ = RUN_SUBPROCESS(["git", "-C", str(incoming), "bundle", "create", str(source_bundle), ref], check=True)
        target = self.checkout / "target"
        target.mkdir(parents=True)
        warm = target / "warm"
        _ = warm.write_text("warm output\n")
        warm_inode = warm.stat().st_ino
        path = Path(mac_queue_run.__file__).resolve()
        work = 'git rev-parse HEAD && test -r "$CARGO_TARGET_DIR/warm" && cat source-file'
        cleanup = 'rm -- "$MAC_SMOKE_LAUNCH_TOKEN" "$COPIES_KEEP_FILE"'
        _ = write_config_fixture(self.root / "production.conf")
        environment = {**self.environment, "MAC_PLACEMENT": episode + "/attempt"}
        with START_SUBPROCESS([sys.executable, str(path), "smoke-folder", str(source), "demo", commit,
                               str(bundle), ref, str(self.root / "launch"), "--",
                               sys.executable, str(path), "smoke-work", work, cleanup],
                              env=environment, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=False) as child:
            assert child.stdout is not None and child.stdin is not None
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            try:
                output: list[bytes] = []
                with closing(offload.bounded_output_lines(child.stdout, lambda: deadline - time.monotonic())) as lines:
                    for _, line in lines:
                        output.append(line)
                        if line == f"mac_smoke_register={episode}\n".encode():
                            _ = child.stdin.write(b"+")
                            child.stdin.flush()
                        elif line == f"mac_smoke_upload={episode}\n".encode():
                            self.assertEqual(build_folders.build_folder_state(self.checkout), "held")
                            self.assertFalse(bundle.exists())
                            saved = cast(dict[str, object], json.loads(mac_queue_worker.smoke_folder_record(episode).read_text()))
                            self.assertEqual(saved["bundle"], str(upload_root / bundle.parent.name / bundle.name))
                            _ = shutil.copyfile(source_bundle, bundle)
                            _ = child.stdin.write(b"\n")
                            child.stdin.flush()
                        elif line == f"mac_smoke_ready={episode}\n".encode():
                            break
                self.assertIn(f"mac_smoke_upload={episode}\n".encode(), output, b"".join(output))
                self.assertIn(f"mac_smoke_ready={episode}\n".encode(), output, b"".join(output))
                self.assertIn(commit.encode() + b"\n", output)
                self.assertIn(b"fixed source\n", output)
                self.assertEqual(build_folders.build_folder_state(self.checkout), "held")
                self.assertEqual(build_folders.folder_lease_fields(self.checkout)["unit"], "demo")
                _ = child.stdin.write(b"\n")
                child.stdin.flush()
                self.assertEqual(child.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            finally:
                child.stdin.close()
                if child.poll() is None:
                    child.kill()
        self.assertEqual(build_folders.build_folder_state(self.checkout), "free")
        self.assertEqual(warm.read_text(), "warm output\n")
        self.assertEqual(warm.stat().st_ino, warm_inode)
        self.assertFalse(bundle.exists())
        self.assertFalse(bundle.parent.exists())
        self.assertFalse(mac_queue_worker.smoke_folder_record(episode).exists())


    def test_smoke_recovers_the_exact_folder_after_checkout_clearance_fails(self) -> None:
        source = self.root / "source"
        _ = RUN_SUBPROCESS(["git", "init", "-q", str(source)], check=True)
        _ = RUN_SUBPROCESS(["git", "-C", str(source), "remote", "add", "origin",
                            "https://example.invalid/team/hana.git"], check=True)
        _ = RUN_SUBPROCESS(["git", "-C", str(source), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture",
                            "--allow-empty", "--no-gpg-sign"], check=True)
        commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        _ = write_config_fixture(self.root / "production.conf")
        _ = write_config_fixture(self.root / "scratch.conf")
        episode = "b" * 32
        launch = self.root / "launch"
        launch.touch()
        runner = Path(mac_queue_run.__file__).resolve()
        command = [sys.executable, str(runner), "smoke-copy", sys.executable, str(runner), "smoke-folder",
                   str(source), "demo", commit, "", "", str(launch), "--", sys.executable, str(runner),
                   "smoke-work", "true", "exit 4"]
        with START_SUBPROCESS(command, env={**self.environment, "MAC_PLACEMENT": episode + "/attempt"},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            assert child.stdout is not None and child.stdin is not None
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            try:
                with closing(offload.bounded_output_lines(child.stdout, lambda: deadline - time.monotonic())) as lines:
                    self.assertEqual(next(lines, (offload.RunStream.RUNNER, b"")),
                                     (offload.RunStream.RUNNER, f"mac_smoke_register={episode}\n".encode()))
                    _ = child.stdin.write(b"+")
                    child.stdin.flush()
                    self.assertIn((offload.RunStream.RUNNER, f"mac_smoke_ready={episode}\n".encode()), lines)
                _ = child.stdin.write(b"\n")
                child.stdin.flush()
                status = child.wait(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(status, 0, child.stdout.read())
            finally:
                child.stdin.close()
                if child.poll() is None:
                    child.kill()
        self.assertEqual(mac_queue_worker.smoke_status_path(episode).read_text(), "4\nretained\n")
        self.assertEqual(build_folders.build_folder_state(self.checkout), "kept")
        self.assertTrue(mac_queue_worker.smoke_launch_token(self.checkout, episode).exists())

        installed = self.root / "installed/scripts"
        (installed / "production").mkdir(parents=True)
        _ = shutil.copy2(runner.parents[1] / "production/mac_run.sh", installed / "production/mac_run.sh")
        (installed / "lib").mkdir()
        proof = installed / "lib/py"
        _ = proof.write_text('#!/bin/sh\n[ "$2" = stop-checkout ] && [ "$3" = "$FIXTURE_CHECKOUT" ] || exit 4\n'
                             + 'printf "%s\\n" "hana-instances: checkout clear"\n')
        proof.chmod(0o755)
        _ = write_config_fixture(self.root / "build_folders.conf", "roots.build=~/other\nroots.build.natedev=~/other\n")
        with (mock.patch.object(mac_queue_worker, "__file__", str(installed / "mac_test/mac_queue_worker.py")),
              mock.patch.dict(os.environ, {"FIXTURE_CHECKOUT": str(self.checkout)})):
            self.assertEqual(mac_queue_worker.recover_smoke_folder(episode), 0)
        self.assertFalse(mac_queue_worker.smoke_folder_record(episode).exists())
        self.assertFalse(mac_queue_worker.smoke_launch_token(self.checkout, episode).exists())
        self.assertFalse(launch.exists())
        self.assertFalse((Path.home() / "other").exists())
        self.assertEqual(build_folders.build_folder_state(self.checkout), "free")


class OffloadCommandTests(OffloadCommandFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["CLAUDE_SESSION_NAME"] = FIXTURE_OWNER
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n",
                                 template="build_folders")

    @override
    def start_admission(self) -> None:
        # Let the private queue fixture name its caller.
        for name in (*admission_records.OWNER_VARIABLES, "CLAUDE_SESSION_FOLDER", "BUILDLOG_RUN", "BUILDLOG_STEP_PLAN"):
            _ = self.environment.pop(name, None)
        super().start_admission()

    def install_real_fixed_folder_transport(self, *, hold_receiver: bool = False, delay_cleanup: bool = False) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        _ = (self.root / "machines.conf").write_text("aliases=mac\nmac.platform=linux\nmac.hosts=fixture\n")
        home = Path(self.environment["HOME"])
        self.use_build_root(self.root / "build_folders.conf", home / "build")
        with mock.patch.dict(os.environ, self.environment):
            _ = activate_fixture_receive(self.root)
        installed = home / ".claude"
        copy_runtime(installed, configuration=False)
        template = Path("config/build_folders.conf")
        (installed / template.parent).mkdir(exist_ok=True)
        _ = shutil.copy2(Path(__file__).resolve().parents[2] / template, installed / template)
        source = self.repository / "source.txt"
        _ = source.write_text("fixture source\n")
        fixture = self.stub_directory
        workload = fixture / "workload.py"
        self.write_executable(workload, rf"""
import os
from pathlib import Path
checkout = Path(Path({str(fixture / "checkout-path")!r}).read_text())
assert Path({str(self.claim_file)!r}).exists()
assert (checkout / 'source.txt').read_text() == 'fixture source\n'
(checkout / 'report').mkdir()
(checkout / 'report/result.txt').write_text('fixture result\n')
(checkout / 'target/debug/deps').mkdir(parents=True)
(checkout / 'target/.rustc_info.json').write_text('{{}}')
old = checkout / 'target/debug/deps/old-build'
old.write_bytes(b'old' * 32768)
os.utime(old, (1, 1))
(checkout / 'target/debug/deps/recent-build').write_text('recent')
""")
        cleanup_bin = fixture / "cleanup-bin"
        cleanup_bin.mkdir()
        self.write_executable(cleanup_bin / "lsof", 'print("p1")\n')
        replacements = self.root / "legacy-bin"
        replacements.mkdir()
        (replacements / "ssh").symlink_to(self.bin_directory / "command-stub")
        ssh = self.bin_directory / "ssh"
        ssh.unlink()
        self.write_executable(ssh, f"""
import os, shlex, sys
from pathlib import Path
command = sys.argv[-1]
shell = "/bin/bash"
if "hold-offload-folder" in command or "fetch_kib=" in command:
    os.execv(shell, [shell, "-c", command])
if "sweep.sweep_workspace" in command and "~/.claude/scripts/lint/lint " not in command:
    Path({str(fixture / "post-fetch-command")!r}).write_text(command)
    if {delay_cleanup!r}:
        sys.exit(255)
    os.environ["PATH"] = {str(cleanup_bin)!r} + os.pathsep + os.environ["PATH"]
    os.execv(shell, [shell, "-c", command])
if "copies.py mirror-use " in command and "\\ndispatch_status=$?\\n" in command:
    prefix, separator, body = command.partition("~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py mirror-use ")
    mirror, end, suffix = body.rpartition("\\n)\\ndispatch_status=$?\\n")
    words = shlex.split(mirror)
    assert words[-3:-1] == ["sh", "-c"], words
    payload = shlex.split(words[-1])
    reporter = payload.index({offload.MAC_VERDICT_REPORTER!r})
    report = shlex.join([sys.executable, "-B", "-c", *payload[reporter:reporter + 3], "0"])
    cleanup = shlex.join(["printf", "%s\\n", "mac_cleanup=0 32715571 59"])
    words[-1] = " && ".join((shlex.join([sys.executable, {str(workload)!r}]), report, cleanup))
    command = prefix + separator + shlex.join(words) + end + suffix
    os.execv(shell, [shell, "-c", command])
fallback = {str(replacements / "ssh")!r}
os.execv(fallback, [fallback, *sys.argv[1:]])
""")
        rsync = self.bin_directory / "rsync"
        rsync.unlink()
        self.write_executable(rsync, f"""
import fcntl, os, shutil, subprocess, sys
from pathlib import Path
fixture = Path({str(fixture)!r})
(fixture / "rsync-started").touch()
claim = Path({str(self.claim_file)!r})
dispatch = Path.home() / ".local/state/mac-test/dispatch-fences"
arguments = sys.argv[1:]
if arguments == ["--server", "--sender"]:
    record, = dispatch.rglob("*.folder")
    assert os.path.samestat(os.fstat(8), record.with_suffix(".lock").stat())
elif arguments == ["--server", "-rlp", ".", "."]:
    record, = dispatch.rglob("*.folder")
    checkout = Path(record.read_text().strip())
    assert checkout.is_relative_to(Path.home()), checkout
    assert Path.cwd() == checkout
    (fixture / "checkout-path").write_text(str(checkout))
    assert claim.exists()
    if {hold_receiver!r}:
        (fixture / "receiver-started").touch()
        with (fixture / "continue-copy").open() as gate:
            assert gate.readline() == "continue\\n"
        (fixture / "receiver-had-claim").write_text(str(claim.exists()))
    else:
        fences = tuple(dispatch.rglob("*.lock"))
        assert len(fences) == 1, fences
        with fences[0].open() as fence:
            try:
                fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                sys.exit("source receiver did not hold the dispatch fence")
    shutil.copyfile({str(source)!r}, "source.txt")
elif any(argument.startswith("--rsync-path=") and "mirror-receive" in argument for argument in arguments):
    remote = next(argument.removeprefix("--rsync-path=") for argument in arguments
                  if argument.startswith("--rsync-path=") and "mirror-receive" in argument)
    destination = arguments[-1].split(":", 1)[1]
    receiver_command = remote + " --server -rlp . " + destination
    with subprocess.Popen(["/bin/bash", "-c", receiver_command], start_new_session=True) as receiver:
        sys.exit(receiver.wait())
else:
    for argument in arguments:
        if argument.startswith("--rsync-path="):
            remote = argument.removeprefix("--rsync-path=")
            subprocess.run(["/bin/bash", "-c", remote + " --server --sender"], check=True)
    checkout = Path((fixture / "checkout-path").read_text())
    assert claim.exists()
    assert checkout.with_name(checkout.name + ".keep").exists()
    shutil.copyfile(checkout / "report/result.txt", Path(arguments[-1]) / "result.txt")
""")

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

    def check_mirror_launch_refusal(self, *, open_file: bool) -> None:
        from scripts.build_queue import admission_service

        self.install_real_fixed_folder_transport()
        admission = caller_admission(self, self.root, self.environment)
        handle = admission.server.handle_request
        reports: list[wire.ExecutionReport] = []

        def record(request: wire.Request,
                   connection: admission_service.Connection | admission_service.NoConnection
                   = admission_service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.ExecutionReport):
                reports.append(request)
            return handle(request, connection)

        _ = self.enterContext(mock.patch.object(admission.server, "handle_request", side_effect=record))
        ssh = self.bin_directory / "ssh"
        log = self.stub_directory / "refusal-cleanup-command"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address = cast(tuple[str, int], listener.getsockname())
            listener.listen()
            listener.settimeout(TEST_HANG_GUARD_SECS)
            branch = 'if "copies.py mirror-use " in command and "\\ndispatch_status=$?\\n" in command:\n'
            stub = ssh.read_text()
            self.assertIn(branch, stub)
            gate = (
                'if "select_leftovers()" in command:\n'
                + f"    Path({str(log)!r}).write_text(command)\n"
                + branch
                + "    import socket\n"
                + f"    with socket.create_connection({address!r}, timeout={TEST_HANG_GUARD_SECS}) as barrier:\n"
                + "        assert barrier.recv(1) == b'+'\n"
            )
            self.write_executable(ssh, stub.replace(branch, gate, 1))
            run = self.start_command(direct_placement=True)
            readable, _, _ = select.select([listener, run.status_descriptor], [], [], TEST_HANG_GUARD_SECS)
            if listener not in readable:
                output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.fail(f"The runner did not reach mirror-use.\n{output}")
            ready = listener.accept()[0]
            with ready:
                checkout = Path((self.stub_directory / "checkout-path").read_text())
                program = "import sys\n"
                if open_file:
                    program += "held = open('active', 'w')\n"
                program += "print('ready', flush=True)\nsys.stdin.read(1)\n"
                with START_SUBPROCESS([sys.executable, "-c", program], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, cwd=checkout, text=True) as outsider:
                    assert outsider.stdin is not None and outsider.stdout is not None
                    try:
                        self.assertTrue(select.select([outsider.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        self.assertEqual(outsider.stdout.readline(), "ready\n")
                        ready.sendall(b"+")
                        output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertIn("mirror process check", output)
                        self.assertEqual(run.returncode, 75, output)
                        self.assert_wire("declined", "busy")
                        self.assertIn(f"pid {outsider.pid} ", self.wire_result().get("holder", ""))
                        self.assertIsNone(outsider.poll())
                        self.assertFalse((checkout / "report").exists())
                        self.assertTrue(self.claim_file.exists(), output)
                        self.assertTrue(build_folders.copy_keep_file(checkout).exists())
                        report, = reports
                        self.assertEqual(report.outcome, placement.AttemptCancelled("busy"))
                        self.assertIsInstance(report.path, placement.DispatchPathSettled)
                        if open_file:
                            self.assertIn("written file", self.wire_result().get("holder", ""))
                        self.assertFalse(log.exists(), log.read_text() if log.exists() else output)
                    finally:
                        outsider.stdin.close()

    def test_offload_refuses_a_registration_killed_after_the_start_mark_before_rsync(self) -> None:
        self.assert_offload_refuses_killed_registration(FixedRegistrationKillPoint.BEFORE_GIT)

    def test_offload_refuses_a_registration_killed_during_rescue_before_rsync(self) -> None:
        self.assert_offload_refuses_killed_registration(FixedRegistrationKillPoint.DURING_RESCUE)

    def assert_offload_refuses_killed_registration(self, point: FixedRegistrationKillPoint) -> None:
        self.install_real_fixed_folder_transport()
        home = Path(self.environment["HOME"])
        source = self.repository
        folder = self.build_root / "hana/mac"
        revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        kill_fixed_registration(source, folder, revision, {**os.environ, **self.environment}, point)
        records = home / ".local/state/mac-test/dispatch-fences"
        smoke = home / ".local/state/mac-queue/smoke-folders"
        attempt = source / ".git/mac-linux-folder.retry"
        before = fixed_registration_snapshot(self.build_root, source, records, smoke, attempt)

        result = self.command(call_id="fixed-holder-killed", subprocess_cli=True)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"  registration start mark: {build_folders.lease_path(folder)}", result.stdout)
        self.assertFalse((self.stub_directory / "rsync-started").exists(), result.stdout)
        self.assertEqual(fixed_registration_snapshot(self.build_root, source, records, smoke, attempt), before)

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
            saved = offload.SavedOffloadFolder(record)
            old_checkout = offload.read_fixed_folder_record(saved).path
            offload.clear_fixed_folder_record(saved)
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

    def test_term_during_source_transfer_keeps_the_claim_for_a_live_receiver(self) -> None:
        self.install_real_fixed_folder_transport(hold_receiver=True)
        gate = os.open(self.stub_directory / "continue-copy", os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, gate)
        process = self.start_command()
        try:
            self.wait_for_path(self.stub_directory / "receiver-started")
            checkout = Path((self.stub_directory / "checkout-path").read_text())
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, output)
            self.assertTrue(self.claim_file.exists())
            self.assertTrue(build_folders.copy_keep_file(checkout).exists())
            claim = claim_state.read_run(self.claim_file)
            assert not isinstance(claim, claim_state.NoRun)
            paths = claim_state.StatePaths(self.state_directory, "mac")
            self.assertTrue(claim_state.claim_pending_start(paths, self.claim_file, claim).exists())
            home = Path(self.environment["HOME"])
            state = offload.fixed_folder_record(claim_state.claim_identity(claim), "mac",
                                               claim_state.claim_fence_scope_key(self.claim_file, claim))
            with self.assertRaises(BlockingIOError):
                offload.clear_fixed_folder_record(offload.SavedOffloadFolder(home / state.path))
        finally:
            _ = os.write(gate, b"continue\n")
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.wait_for_path(checkout / "source.txt")
        self.assertEqual((self.stub_directory / "receiver-had-claim").read_text(), "True")

    def install_fixed_folder_ssh(self, *, drop_clearance: bool) -> tuple[Path, Path]:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n",
                                 template="build_folders")
        checkout = self.root / "remote build/hana/mac"
        holder = self.stub_directory / "holder"
        real_ssh = self.root / "legacy-bin/ssh"
        real_ssh.parent.mkdir()
        real_ssh.symlink_to(self.bin_directory / "command-stub")
        ssh = self.bin_directory / "ssh"
        ssh.unlink()
        self.write_executable(ssh, f"""
import json, os, sys
from pathlib import Path
if "hold-offload-folder" not in sys.argv[-1]:
    os.execv({str(real_ssh)!r}, [{str(real_ssh)!r}, *sys.argv[1:]])
print("build_folder=" + json.dumps({str(checkout)!r}), flush=True)
if sys.stdin.read(1) != "+":
    sys.exit(1)
Path({str(holder)!r}).write_text("held")
print("build_folder_confirmed", flush=True)
if sys.stdin.read(1) != "\\n":
    sys.exit(1)
if not Path({str(self.claim_file)!r}).exists():
    sys.exit("the provider claim disappeared before clearance")
Path({str(holder)!r}).write_text("clearance lost" if {drop_clearance!r} else "released")
if not {drop_clearance!r}:
    print("build_folder_cleared", flush=True)
""")
        return checkout, holder

    def test_lost_fixed_folder_clearance_keeps_the_offload_claim(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True)

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stdout)
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertTrue(self.claim_file.exists())
        claim = cast(claim_state.RunRecord, json.loads(self.claim_file.read_text()))
        self.assertTrue(claim_state.claim_pending_start(
            claim_state.StatePaths(self.state_directory, "mac"), self.claim_file, claim).exists())

    def test_busy_mirror_process_keeps_the_claim_when_clearance_is_unconfirmed(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True)
        detail = "pid 314 cargo (cwd)"
        self.copy_refusal_stub(12, f"copies: /mirror/hana: busy; held by {detail} (mirror process check)",
                               "rsync error: code 12")
        self.add_mirror_refusal_result('    exit "$rsync_status"', "$*",
                                       {"check": "mirror process check", "processes": detail})

        result = self.command(runner_options=("--target", "mac"))

        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), f"mirror processes: {detail}")
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertTrue(self.claim_file.exists())
        claim = cast(claim_state.RunRecord, json.loads(self.claim_file.read_text()))
        pending = claim_state.claim_pending_start(
            claim_state.StatePaths(self.state_directory, "mac"), self.claim_file, claim)
        self.assertEqual(pending.read_text(), offload.MIRROR_OBSERVATION_ONLY)

    def test_fixed_mac_holder_reports_held_when_ssh_exits_zero(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")
        state = offload.fixed_folder_record(identity, "mac", "another-scope").path
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac", "hana", "verify", str(state)])
        holder = self.stub_directory / "fixed-folder-holder"
        first = RUN_SUBPROCESS([str(holder), command], input="+", text=True, capture_output=True,
                               env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        record = Path(self.environment["HOME"]) / state
        with record.with_suffix(".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reply = RUN_SUBPROCESS([str(self.bin_directory / "ssh"), "mac", command],
                                   input="", text=True, capture_output=True,
                                   env=self.environment, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)
            self.assertTrue(reply.stdout.startswith("build_folder_held="), reply.stdout)
            result = self.command()
        self.assert_declined(result, "busy")
        self.assertTrue(record.exists())
        self.assertEqual(self.events_for("rsync"), [])

    def test_malformed_fixed_folder_refusal_declines_with_a_state_error(self) -> None:
        _ = self.install_fixed_folder_ssh(drop_clearance=False)
        ssh = self.bin_directory / "ssh"
        handler = ssh.read_text()
        for reply in ("build_folder_held=\n", 'build_folder_held="truncated\n',
                      'build_folder_held="no newline"', "build_folder_held={}\n",
                      'build_folder_held=""\n'):
            with self.subTest(reply=reply):
                source = handler.replace('print("build_folder="', f'sys.stdout.write({reply!r})\nsys.exit(0)\nprint("build_folder="')
                _ = ssh.write_text(source)
                result = self.command()
                issue = "invalid" if reply.endswith("\n") else "incomplete"
                self.assertEqual(result.returncode, 75, result.stdout)
                self.assertTrue(result.stdout.endswith(
                    f"mac_test: not running on the Mac (the remote host sent an {issue} build folder refusal (SSH exited 0))\n"),
                    result.stdout)
                self.assertNotIn("mac_test: running on the Mac", result.stdout)
                self.assert_wire("declined", "state")
                self.assertFalse(self.claim_file.exists())
                self.assertEqual(self.events_for("rsync"), [])

    @contextmanager
    def held_completion_fence(self, *, release_on_check: bool) -> Generator[None]:
        """Run the generated cleanup command while the exact fence is held."""
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", f'''
from pathlib import Path
Path({str(self.stub_directory / "scan-ran")!r}).touch()
''')
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        blocked = self.stub_directory / "fence-contended"
        python = shutil.which("python3", path=self.environment["PATH"])
        assert python is not None
        self.write_executable(selectors / "python3", f'''
import fcntl
import os
from pathlib import Path
import sys
if sys.argv[1] != "-c" or "opened = os.fstat(8)" not in sys.argv[2]:
    os.execv({python!r}, [{python!r}, *sys.argv[1:]])
original = fcntl.flock
def flock(fd, operation):
    try:
        original(fd, operation)
    except BlockingIOError:
        Path({str(blocked)!r}).touch()
        raise
fcntl.flock = flock
program = sys.argv[2]
sys.argv = ["-c", *sys.argv[3:]]
exec(compile(program, "<fixture fence>", "exec"))
''')
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        read_leftovers = offload.read_leftovers

        def check(connection: eligibility.SshConnectionSettings, host: str, script: str,
                  target: str) -> offload.LeftoverObservation:
            records = (Path(self.environment["HOME"]) / offload.start_fence_directory(target)).rglob("*.folder")
            record, = records
            with record.with_suffix(".lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not release_on_check:
                    # Let the remote fence deadline expire while the lock is still held.
                    transport = replace(connection, leftover_timeout_s=TEST_HANG_GUARD_SECS)
                    return read_leftovers(transport, host, script, target)

                def release() -> None:
                    wait_for_file(blocked)
                    fcntl.flock(lock, fcntl.LOCK_UN)

                worker = Thread(target=release)
                worker.start()
                try:
                    return read_leftovers(connection, host, script, target)
                finally:
                    worker.join(timeout=TEST_HANG_GUARD_SECS)
                    self.assertFalse(worker.is_alive())

        with mock.patch.object(offload, "read_leftovers", side_effect=check):
            yield

    def test_passed_mac_build_without_cleanup_report_releases_the_fixed_folder(self) -> None:
        self.fixture["run_cleanup_line"] = ""

        with self.held_completion_fence(release_on_check=True):
            result = self.command(verb="build", call_id="fixed-build", runner_options=("--target", "mac"))

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertTrue((self.stub_directory / "fence-contended").exists())
        self.assertTrue((self.stub_directory / "scan-ran").exists())
        self.assertNotIn("the fixed build folder clearance is unconfirmed", result.stdout)
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())
        self.assertFalse(self.claim_file.exists())
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt" and row.get("call_id") == "fixed-build")
        self.assertEqual(attempt["cleanup"], "confirmed")
        self.assertEqual(attempt["unresolved_count"], 0)

    def test_passed_mac_build_keeps_a_fence_held_past_the_cleanup_deadline(self) -> None:
        self.fixture["run_cleanup_line"] = ""
        self.config["leftover_timeout_s"] = "2"
        self.sync_config()

        with self.held_completion_fence(release_on_check=False):
            result = self.command(verb="build")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertIn("timed out", result.stdout)
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stdout)
        self.assertTrue((self.stub_directory / "fence-contended").exists())
        self.assertFalse((self.stub_directory / "scan-ran").exists())
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertTrue(build_folders.copy_keep_file(checkout).exists())
        self.assertTrue(self.claim_file.exists())

    def test_claim_release_without_a_remote_scan_leaves_cleanup_unconfirmed(self) -> None:
        result = self.command(verb="build", call_id="no-scan", runner_options=("--target", "mac"))

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.claim_file.exists())
        self.assertEqual(self.leftover_events(), [])
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt" and row.get("call_id") == "no-scan")
        self.assertEqual(attempt["completion"], "confirmed")
        self.assertEqual(attempt["cleanup"], "unconfirmed")
        self.assertIsNone(attempt["unresolved_count"])

    def test_fixed_mac_holder_refuses_the_old_mirror_suffix(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        state = Path("dispatch/old-coordinator.folder")
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac",
                              f"hana/{FIXTURE_MIRROR_ROOT}/hana", "verify", str(state)])

        result = RUN_SUBPROCESS([str(self.stub_directory / "fixed-folder-holder"), command],
                               input="+\n", text=True, capture_output=True, env=self.environment,
                               timeout=TEST_HANG_GUARD_SECS)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the offload request must name only a repository", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((Path(self.environment["HOME"]) / state).exists())
        self.assertFalse((self.build_root / "hana/mac").exists())

    def test_fixed_mac_holder_saves_no_record_without_acknowledgement(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        checkout = self.build_root / "hana/mac"
        state = Path("dispatch/unacknowledged.folder")
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac", "hana", "verify", str(state)])

        result = RUN_SUBPROCESS([str(self.stub_directory / "fixed-folder-holder"), command],
                               input="", text=True, capture_output=True, env=self.environment,
                               timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["build_folder=" + json.dumps(str(checkout))])
        self.assertFalse((Path(self.environment["HOME"]) / state).exists())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())

    def test_fixed_mac_offload_reuses_the_target_after_the_holder_dies(self) -> None:
        self.environment["CLAUDE_SESSION_NAME"] = "fixture offload recovery"
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        fixed = self.build_root / "hana/mac/target"
        fixed.mkdir(parents=True)
        _ = (fixed / "warm").write_bytes(b"Cargo output")
        inode = fixed.stat().st_ino
        marker = build_folders.copy_keep_file(fixed.parent)
        stub = FIXED_FOLDER_HOLDER.replace(
            '        (fixture / "fixed-checkout").write_text(text)',
            f'''        (fixture / "fixed-checkout").write_text(text)
    if path == Path({str(marker)!r}):
        import signal

        os.kill(os.getpid(), signal.SIGKILL)''',
        )
        holder = self.stub_directory / "fixed-folder-holder"
        self.write_executable(holder, stub)

        interrupted = self.process_command()
        self.assertEqual(interrupted.returncode, os.EX_TEMPFAIL, interrupted.stdout)
        self.assertEqual(self.events_for("rsync"), [])
        self.assertTrue(marker.is_file(), interrupted.stdout + interrupted.stderr)
        claim = claim_state.read_run(self.claim_file)
        assert not isinstance(claim, claim_state.NoRun)
        self.assertTrue(claim_state.claim_owner_ended(claim))
        paths = claim_state.StatePaths(self.state_directory, "mac", platform="macos")
        pending = claim_state.claim_pending_start(paths, self.claim_file, claim)
        self.assertTrue(pending.is_file())
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", "raise SystemExit(0)\n")
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        with mock.patch.dict(os.environ, self.environment, clear=True):
            released = mac_test.release_exact_claims(paths, claim["pid"], claim_state.claim_identity(claim),
                str(self.config_path), remote_work=mac_test.EndStoppedWork(HANA))
        self.assertIsInstance(released, mac_test.ClaimsReleased)
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(pending.exists())
        self.assertFalse(marker.exists())
        self.write_executable(holder, FIXED_FOLDER_HOLDER)

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertEqual(fixed.stat().st_ino, inode)
        self.assertEqual((fixed / "warm").read_bytes(), b"Cargo output")
        self.assertTrue(self.events_for("rsync"))

    def test_fixed_mac_offload_uses_one_folder_for_copy_run_and_fetch(self) -> None:
        checkout, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        result = self.command(runner_options=("--fetch", "report"))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        copied, fetched = self.events_for("rsync")
        self.assertIn(f":{shlex.quote(str(checkout))}/", copied["args"][-1])
        self.assertIn(shlex.quote(str(checkout / "report")), fetched["args"][-2])
        ran = next(event["args"][-1] for event in self.events_for("ssh") if "lint nextest" in event["args"][-1])
        self.assertIn(f"cd {shlex.quote(str(checkout))}", ran)
        self.assertIn(f"CARGO_BUILD_BUILD_DIR={shlex.quote(str(checkout / 'target'))}", ran)

    def test_offload_uses_the_fixed_holder_when_the_local_form_is_per_unit(self) -> None:
        checkout, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-unit\n")

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        copied, = self.events_for("rsync")
        self.assertIn(f":{shlex.quote(str(checkout))}/", copied["args"][-1])
        self.assertFalse(self.claim_file.exists())

    def test_source_copy_interrupt_releases_claim_after_fixed_folder_clearance(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        capture = offload.ProcessController.capture_copy

        def interrupt_copy(controller: offload.ProcessController, arguments: Sequence[str],
                           deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT
                           ) -> offload.CapturedCommandResult:
            if arguments[0] == "rsync":
                self.assertEqual(holder.read_text(), "held")
                self.assertTrue(self.claim_file.exists())
                raise offload.OffloadInterrupted(signal.SIGTERM)
            return capture(controller, arguments, deadline)

        with mock.patch.object(offload.ProcessController, "capture_copy", interrupt_copy):
            result = self.command()

        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        self.assertFalse(self.claim_file.exists())
    def test_stalled_transfers_report_failure(self) -> None:
        self.config["probe_timeout_s"] = "0.5"
        self.sync_config()
        write_mac_target_registry(self.root, self.config_path.name, stall_timeout_seconds=1)
        for program in ("rsync", "ssh"):
            executable = self.bin_directory / program
            executable.unlink()
            write_stdlib_tool(executable, r"""
import os
from pathlib import Path
import select
import sys

name = Path(sys.argv[0]).name
arguments = sys.argv[1:]
if name == "ssh" and "fetch_kib=" in arguments[-1]:
    print("fetch_kib=12\nrc=0")
    raise SystemExit(0)
Path(os.environ["TRANSFER_MARKER"]).write_text(name)
for argument in arguments:
    if argument.startswith("--timeout="):
        timeout = int(argument.split("=", 1)[1])
        if 0 < timeout <= 1:
            select.select([], [], [], timeout)
            print("I/O timeout", file=sys.stderr)
            raise SystemExit(30)
select.select([], [], [], 2)
""")
        marker = self.root / "transfer"
        environment = {**self.environment, "TRANSFER_MARKER": str(marker)}
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, environment, clear=True):
            config = eligibility.read_config(self.config_path)
            request = offload.OffloadRequest(
                self.repository, "hana", "timeout", offload.NO_RESULT_FILE, (), owner="verify",
                holder_session="fixture", fetch=offload.FetchFolder("output"))
            for operation, expected_program in (
                ("scripts", "rsync"), ("stamp", "ssh"), ("mirror", "rsync"), ("fetch", "rsync"),
            ):
                with self.subTest(operation=operation):
                    marker.unlink(missing_ok=True)
                    controller = offload.ProcessController()
                    controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                    if operation in ("scripts", "stamp"):
                        self.check_stalled_script_transfer(controller, config, stamp=operation == "stamp")
                    elif operation == "mirror":
                        self.assertFalse(offload.copy_tree(controller, config, request, HANA))
                        self.assertIn("I/O timeout", controller.copy_failure_detail)
                    else:
                        self.assertEqual(offload.fetch_folder(controller, config, request, HANA),
                                         offload.FetchFailed("the folder copy from the Mac failed"))
                        self.assertEqual(list((self.state_directory / "fetched").iterdir()), [])
                    self.assertEqual(marker.read_text(), expected_program)

    def check_stalled_script_transfer(
        self, controller: offload.ProcessController, config: eligibility.OffloadConfig, *, stamp: bool,
    ) -> None:
        capture = controller.capture

        def capture_transfer(arguments: Sequence[str],
                             deadline: offload.CommandDeadline) -> offload.CapturedCommandResult:
            if arguments[0] == "git":
                if "ls-files" in arguments:
                    return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
                if "rev-parse" in arguments:
                    return offload.CommandOutput(0, "fixture-commit\n", "")
                return offload.CommandOutput(0, "", "")
            if stamp and arguments[0] == "rsync":
                return offload.CommandOutput(0, "", "")
            return capture(arguments, deadline)

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with (mock.patch.object(controller, "capture", side_effect=capture_transfer),
              mock.patch.object(offload, "expected_linux_parity", return_value=parity)):
            self.assertFalse(offload.copy_tracked_scripts(controller, config))
        detail = "copy: ssh: timed out" if stamp else "copy: rsync: I/O timeout"
        self.assertEqual(controller.copy_failure_detail, detail)

    def test_waiter_hands_relative_path_claim_to_runner_for_cleanup_only(self) -> None:
        assignment = self.assignment_options(self.repository, "nextest", self.config_path, ())
        retained = self.write_kept_claim(legacy=True)
        claim_file = self.claim_file.rename(self.claim_file.with_name("saved-legacy.json"))
        _ = claim_file.write_text(json.dumps({**retained, "worktree": ".", "repo_name": "hana"}))
        reservation = self.root / "reservation"
        identity = self.root / "reservation.identity"
        waiter = str(os.getpid())
        result = invoke_cli(build_targets, build_targets.main, [
            "reserve", *assignment, "--repo-root", str(self.repository), "--package", "hana",
            "--kind", "test", "--pid", waiter, "--reservation-file", str(reservation),
            "--claim-identity-file", str(identity),
        ], self.environment, self.root,
            environment_lock=caller_admission(self, self.root, self.environment).loop_access)
        self.assertEqual(result.returncode, 13, result.stdout + result.stderr)
        target, settings = reservation.read_text().rstrip("\n").split("\t")
        claim_id, episode, attempt, session = identity.read_text().rstrip("\n").split("\t")

        missing = self.repository
        _ = missing.rename(self.root / "former-checkout")
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", f"print('p41\\nn/home/fixture/{FIXTURE_MIRROR_ROOT}/old-mirror')\n")
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        # The fixture names the leftover command, so the test reads no live process.
        self.write_executable(selectors / "ps", "print('fixture-leftover --run')\n")
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        result = self.command(repository=missing, subprocess_cli=True, assigned_adapter=True, settings=Path(settings), runner_options=(
            *assignment, "--target", target, "--claim-owner-pid", waiter, "--claim-id", claim_id,
            "--episode", episode, "--attempt", attempt, "--claim-session", session,
        ))
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertTrue(result.stdout.endswith(f"mac_test: not running on the {target} (busy)\n"), result.stdout)
        self.assert_wire("declined", "busy")
        self.assertTrue(claim_file.exists())
        given = claim_state.read_run(claim_file)
        assert not isinstance(given, claim_state.NoRun)
        self.assertEqual((given["pid"], given["proc_start"]), (retained["pid"], retained["proc_start"]))
        cleanup, = self.leftover_events()
        self.assertEqual(self.events(), [cleanup])
        adopted = cleanup.get("claim")
        self.assertIsNotNone(adopted)
        assert adopted is not None
        self.assertNotEqual(adopted["pid"], int(waiter))
        self.assertEqual(adopted["claim_id"], retained["claim_id"])
        self.assertEqual(adopted["worktree"], ".")
        self.assertEqual(adopted["remote_host"], retained["remote_host"])
        script = cleanup["args"][-1]
        self.assertNotIn("kill ", script)
        # The leftover carries no run token, so it gets no signal, and the cleanup names it.
        self.assertEqual((self.stub_directory / "selector-answer").read_text().splitlines(),
                         ["leftover_unended pid=41 command=fixture-leftover --run", "leftovers=1", "rc=0"])

    def test_claim_stub_preserves_the_host_and_worktree_during_cleanup_handoff(self) -> None:
        kept = self.write_kept_claim(legacy=True)
        _ = self.claim_file.write_text(json.dumps({**kept, "worktree": "older-path", "cleanup_pending": True}))
        (self.stub_directory / "finish-claim").touch()
        result = subprocess.run([sys.executable, "-c", CLAIM_STUB, "claim", "--from-pid", str(kept["pid"]),
            "--pid", str(os.getpid()), "--what", "new check", "--worktree", str(self.repository),
            "--remote", "new-mac", "--claim-id", kept["claim_id"], "--episode", kept["episode"],
            "--attempt", kept["attempt"], "--session", kept["submitting_session"]],
            cwd=Path(offload.__file__).parents[2], env=self.environment, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 13, result.stderr)
        self.assertIn(f"leftovers: {kept['remote_host']}\n", result.stdout)
        saved = self.remote_claim()
        self.assertEqual((saved["remote_host"], saved["worktree"], saved["pid"]),
                         (kept["remote_host"], "older-path", os.getpid()))

    def test_wait_claim_decline_prints_the_child_status_and_failed_check(self) -> None:
        result = self.command(runner_options=(
            "--claim-owner-pid", str(os.getpid()), "--claim-id", "missing-claim",
            "--episode", "wait-episode", "--attempt", "wait-attempt",
        ))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("mac_test: not running on the Mac (state: claim child exited 12: "
                      + "cannot adopt the Mac claim: no reservation)", result.stdout)
        self.assert_wire("declined", "state")
        self.assertEqual(self.events(), [])

    def test_remote_build_target_directory_reaches_the_result_file(self) -> None:
        self.write_portable_workspace()
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace("$remote == *'lint doc'*",
            "$remote == *'lint doc'* || $remote == *'lint build'*"))
        self.fixture["run_status_line"] = "build_target_directory=/remote/cargo output\nmac_exit=0"
        self.sync_fixture()
        result = self.command("--workspace", "--bins", verb="build")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("build_target_directory=/remote/cargo output\n", self.result_path.read_text())

    def test_configuration_declines_before_claiming(self) -> None:
        self.mac_enabled: str = "off"
        self.sync_config()
        self.assert_declined(self.command(assigned_adapter=True), "off")
        self.assertEqual(self.events(), [])

        self.mac_enabled = "on"
        self.sync_config()
        registry = self.config_path.with_name("build_targets.conf")
        active_registry = registry.read_text()
        _ = registry.write_text("".join(line for line in active_registry.splitlines(keepends=True)
                                        if not line.startswith("lanes.mac.hana=")))
        self.assert_declined(self.command(assigned_adapter=True), "repo")
        self.assertEqual(self.events(), [])

        _ = registry.write_text(active_registry)
        self.config["linux_only.hana"] = "hana,platform_only"
        self.sync_config()
        self.assert_declined(self.command(assigned_adapter=True), "linux_only")
        self.assertEqual(self.events(), [])

    def test_assigned_offload_reaches_the_claim_with_the_mac_switch_off(self) -> None:
        self.mac_enabled = "off"
        self.sync_config()
        request = offload.OffloadRequest(self.repository, "hana", "call", offload.NO_RESULT_FILE, (), "", "")
        scope = claim_state.RepositoryScope("hana", HANA.key)
        assignment = placement.PlacementAssignment("episode", "attempt", placement.PlacementDestination(
            "mac", "mac", "fixture-mac", scope), execution_identity.SourceKeyKnown("source"),
            placement.SubmittingOwner("fixture", 1, "start"), NoOwningSession(), time.time())
        started = time.monotonic()
        controller = offload.ProcessController()
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(copies, "remote_lease", return_value=nullcontext()),
              mock.patch.object(offload, "leased_offload", return_value=offload.declined("state", started)) as claim):
            config = eligibility.read_config(self.config_path)
            result = offload.run_offload(controller, config, request, started)
            assert isinstance(result, offload.DeclinedMacRun), result
            self.assertEqual(result.reason, "off")
            claim.assert_not_called()

            assigned = replace(request, placement=offload.AssignedOffloadRequest(assignment))
            result = offload.run_offload(controller, config, assigned, started)
            assert isinstance(result, offload.DeclinedMacRun), result
            self.assertEqual(result.reason, "state")
            claim.assert_called_once()

    def test_directory_outside_git_declines_as_unknown_repository(self) -> None:
        # The queue reads the repository of the command kind and refuses a folder outside Git (List 2760).
        reply = self.fixture_placement(self.unknown_directory, "nextest", eligibility.DEFAULT_MAC_SETTINGS, ())
        assert isinstance(reply, wire.DispatchStatus), reply
        self.assertEqual(reply.retry, placement.DoNotRetry("repo"))
        self.assertEqual(self.events(), [])

    def mac_probe_events(self) -> list[CommandEvent]:
        return [event for event in self.events_for("ssh") if "\nprobe_status=$?\n" in event["args"][-1]]

    def assert_probe_and_settlement_use_the_same_fence(self) -> None:
        probe, settlement = self.events_for("ssh")
        self.assertEqual(self.mac_probe_events(), [probe])
        self.assertIn("dispatch_start_settled=", probe["args"][-1])
        self.assertIn("dispatch_start_settled=", settlement["args"][-1])
        assert "claim" in probe
        claim = probe["claim"]
        identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
        for event in (probe, settlement):
            self.assertIn(offload.pending_start_key(identity), event["args"][-1])

    def test_unreachable_status_sets_backoff_without_a_second_probe(self) -> None:
        self.fixture["probe_status"] = 255
        self.sync_fixture()
        self.assert_declined(self.command(), "unreachable")
        self.assert_probe_and_settlement_use_the_same_fence()

        self.clear_events()
        self.assert_declined(self.command(), "backoff")
        self.assertEqual(self.events(), [])

    def test_invalid_backoff_file_does_not_skip_probe(self) -> None:
        self.state_directory.mkdir()
        _ = (self.state_directory / "unreachable_until").write_text(
            "not a number\n", encoding="utf-8"
        )
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.stub_directory / "probe-started").exists())
        self.assertEqual(len(self.mac_probe_events()), 1)
        _ = self.remote_lint_event()

    def test_probe_timeout_declines_as_unreachable(self) -> None:
        self.fixture["hold_probe"] = True
        self.sync_config()
        self.sync_fixture()
        original_launch = subprocess.Popen
        original_communicate = cast(Callable[[subprocess.Popen[str], str | None, float | None], tuple[str, str]],
                                    original_launch.communicate)

        def communicate(process: subprocess.Popen[str], input: str | None = None,
                        timeout: float | None = None) -> tuple[str, str]:
            arguments = cast(Sequence[str], process.args)
            if "\nprobe_status=$?\n" in arguments[-1]:
                assert timeout is not None
                self.wait_for_path(self.stub_directory / "probe-started")
                raise subprocess.TimeoutExpired(process.args, timeout)
            return original_communicate(process, input, timeout)

        with mock.patch.object(original_launch, "communicate", communicate):
            result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertRegex(result.stderr, r"^mac_test: could not reach the Mac: .*300.*\n$")
        self.assertRegex(result.stderr, r"(?i)tim(?:e|ed).*out|limit|finish")
        self.assertTrue((self.stub_directory / "probe-started").exists())
        self.assert_probe_and_settlement_use_the_same_fence()

    def test_probe_without_final_status_declines_as_unreachable(self) -> None:
        self.fixture["probe_lines"] = self.fixture["probe_lines"][:-1]
        self.sync_fixture()
        result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertEqual(result.stderr, "mac_test: could not reach the Mac: the probe answer could not be read\n")
        self.assert_probe_and_settlement_use_the_same_fence()

    def test_failed_probe_prints_collapsed_ssh_error_before_unreachable_decline(self) -> None:
        self.fixture["probe_status"] = 255
        self.fixture["probe_error"] = "ssh:\tconnection refused\n  host mac is unavailable  "
        self.sync_fixture()
        result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertEqual(result.stderr, "mac_test: could not reach the Mac: host mac is unavailable\n")
        self.assertEqual(self.events_for("rsync"), [])
        self.assertTrue((self.state_directory / "unreachable_until").exists())

    def test_other_build_processes_do_not_decline_mac_tests(self) -> None:
        self.fixture["probe_lines"] = [
            "procs=1",
            "free_gib=120",
            "host=Mac",
            "rc=0",
        ]
        self.sync_fixture()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertEqual(len(self.mac_probe_events()), 1)
        _ = self.remote_lint_event()
        self.assertEqual(len(self.events_for("rsync")), 1)

    def test_linux_ssh_refuses_before_placement_or_commands(self) -> None:
        registry = Path(self.environment["CONF_DIR"]) / "build_targets.conf"
        _ = registry.write_text(
            f"targets=builder\nkind.builder=ssh\nplatform.builder=linux\nsettings.builder={self.root / 'linux.conf'}\n"
            + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(self.root / "linux.conf", "kinds=test\n", template="mac_test")

        with mock.patch.object(admission_client, "request_placement") as place:
            result = self.command(runner_options=("--target", "builder"), direct_placement=True)

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "mac_test: not running on the builder (target does not permit this command)\n")
        self.assertIn("reason=target does not permit this command", self.result_path.read_text().splitlines())
        place.assert_not_called()
        self.assertEqual(self.events(), [])

    def test_run_settings_selects_alternate_host_and_budget_over_environment_default(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        alternate = self.root / "alternate settings.conf"
        values = {**self.config, "host": "alternate-mac", "mac_budget_gib.hana": "8"}
        _ = write_config_fixture(alternate, "".join(f"{key}={value}\n" for key, value in values.items()),
                                 template="mac_test")
        linux_settings = self.root / "linux.conf"
        _ = write_config_fixture(linux_settings, "host=fixture-linux\nkinds=test\n", template="mac_test")
        registry = Path(self.environment["CONF_DIR"]) / "build_targets.conf"
        _ = write_config_fixture(registry, "targets=mac,builder\nkind.mac=ssh\nplatform.mac=macos\n"
            + f"settings.mac={alternate}\nkind.builder=ssh\nplatform.builder=linux\nsettings.builder={linux_settings}\n"
            + UNREACHABLE_WAIT_FIXTURE)
        request_placement = admission_client.request_placement

        def submit(request: wire.PlacementRequest
                   ) -> wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus:
            self.assertEqual(request.plan, admission_records.StepPlan(1, 1))
            self.assertEqual([candidate.settings for candidate in request.constraints.candidates
                              if candidate.destination.target == "mac"],
                             [placement.ExplicitProviderSettings(alternate.resolve())])
            return request_placement(request)

        for index, (target, settings) in enumerate((
            ("", alternate), ("", alternate.relative_to(self.root)),
            ("mac", alternate), ("mac", Path(alternate.name)), ("builder", alternate),
        )):
            with self.subTest(target=target, settings=settings), mock.patch.object(
                    admission_client, "request_placement", side_effect=submit):
                self.clear_events()
                options = ("--target", target) if target else ()
                if target == "builder":
                    with (
                        mock.patch.object(eligibility, "mac_step_eligibility", return_value=HANA),
                        mock.patch.object(offload, "trusted_linux_source", return_value=True),
                        mock.patch.object(offload, "claim_for_run", return_value=offload.FreshMacClaim()),
                        mock.patch.object(offload, "expected_linux_parity", return_value={}),
                        mock.patch.object(offload, "copy_tracked_scripts", return_value=False) as scripts_copy,
                    ):
                        result = self.command(settings=settings, runner_options=options, separate_stderr=True,
                                              direct_placement=True)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(str(alternate.resolve()), result.stderr)
                    self.assertIn(str(linux_settings.resolve()), result.stderr)
                    self.assertEqual(self.events_for("rsync"), [])
                    scripts_copy.assert_not_called()
                    continue
                if index == 0:
                    result = self.command(settings=settings, runner_options=options, direct_placement=True)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assert_wire("passed", "")
                    probe, = self.mac_probe_events()
                    run = self.remote_lint_event()
                    self.assertEqual(probe["args"][-2], "alternate-mac")
                    self.assertEqual(run["args"][-2], "alternate-mac")
                    self.assertIn("LINT_SWEEP_BUDGET_GIB=8", run["args"][-1])
                    remote_words, _ = split_mac_run_command(run["args"][-1])
                    lint_index = remote_words.index("~/.claude/scripts/lint/lint")
                    self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
                    self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
                    self.assertEqual(remote_words[lint_index + 1 :], ["nextest"])
                    checkout = (self.stub_directory / "fixed-checkout").read_text().strip()
                    self.assertEqual(self.events_for("rsync")[0]["args"][-1], f"alternate-mac:{checkout}/")
                    continue
                observed: list[tuple[eligibility.OffloadConfig, offload.OffloadRequest]] = []

                def observe(_controller: offload.ProcessController, config: eligibility.OffloadConfig,
                            request: offload.OffloadRequest, _started: float) -> offload.MacOffloadResult:
                    observed.append((config, request))
                    return offload.PassedOnMac(0)

                with mock.patch.object(offload, "run_offload", side_effect=observe):
                    result = self.command(settings=settings, runner_options=options, call_id="settings",
                                          direct_placement=True)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assert_wire("passed", "")
                config, request = observed[0]
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    prefix = offload.ssh_prefix(config)
                    remote = offload.remote_test_command(config, request, HANA)
                    mirror = offload.request_remote_folder(config, request, HANA)
                    copied = copies.remote_rsync(self.repository, mirror, self.root / "excludes",
                                                  offload.ssh_options(config.connection))
                self.assertEqual(prefix[-1], "alternate-mac")
                self.assertIn("LINT_SWEEP_BUDGET_GIB=8", remote)
                remote_words, _ = split_mac_run_command(remote)
                lint_index = remote_words.index("~/.claude/scripts/lint/lint")
                self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
                self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
                self.assertEqual(remote_words[lint_index + 1 :], ["nextest"])
                self.assertEqual(copied[-1], f"alternate-mac:{self.root / 'build/hana/mac'}/")

    def test_low_disk_declines_after_probe(self) -> None:
        install_floor_sweep_stub(self)
        self.fixture["probe_lines"] = ["free_gib=59", "host=Mac", "rc=0"]
        self.sync_fixture()
        self.assert_declined(self.command(), "disk")
        self.assertEqual(self.events_for("rsync"), [])
        [arguments] = [event["args"] for event in self.events_for("ssh")
                       if "sweep.py --mac-floor-deadline " in event["args"][-1]]
        self.assertIn("-tt", arguments)
        self.assertEqual(arguments[arguments.index("-S") + 1], "none")

    def test_battery_power_does_not_decline_mac_tests(self) -> None:
        self.assertNotIn("pmset", offload.probe_script(eligibility.KnownRepository("hana")))
        self.fixture["probe_lines"] = ["power=battery", "free_gib=120", "host=Mac", "rc=0"]
        self.sync_fixture()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")

    def test_claim_exit_reasons_never_reach_external_commands(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.state_directory.mkdir()
        block = {
            "version": 2,
            "holder": "alice",
            "for": "demo",
            "since": now.isoformat(),
            "expires": (now + timedelta(hours=1)).isoformat(),
            "session": None,
            "showrunner": None,
            "state": "active",
            "ci": "not_configured",
            "free_message": {"kind": "not_needed"},
        }
        _ = (self.state_directory / "block.json").write_text(
            json.dumps(block), encoding="utf-8"
        )
        self.assert_declined(self.command(assigned_adapter=True), "blocked")
        self.assertEqual(self.events(), [])

        (self.state_directory / "block.json").unlink()
        claimed = self.state_command(
            "claim",
            "--pid",
            str(os.getpid()),
            "--what",
            "other tests",
            "--worktree",
            str(self.repository),
        )
        self.assertEqual(claimed.returncode, 0, claimed.stdout + claimed.stderr)
        busy = self.command(assigned_adapter=True)
        self.assertEqual(busy.returncode, 75, busy.stdout)
        self.assertTrue(busy.stdout.endswith("mac_test: not running on the Mac (busy)\n"), busy.stdout)
        self.assertIn("busy", busy.stdout)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), "other tests")
        self.assertTrue(self.claim_file.exists())
        self.assertEqual(self.events(), [])
        claim = self.remote_claim()
        released = self.state_command("release", "--pid", str(os.getpid()), "--claim-id", claim["claim_id"],
                                      "--episode", claim["episode"], "--attempt", claim["attempt"])
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)

        _ = (self.state_directory / "block.json").write_text(
            "damaged\n", encoding="utf-8"
        )
        unreadable = self.command(assigned_adapter=True)
        self.assert_declined(unreadable, "state")
        self.assertIn("state unreadable", unreadable.stdout)
        self.assertIn("block.json", unreadable.stdout)
        self.assertEqual(self.events(), [])

    def test_retained_expired_block_still_declines_and_prints_holder_diagnostic(self) -> None:
        self.state_directory.mkdir()
        now = datetime.now(timezone.utc)
        block = {"version": 2, "holder": "alice", "for": "restore CI first",
                 "since": (now - timedelta(hours=2)).isoformat(),
                 "expires": (now - timedelta(seconds=1)).isoformat(),
                 "session": None, "showrunner": None, "state": "active",
                 "ci": "off_by_this_block", "free_message": {"kind": "not_needed"}}
        path = self.state_directory / "block.json"
        _ = path.write_text(json.dumps(block))
        before = path.read_bytes()
        result = self.command(assigned_adapter=True)
        self.assert_declined(result, "blocked")
        self.assertIn("blocked by alice: restore CI first", result.stdout)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.events(), [])

    def test_repeated_busy_decline_is_silent_and_preserves_wire_result(self) -> None:
        claimed = self.state_command("claim", "--pid", str(os.getpid()), "--what", "other tests",
                                     "--worktree", str(self.repository))
        self.assertEqual(claimed.returncode, 0, claimed.stdout + claimed.stderr)
        first = self.command(separate_stderr=True, assigned_adapter=True)
        first_wire = self.wire_result()
        self.assertEqual(first.stdout, "mac_test: not running on the Mac (busy)\n")
        self.assertTrue(first.stderr)
        repeated = self.command(last_decline="busy", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (75, "", ""))
        self.assertEqual(repeated.returncode, first.returncode)
        self.assertEqual(self.wire_result()["mac"], first_wire["mac"])
        self.assertEqual(self.wire_result()["reason"], first_wire["reason"])
        self.assertEqual(self.wire_result().get("holder"), "other tests")
        self.assertEqual(self.events(), [])
        self.assertTrue(self.claim_file.exists())

    def test_a_direct_busy_result_releases_its_place_before_the_attempt_log_finishes(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        replies: list[wire.Reply] = []
        waiting: list[str] = []
        results: list[str] = []

        def write_attempt(request: offload.OffloadRequest, *_: object) -> None:
            results.append(self.wire_result()["reason"])
            assert isinstance(request.placement, offload.AssignedOffloadRequest)
            assignment = request.placement.assignment
            with admission.loop_turn():
                server = admission.server
                submitted = server.placement_requests[assignment.episode]
                waiting.extend(server.waiters)
                peer = admission.request()
                second = replace(submitted, episode=peer.episode, since=peer.since, identity=peer.identity,
                                 owner=placement.SubmittingOwner(server.host, peer.owner.pid, peer.owner.start_time))
                key = server.host_evidence_key(second, assignment.destination)
                attempt_key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                report = server.assignments[attempt_key].terminal_report
                assert isinstance(report, placement.TerminalAttemptReport)
                server.publish_host_evidence(placement.FreshHostEvidence(
                    key, report.received_at, "", placement.AllowedHost()))
                replies.extend(server.handle_request(second))
                admission.clock.advance(1)
                server.publish_host_evidence(placement.FreshHostEvidence(
                    key, admission.clock.now(), "", placement.AllowedHost()))
                replies.extend(server.handle_request(second))

        busy = offload.BusyMacDecline(offload.UnreadableMacHolder(), 0)
        with (mock.patch.object(offload, "run_offload", return_value=busy),
              mock.patch.object(offload, "persist_attempt", side_effect=write_attempt)):
            result = self.command(runner_options=("--target", "mac"), direct_placement=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertEqual(results, ["busy"])
        self.assertEqual(waiting, [])
        before, after = replies
        self.assertIsInstance(before, wire.PlacementWait)
        self.assertIsInstance(after, wire.Assignment)
        assert isinstance(before, wire.PlacementWait) and isinstance(after, wire.Assignment)
        self.assertEqual(after.assignment.episode, before.episode)

    def test_a_direct_busy_result_write_failure_still_ends_the_episode(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        busy = offload.BusyMacDecline(offload.UnreadableMacHolder(), 0)
        with (mock.patch.object(offload, "run_offload", return_value=busy),
              mock.patch.object(offload, "write_result", side_effect=OSError("result write failed"))):
            result = self.command(runner_options=("--target", "mac"), direct_placement=True)

        self.assertEqual(result.returncode, 75)
        self.assertIn("result write failed", result.stdout)
        self.assertFalse(self.result_path.exists())
        with admission.loop_turn():
            saved, = admission.server.assignments.values()
            self.assertEqual(saved.state, placement.ClosedAssignment("cancelled"))
            self.assertEqual(saved.retry, placement.DoNotRetry("busy"))
            report = saved.terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertEqual(report.outcome, placement.AttemptCancelled("busy"))

    def test_changed_decline_prints_normally_and_repeated_blocked_decline_is_silent(self) -> None:
        self.state_directory.mkdir()
        now = datetime.now(timezone.utc)
        block = {"version": 2, "holder": "alice", "for": "restore CI first",
                 "since": now.isoformat(), "expires": (now + timedelta(hours=1)).isoformat(),
                 "session": None, "showrunner": None, "state": "active",
                 "ci": "not_configured", "free_message": {"kind": "not_needed"}}
        _ = (self.state_directory / "block.json").write_text(json.dumps(block))
        first = self.command(separate_stderr=True, assigned_adapter=True)
        changed = self.command(last_decline="busy", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((changed.returncode, changed.stdout, changed.stderr),
                         (first.returncode, first.stdout, first.stderr))
        self.assertEqual(changed.stdout, "mac_test: not running on the Mac (blocked)\n")
        self.assertIn("blocked by alice: restore CI first", changed.stderr)
        self.assert_wire("declined", "blocked")
        repeated = self.command(last_decline="blocked", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (75, "", ""))
        self.assert_wire("declined", "blocked")
        self.assertEqual(self.events(), [])

    def test_copy_failure_releases_claim(self) -> None:
        self.environment["CLAUDE_SESSION_NAME"] = "fixture offload copy"
        self.config["mirror_busy_backoff_s"] = "120"
        self.sync_config()
        self.fixture["rsync_status"] = 23
        self.sync_fixture()
        self.assert_declined(self.command(), "copy")
        probe, settlement = self.events_for("ssh")
        self.assertIn(".folder || exit 75", probe["args"][-1])
        self.assertIn("dispatch_start_settled=", settlement["args"][-1])
        self.assertIn("claim", probe)
        assert "claim" in probe
        claim = probe["claim"]
        identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
        self.assertIn(offload.pending_start_key(identity), settlement["args"][-1])
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assert_claimed_commands()
        path = self.state_directory / "mirror-busy-hana.until"
        self.assertFalse(path.exists())
        self.fixture["rsync_status"] = 0
        self.sync_fixture()
        config = eligibility.read_config(self.config_path)
        request = offload.OffloadRequest(self.repository, "hana", "busy", offload.NO_RESULT_FILE, (),
                                        owner="verify", target="mac", holder_session="fixture")
        mirror = offload.request_mirror(config, request, HANA)
        with mock.patch.dict(os.environ, self.environment), copies.remote_lease(mirror):
            result = self.command(runner_options=("--target", "mac"))
            self.assertEqual(result.returncode, 75, result.stdout)
            self.assertEqual(result.stdout, "mac_test: not running on the mac (busy)\n")
            self.assert_wire("declined", "busy")
        self.assertGreater(float(path.read_text()), time.time())
        self.assertLessEqual(float(path.read_text()), time.time() + 120)
        result = self.command(runner_options=("--target", "mac"))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(path.exists())
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = copy_record.COPY_ERROR_STATUS
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "copies: /mirror/hana: busy; held by session grep"}]
        self.add_mirror_refusal_result('    exit "$run_ssh_status"', "$remote", {"session": "grep"})
        self.sync_fixture()
        result = self.command(runner_options=("--target", "mac"), direct_placement=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), "last recorded mirror session grep")
        self.assertNotIn("without a final status", result.stdout)
        self.assertTrue(path.exists())
        self.assertFalse(self.claim_file.exists())

        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            assigned = [saved for saved in admission.server.assignments.values()
                        if isinstance(saved.permission, placement.PermissionConsumed)]
            self.assertTrue(assigned)
            for saved in assigned:
                if isinstance(saved.state, placement.ClosedAssignment):
                    continue
                submitted = admission.server.placement_requests[saved.assignment.episode]
                key = admission.server.host_evidence_key(submitted, saved.assignment.destination)
                admission.server.publish_host_evidence(admission.server.host_probe(key))
        _ = admission.run_pass()
        with admission.loop_turn():
            self.assertTrue(all(isinstance(admission.server.assignments[execution_identity.attempt_key(
                saved.assignment.episode, saved.assignment.attempt)].state, placement.ClosedAssignment)
                for saved in assigned), assigned)

        with self.subTest(owner="retired owner"):
            staff_file = self.root / "private-staff.json"
            _ = staff_file.write_text('{"schema": 2, "rows": []}\n')
            before = self.events_for("rsync")
            with mock.patch.dict(self.environment, {"STAFF_FILE": str(staff_file)}), \
                    mock.patch.object(copies, "source_owner", return_value="00000000-0000-4000-8000-000000000001"):
                refused = self.command(direct_placement=True, separate_stderr=True)
            self.assertEqual(self.events_for("rsync"), before, refused.stderr)
            self.assertEqual(refused.returncode, 75, refused.stdout)
            self.assertIn("copy owner is absent from staff", refused.stdout)
            self.assertFalse(self.claim_file.exists())

        for change in ("session changes", "worktree moves", "owner retires after reuse", "owner retires after creation"):
            with self.subTest(change=change), mock.patch.dict(self.environment), ExitStack() as fixture_scope:
                from scripts.agents import remote

                self.fixture.update(run_status_reported=True, run_lines=[])
                self.sync_fixture()
                path.unlink(missing_ok=True)
                fixture = self.root / change
                fixture.mkdir()
                staff_file = fixture / "staff.json"
                mirror_path = fixture / "mirror"
                contents = mirror_path / "contents.txt"
                reused = change == "owner retires after reuse"
                fresh = change == "owner retires after creation"
                if reused:
                    mirror_path.mkdir()
                    _ = contents.write_text("existing mirror contents")
                _ = fixture_scope.enter_context(isolated_staff_file(staff_file, self.environment))
                parent = fixture_member("showrunner", name="offload-owner-parent")
                staff_before_owner = staff_file.read_bytes()
                owner = fixture_member("unit", name="offload-owner", parent=parent.id,
                                       runtime_id=fixture_runtime_id(f"offload-owner:{change}"),
                                       worktree=staff.PresentWorktree("natedev", self.repository))
                copy_tree = offload.copy_tree_with_key
                replacement = staff.native_id(fixture_runtime_id("offload-new-session"))

                def transfer(controller: offload.ProcessController, config: eligibility.OffloadConfig,
                             request: offload.OffloadRequest, repository: eligibility.KnownRepository
                             ) -> offload.CopiedTree | offload.TreeCopyFailed:
                    if fresh:
                        self.assertFalse(mirror_path.exists())
                    if change == "session changes":
                        with staff.slot_operation(owner.id, owner.name, join=False):
                            _ = staff.update_current_session(owner.current_session, replacement)
                    result = copy_tree(controller, config, request, repository)
                    self.assertIsInstance(result, offload.CopiedTree)
                    mirror_path.mkdir(exist_ok=True)
                    if fresh:
                        _ = contents.write_text("new mirror contents")
                    copies.mark_mirror(mirror_path, owner.id, repository.name, request.holder_session)
                    if change == "worktree moves":
                        _ = staff.set_worktree(owner.id, staff.PresentWorktree("mac", self.repository),
                                               expected=owner.worktree)
                    if reused or fresh:
                        _ = staff_file.write_bytes(staff_before_owner)
                    return result

                with (mock.patch.object(remote, "local_machine", return_value="natedev"),
                      mock.patch.object(copies, "source_owner", return_value=owner.id),
                      mock.patch.object(offload, "copy_tree_with_key", side_effect=transfer),
                      mock.patch.object(copies, "remove_remote_mirror") as remove_peer):
                    result = self.command(direct_placement=True)
                with mock.patch.dict(os.environ, self.environment):
                    if reused or fresh:
                        self.assertEqual(result.returncode, 75, result.stdout)
                        self.assertIn("copy owner is absent from staff", result.stdout)
                        self.assertEqual(contents.read_text(), "new mirror contents" if fresh else "existing mirror contents")
                        self.assertEqual(copies.owned_remote_mirrors(owner.id), [])
                        remove_peer.assert_not_called()
                    else:
                        self.assertEqual(result.returncode, 0, result.stdout)
                        if change == "session changes":
                            self.assertEqual(staff.authority_snapshot().by_id(owner.id),
                                             replace(owner, current_session=replacement))
                        else:
                            self.assertEqual(copies.owned_remote_mirrors(owner.id), [])
                self.assertFalse(self.claim_file.exists())

    def test_busy_run_output_keeps_claim_when_leftovers_remain(self) -> None:
        self.fixture["run_status_reported"] = False
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "copies: /mirror/hana: busy; held by a live claim"}]
        self.fixture["cleanup_lines"] = ["leftovers=3", "rc=0"]
        self.sync_fixture()
        result = self.process_command(runner_options=("--target", "mac"))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertTrue(self.claim_file.exists())
        checks = [event["args"][-1] for event in self.events_for("ssh") if "select_leftovers()" in event["args"][-1]]
        self.assertTrue(checks)
        for command in checks:
            self.assertNotIn('kill "$leftover_pid"', command)
            self.assertNotIn('kill -9 "$leftover_pid"', command)
        retained = self.remote_claim()
        self.clear_events()
        result = self.command("--no-fail-fast", runner_options=("--target", "mac"), subprocess_cli=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "busy")
        self.assertTrue(self.claim_file.exists())
        current = self.remote_claim()
        self.assertEqual((current["claim_id"], current["episode"], current["attempt"]),
                         (retained["claim_id"], retained["episode"], retained["attempt"]))
        takeover, = self.leftover_events()
        self.assertNotIn('kill "$leftover_pid"', takeover["args"][-1])
        self.assertNotIn('kill -9 "$leftover_pid"', takeover["args"][-1])

    def test_copy_refusal_records_cleanup_without_receiver_proof_as_unconfirmed(self) -> None:
        self.fixture["rsync_status"] = 23
        self.sync_fixture()
        result = self.command(call_id="copy-without-cleanup-proof",
                              runner_options=("--target", "mac"), assigned_adapter=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("declined", "copy")
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(any("select_leftovers()" in event["args"][-1] for event in self.events_for("ssh")))
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt"
                    and row.get("call_id") == "copy-without-cleanup-proof")
        self.assertEqual(attempt["cleanup"], "unconfirmed")
        self.assertIsNone(attempt["unresolved_count"])

    def test_copy_refusal_with_lost_clearance_keeps_takeover_read_only(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True)
        self.copy_refusal_stub(12, "copies: /mirror/hana: busy; held by a live claim", "rsync error: code 12")
        self.fixture["cleanup_lines"] = ["leftovers=1", "rc=0"]
        self.sync_fixture()
        stub = self.bin_directory / "command-stub"
        observed = self.stub_directory / "copy-observation"
        pending_starts = shlex.quote(str(self.state_directory / "pending-starts"))
        _ = stub.write_text(stub.read_text().replace('    exit "$rsync_status"',
            f"    cat {pending_starts}/* > {shlex.quote(str(observed))}\n" + '    exit "$rsync_status"'))

        result = self.process_command(runner_options=("--target", "mac"))

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assertEqual(self.leftover_events(), [])
        claim = claim_state.read_run(self.claim_file)
        assert not isinstance(claim, claim_state.NoRun)
        paths = claim_state.StatePaths(self.state_directory, "mac")
        pending = claim_state.claim_pending_start(paths, self.claim_file, claim)
        self.clear_events()

        retry = self.command(runner_options=("--target", "mac"), subprocess_cli=True)

        self.assertEqual(retry.returncode, 75, retry.stdout + retry.stderr)
        self.assert_wire("declined", "busy")
        self.assertTrue(self.claim_file.exists())
        self.assertEqual(self.events_for("rsync"), [])
        given = self.remote_claim()
        self.assertEqual((given["pid"], given["proc_start"]), (claim["pid"], claim["proc_start"]))
        takeover, = self.leftover_events()
        self.assertNotIn('kill "$leftover_pid"', takeover["args"][-1])
        self.assertNotIn('kill -9 "$leftover_pid"', takeover["args"][-1])
        self.assertEqual(observed.read_text(), offload.MIRROR_OBSERVATION_ONLY)
        self.assertEqual(pending.read_text(), offload.MIRROR_OBSERVATION_ONLY)

    def copy_refusal_stub(self, status: int, first_line: str, second_line: str) -> None:
        """Make the fixture rsync print two stderr lines and exit with the status."""
        self.fixture["rsync_status"] = status
        self.sync_fixture()
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace('    exit "$rsync_status"',
            f"    printf '%s\\n' '{first_line}' '{second_line}' >&2\n" + '    exit "$rsync_status"'))

    def add_mirror_refusal_result(self, exit_line: str, command: str, holder: dict[str, str]) -> None:
        stub = self.bin_directory / "command-stub"
        script = stub.read_text()
        self.assertIn(exit_line, script)
        prefix = shlex.quote(floor_claims.MIRROR_REFUSAL_RESULT)
        record = shlex.quote(json.dumps(holder))
        marker = (
            f"    if [[ \"{command}\" =~ {floor_claims.MIRROR_REFUSAL_KEY}=([0-9a-f]{{32}}) ]]; then\n"
            + f"""        printf '%s%s %s\\n' {prefix} "${{BASH_REMATCH[1]}}" {record} >&2\n"""
            + "    fi\n"
        )
        _ = stub.write_text(script.replace(exit_line, marker + exit_line, 1))

    def test_copy_refusal_keeps_rsync_stderr_in_output_and_the_result(self) -> None:
        self.copy_refusal_stub(23, "rsync: destination denied", "rsync error: code 23")

        result = self.command()

        self.assert_declined(result, "copy: rsync: rsync: destination denied; rsync error: code 23")
        self.assert_claimed_commands()
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assert_probe_and_settlement_use_the_same_fence()

        self.assertNotIn("holder", self.wire_result())
        self.assertFalse((self.state_directory / "mirror-busy-hana.until").exists())

    def assert_busy_mirror_copy_names_the_holder(self, check: str) -> None:
        # Each check is a separate test, so no earlier fixture placement holds the Mac scope (List 519).
        self.copy_refusal_stub(12, f"copies: /mirror/hana: busy; held by session reader ({check})",
                               "rsync error: code 12")
        self.add_mirror_refusal_result('    exit "$rsync_status"', "$*", {"session": "reader", "check": check})
        backoff = self.state_directory / "mirror-busy-hana.until"
        before = len(self.events_for("rsync"))
        result = self.command(runner_options=("--target", "mac"))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "busy")
        holder = ("unreadable (mirror process check)" if check == "mirror process check"
                  else f"last recorded mirror session reader ({check})")
        self.assertEqual(self.wire_result().get("holder"), holder)
        self.assertEqual(len(self.events_for("rsync")), before + 1)
        self.assertGreater(float(backoff.read_text()), time.time())
        self.assertFalse(self.claim_file.exists())

    def test_a_busy_mirror_lease_copy_names_the_holder(self) -> None:
        self.assert_busy_mirror_copy_names_the_holder("mirror lease")

    def test_a_busy_mirror_process_check_copy_names_the_holder(self) -> None:
        self.assert_busy_mirror_copy_names_the_holder("mirror process check")

    def test_tracked_script_transfer_keeps_the_failed_command_error(self) -> None:
        controller = offload.ProcessController()
        config = eligibility.read_config(self.config_path)
        commands: list[list[str]] = []

        def capture(arguments: Sequence[str],
                    deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT) -> offload.CapturedCommandResult:
            del deadline
            argv = list(arguments)
            commands.append(argv)
            if argv[0] == "rsync":
                return offload.CommandOutput(23, "", "rsync: config denied\n")
            if "ls-files" in argv:
                return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
            if "rev-parse" in argv:
                return offload.CommandOutput(0, "fixture-commit\n", "")
            return offload.CommandOutput(0, "", "")

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with mock.patch.object(controller, "capture", side_effect=capture), \
                mock.patch.object(offload, "expected_linux_parity", return_value=parity):
            copied = offload.copy_tracked_scripts(controller, config)

        self.assertFalse(copied)
        self.assertEqual(controller.copy_failure_detail, "copy: rsync: rsync: config denied")
        self.assertEqual(commands[-1][0], "rsync")
        self.assertIn("--compress", commands[-1])
        self.assertIn("-rlpc", commands[-1])

    def test_tracked_script_stamp_fails_when_the_ssh_stub_exits_zero(self) -> None:
        controller = offload.ProcessController()
        config = eligibility.read_config(self.config_path)
        ssh = self.root / "stamp-ssh"
        home = self.root / "stamp-home"
        home.mkdir()
        _ = ssh.write_text("#!/bin/bash\n/bin/sh -c \"${!#}\"\nexit 0\n")
        ssh.chmod(0o755)

        def capture(arguments: Sequence[str], _deadline: offload.CommandDeadline) -> offload.CommandOutput:
            if arguments[0] == "ssh":
                result = subprocess.run([str(ssh), *arguments[1:]], env={**os.environ, "HOME": str(home)},
                                        capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0)
                return offload.CommandOutput(result.returncode, result.stdout, result.stderr)
            if "ls-files" in arguments:
                return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
            if "rev-parse" in arguments:
                return offload.CommandOutput(0, "fixture-commit\n", "")
            return offload.CommandOutput(0, "", "")

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with (mock.patch.object(controller, "capture", side_effect=capture),
              mock.patch.object(offload, "expected_linux_parity", return_value=parity)):
            self.assertFalse(offload.copy_tracked_scripts(controller, config))
            self.assertIn(".build-target-script-commit", controller.copy_failure_detail)
            (home / ".claude").mkdir()
            self.assertTrue(offload.copy_tracked_scripts(controller, config))
        self.assertEqual((home / ".claude/.build-target-script-commit").read_text(), "fixture-commit\n")

    def test_each_mac_verb_keeps_arguments_and_names_its_claim(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.config["mac_skip.hana"] = "test(skip-this)"
        self.sync_config()
        for verb in ("nextest", "check", "clippy", "mend-check", "doc"):
            with self.subTest(verb=verb):
                words = ("--workspace", "--all-features")
                if verb == "nextest":
                    result = self.command(*words, verb=verb)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    remote = self.remote_lint_event()["args"][-1]
                    # The local claim is read by rsync before remote execution.
                    held = self.events_for("rsync")[-1]
                    self.assertTrue(held["claimed"])
                    self.assertEqual(held.get("what"), f"{verb} hana")
                else:
                    with mock.patch.dict(os.environ, self.environment, clear=True):
                        config = eligibility.read_config(self.config_path)
                        request = offload.OffloadRequest(self.repository, "hana", "call-17",
                            offload.NO_RESULT_FILE, words, owner="verify", holder_session="fixture", verb=verb)
                        remote = offload.remote_test_command(config, request, HANA)
                        claim = offload.claim_arguments(request, config)
                    self.assertEqual(claim[claim.index("--what") + 1], f"{verb} hana")
                sent, _ = split_mac_run_command(remote)
                position = sent.index("~/.claude/scripts/lint/lint")
                self.assertEqual(sent[position + 1:], [verb, *words])
                if verb == "doc":
                    self.assertIn("LINT_CONFIG_FORCE=1", sent[:position])

    def test_no_package_names_the_mac_claim_for_the_workspace(self) -> None:
        self.write_portable_workspace()
        result = self.command("--workspace", verb="check", package="")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.events_for("rsync")[-1].get("what"), "check workspace")

    def test_exit_four_is_no_tests_only_for_nextest(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.fixture["run_status_line"] = "mac_exit=4"
        self.sync_fixture()
        for verb in ("check", "clippy", "mend-check", "doc", "nextest"):
            with self.subTest(verb=verb):
                if verb == "check":
                    result = self.command("--workspace", verb=verb)
                    status, output = result.returncode, result.stdout
                else:
                    controller = offload.ProcessController()
                    request = offload.OffloadRequest(self.repository, "hana", "call-17",
                        offload.ResultFile(self.result_path), ("--workspace",),
                        owner="verify", holder_session="fixture", verb=verb)
                    with (
                        mock.patch.dict(os.environ, self.environment, clear=True),
                        mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(120, "Mac")),
                        mock.patch.object(offload, "copy_tree_with_key", return_value=offload.CopiedTree(offload.UNAVAILABLE_TREE_KEY)),
                        mock.patch.object(copies, "register_remote"),
                        mock.patch.object(offload, "release_claim"),
                        mock.patch.object(controller, "stream_mac_run", return_value=offload.ReportedMacStatus(4, offload.CleanupKept())),
                        redirect_stdout(io.StringIO()) as captured,
                    ):
                        config = eligibility.read_config(self.config_path)
                        outcome = offload.claimed_run(controller, config, request, HANA, time.monotonic())
                        status = offload.write_result(outcome, request.result, verb=verb)
                    output = captured.getvalue()
                if verb == "nextest":
                    self.assertEqual(status, 75, output)
                    self.assertIn("mac_test: no test matched on the Mac; running on natedev instead", output)
                    self.assert_wire("declined", "no_tests")
                else:
                    self.assertEqual(status, 4, output)
                    self.assertIn("fix the finding in the local worktree", output)
                    self.assertNotIn("only a test", output)
                    self.assert_wire("failed", "")

    def test_non_test_verbs_never_apply_nextest_skip_words_or_start_a_copy(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        self.write_portable_workspace()
        self.config["mac_skip.hana"] = "test(skip-this)"
        self.sync_config()
        for verb in ("check", "clippy", "mend-check", "doc"):
            with self.subTest(verb=verb):
                if verb == "check":
                    result = self.command("-E", "leave-this-argument", verb=verb)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    remote = self.remote_lint_event()["args"][-1]
                    self.assertFalse(self.events_for("rsync")[-1].get("copy_claim"))
                else:
                    with mock.patch.dict(os.environ, self.environment, clear=True):
                        config = eligibility.read_config(self.config_path)
                        request = offload.OffloadRequest(self.repository, "hana", "call-17",
                            offload.NO_RESULT_FILE, ("-E", "leave-this-argument"),
                            owner="verify", holder_session="fixture", verb=verb)
                        remote = offload.remote_test_command(config, request, HANA)
                        claim = offload.claim_arguments(request, config)
                    self.assertNotIn("--copy", claim)
                self.assertIn("-E leave-this-argument", remote)
                self.assertNotIn("skip-this", remote)
                for option in ("copy", "filter"):
                    with self.subTest(option=option):
                        result = invoke_cli(offload, offload.main, ["run", "--repo-root", str(self.repository),
                            "--call-id", "call-17", "--verb", verb,
                            "--copy" if option == "copy" else "--filter-run"], self.environment, self.root,
                            environment_lock=caller_admission(self, self.root, self.environment).loop_access)
                        self.assertEqual(result.returncode, 2, result.stdout)

    def test_linux_only_workspace_member_declines_a_workspace_build_before_claim(self) -> None:
        self.write_portable_workspace()
        self.config["linux_only.hana"] = "portable"
        self.sync_config()
        for verb in ("build",):
            with self.subTest(verb=verb):
                self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_named_package_is_checked_alone_and_compile_verbs_ignore_linux_only(self) -> None:
        # linux_only keeps the named package's tests and builds off the Mac; a package that depends on it still builds.
        # check, lint and doc only compile, and only the Mac compiles macOS code, so linux_only never applies to them.
        self.write_portable_workspace()
        _ = (self.repository / "Cargo.toml").write_text('[workspace]\nmembers=["portable", "linux-part"]\n')
        member = self.repository / "linux-part"
        member.mkdir(exist_ok=True)
        _ = (member / "Cargo.toml").write_text('[package]\nname="linux-part"\nversion="0.1.0"\n')
        with (self.repository / "portable/Cargo.toml").open("a") as output:
            _ = output.write('[dependencies]\nlinux-part={path="../linux-part"}\n')
        self.config["linux_only.hana"] = "linux-part"
        self.sync_config()
        config = eligibility.read_config(self.config_path)
        compile_verbs: tuple[eligibility.MacVerb, ...] = ("check", "clippy", "mend-check", "doc")
        for verb in (*compile_verbs, "nextest", "build"):
            with self.subTest(verb=verb):
                self.assertIsInstance(eligibility.mac_step_eligibility(config, self.repository, "portable", verb),
                                      eligibility.KnownRepository)
                for package in ("linux-part", ""):
                    policy = eligibility.mac_step_eligibility(config, self.repository, package, verb)
                    if verb in compile_verbs:
                        self.assertIsInstance(policy, eligibility.KnownRepository)
                    else:
                        self.assertEqual(policy, eligibility.IneligibleMacStep("linux_only"))
                if verb not in compile_verbs:
                    self.assert_declined(self.command(verb=verb, package="linux-part"), "linux_only")
                    self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])
        self.assertEqual(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy", kind="example"),
                         eligibility.IneligibleMacStep("linux_only"))
        result = self.command(verb="clippy", package="linux-part")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.events_for("rsync")), 1)
        _ = self.config.pop("linux_only.hana")
        self.sync_config()
        config = eligibility.read_config(self.config_path)
        self.assertIsInstance(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy"),
                              eligibility.KnownRepository)
        _ = write_config_fixture(self.config_path.with_name("build_targets.conf"), "lanes.mac.hana=0\n")
        self.assertEqual(eligibility.mac_step_eligibility(config, self.repository, "linux-part", "clippy"),
                         eligibility.IneligibleMacStep("repo"))

    def test_workspace_test_with_a_linux_only_member_declines_before_claim(self) -> None:
        self.write_portable_workspace()
        self.config["linux_only.hana"] = "portable"
        self.sync_config()
        self.assert_declined(self.command("--workspace", package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_implicit_linux_member_blocks_workspace_verbs_through_target_and_shared_dependencies(self) -> None:
        for section in ("dependencies", "dev-dependencies", "build-dependencies", 'target.\'cfg(unix)\'.dependencies'):
            with self.subTest(section=section):
                self.write_portable_workspace()
                _ = (self.repository / "Cargo.toml").write_text(
                    '[workspace]\nmembers=["portable"]\n[workspace.dependencies]\nimplicit={path="implicit"}\n')
                member = self.repository / "implicit"
                member.mkdir(exist_ok=True)
                _ = (member / "Cargo.toml").write_text('[package]\nname="linux-part"\nversion="0.1.0"\n')
                with (self.repository / "portable/Cargo.toml").open("a") as output:
                    _ = output.write(f'[{section}]\nimplicit={{workspace=true}}\n')
                self.config["linux_only.hana"] = "linux-part"
                self.sync_config()
                for verb in ("nextest", "build"):
                    self.assert_declined(self.command("--workspace", verb=verb, package=""), "linux_only")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_unreadable_implicit_membership_refuses_workspace_before_claim(self) -> None:
        self.write_portable_workspace()
        with (self.repository / "portable/Cargo.toml").open("a") as output:
            _ = output.write('[dependencies]\nmissing={path="../missing"}\n')
        for verb in ("nextest", "build"):
            self.assert_declined(self.command("--workspace", verb=verb, package=""), "repo")
        self.assertEqual(self.events_for("ssh"), [])
        self.assertEqual(self.events_for("rsync"), [])

    def test_doc_copies_the_supplied_snapshot_without_working_tree_ignores(self) -> None:
        self.write_portable_workspace()
        snapshot = self.root / "staged-doc"
        snapshot.mkdir()
        _ = (snapshot / "Cargo.toml").write_text('[package]\nname="staged"\nversion="0.1.0"\n')
        _ = (self.repository / ".gitignore").write_text("staged-file.rs\n")
        _ = (snapshot / "staged-file.rs").write_text("staged source")
        git_environment = {name: value for name, value in self.environment.items() if not name.startswith("GIT_")}
        git_environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE})
        git = ["git", "-C", str(snapshot), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "core.hooksPath=/dev/null"]
        _ = subprocess.run([*git, "init", "-q"], check=True, env=git_environment)
        _ = subprocess.run([*git, "add", "--", "Cargo.toml", "staged-file.rs"], check=True, env=git_environment)
        _ = subprocess.run([*git, "commit", "-qm", "Staged doc source", "--no-gpg-sign"],
                           check=True, env=git_environment)
        snapshot_source = offload.StagedDocSnapshot(snapshot)
        result = self.command("--workspace", verb="doc", source=snapshot_source)
        self.assertEqual(result.returncode, 0, result.stdout)
        copied, = self.events_for("rsync")
        self.assertIn(str(snapshot) + "/", copied["args"])
        self.assertNotIn(str(self.repository) + "/", copied["args"])
        self.assertNotIn("/staged-file.rs", copied.get("exclude", ""))
        self.config["linux_only.hana"] = "staged"
        self.sync_config()
        result = self.command("--workspace", verb="doc", package="", source=snapshot_source)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.events_for("rsync")), 2)

    def test_remote_test_command_sets_development_deployment_target_before_nextest(self) -> None:
        words = ("--no-fail-fast", "unit_case")
        result = self.command(*words, runner_options=("--run-id", "123:456"))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        remote = self.remote_lint_event()["args"][-1]
        remote_words, _ = split_mac_run_command(remote)
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
        self.assertIn("BUILDLOG_RUN=123:456", remote_words)
        self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
        self.assertEqual(remote_words[lint_index + 1 :], ["nextest", *words])

    def test_native_mac_nextest_keeps_the_item_from_the_verify_assignment(self) -> None:
        options = self.assignment_options(self.repository, "nextest", eligibility.DEFAULT_MAC_SETTINGS, ())
        assignment_file = Path(options[1])
        reply = admission_client.read_assignment(assignment_file)
        assert isinstance(reply, wire.Assignment)
        item = admission_records.ItemRecord("L2467", "PHASE")
        admission_client.write_assignment(assignment_file, replace(reply, item=item))

        result = self.command("unit_case", runner_options=tuple(options))

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        remote_words, _ = split_mac_run_command(self.remote_lint_event()["args"][-1])
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertIn("BUILDLOG_ITEM=L2467", remote_words[:lint_index])
        self.assertIn("BUILDLOG_ITEM_SOURCE=PHASE", remote_words[:lint_index])
        self.assertEqual(remote_words[lint_index + 1 :], ["nextest", "unit_case"])

    def test_offload_refuses_the_mirror_descriptor_environment_variable(self) -> None:
        name = "COPIES_MIRROR_LEASE_FDS"
        self.environment[name] = ""
        result = self.command(runner_options=("--env", name), separate_stderr=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"offload: --env {name}: the runner sets it; it is not forwarded.\n")
        self.assertEqual(self.events_for("ssh"), [])

    def test_nextest_and_copy_runs_deliver_forwarded_environment_to_the_remote_command(self) -> None:
        self.environment.update({"NO_COLOR": "1", "TERM": "xterm-256color", "TERM_PROGRAM": "verify"})
        for copy in (False, True):
            with self.subTest(copy=copy):
                self.clear_events()
                result = self.command(copy=copy, runner_options=("--env", "NO_COLOR", "--env", "TERM", "--env", "TERM_PROGRAM"))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assert_wire("passed", "")
                remote, _ = split_mac_run_command(self.remote_lint_event()["args"][-1])
                for name in ("NO_COLOR", "TERM", "TERM_PROGRAM"):
                    self.assertIn(name + "=" + self.environment[name], remote)

    def test_mac_nextest_clears_target_values_before_applying_call_values(self) -> None:
        request = offload.OffloadRequest(
            self.repository, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify",
            holder_session="fixture-session", fetch=offload.FetchFolder("output"),
            environment=(("CLICOLOR", "call-value"),))
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, self.environment, clear=True):
            config = eligibility.read_config(self.config_path)
            remote = offload.remote_test_command(config, request, eligibility.KnownRepository("hana"))
            mirror = folder.path
        mirror.mkdir(parents=True, exist_ok=True)
        _ = install_nextest_log_writer(self.root)
        lint = self.root / ".claude/scripts/lint/lint"
        lint.parent.mkdir(parents=True, exist_ok=True)
        capture = self.root / "received-environment.json"
        self.write_executable(lint, "import json, os\nfrom pathlib import Path\n"
                              + f"Path({str(capture)!r}).write_text(json.dumps(dict(os.environ)))\n")
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell):
                result = subprocess.run([shell, "-c", remote], cwd=self.root, env={
                    **self.environment, "HOME": str(self.root), "PATH": os.environ["PATH"],
                    "NO_COLOR": "target-value", "HANA_TARGET_ONLY": "target-value",
                    "CLICOLOR": "target-value", "LC_TERMINAL": "target-terminal",
                }, capture_output=True, text=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                observed = cast(dict[str, str], json.loads(capture.read_text()))
                self.assertNotIn("NO_COLOR", observed)
                self.assertNotIn("HANA_TARGET_ONLY", observed)
                self.assertEqual(observed["CLICOLOR"], "call-value")
                self.assertEqual(observed["LC_TERMINAL"], "target-terminal")

    def test_mac_cleanup_writes_only_markers_after_the_verdict(self) -> None:
        request = offload.OffloadRequest(
            self.repository, "hana", "call", offload.NO_RESULT_FILE, (), owner="verify", holder_session="fixture-session")
        repository = eligibility.KnownRepository("hana")
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, self.environment, clear=True):
            config = eligibility.read_config(self.config_path)
            cleanup = offload.remote_cleanup_command(config, request, repository)
            mirror = folder.path
        self.assertNotIn(free_space.IMPORTANT_USAGE_KEY, cleanup)
        self.assertNotIn("rm -rf", cleanup)
        self.assertIn("MacRunTrim.LEASED_MIRROR", cleanup)
        # The cleanup hides the error if the mirror is missing.
        for present in (False, True):
            with self.subTest(mirror_present=present):
                if present:
                    mirror.mkdir(parents=True)
                result = subprocess.run(["bash", "-c", "echo mac_exit=42; " + cleanup], cwd=self.root,
                                        env={**self.environment, "HOME": str(self.root), "PATH": os.environ["PATH"]},
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
                                        timeout=30)
                verdict, *after = result.stdout.splitlines()
                self.assertEqual(verdict, "mac_exit=42")
                if present:
                    self.assertTrue(after and after[0].startswith("mac_trim="), result.stdout)
                    self.assertTrue(all(line.startswith(("mac_trim=", "mac_cleanup=")) for line in after), result.stdout)
                else:
                    self.assertEqual(after, ["mac_cleanup=1"])

    def test_probe_copy_and_run_arguments_preserve_nextest_words(self) -> None:
        _ = (self.repository / ".gitignore").write_text(
            "generated/\n", encoding="utf-8"
        )
        generated = self.repository / "generated"
        generated.mkdir()
        _ = (generated / "artifact").write_text("ignored\n", encoding="utf-8")
        words = ("-E", FILTER, "--no-fail-fast", "unit_case")
        result = self.command(*words, filter_run=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertFalse(self.claim_file.exists())
        self.assert_claimed_commands()

        events = self.events()
        self.assertEqual([event["command"] for event in events], ["ssh", "rsync", "ssh", "ssh"])
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertEqual(checkout, self.build_root / "hana/mac")
        ssh_arguments = [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=6",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "mac",
        ]
        probe = events[0]["args"]
        self.assertEqual(probe[: len(ssh_arguments)], ssh_arguments)
        probe_script = probe[len(ssh_arguments)]
        for fragment in (
            free_space.IMPORTANT_USAGE_KEY,
            "hostname -s",
        ):
            self.assertIn(fragment, probe_script)
        self.assertNotIn(".local/state/mac-test/test-mirror/hana", probe_script)
        self.assertNotIn("loadavg", probe_script)
        self.assertNotIn("pgrep", probe_script)
        self.assertNotIn("procs", probe_script)
        self.assertNotIn("pmset", probe_script)

        copy = events[1]
        session = (self.environment.get("CLAUDE_CODE_SESSION_ID")
                   or self.environment.get("CODEX_THREAD_ID") or f"pid-{os.getpid()}")
        receiver_argument = next(word for word in copy["args"] if word.startswith("--rsync-path="))
        for fragment in ("run_after_mac_floor_group", "mirror-receive", "dispatch_start_settled=",
                         checkout.as_posix().encode().hex(), copies.quote_shell_path_parts(str(checkout)),
                         shlex.join(["--owner", "verify", "--repository", "hana", "--session", session])):
            self.assertIn(fragment, receiver_argument)
        self.assertIn("--exclude=/mac.keep", copy["args"])
        self.assertEqual(copy["args"][-2:], [f"{self.repository}/", f"mac:{shlex.quote(str(checkout))}/"])
        self.assertEqual(copy.get("exclude"), "/.git\n/target\n/generated/\n/.linux-run.json\n")

        run = events[2]["args"]
        self.assertEqual(run[: len(ssh_arguments)], ssh_arguments)
        raw_events = (self.stub_directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
        raw_run = cast(CommandEvent, json.loads(raw_events[2]))
        launch = next(line for line in raw_run["args"][-1].splitlines() if "copies.py mirror-use " in line)
        wrapper, payload_start, _ = launch.partition(" -- sh -c ")
        self.assertEqual(payload_start, " -- sh -c ")
        launcher, bytecode_mode, script_mode, program, encoded_mirror, *_ = shlex.split(wrapper)
        self.assertEqual([launcher, bytecode_mode, script_mode], ["~/.claude/scripts/lib/py", "-B", "-c"],
                         "the Mac launch must carry the floor lease wrapper")
        self.assertIn("run_after_mac_floor_group(", program)
        self.assertEqual(bytes.fromhex(encoded_mirror).decode(), str(checkout))
        remote = run[-1]
        remote_words, cleanup = split_mac_run_command(remote)
        self.assertIn("mac_cleanup=", cleanup)
        lint_index = remote_words.index("~/.claude/scripts/lint/lint")
        self.assertEqual(
            remote_words[lint_index :],
            ["~/.claude/scripts/lint/lint", "nextest", *words],
        )
        self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
        self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
        self.assertIn("PATH=$HOME/.claude/scripts/mac_test/cargo_gate/bin:$HOME/.claude/scripts/mac_test/run_token_bin:"
                      + "$HOME/.cargo/bin:$PATH", remote_words)
        self.assertIn("BUILDLOG_CALLER=verify-mac", remote_words)
        self.assertIn("BUILDLOG_CALL_ID=call-17", remote_words)
        self.assertIn("BUILDLOG_SYNC=1", remote_words)
        self.assertIn("LINT_SWEEP_BUDGET_GIB=64", remote_words)
        self.assertIn(shlex.quote(FILTER), remote)

        for stats, sent, received, complete in (
            ("Total bytes sent: 1,234\nTotal bytes received: 56\n", 1234, 56, True),
            ("sent 1,234 bytes  received 56 bytes  1.0 bytes/sec\n", 1234, 56, True),
            ("", 0, 0, False),
        ):
            with self.subTest(stats=stats):
                ssh = events[2]
                self.assertIn("claim", ssh)
                assert "claim" in ssh
                claim = ssh["claim"]
                identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
                marker = "dispatch_start_settled=" + offload.pending_start_key(identity) + "\n"
                controller = offload.ProcessController()
                controller.claim_identity = identity
                wire_output = "résultat\nanomaly\nmac_exit=0\nmac_cleanup=0 32715571 59\n" + marker
                copy_process = mock.Mock(communicate=mock.Mock(return_value=(stats.encode(), b"")), returncode=0)
                request = offload.OffloadRequest(self.repository, "hana", "byte-record",
                    offload.NO_RESULT_FILE, words, owner="verify", holder_session="fixture", target="mac")
                with (
                    mock.patch.dict(os.environ, self.environment, clear=True),
                    fixture_ssh_process(wire_output.encode("utf-8"), b"", 0) as run_process,
                    mock.patch.object(subprocess, "Popen", side_effect=[copy_process, run_process]),
                    redirect_stdout(io.StringIO()) as captured,
                ):
                    controller.observe_command(["ssh", *probe], b"free_gib=120\nhost=Mac\nrc=0\n", b"")
                    _ = controller.capture_copy(["rsync", *copy["args"]])
                    outcome = controller.stream_mac_run(["ssh", *ssh["args"]])
                    self.assertIsInstance(outcome, offload.ReportedMacStatus)
                    if not isinstance(outcome, offload.ReportedMacStatus):
                        self.fail("The runner did not send a completion status")
                    self.assertEqual(outcome.status, 0, captured.getvalue())
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    offload.persist_attempt(request, offload.PassedOnMac(0), controller.attempt_evidence, time.monotonic())
                rows = [cast(dict[str, object], json.loads(line))
                        for path in (self.root / "buildlog").glob("*/*.jsonl")
                        for line in path.read_text().splitlines()]
                attempt = [row for row in rows if row.get("kind") == "ssh_attempt"
                           and row.get("call_id") == "byte-record"][-1]
                transfers = cast(list[buildlog_sync.TransferBytes], attempt["transfers"])
                self.assertEqual([entry["operation"] for entry in transfers],
                                 ["ssh_control", "rsync_source", "ssh_run"])
                self.assertEqual(transfers[1], {"operation": "rsync_source", "sent_bytes": sent,
                                               "received_bytes": received, "complete": complete})
                self.assertEqual(transfers[2]["received_bytes"],
                    len(("résultat\nanomaly\nmac_exit=0\nmac_cleanup=0 32715571 59\n" + marker).encode("utf-8")))
                self.assertEqual(attempt["sent_bytes"], sum(entry["sent_bytes"] for entry in transfers))
                self.assertEqual(attempt["received_bytes"], sum(entry["received_bytes"] for entry in transfers))
                self.assertIn("résultat\nanomaly\n", captured.getvalue())
                self.assertNotIn("Total bytes sent", captured.getvalue())

    def test_non_ascii_ignored_directory_is_in_the_exclude_file(self) -> None:
        _ = (self.repository / ".gitignore").write_text(
            "café/\n", encoding="utf-8"
        )
        ignored_directory = self.repository / "café"
        ignored_directory.mkdir()
        _ = (ignored_directory / "artifact").write_text(
            "ignored\n", encoding="utf-8"
        )
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        copy = self.events_for("rsync")[0]
        self.assertIn("/café/\n", copy.get("exclude", ""))

    def test_repository_skip_is_added_to_filter(self) -> None:
        self.config["mac_skip.hana"] = "test(slow) | test(gpu)"
        self.sync_config()
        result = self.command("-E", FILTER, filter_run=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        remote = self.remote_lint_event()["args"][-1]
        remote_words, cleanup = split_mac_run_command(remote)
        self.assertIn("mac_cleanup=", cleanup)
        self.assertIn(f"({FILTER}) & not (test(slow) | test(gpu))", remote_words)
        self.assertNotIn(FILTER, remote_words)

    def test_unwritable_result_destination_returns_internal_error(self) -> None:
        self.result_path: Path = self.root / "missing" / "result"
        with mock.patch.object(offload, "run_offload", return_value=offload.declined("off", time.monotonic())):
            result = self.command()
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertIn("mac_test: not running on the Mac (off)\n", result.stdout)
        self.assertIn("FileNotFoundError", result.stdout)
        self.assertFalse(self.result_path.exists())



class MirrorExcludeTests(unittest.TestCase):
    def test_a_symlinked_target_leaves_the_mirror_target_folder_alone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, cache, mirror = root / "source", root / "cache", root / "mirror"
            for folder in (source, cache, mirror / "target"):
                folder.mkdir(parents=True)
            _ = (source / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")
            _ = (cache / "gate.o").write_text("gate\n", encoding="utf-8")
            (source / "target").symlink_to(cache)
            _ = (mirror / "target" / "mac.o").write_text("mac\n", encoding="utf-8")
            excludes = root / "excludes"
            _ = excludes.write_text(offload.MIRROR_EXCLUDES, encoding="utf-8")
            result = subprocess.run(["rsync", "-rlpc", "--delete", f"--exclude-from={excludes}",
                                     f"{source}/", f"{mirror}/"], capture_output=True, text=True,
                                    check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((mirror / "target").is_symlink())
            self.assertEqual((mirror / "target" / "mac.o").read_text(encoding="utf-8"), "mac\n")
            self.assertEqual((mirror / "lib.rs").read_text(encoding="utf-8"), "fn main() {}\n")


class BackoffReadTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(mac_on_configuration("lanes.mac.hana=1\n"))

    def test_strict_read_names_an_unreadable_backoff_and_the_default_read_ignores_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unreachable_until"
            with mock.patch.object(eligibility, "backoff_path", return_value=path):
                self.assertIs(eligibility.read_backoff(100, strict=True), eligibility.NO_BACKOFF)
                for text, reason in (("soon", "could not convert string to float: 'soon'"), ("inf", "backoff time is not finite")):
                    with self.subTest(text=text):
                        _ = path.write_text(text, encoding="utf-8")
                        self.assertEqual(eligibility.read_backoff(100, strict=True), eligibility.UnreadableBackoff(reason))
                        self.assertIs(eligibility.read_backoff(100), eligibility.NO_BACKOFF)
                _ = path.write_text("200", encoding="utf-8")
                self.assertIs(eligibility.read_backoff(100, strict=True), eligibility.ACTIVE_BACKOFF)

    def test_a_passed_backoff_decides_eligibility_without_a_read(self) -> None:
        config = eligibility.OffloadConfig(True, eligibility.SshConnectionSettings("dummy", 1, 1, UNREACHABLE_WAIT_FIXTURE_SECONDS), 1, 1, 1, "1",
                                       {"linux_only.hana": ""})
        root = Path("/fixture/hana")
        key = "https://fixture.invalid/hana"
        mirror = claim_state.ResolvedMacMirror(key, "hana", "hana.json", "hana", str(root))
        cases: tuple[tuple[eligibility.BackoffState, eligibility.KnownRepository | eligibility.IneligibleMacStep], ...] = (
            (eligibility.UnreadableBackoff("bad"), eligibility.IneligibleMacStep("state")),
            (eligibility.ACTIVE_BACKOFF, eligibility.IneligibleMacStep("backoff")),
            (eligibility.NO_BACKOFF, eligibility.KnownRepository("hana", key)),
        )
        with mock.patch.object(eligibility, "read_backoff", side_effect=AssertionError("backoff was passed")):
            for backoff, expected in cases:
                with self.subTest(backoff=type(backoff).__name__):
                    self.assertEqual(eligibility.mac_step_eligibility(config, root, "hana", "nextest",
                                                                  backoff=backoff, mac_repository=mirror), expected)

    def test_a_backoff_written_just_after_a_probe_starts_survives_its_good_answer(self) -> None:
        """A record written after the probe start is newer than the start, so the good answer keeps it."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unreachable_until"
            with mock.patch.object(eligibility, "backoff_path", return_value=path):
                for attempt in range(500):
                    started = offload.probe_start_ns()
                    offload.write_backoff(time.time() + 60)
                    offload.record_reachable("mac", probe_started_ns=started)
                    self.assertTrue(path.exists(), f"attempt {attempt} lost the newer backoff")
                    path.unlink()

    def test_a_backoff_written_just_before_a_probe_starts_ends_at_its_good_answer(self) -> None:
        """A file time can lead every clock reading by one tick; the good answer still ends the older backoff (List 2628)."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unreachable_until"
            with mock.patch.object(eligibility, "backoff_path", return_value=path):
                for attempt in range(500):
                    offload.write_backoff(time.time() + 60)
                    started = offload.probe_start_ns()
                    offload.record_reachable("mac", probe_started_ns=started)
                    self.assertFalse(path.exists(), f"attempt {attempt} kept the older backoff")

if __name__ == "__main__":
    _ = unittest.main()

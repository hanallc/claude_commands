"""Offload routing and command arguments."""
from __future__ import annotations
from typing import TYPE_CHECKING
from collections.abc import Buffer, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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
import threading
from types import SimpleNamespace
import time
import unittest
from contextlib import AbstractContextManager, ExitStack, chdir, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import fields, replace
import io
from pathlib import Path
from typing import IO, cast, final, override
from unittest import mock
from scripts.mac_test import command_capture
from scripts.copies import remote_copy_records
from scripts.build_queue import execution_identity
from scripts.direct import verify_mac_offload_test_support
from scripts.direct.verify_doc_test_support import install_verify_answers
from scripts.lint import prebuild
from scripts.lint.memory_test_support import (
    UNREACHABLE_WAIT_FIXTURE_SECONDS, mac_on_configuration, write_config_fixture, write_config_fault,
    commit_config_fixture,
)
from scripts.mac_test import (
    checkout_processes, claim_state, eligibility, fix_return, floor_claims, mac_queue_run, mac_queue_worker, mac_test,
    mac_transport, nextest_log, offload, offload_folder_record,
)
from scripts.build_queue import admission_client, admission_protocol as wire, placement, queue_snapshot
from scripts.build_queue.admission_test_support import AdmissionFixture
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
from scripts.lib import build_folders, conf, conf_reads, process_group, process_supervisor, session_folder
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.copies import copies
from scripts.copies.copies_test_support import copies_environment
from scripts.mac_test.offload_test_support import (
    HANA, HANA_COMMAND_PATTERN, hold_fixture_offload_folder, write_mac_target_registry,
)
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test.offload_command_test_support import RUN_SUBPROCESS, START_SUBPROCESS, fixture_ssh_process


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
            _ = invoke.write_text('run() { "$@"; }\nwith_gate_report() { "$@"; }\nlint_remove_run_folder() { :; }\n')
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
            _ = invoke.write_text('run() { "$@"; }\nwith_gate_report() { "$@"; }\nlint_remove_run_folder() { :; }\n')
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
                'run() { printf "%s\\n" "$@"; }\nlint_remove_run_folder() { :; }\n'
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
                'with_gate_report() { "$@"; }\nlint_remove_run_folder() { :; }\n'
                + 'run() { printf "%s\\n" "$@"; }\n'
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
                          mock.patch.object(command_capture, registration, side_effect=KeyboardInterrupt) as register,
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
                        self.assertIs(controller.active, command_capture.IDLE_PROCESS)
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

    def test_only_the_gate_file_reports_a_lost_gate_link(self) -> None:
        channel = offload.NativeMacVerdictChannel(Path("fixture-fence"), "fixture-attempt")
        forged = ("print('mac cargo gate refused: no answer in 10s'); "
                  + "print('mac_exit=125 mac_gate=link_failed'); raise SystemExit(125)")
        answered, failed, later = offload.MacGateLink
        for answer, status, expected in (
            (None, 125, answered), ("started", 125, answered), ("refused", 125, answered),
            ("link_failed", 0, answered), ("link_failed", 125, failed), ("link_failed", 2, failed),
            ("link_failed_after_start", 125, later),
        ):
            with self.subTest(answer=answer, status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                report = root / channel.gate_report
                if answer is not None:
                    _ = report.write_text(answer + "\n")
                program = forged.replace("SystemExit(125)", f"SystemExit({status})")
                reporter = process_supervisor.run([
                    sys.executable, "-B", "-c", offload.MAC_VERDICT_REPORTER, str(channel.fence), channel.key,
                    "nextest", "4096", "1024", sys.executable, "-c", program,
                ], env={**os.environ, "HOME": str(root)}, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(reporter.returncode, 0, reporter.stderr)
                self.assertFalse(report.exists())
                saved = (root / "fixture-fence.verdict").read_text()
                self.assertEqual(offload.keyed_mac_verdict(saved, channel),
                                 offload.ReportedMacStatus(status, gate_link=expected))
                controller = offload.ProcessController()
                controller.native_verdict = channel
                with (fixture_ssh_process(reporter.stdout.encode(), b"", 0) as process,
                      mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as log):
                    self.assertEqual(controller.stream_mac_run(["ssh", "fixture", "run"]),
                                     offload.ReportedMacStatus(status, gate_link=expected))
                self.assertNotIn(channel.key, log.getvalue())
        self.assertIsInstance(offload.keyed_mac_verdict(channel.prefix + "mac_exit=125 mac_gate=other\n", channel),
                              offload.MalformedMacVerdict)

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
                result = controller.capture(arguments, command_capture.CommandTimeLimit(1))
            self.assertIsInstance(result, command_capture.CommandTimedOut)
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
                result = offload.release_claim(controller, deadline=command_capture.CommandTimeLimit(1))

            self.assertIsInstance(result, offload.ClaimReleaseUnconfirmed)
            self.assertEqual(controller.claim_identity, identity)
            reader.settimeout(1)
            try:
                self.assertEqual(reader.recv(1), b"")
            except TimeoutError:
                self.fail("The SSH child survived the claim release deadline")

    def test_mac_failures_before_the_tail_reach_the_run_log(self) -> None:
        first = "        FAIL [   0.284s] ( 81/629) tools fusion::packed_yuyv"
        second = "  TRY 2 FAIL [   0.123s] ( 82/629) tools fusion::other"
        passed = "        PASS [   0.001s] ( 83/629) tools fusion::passed"
        summary = "     Summary [  10.151s] 629 tests run: 627 passed, 2 failed, 0 skipped"
        log = io.BytesIO(("\n".join([
            first, "  stderr ───", "", "    thread 'packed_yuyv' panicked at src/lib.rs:30:9:",
            "    assertion failed: decoded", second, "  stdout ───", "    other panic text",
            passed, "    output from a passing test", "────────────", summary, first, second,
            "error: test run failed",
        ]) + "\n").encode())
        wire = io.BytesIO()
        nextest_log.replay_log(log, Path("nextest.fixture"), 42, nextest_log.NextestOutputLimits(64, 1024), wire)
        _ = wire.write(b"mac_exit=42\nmac_cleanup=kept\n")
        with (fixture_ssh_process(wire.getvalue(), b"", 0) as process,
              mock.patch.object(subprocess, "Popen", return_value=process), redirect_stdout(io.StringIO()) as output):
            result = offload.ProcessController().stream_mac_run(["ssh", "fixture", "run"])
        self.assertEqual(result, offload.ReportedMacStatus(42, offload.CleanupKept()))
        self.assertEqual(output.getvalue().splitlines(), [
            "mac_test: full nextest log: nextest.fixture", first, "  stderr ───", "",
            "    thread 'packed_yuyv' panicked at src/lib.rs:30:9:", "    assertion failed: decoded",
            second, "  stdout ───", "    other panic text", summary, first, second,
        ])

    def test_tail_sends_the_summary_once_and_keeps_only_whole_final_rows(self) -> None:
        failed = "        FAIL [   0.010s] (1/1) alpha known"
        summary = "     Summary [   0.010s] 1 test run: 0 passed, 1 failed, 0 skipped"
        log = io.BytesIO(f"{failed}\n  stderr ───\n    panic\n────────────\n{summary}\n{failed}\nerror: test run failed\n".encode())
        for limit in (1024, len(summary) + 8):
            with self.subTest(limit=limit):
                wire = io.BytesIO()
                nextest_log.replay_log(log, Path("nextest.fixture"), 100, nextest_log.NextestOutputLimits(1024, limit), wire)
                lines = wire.getvalue().decode().splitlines()
                self.assertEqual(lines.count(summary), 1)
                self.assertEqual(lines[lines.index(summary) + 1:], [failed] if limit == 1024 else [])

    def test_captured_summary_keeps_the_next_panic(self) -> None:
        first = " FAIL [   0.010s] (1/2) alpha first"
        second = " FAIL [   0.020s] (2/2) alpha second"
        captured = "    Summary [   0.010s] 1 test run: 1 passed, 0 skipped"
        summary = " Summary [   0.030s] 2 tests run: 0 passed, 2 failed, 0 skipped"
        log = io.BytesIO("\n".join([first, "  stdout ───", captured, second, "  stderr ───", "    second panic",
                                   "────────────", summary, first, second, "error: test run failed"]).encode())
        wire = io.BytesIO()
        nextest_log.replay_failures(log, nextest_log.NextestOutputLimits(32, 1024), wire)
        self.assertIn("    second panic", wire.getvalue().decode().splitlines())

    def test_tail_boundaries_keep_one_readable_summary_and_failure(self) -> None:
        failed = " FAIL [   0.010s] (1/1) alpha known"
        summary = " Summary [   0.010s] 1 test run: 0 passed, 1 failed, 0 skipped"
        final = f"{failed}\nerror: test run failed\n"
        block = f"{summary}\n{final}"
        for tail in (final, block):
            with self.subTest(tail=tail):
                wire = io.BytesIO()
                log = io.BytesIO(f"{failed}\n────────────\n{block}".encode())
                nextest_log.replay_failures(log, nextest_log.NextestOutputLimits(len(tail), 1024), wire)
                lines = wire.getvalue().decode().splitlines()
                self.assertEqual(lines.count(summary), 1)
                self.assertEqual(lines.count(failed), 1)
                self.assertEqual(lines[lines.index(summary) + 1], failed)
                self.assertIn("error: test run failed", lines)

    def test_tail_keeps_the_error_after_a_zero_test_summary(self) -> None:
        error = "error: no tests to run (hint: use --no-tests to customize)"
        log = io.BytesIO(f" Summary [   0.010s] 0 tests run: 0 passed, 0 skipped\n{error}\n".encode())
        wire = io.BytesIO()
        nextest_log.replay_failures(log, nextest_log.NextestOutputLimits(65536, 64), wire)
        self.assertIn(error, wire.getvalue().decode().splitlines())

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

    def test_a_direct_run_that_is_replaced_or_has_a_refused_replace_ends_with_status_2_and_no_traceback(self) -> None:
        result = self.root / "result"
        replaced = admission_client.RunReplaced("Replaced: a newer run of queue took the place of this run.")
        broken = io.StringIO()
        broken.write = mock.Mock(side_effect=BrokenPipeError("The reader of stderr left"))
        for error, stderr, expected, traced in (
                (admission_client.ReplacementRefused("--replace 20261225T082204-11-96dd names no waiting run of unit queue"),
                 io.StringIO(), 2, False),
                (replaced, io.StringIO(), 2, False),
                (replaced, broken, 2, False),
                (admission_client.PlacementRefused("fixture refusal"), io.StringIO(), 75, True)):
            _ = result.write_text("mac=passed\n")
            with (self.subTest(reason=error.reason, broken=stderr is broken),
                  mock.patch.object(sys, "argv", ["offload", "run", "--repo-root", str(self.root), "--call-id", "call",
                                                  "--result", str(result)]),
                  redirect_stderr(stderr) as errors,
                  mock.patch.object(override_guard, "refuse_overrides"),
                  mock.patch.object(copies, "source_owner", return_value="fixture"),
                  mock.patch.object(offload, "holder_session", return_value="fixture"),
                  mock.patch.object(offload, "restore_ignored_interrupt_default"),
                  mock.patch.object(offload, "submit_direct_placement", side_effect=error),
                  mock.patch.object(offload, "run_offload", side_effect=AssertionError("The refused run started")),
                  mock.patch.object(offload, "report_offload_completion") as completion):
                self.assertEqual(offload.main(), expected)
                completion.assert_called_once()
                self.assertFalse(result.exists())
            self.assertEqual("Traceback" in errors.getvalue(), traced)
            if not traced:
                # The client printed the refusal, but not the line of a replaced run.
                printed = f"{error}\n" if error is replaced and stderr is not broken else ""
                self.assertEqual(errors.getvalue(), printed)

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
                    deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT) -> command_capture.CapturedCommandResult:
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
        calls: list[tuple[list[str], command_capture.CommandDeadline]] = []

        def capture(
            arguments: list[str],
            deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT,
        ) -> command_capture.CapturedCommandResult:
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
        self.assertEqual(deadline, command_capture.CommandTimeLimit(3.0))
        self.assertFalse((self.root / "state").exists())

    def test_failed_reachability_command_reports_unreachable(self) -> None:
        config = eligibility.read_config(self.settings)
        failures: tuple[command_capture.CapturedCommandResult, ...] = (
            offload.CommandOutput(255, "", "connection refused"),
            offload.CommandOutput(1, "", "remote command failed"),
            command_capture.COMMAND_TIMED_OUT,
            command_capture.COMMAND_COULD_NOT_START,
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
        script = offload.probe_script()
        self.assertNotIn("pgrep", script)
        self.assertNotIn("procs", script)

    def test_leftover_check_requires_count_and_printed_success_on_the_named_host(self) -> None:
        config = eligibility.read_config(self.settings)
        for answer, expected in (("leftovers=0\nrc=0\n", offload_folder_record.LeftoversEnded()),
                                 ("leftovers=4\nrc=0\n", offload_folder_record.LeftoversRemain(4))):
            with self.subTest(answer=answer):
                diagnostic = "mac_trim=status=1 detail=temporary folder removal failed: permission denied\n"
                response = subprocess.CompletedProcess(["ssh"], 0, answer, diagnostic)
                with mock.patch.object(subprocess, "run", return_value=response) as run, redirect_stderr(io.StringIO()) as log:
                    self.assertEqual(offload.check_leftovers(config.connection, "kept-host", HANA), expected)
                self.assertEqual(log.getvalue(), diagnostic)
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
                self.assertIsInstance(result, offload_folder_record.LeftoverCheckFailed)
                if isinstance(result, offload_folder_record.LeftoverCheckFailed):
                    self.assertIn("answer could not be read", result.reason)

    def test_leftover_check_reports_timeout_start_failure_and_ssh_error(self) -> None:
        config = eligibility.read_config(self.settings)
        for error, expected in ((subprocess.TimeoutExpired("ssh", 10), "timed out after 10"),
                                (FileNotFoundError("ssh missing"), "could not start")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(subprocess, "run", side_effect=error):
                    result = offload.check_leftovers(config.connection, "kept-host", HANA)
                self.assertIsInstance(result, offload_folder_record.LeftoverCheckFailed)
                if isinstance(result, offload_folder_record.LeftoverCheckFailed):
                    self.assertIn(expected, result.reason)
                    self.assertIn("10", result.reason)
        response = subprocess.CompletedProcess(["ssh"], 255, "", "connection\n refused\tby host")
        with mock.patch.object(subprocess, "run", return_value=response):
            result = offload.check_leftovers(config.connection, "kept-host", HANA)
        self.assertIsInstance(result, offload_folder_record.LeftoverCheckFailed)
        if isinstance(result, offload_folder_record.LeftoverCheckFailed):
            self.assertEqual(result.reason, "connection refused by host")

    @mock.patch("subprocess.run", new=RUN_SUBPROCESS)
    @mock.patch("subprocess.Popen", new=START_SUBPROCESS)
    def test_leftover_check_uses_configured_timeout_and_reports_it(self) -> None:
        _ = write_config_fixture(self.settings, "leftover_timeout_s=0.125\n", template="mac_test")
        config = eligibility.read_config(self.settings)
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 0.125)) as run:
            result = offload.check_leftovers(config.connection, "kept-host", HANA)
        self.assertEqual(run.call_args.kwargs["timeout"], 0.125)
        self.assertEqual(result, offload_folder_record.LeftoverCheckFailed("SSH leftover check timed out after 0.125 s"))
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
        self.assertTrue(remote_copy_records.remote_lease_path(mirror).is_relative_to(self.root))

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
        responses = [command_capture.COMMAND_COULD_NOT_START, offload.CommandOutput(0, "", "")]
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
            words = shlex.split(arguments[-1])
            self.assertEqual(words[1], f"{offload_folder_record.TEMP_REQUEST}=1")
            self.assertEqual(words[4:7], ["hold-offload-folder", "mac", "hana"])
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
        arguments, deadline = cast(tuple[list[str], command_capture.CommandDeadline], capture.call_args_list[0].args)
        directory_check, = (line for line in arguments[-1].splitlines() if line.startswith("test -d "))
        self.assertEqual(shlex.split(directory_check), ["test", "-d", str(checkout), "||", "exit", "1"])
        self.assertNotIn(str(checkout), arguments[-1])
        self.assertEqual(deadline, command_capture.CommandTimeLimit(2.5))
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
        install_verify_answers(self.home)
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


@final
class StandInHolder:
    """A folder holder process. As with a real process, `returncode` holds no status before `wait` returns one."""

    def __init__(self, stdin: IO[bytes], stdout: IO[bytes], *outcomes: int | subprocess.TimeoutExpired) -> None:
        self.stdin = stdin
        self.stdout = stdout
        self.returncode: int | None = None
        self.kill = mock.Mock()
        self.outcomes = list(outcomes)

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self.returncode is None:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, subprocess.TimeoutExpired):
                raise outcome
            self.returncode = outcome
        return self.returncode


class FixedFolderRouteTests(unittest.TestCase):
    temp: Path = Path()
    record: Path = Path()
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
        self.temp = home / ".local/state/mac-test/t/hana"
        self.record = home / offload.start_fence_directory("mac") / "scope/current.folder"

    @contextmanager
    def run_holder(self) -> Generator[tuple[subprocess.Popen[bytes], offload.HeldOffloadFolder]]:
        command = self.fixed_holder_command("darwin", self.record.relative_to(Path.home()))
        environment = {**self.environment, offload_folder_record.CALLER_WAIT_ENVIRONMENT: str(TEST_HANG_GUARD_SECS),
                       offload_folder_record.TEMP_REQUEST: "1"}
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=environment, text=False) as process:
            assert process.stdin and process.stdout and process.stderr
            try:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                with closing(offload.bounded_output_lines(process.stdout, lambda: deadline - time.monotonic())) as lines:
                    _, first = next(lines)
                    self.assertTrue(first.startswith(b"build_folder="), first)
                    _ = process.stdin.write(b"+")
                    process.stdin.flush()
                    _, confirmation = next(lines)
                held = offload.HeldOffloadFolder.confirmed(self.checkout, confirmation)
                self.assertEqual(held.temporary, self.temp, confirmation)
                yield process, held
            finally:
                process.kill()

    def temp_command(self, held: offload.HeldOffloadFolder) -> str:
        settings = self.root / "mac_test.conf"
        _ = write_config_fixture(settings, "delete_build_output=off\n")
        request = offload.OffloadRequest(self.root, "hana", "temp", offload.NO_RESULT_FILE, (),
                                         owner="demo", holder_session="fixture", verb="check",
                                         environment=(("TMPDIR", "/wrong"), ("TMP", "/wrong"), ("TEMP", "/wrong")))
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(held))
        return offload.remote_test_command(eligibility.read_config(settings), request, HANA)

    def test_run_temp_through_clearance(self) -> None:
        lint = Path.home() / ".claude/scripts/lint/lint"
        lint.parent.mkdir(parents=True)
        write_stdlib_tool(lint, """
import os, sys
from pathlib import Path
folder = Path(os.environ['TMPDIR'])
assert folder == Path(os.environ['TEMP']) == Path(os.environ['TMP'])
assert folder == Path.home() / ".local/state/mac-test/t/hana"
assert folder.stat().st_mode & 0o777 == 0o700
(folder / 'from-test').write_text('result')
sys.exit(int(os.environ['RESULT']))
""")
        self.temp.mkdir(parents=True)
        _ = (self.temp / "old").write_text("failed cleanup")
        for status in (0, 17):
            with self.subTest(status=status), self.run_holder() as (process, held):
                result = subprocess.run(["bash", "-c", self.temp_command(held)], text=True, capture_output=True,
                                        env={**self.environment, "RESULT": str(status)})
                self.assertIn(f"mac_exit={status}\n", result.stdout, result.stderr)
                self.assertEqual(list(self.temp.iterdir()), [self.temp / "from-test"])
                output, errors = process.communicate(b"\n", timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(output, b"build_folder_cleared\n", errors)
                self.assertEqual(list(self.temp.parent.iterdir()), [], errors)

    def test_disconnect_keeps_temp_until_the_last_fence_user_exits(self) -> None:
        with self.run_holder() as (process, _):
            assert process.stdin and process.stderr
            with self.record.with_suffix(".lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                process.stdin.close()
                with self.assertRaises(subprocess.TimeoutExpired):
                    _ = process.wait(timeout=0.2)
                _ = (self.temp / "still-running").write_text("last result")
            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), 1)
            self.assertEqual(list(self.temp.parent.iterdir()), [], process.stderr.read())
            self.assertEqual(self.record.read_text().strip(), str(self.checkout))

    def test_temp_failure_refuses_the_command(self) -> None:
        self.checkout.mkdir(parents=True)
        self.temp.parent.mkdir(parents=True)
        self.temp.symlink_to(self.checkout)
        with redirect_stderr(io.StringIO()) as errors:
            offload_folder_record.remove_run_temp(self.checkout, self.record)
        line, = errors.getvalue().splitlines()
        self.assertTrue(line.startswith("mac_trim="), line)
        confirmation = offload_folder_record.prepare_run_temp(self.checkout, self.record)
        command = self.temp_command(offload.HeldOffloadFolder.confirmed(self.checkout, confirmation))
        result = subprocess.run(["bash", "-c", command], text=True, capture_output=True)
        self.assertIn(str(self.temp), result.stderr)
        self.assertEqual(result.stdout.splitlines(), [offload.MAC_NEXTTEST_SETUP_FAILURE, "mac_cleanup=kept"])

    @unittest.skipUnless(sys.platform == "linux", "Bubblewrap needs Linux")
    def test_temp_removal_preserves_the_link_target(self) -> None:
        from scripts.lib.removal_bwrap_test_support import config_read_mounts, inventory

        self.checkout.mkdir(parents=True)
        _ = (self.checkout / "data").write_text("keep")
        self.temp.parent.mkdir(parents=True)
        before = inventory(self.root)
        child = self.temp / "locked"
        child.mkdir(parents=True)
        (child / "link").symlink_to(self.checkout)
        child.chmod(0o500)
        source = Path(mac_queue_worker.__file__).resolve().parents[2]
        program = ("from pathlib import Path; import sys; "
                   f"sys.path.insert(0, {str(source)!r}); "
                   "from scripts.mac_test.offload_folder_record import remove_run_temp; "
                   "remove_run_temp(Path(sys.argv[1]), Path(sys.argv[2]))")
        command = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev",
                   "--proc", "/proc", *config_read_mounts(), "--bind", str(self.root), str(self.root),
                   sys.executable, "-I", "-B", "-c", program, str(self.checkout), str(self.record)]
        result = subprocess.run(command, text=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(inventory(self.root), before, result.stderr)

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

    def fixed_holder_command(self, platform: str, state: Path, *, check: str = "") -> list[str]:
        """Run the real Mac holder with a private process list."""
        proc = self.root / "proc"
        proc.mkdir(exist_ok=True)
        program = """
import sys
from pathlib import Path
source, platform, proc, state = sys.argv[1:]
sys.path.insert(0, source)
from scripts.agents import remote
from scripts.mac_test import checkout_processes, mac_queue_worker, offload_folder_record

remote.this_machine = lambda: "mac"
offload_folder_record.HOST_PLATFORM = platform
selector = checkout_processes.checkout_selector_program
def private_selector(**options):
    return ("from pathlib import Path; from scripts.mac_test import checkout_processes; "
            f"checkout_processes.PROC_ROOT = Path({proc!r}); " + selector(**options))
checkout_processes.checkout_selector_program = private_selector
status = mac_queue_worker.main(["hold-offload-folder", "mac", "hana", "demo", state])
""" + check + "sys.exit(status)\n"
        source = Path(mac_queue_worker.__file__).resolve().parents[2]
        return [sys.executable, "-I", "-B", "-c", program, str(source), platform, str(proc), str(state)]

    def test_normal_holder_clears_without_importing_offload(self) -> None:
        check = """
if "scripts.mac_test.offload" in sys.modules:
    sys.exit("The holder imported offload.")
"""
        for platform in ("linux", "darwin"):
            for wait, orders, confirmed in (("", "+\n", "build_folder_confirmed"),
                                            (str(TEST_HANG_GUARD_SECS), "+..\n", "build_folder_confirmed caller_wait")):
                with self.subTest(platform=platform, wait=wait):
                    environment = {**os.environ}
                    if wait:
                        environment[offload_folder_record.CALLER_WAIT_ENVIRONMENT] = wait
                    result = subprocess.run(
                        self.fixed_holder_command(platform, Path("state/attempt.folder"), check=check), cwd=self.root,
                        env=environment, input=orders, capture_output=True, text=True,
                        timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [
                        "build_folder=" + json.dumps(str(self.checkout)), confirmed, "build_folder_cleared"])
                    self.assertFalse((Path.home() / "state/attempt.folder").exists())
                    self.assertFalse(build_folders.copy_keep_file(self.checkout).exists())

    def test_caller_wait_counts_sleep_and_reads_queued_bytes_first(self) -> None:
        class MacClock:
            CLOCK_MONOTONIC: int = 1
            awake: float = 0
            asleep: float = 0
            sent: bool = False
            sleep_clock: int = CLOCK_MONOTONIC

            def read(self, value: float) -> float:
                if event == "first read":
                    self.asleep = sleep
                return value

            def monotonic(self) -> float:
                return self.read(self.awake)

            def clock_gettime(self, clock: int) -> float:
                if event == "expiry" and self.awake == 15 and not self.sent:
                    _ = caller.write(queued)
                    self.sent = True
                return self.read(self.awake + self.asleep if clock == self.sleep_clock else self.awake)

        class LinuxClock(MacClock):
            CLOCK_BOOTTIME: int = 2
            sleep_clock: int = CLOCK_BOOTTIME

        for platform in (MacClock, LinuxClock):
            for event, sleep, queued, later, expected, elapsed in (
                ("wait", 0, b"", (), "", 600),
                ("wait", 616, b"", (), "", 15),
                ("wait", 615, b"", (), "", 15),
                ("wait", 614, b"", ((15.5, b"."), (605, b"+")), "+", 605),
                ("wait", 700, b".", ((605, b"+"),), "+", 605),
                ("wait", 700, b"\n", (), "\n", 15),
                ("expiry", 700, b"+", (), "+", 15),
                ("expiry", 700, b".", ((605, b"+"),), "+", 605),
                ("first read", 700, b"", (), "", 0),
            ):
                with self.subTest(platform=platform.__name__, event=event, sleep=sleep, queued=queued):
                    clock = platform()
                    events: list[tuple[float, bytes]] = list(later)
                    reader, writer = os.pipe()
                    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as caller:
                        def wait(inputs: list[int], outputs: list[int], errors: list[int],
                                 timeout: float) -> tuple[list[int], list[int], list[int]]:
                            ready = select.select(inputs, outputs, errors, 0)
                            if ready[0] or timeout == 0:
                                return ready
                            if clock.awake == 0:
                                clock.asleep = sleep
                                if event == "wait" and queued:
                                    _ = caller.write(queued)
                            if events and events[0][0] <= clock.awake + timeout:
                                clock.awake, message = events.pop(0)
                                _ = caller.write(message)
                            else:
                                clock.awake += timeout
                            # The wait can expire as the Mac wakes with input already in the pipe.
                            return ready

                        with (mock.patch.object(sys, "stdin", source),
                              mock.patch.object(mac_queue_worker, "time", clock),
                              mock.patch.object(mac_queue_worker, "select", SimpleNamespace(select=wait))):
                            self.assertEqual(mac_queue_worker.read_caller_order(600), expected)
                        self.assertEqual(clock.awake, elapsed)

    def test_holder_of_a_lost_connection_ends_and_the_next_step_gets_the_folder(self) -> None:
        records = [offload.fixed_folder_record(claim_state.ClaimIdentity(name, "episode", "attempt"), "mac", "scope").path
                   for name in ("lost", "next")]
        lost, following = (self.fixed_holder_command("linux", record) for record in records)

        def next_step() -> subprocess.CompletedProcess[str]:
            return subprocess.run(following, cwd=self.root, input="+\n", capture_output=True, text=True,
                                  timeout=TEST_HANG_GUARD_SECS, check=False)

        environment = {**os.environ, offload_folder_record.CALLER_WAIT_ENVIRONMENT: "0.1"}
        with subprocess.Popen(lost, cwd=self.root, env=environment, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as holder:
            assert holder.stdin is not None
            _ = holder.stdin.write("+")
            holder.stdin.flush()
            # The input stays open, as after a lost network.
            try:
                self.assertEqual(holder.wait(timeout=TEST_HANG_GUARD_SECS), 1)
            finally:
                holder.kill()
        fence = (Path.home() / records[0]).with_suffix(".lock")
        with fence.open("r") as remote_work:
            fcntl.flock(remote_work, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = next_step()
            self.assertEqual(refused.returncode, os.EX_TEMPFAIL, refused.stdout + refused.stderr)
            self.assertTrue(refused.stdout.startswith("build_folder_held="), refused.stdout)
            self.assertTrue((Path.home() / records[0]).exists())
        taken = next_step()
        self.assertEqual(taken.returncode, 0, taken.stdout + taken.stderr)
        self.assertEqual(taken.stdout.splitlines()[-1], "build_folder_cleared")
        self.assertFalse(fence.exists())

    def test_caller_sends_signs_of_life_only_to_a_holder_that_reads_them(self) -> None:
        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "signs", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        for confirmation, signs in ((offload_folder_record.TEMP_CONFIRMATION + os.fsencode(self.temp) + b"\n", True),
                                    (offload_folder_record.FOLDER_CONFIRMED_WITH_CALLER_WAIT, True),
                                    (offload_folder_record.FOLDER_CONFIRMED, False)):
            with self.subTest(confirmation=confirmation):
                controller = offload.ProcessController()
                controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                sent = threading.Event()

                class Orders(io.BytesIO):
                    @override
                    def write(self, buffer: Buffer, /) -> int:
                        if bytes(buffer) == offload_folder_record.CALLER_ALIVE:
                            sent.set()
                        return super().write(buffer)

                    @override
                    def close(self) -> None:
                        pass

                orders = Orders()
                read_descriptor, write_descriptor = os.pipe()
                with os.fdopen(read_descriptor, "rb") as replies:
                    with os.fdopen(write_descriptor, "wb") as writer:
                        _ = writer.write(b"build_folder=" + json.dumps(str(self.checkout)).encode() + b"\n" + confirmation)
                    holder = StandInHolder(orders, replies, 1)
                    with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(holder)) as start,
                          mock.patch.object(eligibility, "SERVER_ALIVE_INTERVAL_SECONDS", 0.001),
                          mock.patch.object(copies, "record_remote_holder"),
                          mock.patch.object(copies, "unregister_remote"),
                          mock.patch.object(offload, "caller_signs_of_life", wraps=offload.caller_signs_of_life) as sender,
                          offload.remote_fixed_folder(controller, config, request, eligibility.KnownRepository("hana"))):
                        if signs:
                            self.assertTrue(sent.wait(TEST_HANG_GUARD_SECS))
                        expected = self.temp if confirmation.startswith(offload_folder_record.TEMP_CONFIRMATION) else offload.InheritedRunTemp()
                        self.assertEqual(offload.offload_fixed_folder.get(), offload.HeldOffloadFolder(self.checkout, expected))
                self.assertEqual(sender.called, signs)
                self.assertEqual(orders.getvalue().strip(offload_folder_record.CALLER_ALIVE), b"+")
                command = cast(list[str], start.call_args.args[0])[-1]
                self.assertTrue(command.startswith(
                    f"{offload_folder_record.CALLER_WAIT_ENVIRONMENT}={config.unreachable_wait_s} "), command)

    def test_time_limit_before_the_folder_confirmation_is_a_lost_link(self) -> None:
        config = eligibility.read_config(self.root / "mac_test.conf")
        request = offload.OffloadRequest(self.root, "hana", "silent", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        # A complete wrong line is an answer of the holder, so it is no lost link.
        cases: tuple[tuple[bytes, type[Exception], str], ...] = (
            (b"", offload.MacFolderReceiptUnavailable, "confirmation timed out"),
            (b"build_folder_conf", offload.MacFolderReceiptUnavailable, "confirmation timed out"),
            (b"wrong\n", ValueError, "did not confirm the build folder lease"))
        for confirmation, failure, reason in cases:
            with self.subTest(confirmation=confirmation):
                controller = offload.ProcessController()
                controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                read_descriptor, write_descriptor = os.pipe()
                with os.fdopen(read_descriptor, "rb") as replies:
                    with os.fdopen(write_descriptor, "wb") as writer:
                        _ = writer.write(b"build_folder=" + json.dumps(str(self.checkout)).encode() + b"\n" + confirmation)
                    # The output ended, but the process did not end in the time limit.
                    holder = StandInHolder(io.BytesIO(), replies, subprocess.TimeoutExpired("ssh", 1), 1)
                    with (mock.patch.object(subprocess, "Popen", return_value=nullcontext(holder)),
                          self.assertRaisesRegex(failure, reason),
                          offload.remote_fixed_folder(controller, config, request, eligibility.KnownRepository("hana"))):
                        self.fail("the runner used an unconfirmed folder")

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
            result = offload.fetch_folder(offload.ProcessController(), config, request)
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
        fence = offload_folder_record.retire_fixed_offload_fence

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
              mock.patch.object(offload_folder_record, "retire_fixed_offload_fence", check_fence),
              mock.patch.object(offload_folder_record, "check_fixed_folder_clearance")):
            offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record))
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
from scripts.mac_test import offload_folder_record
def scan(checkout, *, timeout):
    assert 0 < timeout <= 8, timeout
    with checkout.with_suffix(".lock").open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            Path({str(scan)!r}).touch()
            return offload_folder_record.LeftoversEnded()
        raise AssertionError("the cleanup lease is required")
offload_folder_record.scan_fixed_folder_clearance = scan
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
            return offload.LeftoverObservation(offload_folder_record.parse_leftover_check(run.stdout), run.stdout)

        with (mock.patch.object(offload, "read_leftovers", run_settlement),
              mock.patch.object(offload, "mirror_selector_script", return_value=(
                  "select_leftovers() { return 9; }" if native_mac else "select_leftovers() { :; }"))):
            self.assertIsInstance(offload.settle_restarted_mac(
                controller, config, request, eligibility.KnownRepository("hana")), offload_folder_record.LeftoversEnded)
        self.assertTrue(scan.exists())
        self.assertFalse(marker.exists())
        self.assertFalse(record.exists())
        self.assertFalse(record.with_suffix(".lock").exists())

    def test_missing_saved_checkout_has_a_named_clearance_state(self) -> None:
        record = offload_folder_record.SavedOffloadFolder(self.root / "missing.folder")
        with offload_folder_record.hold_saved_folder_names(record) as folder:
            self.assertIsInstance(folder, offload_folder_record.MissingSavedCheckout)
            offload_folder_record.clear_saved_folder(record, folder)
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
            result = offload.fetch_folder(offload.ProcessController(), config, request)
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
            _ = offload.fetch_folder(controller, config, request)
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
                    holder = StandInHolder(io.BytesIO(), output, status, 0)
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
                    holder.kill.assert_called_once_with()
                else:
                    holder.kill.assert_not_called()

    def test_clear_order_without_a_reply_is_a_lost_link(self) -> None:
        config = eligibility.read_config(self.root / "mac_test.conf")
        config = replace(config, connection=replace(config.connection, leftover_timeout_s=0.05))
        request = offload.OffloadRequest(self.root, "hana", "refusal", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        repository = eligibility.KnownRepository("hana")
        initial = ("build_folder=" + json.dumps(str(self.checkout)) + "\nbuild_folder_confirmed\n").encode()
        disconnect = b"client_loop: send disconnect: Broken pipe\n"
        held = b'build_folder_held="an outside process holds the folder"\n'
        clearance = offload.FixedOffloadClearance
        for ordered, silent, reply, status, diagnostic, expected in (
            (clearance.PERMITTED, True, b"", 0, b"", clearance.NO_REPLY),
            (clearance.PERMITTED, False, b"", 255, disconnect, clearance.NO_REPLY),
            (clearance.PERMITTED, False, b"build_folder_cl", 255, disconnect, clearance.NO_REPLY),
            (clearance.LAUNCH_REFUSED, False, b"", 255, disconnect, clearance.NO_REPLY),
            (clearance.PERMITTED, False, b"", 255, b"", clearance.PERMITTED),
            (clearance.PERMITTED, False, b"", 1, disconnect, clearance.PERMITTED),
            (clearance.PERMITTED, False, held, 255, disconnect, clearance.PERMITTED),
            (clearance.PENDING, False, b"", 255, disconnect, clearance.PENDING),
        ):
            with self.subTest(ordered=ordered, silent=silent, reply=reply, status=status, diagnostic=diagnostic):
                controller = offload.ProcessController()
                controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                read_descriptor, write_descriptor = os.pipe()
                with os.fdopen(read_descriptor, "rb") as output, os.fdopen(write_descriptor, "wb") as writer:
                    _ = writer.write(initial + reply)
                    writer.flush()
                    if not silent:
                        writer.close()
                    holder = StandInHolder(io.BytesIO(), output, status)

                    def start(*_arguments: object, stderr: IO[bytes], diagnostic: bytes = diagnostic,
                              holder: StandInHolder = holder, **_options: object
                              ) -> AbstractContextManager[StandInHolder]:
                        _ = stderr.write(diagnostic)
                        return nullcontext(holder)

                    with (mock.patch.object(subprocess, "Popen", side_effect=start),
                          mock.patch.object(copies, "record_remote_holder"),
                          mock.patch.object(copies, "unregister_remote"),
                          offload.remote_fixed_folder(controller, config, request, repository)):
                        controller.fixed_clearance = ordered
                self.assertIs(controller.fixed_clearance, expected)
                self.assertIsInstance(controller.pending, offload.PendingStartOperation)
                self.assertEqual(controller.attempt_evidence.cleanup, "unconfirmed")

    def test_lost_offload_recovers_the_recorded_folder_without_allocating(self) -> None:
        state = Path("state/claim.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = Path.home() / state
        self.assertEqual(offload_folder_record.read_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record)).path, self.checkout)
        self.assertEqual(build_folders.build_folder_state(self.checkout), "kept")
        with self.assertRaises(BlockingIOError):
            with build_folders.fixed_repository_build_folder("hana", machine="mac", unit="other"):
                self.fail("The retained folder accepted a second run.")
        _ = write_config_fixture(self.root / "build_folders.conf", "roots.build=~/other\nroots.build.natedev=~/other\n")
        saved = offload_folder_record.SavedOffloadFolder(record)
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
                    offload_folder_record.clear_fixed_folder_record(saved)
                self.assertTrue(record.exists())
                self.assertEqual(build_folders.copy_keep_file(self.checkout).read_text().strip(), str(record))
                offload_folder_record.clear_fixed_folder_record(saved)
        else:
            offload_folder_record.clear_fixed_folder_record(saved)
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
        self.temp.mkdir(parents=True)
        _ = (self.temp / "interrupted").write_text("unfinished")
        warm = self.checkout / "warm"
        _ = warm.write_text("build output")

        for lock in (self.checkout.with_suffix(".lock"), fence):
            with self.subTest(lock=lock), lock.open("r") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (self.assertRaises(BlockingIOError),
                      mock.patch.object(offload_folder_record, "fixed_folder_selector_script") as selector):
                    _ = mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state)
                selector.assert_not_called()
                self.assertEqual(marker.read_text().strip(), str(record))
                self.assertTrue(record.exists())

        with (mock.patch.object(offload_folder_record, "fixed_folder_selector_script",
                                return_value="select_leftovers() { echo 1; }"),
              self.assertRaises(BlockingIOError)):
            _ = mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state)
        self.assertTrue(fence.exists())
        self.assertTrue(record.exists())
        self.assertTrue(marker.exists())

        # Pause after the old holder opens the fence. Recovery can now retire it.
        opened = threading.Event()
        resume = threading.Event()
        flock = fcntl.flock

        def delayed_lock(lock: IO[str], operation: int) -> None:
            opened.set()
            self.assertTrue(resume.wait(TEST_HANG_GUARD_SECS))
            flock(lock, operation)

        worker = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.addCleanup(resume.set)
        with mock.patch.object(fcntl, "flock", delayed_lock):
            cleanup = worker.submit(offload_folder_record.finish_disconnected_run, self.checkout, record)
            self.assertTrue(opened.wait(TEST_HANG_GUARD_SECS))

        self.assertEqual((self.temp / "interrupted").read_text(), "unfinished")
        with (mock.patch.object(offload_folder_record, "fixed_folder_selector_script", return_value="select_leftovers() { :; }"),
              mock.patch.object(sys, "stdin", io.StringIO("+\n")), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "other", new_state), 0)
        self.assertEqual(output.getvalue().splitlines()[-1], "build_folder_cleared")
        self.assertFalse(record.exists())
        self.assertFalse(fence.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(warm.read_text(), "build output")
        self.assertEqual(list(self.temp.parent.iterdir()), [])
        # Reuse the name so the old descriptor and the current path name different files.
        self.record = record
        with self.run_holder() as (process, _):
            _ = (self.temp / "new").write_text("live")
            resume.set()
            cleanup.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((self.temp / "new").read_text(), "live")
            _ = process.communicate(b"\n", timeout=TEST_HANG_GUARD_SECS)

    def test_linux_clearance_checks_readable_processes(self) -> None:
        self.checkout.mkdir(parents=True)
        proc = self.root / "proc"
        process = proc / "200"
        descriptors = process / "fd"
        fd = descriptors / "4"
        owner = os.getuid()
        read_text = Path.read_text
        read_bytes = Path.read_bytes
        read_dir = Path.iterdir
        read_link = os.readlink
        unresolved = checkout_processes.CHECKOUT_PROCESSES_UNRESOLVED
        skipped_one = "Linux clearance scan skipped 1 processes"
        skipped_none = "Linux clearance scan skipped 0 processes"
        incomplete = "process 200 has an incomplete file inventory"
        for uid, unreadable, error_code, expected, detail in (
            (owner, "fd", errno.EACCES, 0, skipped_one),
            (owner + 1, "fd", errno.EPERM, 0, skipped_one),
            (owner, "status", errno.EPERM, 0, skipped_one),
            (owner + 1, "status", errno.EACCES, 0, skipped_one),
            *((owner, field, code, 0, skipped_one)
              for field in ("stat", "cwd", "link")
              for code in (errno.EACCES, errno.EPERM)),
            (owner, "cwd-in-checkout", 0, 0, skipped_none),
            (owner, "exited-during-fd-list", errno.ESRCH, 0, skipped_one),
            (owner, "exited-during-fd-list", errno.ENOENT, 0, skipped_one),
            (owner, "fd", errno.ESRCH, unresolved, incomplete),
            (owner, "exited-during-cwd", errno.ESRCH, 0, skipped_one),
            (owner, "exited-during-cwd", errno.ENOENT, 0, skipped_one),
            (owner, "cwd", errno.ESRCH, unresolved, incomplete),
            (owner, "cwd", errno.ENOENT, unresolved, incomplete),
            (owner, "link", errno.ENOENT, 0, skipped_none),
            (owner, "exiting-cwd", errno.ENOENT, 0, skipped_one),
            (owner, "link", errno.ESRCH, unresolved, incomplete),
            (owner, "link", errno.EIO, 1, os.strerror(errno.EIO)),
            (owner + 1, "open-file", 0, unresolved, "a process has a checkout file open"),
            (owner, "fd", errno.EIO, 1, os.strerror(errno.EIO)),
            (owner, "cwd", errno.EIO, 1, os.strerror(errno.EIO)),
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
                _ = (process / "status").write_text(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
                in_checkout = unreadable == "cwd-in-checkout"
                cwd = process / "cwd"
                cwd.symlink_to(self.checkout if in_checkout else self.root / "deleted-directory")
                link_reads = 0

                def read_error(path: Path) -> OSError:
                    return OSError(error_code, os.strerror(error_code), path)

                def read(path: Path) -> str:
                    if path.parent == process and path.name == unreadable:
                        raise read_error(path)
                    return read_text(path)

                def read_evidence(path: Path) -> bytes:
                    if path.parent == process and path.name == unreadable:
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
                    if path == cwd and unreadable == "exited-during-cwd":
                        shutil.rmtree(process)
                        raise read_error(path)
                    if path == cwd and unreadable in ("cwd", "exiting-cwd"):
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
                      mock.patch.object(checkout_processes, "PROC_ROOT", proc),
                      redirect_stderr(io.StringIO()) as diagnostics,
                      redirect_stdout(io.StringIO()) as selected):
                    self.assertEqual(checkout_processes.print_checkout_processes(
                        self.checkout, include_open_files=True), expected, diagnostics.getvalue())
                self.assertIn(detail, diagnostics.getvalue())
                self.assertEqual(selected.getvalue(), "200\n" if in_checkout else "")
                if unreadable == "link":
                    # A closed descriptor gets one read and no retry.
                    self.assertEqual(link_reads, 1)

    def test_mac_open_file_scan_skips_name_lookups(self) -> None:
        # Host and port name lookups made the Mac clearance scan pass its time limit.
        script = offload_folder_record.mac_mirror_selector_script(eligibility.KnownRepository("hana"),
                                                    offload_folder_record.RecordedOffloadCheckout(self.checkout),
                                                    include_open_files=True)
        self.assertIn('file_records=$(lsof -n -P -a -u "$uid" -Fpn) || return 1', script)

    def use_direct_mac_scan(self) -> None:
        """Run the short selector scripts with the fixture tools and the real folder descriptors."""
        def capture(command: list[str], *, timeout: float | None = None) -> offload.CommandOutput:
            if timeout is None:
                timeout = eligibility.read_target_settings().number("leftover_timeout_s")
            result = subprocess.run(command, capture_output=True, timeout=timeout, check=False,
                                    pass_fds=build_folders.held_build_folder_descriptors())
            return offload.CommandOutput(result.returncode, result.stdout.decode(errors="replace"),
                                         result.stderr.decode(errors="replace"))

        _ = self.enterContext(mock.patch.object(offload_folder_record, "capture_fixed_folder_scan", capture))

    def test_mac_clearance_uses_kernel_executable_for_open_file_holders(self) -> None:
        self.use_direct_mac_scan()
        _ = self.enterContext(mock.patch.object(offload_folder_record, "HOST_PLATFORM", "darwin"))
        tools = self.root / "selectors"
        indexer = "/System/Library/Frameworks/CoreServices.framework/Support/mdworker_shared"
        normal = "/Users/fixture/.cargo/bin/cargo-nextest"
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")

        def clear_record(record: Path) -> None:
            write_stdlib_tool(tools / "lsof", "raise SystemExit(0)\n")
            write_stdlib_tool(tools / "pgrep", "raise SystemExit(1)\n")
            offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record))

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
                with (mock.patch.object(offload_folder_record, "MacProcessExecutable", return_value=read_executable),
                      mock.patch.object(os, "kill", probe)):
                    if held:
                        with self.assertRaisesRegex(BlockingIOError, "the checkout can still have work"):
                            offload_folder_record.check_fixed_folder_clearance(self.checkout)
                        with self.assertRaisesRegex(BlockingIOError, "the saved attempt can still have work"):
                            _ = offload.recover_idle_fixed_offload_folder(self.checkout, "mac")
                    else:
                        offload_folder_record.check_fixed_folder_clearance(self.checkout)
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
        self.use_direct_mac_scan()
        _ = self.enterContext(mock.patch.object(offload_folder_record, "HOST_PLATFORM", "darwin"))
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
                offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record))

    def test_holder_checks_open_files_before_acknowledging_clearance(self) -> None:
        self.use_direct_mac_scan()
        _ = self.enterContext(mock.patch.object(offload_folder_record, "HOST_PLATFORM", "darwin"))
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
                    offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record))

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
        with mock.patch.object(offload_folder_record, "fixed_folder_selector_script", return_value=selector):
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
        offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(record))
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
        record = offload_folder_record.SavedOffloadFolder(Path.home() / state)
        read_record = offload_folder_record.read_fixed_folder_record
        selector = offload_folder_record.fixed_folder_selector_script

        with ExitStack() as next_run:
            def delayed_read(saved: offload_folder_record.SavedOffloadFolder) -> offload_folder_record.RecordedOffloadCheckout:
                folder = read_record(saved)
                with (mock.patch.object(offload_folder_record, "read_fixed_folder_record", read_record),
                      mock.patch.object(offload_folder_record, "fixed_folder_selector_script", selector)):
                    offload_folder_record.clear_fixed_folder_record(saved)
                checkout = next_run.enter_context(
                    build_folders.fixed_repository_build_folder("hana", machine="mac", unit="next-run"))
                self.assertEqual(checkout, folder.path)
                return folder

            with (mock.patch.object(offload_folder_record, "read_fixed_folder_record", side_effect=delayed_read),
                  mock.patch.object(offload_folder_record, "fixed_folder_selector_script", wraps=selector) as select):
                with self.assertRaises(BlockingIOError):
                    _ = offload.recover_fixed_offload_folder(record, "", recovery=offload.SavedFolderRecovery.CLEAR)
            select.assert_not_called()
            self.assertFalse(record.path.exists())

    def test_offload_recovery_holds_the_folder_through_the_scan(self) -> None:
        state = Path("state/claim.folder")
        with mock.patch.object(sys, "stdin", io.StringIO("+")), redirect_stdout(io.StringIO()):
            self.assertEqual(mac_queue_worker.hold_offload_folder("mac", "hana", "demo", state), 1)
        record = offload_folder_record.SavedOffloadFolder(Path.home() / state)
        existing = set(build_folders.held_build_folder_descriptors())

        def selector(*_args: object, **_kwargs: object) -> str:
            descriptor, = set(build_folders.held_build_folder_descriptors()) - existing
            with self.assertRaises(BlockingIOError):
                offload_folder_record.clear_fixed_folder_record(record)
            self.assertTrue(record.path.exists())
            return f"test -e /dev/fd/{descriptor} || exit 1\nselect_leftovers() {{ :; }}"

        checks = "printf 'leftovers=0\\nrc=0\\n'\n"
        with mock.patch.object(offload_folder_record, "fixed_folder_selector_script", side_effect=selector), redirect_stdout(io.StringIO()) as output:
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

    def test_a_mac_that_is_off_refuses_a_step_with_a_lane(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CONF_DIR": directory}):
            _ = (Path(directory) / "build_targets.conf").write_text("enabled.mac=off\nlanes.mac.hana=1\n")
            self.assertEqual(eligibility.mac_step_eligibility(conf.read("build_targets"), Path(directory), "hana", "nextest"),
                             eligibility.IneligibleMacStep("off"))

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


class OldCopyTargetTest(unittest.TestCase):
    def test_an_old_copy_call_with_target_and_no_assignment_runs_on_the_mac_and_says_target_is_ignored(self) -> None:
        # A verify copy made before L2602 part a sends --target; the target does not pick the machine.
        repo = str(Path(__file__).resolve().parents[2])
        words = ["run", "--repo-root", repo, "--call-id", "call", "--settings", "", "--target", "natedev"]
        arguments = offload.parser().parse_args(words, namespace=offload.CliArguments())
        errors = io.StringIO()
        with redirect_stderr(errors):
            request = offload.request_from_arguments(arguments)
        self.assertEqual(request.target, "mac")
        self.assertEqual(errors.getvalue(),
                         "offload.py: --target natedev is ignored; the queue's assignment names the machine\n")


if __name__ == "__main__":
    _ = unittest.main()

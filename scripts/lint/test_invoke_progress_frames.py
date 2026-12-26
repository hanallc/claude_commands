"""Keep Cargo frames in the capture log, stream readable output and keep each log in the folder of the run."""
from __future__ import annotations

import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import tempfile
import time
from typing import override
import unittest

from scripts.lib import build_folders, process_supervisor
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import config_environment

INVOKE = Path(__file__).with_name("invoke.sh")
CARGO = """#!/usr/bin/env bash
echo 'Compiling a'
echo $ > "$TEST_READY"
read -r _ < "$TEST_RELEASE"
"""
MKTEMP = """#!/usr/bin/env bash
path=$("$TEST_MKTEMP" "$@") || exit
printf '%s\\n' "$path" >> "$TEST_MKTEMP_PATHS"
printf '%s\\n' "$path"
"""
# A caller of invoke.sh has this form. The stand-in recorder reads the held log.
CALLER = """set -euo pipefail
source "$1"
trap lint_remove_run_folder EXIT
buildlog_step_compiles() { return 1; }
buildlog_read_context() { :; }
buildlog_memory_python() { :; }
buildlog_write_step() { cp -- "$5" "$TEST_RECORDED"; }
sweep_after_step() { :; }
run_step_attempt cargo x
"""


class InvokeProgressFramesTests(unittest.TestCase):
    def test_cargo_frames_stay_in_the_log_and_preserve_the_command_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cargo = root / "cargo"
            _ = cargo.write_text("#!/usr/bin/env bash\nprintf '\\rBuilding [=>] 1/4: a\\r\\033[K   Compiling a\\nlast line'\nexit 23\n")
            cargo.chmod(0o700)
            config = root / "lint_config.sh"
            _ = config.write_text("lint_config_enabled() { return 0; }\nlint_config_skip_notice() { :; }\n")
            environment = {key: value for key, value in os.environ.items() if not key.startswith("BUILDLOG_")}
            environment.update(HOME=str(root), TMPDIR=str(root), BUILDLOG_OFF="1", LINT_CONFIG_READER=str(config),
                               BUILD_HOLD_DIR=str(root / "holders"))
            command = '''source "$1"
buildlog_step_compiles() { return 1; }
buildlog_end() { cp -- "$2" "$saved_log"; }
sweep_after_step() { :; }
saved_log=$3
run_step_attempt "$2"
'''
            result = subprocess.run(["bash", "-c", command, "frames", str(Path(__file__).with_name("invoke.sh")),
                str(cargo), str(root / "saved.log")], env=environment, text=True, capture_output=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertIn("   Compiling a\nlast line\n", result.stdout)
            self.assertNotIn("Building", result.stdout)
            self.assertNotIn("\r", result.stdout)
            self.assertIn(b"\rBuilding [=>] 1/4: a\r", (root / "saved.log").read_bytes())


class InvokeRunFolderTests(unittest.TestCase):
    root: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = self.root / "bin"
        tools.mkdir()
        for name, text in (("cargo", CARGO), ("mktemp", MKTEMP)):
            _ = (tools / name).write_text(text)
            (tools / name).chmod(0o700)
        (self.root / "home").mkdir()
        for name in ("ready", "release"):
            os.mkfifo(self.root / name)
        config = self.root / "lint_config.sh"
        _ = config.write_text("lint_config_enabled() { return 0; }\nlint_config_skip_notice() { :; }\n")
        real_mktemp = shutil.which("mktemp")
        assert real_mktemp is not None
        self.environment = {
            **verify_test_environment(), **config_environment(self.root / "config"), "HOME": str(self.root / "home"),
            # No test reaches the live admission service.
            "ADMISSION_SOCKET": str(self.root / "unused.sock"),
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "LINT_INVOKE_SOURCED": "", "LINT_CONFIG_READER": str(config),
            "BUILD_HOLD_DIR": str(self.root / "holders"), "BUILDLOG_OFF": "", "BUILDLOG_SCOPE": "0",
            "TEST_READY": str(self.root / "ready"), "TEST_RELEASE": str(self.root / "release"),
            "TEST_RECORDED": str(self.root / "recorded.log"), "TEST_MKTEMP": real_mktemp,
            "TEST_MKTEMP_PATHS": str(self.root / "mktemp-paths"),
        }
        for name in ("TMPDIR", "CARGO_TARGET_DIR"):
            _ = self.environment.pop(name, None)

    def files(self) -> set[Path]:
        """List each file outside the home folder, which holds the interpreter cache and the build records."""
        home = self.root / "home"
        return {path for path in self.root.rglob("*") if not path.is_dir() and not path.is_relative_to(home)}

    def start(self, cwd: Path | None = None, **environment: str) -> process_supervisor.ManagedProcess[str]:
        """Start a step and return while its stand-in Cargo waits and the log of the step exists."""
        process = self.enterContext(process_supervisor.launch(
            ["bash", "-c", CALLER, "run-folder", str(INVOKE)], cwd=cwd or self.root,
            env={**self.environment, **environment}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
        # A read-write open does not wait for the writer.
        ready = os.open(self.root / "ready", os.O_RDWR)
        self.addCleanup(os.close, ready)
        readable, _, _ = select.select([ready], [], [], TEST_HANG_GUARD_SECS)
        self.assertTrue(readable, "the stand-in Cargo did not start")
        _ = os.read(ready, 64)
        # The shell starts Cargo and the program that makes the log at the same time.
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while not any(path.name.startswith("lint_invoke.") for path in self.files()):
            self.assertLess(time.monotonic(), deadline, "the step made no log")
            time.sleep(0.01)
        return process

    def kill(self, process: process_supervisor.ManagedProcess[str]) -> str:
        """Stop the whole group, so no shell code runs after the signal."""
        process.send_group_signal(signal.SIGKILL)
        output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        return output

    def finish(self, process: process_supervisor.ManagedProcess[str]) -> str:
        release = os.open(self.root / "release", os.O_RDWR)
        self.addCleanup(os.close, release)
        _ = os.write(release, b"go\n")
        output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        return output

    def check_killed_step(self, parent: Path, cwd: Path | None = None, **environment: str) -> None:
        before = self.files()
        output = self.kill(self.start(cwd, **environment))
        folder = parent / "lint-run"
        # The lock and the owner record of a claimed folder are beside the folder.
        claim = {folder.with_suffix(".lock"), build_folders.lease_path(folder)}
        made = self.files() - before - claim
        self.assertTrue([path for path in made if path.name.startswith("lint_invoke.")], output)
        self.assertEqual([path for path in made if not path.is_relative_to(folder)], [], output)

    def test_a_killed_step_leaves_its_logs_in_the_run_folder_below_tmpdir(self) -> None:
        parent = self.root / "run"
        parent.mkdir()
        self.check_killed_step(parent, TMPDIR=str(parent))

    def test_a_killed_step_without_tmpdir_leaves_its_logs_in_the_cargo_target_folder(self) -> None:
        target = self.root / "mirror/target"
        self.check_killed_step(target, CARGO_TARGET_DIR=str(target))

    def test_a_killed_step_with_no_parent_leaves_its_logs_in_the_target_folder_of_the_checkout(self) -> None:
        checkout = self.root / "checkout"
        member = checkout / "crates/member"
        member.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "--quiet", str(checkout)], env=self.environment, check=True,
                           timeout=TEST_HANG_GUARD_SECS)
        self.check_killed_step(checkout / "target", cwd=member)
        self.assertEqual(list(member.iterdir()), [])

    def test_the_next_run_removes_the_folder_of_a_killed_run(self) -> None:
        parent = self.root / "run"
        parent.mkdir()
        _ = self.kill(self.start(TMPDIR=str(parent)))
        old = self.files()
        process = self.start(TMPDIR=str(parent))
        self.assertEqual([path.name for path in parent.iterdir() if path.is_dir()], ["lint-run"])
        self.assertEqual([path for path in old & self.files() if path.name.startswith("lint_invoke.")], [])
        _ = self.finish(process)

    def test_the_run_folder_is_gone_after_a_normal_end(self) -> None:
        parent = self.root / "run"
        parent.mkdir()
        process = self.start(TMPDIR=str(parent))
        self.assertEqual([path.name for path in parent.iterdir() if path.is_dir()], ["lint-run"])
        output = self.finish(process)
        self.assertEqual(process.returncode, 0, output)
        self.assertEqual((self.root / "recorded.log").read_text(), "Compiling a\n", output)
        self.assertEqual(list(parent.iterdir()), [], output)

    def test_the_run_folder_is_gone_after_a_term_signal(self) -> None:
        parent = self.root / "run"
        parent.mkdir()
        process = self.start(TMPDIR=str(parent))
        self.assertEqual([path.name for path in parent.iterdir() if path.is_dir()], ["lint-run"])
        # A stopped run sends the signal to its whole group.
        process.send_group_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertNotEqual(process.returncode, 0, output)
        self.assertEqual(list(parent.iterdir()), [], output)

    def test_a_failed_removal_of_the_run_folder_keeps_the_status_of_the_step(self) -> None:
        command = """set -euo pipefail
source "$1"
trap lint_remove_run_folder EXIT
LINT_RUN_DIR=$2
exit 23
"""
        result = subprocess.run(
            ["bash", "-c", command, "run-folder", str(INVOKE), str(self.root / "not-claimed")], cwd=self.root,
            env=self.environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)

    def test_a_refused_claim_stops_the_step_with_one_line(self) -> None:
        blocked = self.root / "blocked"
        _ = blocked.write_text("not a folder\n")
        target = blocked / "target"
        result = subprocess.run(
            ["bash", "-c", CALLER, "run-folder", str(INVOKE)], cwd=self.root,
            env={**self.environment, "CARGO_TARGET_DIR": str(target)}, capture_output=True, text=True, check=False,
            timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.splitlines()[-1],
                         f"lint: cannot make the folder of the run in {target}; step refused")

    def test_each_temporary_file_of_a_step_has_a_path_in_the_run_folder(self) -> None:
        parent = self.root / "run"
        parent.mkdir()
        command = """set -euo pipefail
source "$1"
trap lint_remove_run_folder EXIT
build_hold_applies() { return 0; }
build_hold_nothing_held() { return 1; }
buildlog_memory_python() { :; }
lint_run_folder
build_hold_wait_local
OSTYPE=linux-gnu buildlog_wait_for_memory cargo build
"""
        result = subprocess.run(["bash", "-c", command, "run-folder", str(INVOKE)], cwd=self.root,
                                env={**self.environment, "TMPDIR": str(parent)}, capture_output=True, text=True,
                                check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [Path(line) for line in (self.root / "mktemp-paths").read_text().splitlines()]
        self.assertCountEqual([path.name.split(".")[0] for path in paths], ["hold-check", "grant"], result.stderr)
        self.assertEqual({path.parent for path in paths}, {parent / "lint-run"})

    def test_invoke_gives_its_logs_no_default_folder(self) -> None:
        text = INVOKE.read_text()
        for name in ('.peak"', '.log"', '.width"'):
            lines = [line.strip() for line in text.splitlines() if "$RANDOM" in line and line.endswith(name)]
            self.assertTrue(lines, name)
            self.assertEqual([line for line in lines if '="$LINT_RUN_DIR/' not in line], [], name)

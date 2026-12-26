"""Gate checkpoint contracts."""
from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from textwrap import dedent
from typing import cast
from unittest import mock
import ast
import errno
import importlib.util
import io
import json
import os
import py_compile
import re
import select
import subprocess
import sys
import tempfile
import time
import traceback
import unittest

from scripts.build_hold import build_hold
from scripts.build_queue import (
    admission_client, admission_records, admission_wire, execution_identity, first_step, placement, queue_place,
)
from scripts.build_queue.placement_test_support import gate_names
from scripts.build_targets import mac_linux
from scripts.buildlog import treekey
from scripts.buildlog.store import host_name
from scripts.copies import caller_env, copies
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import (
    build_folders, conf, folder_publication, removal_approval, removal_guard, scratch, session_folder,
    testing_folders, waits,
)
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.build_steps import (
    GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS, gate_job_for_command,
)
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import short_socket_address_examples
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import gate, staff
from scripts.production.gate_handoff_test_support import GATE_EVENTS, record_gate_event
from scripts.production.gate_modules import FAST_TRACK_IMPORTS, GateRefused, discover_test_modules
from scripts.production.gate_test_support import prepared_gate_main
from scripts.production.staff_test_support import isolated_staff_file
from scripts.production.test_gate_default_placement import CHECKOUT_SETTINGS, placed


def literal_config_key(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = literal_config_key(node.left), literal_config_key(node.right)
        if left and right:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                if part.conversion != -1 or part.format_spec is not None:
                    return ""
                part = part.value
            text = literal_config_key(part)
            if not text:
                return ""
            parts.append(text)
        return "".join(parts)
    return ""


# Split the search strings so this test does not match its own declarations.
_OLD_MEMORY_ROOT = "/dev/" + "shm"


_OLD_GATE_KEY = "roots." + "gate"


_OLD_ROOT_READER = "configured_" + "gate_root"


def old_root_references(checkout: Path) -> list[tuple[str, str]]:
    memory, gate_key, root_reader = _OLD_MEMORY_ROOT, _OLD_GATE_KEY, _OLD_ROOT_READER
    root_prefix, gate_name = gate_key.split(".")
    computed_gate_key = re.compile(
        rf'([\'\"]){root_prefix}\.\{{(\w+)\}}\1[^\n]*\n\s*for \2 in \([^\n]*([\'\"]){gate_name}\3')
    # The first nonempty literal starts with a key prefix, the full key or an escape for the first letter.
    prefixes = "|".join(re.escape(gate_key[:end]) for end in range(1, len(gate_key)))
    first = ord(gate_key[0])
    escaped_first = rf"\\(?:{first:o}|[xuU]0*{first:x}|N\{{)"
    join = r"""(?:\s|\)|\\\n|#[^\n]*\n)*(?:\+|[a-zA-Z]{0,2}["']|})"""
    key_start = re.compile(
        rf"""["'](?:\\\n)*(?:{re.escape(gate_key)}|{escaped_first}|(?:{prefixes})(?:\{{|\\|["']{join}))""")
    excluded = {".git", "__pycache__", "docs", "node_modules", "target", "test-runs", "typecheck-venv"}
    # The /tune order record names each tuned key with its order number. It reads no root.
    order_record = Path("config/settings-orders.json")
    source_suffixes = {".bash", ".conf", ".js", ".json", ".mjs", ".nix", ".py", ".rs", ".sh", ".toml",
                       ".ts", ".yaml", ".yml", ".zsh"}
    found: list[tuple[str, str]] = []
    readers = {"value", "text", "number", "whole", "whole_upper_bound", "words", "origin", "values"}
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--deduplicate", "-z"], cwd=checkout,
        check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS,
    )
    for name in os.fsdecode(tracked.stdout).split("\0"):
        if not name:
            continue
        relative = Path(name)
        if excluded.intersection(relative.parts[:-1]):
            continue
        path = checkout / relative
        is_source = (path.suffix in source_suffixes or relative.parts[0] == "config"
                     or not path.suffix and os.access(path, os.X_OK))
        if not is_source or relative == order_record or path.is_symlink() or not path.is_file():
            continue
        source = path.read_text(errors="replace")
        for line in source.splitlines():
            if memory in line or gate_key in line or root_reader in line:
                found.append((relative.as_posix(), line.strip()))
        for match in computed_gate_key.finditer(source):
            found.append((relative.as_posix(), " ".join(match.group().split())))
        if path.suffix == ".py" and root_prefix in source and gate_name in source and key_start.search(source):
            lines = source.splitlines()
            for call in ast.walk(ast.parse(source, filename=str(path))):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or call.func.attr not in readers:
                    continue
                keys = (call.args if call.func.attr == "values" else call.args[:1])
                keys = [*keys, *(argument.value for argument in call.keywords if argument.arg == "key")]
                for key in keys:
                    value = literal_config_key(key)
                    if (value == gate_key or value.startswith(gate_key + ".")) and gate_key not in lines[key.lineno - 1]:
                        found.append((relative.as_posix(), ast.unparse(key)))
    return found


class GateFolderGuardTests(unittest.TestCase):
    def test_failed_module_rmdir_keeps_the_stage_and_the_original_failure(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        parent = root / "build"
        parent.mkdir()
        recovery = gate.GateRecovery(root / "run.json", str(root), os.getpid(), "fixture")
        rmdir = os.rmdir
        stages: list[Path] = []

        def write_after_listing(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *,
                                dir_fd: int | None = None) -> None:
            name = os.fsdecode(path)
            if name.startswith(".removing-") and not stages:
                stages.append(suite / name)
                # The writer still has the module directory as its working directory.
                assert writer.stdin is not None
                _ = writer.stdin.write(b"x")
                self.assertEqual(writer.communicate(timeout=TEST_HANG_GUARD_SECS), (b"", b""))
                self.assertEqual(writer.returncode, 0)
            rmdir(path, dir_fd=dir_fd)

        with (build_folders.use_build_root(parent), redirect_stderr(io.StringIO()) as errors,
              self.assertRaisesRegex(GateRefused, "original failure"),
              gate.gate_temporary(recovery, "g", parent) as suite):
            request = build_folders.BuildFolderSpec(kind="tool", parent=suite, purpose="m0001", suffix_length=0)
            with (mock.patch.object(os, "rmdir", side_effect=write_after_listing),
                  gate.module_folder(recovery, request) as module):
                writer = self.enterContext(launch(
                    [sys.executable, "-IS", "-c", "import os; os.read(0, 1); open('late', 'w').close()"],
                    cwd=module, stdin=subprocess.PIPE))
                raise GateRefused("original failure")
        self.assertEqual(len(stages), 1, errors.getvalue())
        self.assertIn(str(stages[0]), errors.getvalue())
        self.assertIn(os.strerror(errno.ENOTEMPTY), errors.getvalue())
        self.assertTrue((stages[0] / "late").exists())
        with build_folders.use_build_root(parent):
            build_folders.sweep_temporary_build_folders(suite)
        self.assertFalse(stages[0].exists())

    def test_startup_and_stop_failures_keep_the_module_and_suite(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        parent = root / "build"
        parent.mkdir()
        recovery = gate.GateRecovery(root / "run.json", str(root), os.getpid(), "fixture")
        token = gate.ACTIVE_GATE_RECOVERY.set(recovery)
        self.addCleanup(gate.ACTIVE_GATE_RECOVERY.reset, token)
        with (build_folders.use_build_root(parent), redirect_stderr(io.StringIO()),
              gate.gate_temporary(recovery, "g", parent) as suite):
            request = build_folders.BuildFolderSpec(kind="tool", parent=suite, purpose="m0001", suffix_length=0)
            with (gate.module_folder(recovery, request) as module,
                  mock.patch.object(gate, "python_shim", return_value=Path(sys.executable)),
                  mock.patch.object(subprocess, "Popen", return_value=mock.Mock(pid=12345)),
                  mock.patch.object(recovery, "add_group", side_effect=OSError("save failed")) as save,
                  mock.patch.object(gate, "stop_gate_jobs", side_effect=GateRefused("stop failed")) as stop,
                  self.assertRaisesRegex(GateRefused, "stop failed")):
                _ = gate.start_gate_job("hooks", Path("test_fixture.py"), (), root, {}, module / "output.log")
        save.assert_called_once_with(12345)
        stop.assert_called_once()
        self.assertEqual(recovery.unsettled_modules, {module})
        self.assertEqual(recovery.retained_module_parents, {suite})
        self.assertTrue((module / "output.log").is_file())

    def test_retained_fixtures_under_both_parent_names_are_reported(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        current = gate.gate_test_parent(root / "mg-current") / "fixture"
        old = root / "mg-old" / gate.OLD_GATE_TEST_PARENT_NAME / "fixture"
        for folder in (current, old):
            folder.mkdir(parents=True)
            folder.with_name("link").symlink_to(folder, target_is_directory=True)

        with redirect_stderr(io.StringIO()) as report:
            gate.report_retained_gate_test_folders(root)

        self.assertEqual(report.getvalue().splitlines(), [
            f"kept for a manual removal list: {folder} (gate, an earlier test fixture created this folder)"
            for folder in (current, old)
        ])
        self.assertTrue(current.is_dir())
        self.assertTrue(old.is_dir())

    def test_gate_makes_the_test_runs_parent_again_after_a_prune(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        build = root / "build"
        checkout = build / "claude/verify/2"
        guest_checkout = build / "claude/guest/2"
        checkout.mkdir(parents=True)
        guest_checkout.mkdir(parents=True)
        parent = build / "test-runs/claude/verify/2"
        guest_parent = build / "test-runs/claude/guest/2"
        parents = {parent, guest_parent}
        mkdir = os.mkdir
        pruned: set[Path] = set()

        def mkdir_during_prune(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                               mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            target = Path(os.fsdecode(path))
            if target in parents and target not in pruned and target.parent.is_dir():
                target.parent.rmdir()
                pruned.add(target)
            mkdir(path, mode, dir_fd=dir_fd)

        with (build_folders.use_build_root(build),
              mock.patch.object(build_folders, "configured_target_gate_root", return_value=build),
              mock.patch.object(os, "mkdir", side_effect=mkdir_during_prune)):
            self.assertEqual(gate.gate_suite_parent(checkout, gate.CHECKOUT_TEST_RUNS), parent)
            self.assertEqual(mac_linux.prepare_guest_gate_parent(guest_checkout, root / "home"), guest_parent)
        self.assertEqual(pruned, parents)
        self.assertTrue(parent.is_dir())
        self.assertTrue(guest_parent.is_dir())

    def test_gate_test_folders_are_outside_git_working_trees(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        build = root / "build"
        guest_build = root / "guest/build"
        scratch = root / "scratch"
        scratch.mkdir()
        copy = build / "claude/verify/1"
        worktree = root / "worktree"
        worktree_output = build / "claude/verify/deadbeef"
        main = root / "main"
        main_output = build / "claude/main"
        unmodeled = root / "checkout"
        guest = guest_build / "claude/verify/2"
        for checkout in (copy, worktree, main, unmodeled, guest):
            checkout.mkdir(parents=True)
            _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        for checkout, output in ((worktree, worktree_output), (main, main_output)):
            output.mkdir(parents=True)
            (checkout / "target").symlink_to(output, target_is_directory=True)
        guest_home = guest / "target/mac-linux/home"
        guest_home.mkdir(parents=True)
        cases = (
            (copy, build, root, scratch, build / "test-runs/claude/verify/1"),
            (worktree, build, root, scratch, build / "test-runs/claude/verify/deadbeef"),
            (main, build, root, scratch, build / "test-runs/claude/main"),
            (unmodeled, build, root, scratch, scratch / "gate-test-runs"),
            (guest, guest_build, guest_home, guest_home.parent, guest_build / "test-runs/claude/verify/2"),
        )
        for checkout, build_root, home, temporary, expected in cases:
            with (self.subTest(checkout=checkout), build_folders.use_build_root(build_root),
                  mock.patch.dict(os.environ, {"HOME": str(home), "TMPDIR": str(temporary),
                                               build_folders.TEST_RUN_FOLDER_ENV: ""})):
                parent = gate.gate_suite_parent(checkout, gate.CHECKOUT_TEST_RUNS)
                self.assertEqual(parent, expected)
                request = build_folders.GateSuiteFolder("g-", build_folders.ExplicitBuildParent(parent))
                with build_folders.temporary_build_folder(request) as folder:
                    inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=folder,
                                            capture_output=True, text=True, check=False)
                    self.assertEqual(inside.returncode, 128, inside.stdout + inside.stderr)
                    self.assertIn("not a git repository", inside.stderr)
        with (build_folders.use_build_root(build),
              mock.patch.dict(os.environ, {"TMPDIR": str(unmodeled), build_folders.TEST_RUN_FOLDER_ENV: ""})):
            with self.assertRaisesRegex(GateRefused, "inside a Git checkout"):
                _ = gate.gate_suite_parent(unmodeled, gate.CHECKOUT_TEST_RUNS)
        self.assertFalse((unmodeled / "gate-test-runs").exists())
        # The AWS gate box names its memory root; the checkout guard still applies.
        self.assertEqual(gate.gate_suite_parent(unmodeled, gate.GateBoxParent(scratch)), scratch)
        with self.assertRaisesRegex(GateRefused, "inside a Git checkout"):
            _ = gate.gate_suite_parent(unmodeled, gate.GateBoxParent(unmodeled))

    def test_direct_cleanup_preserves_an_inherited_gate_folder_and_record(self) -> None:
        from scripts.lint.memory_test_support import config_environment, write_config_fixture

        private = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = private / "case"
        home = private / "home"
        home.mkdir()
        config = private / "config"
        environment = config_environment(config)
        _ = write_config_fixture(config / "build_folders.conf", "".join(
            f"roots.{key}={home / key}\n"
            for key in ("system", "scratch", "copies", "workspace", "session", "session.natedev")
        ))
        environment.update({"HOME": str(home), session_folder.ROOT_ENV: str(home / "session"),
                            session_folder.FORMER_ROOT_ENV: str(home / "former-session")})
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        _ = os.environ.pop("GUEST_REMOVAL_ROOT", None)
        _ = os.environ.pop("GUEST_REMOVAL_IDENTITY", None)
        guest_root = ContextVar("guest_removal_root", default=build_folders.NoGuestRemovalRoot.UNSET)
        _ = self.enterContext(mock.patch.object(folder_publication, "guest_removal_root", guest_root))
        build = root / "build"
        cases = (
            (root / "unmodeled", root / "gate-test-runs", root / "test-runs"),
            (build / "claude/verify/1", build / "test-runs/claude/verify/1",
             build / "claude/verify/1/target/test-runs"),
        )
        for checkout, gate_parent, direct_parent in cases:
            with (self.subTest(checkout=checkout), build_folders.use_build_root(build),
                  mock.patch.dict(os.environ, {"TMPDIR": str(root), testing_folders.RUN_FOLDER_ENV: ""})):
                checkout.mkdir(parents=True)
                parent = gate.gate_suite_parent(checkout, gate.CHECKOUT_TEST_RUNS)
                request = build_folders.GateSuiteFolder("g-", build_folders.ExplicitBuildParent(parent))
                with (gate.private_gate_recovery(checkout, parent) as recovery,
                      build_folders.temporary_build_folder(request, keep_on_exit=lambda: True) as retained):
                    recovery.folders.append(str(retained))
                record = recovery.path.read_bytes()
                self.assertEqual(build_folders.build_folder_state(retained), "free")

                direct_parent.mkdir(parents=True, exist_ok=True)
                stale_request = build_folders.UniqueBuildFolder("r", build_folders.ExplicitBuildParent(direct_parent))
                with build_folders.temporary_build_folder(stale_request, keep_on_exit=lambda: True) as stale:
                    pass

                with testing_folders.test_run_folder(parent) as outer:
                    self.assertEqual(os.environ["TMPDIR"], str(outer))
                    self.assertEqual(os.environ[testing_folders.RUN_FOLDER_ENV], str(outer))
                    if not checkout.is_relative_to(build):
                        self.assertFalse(build_folders.remove_build_folder(stale, wait=False))
                    direct = testing_folders.prepare_test_runs_parent(checkout)
                    self.assertTrue(retained.is_dir())
                    self.assertEqual(recovery.path.read_bytes(), record)
                    self.assertFalse(stale.exists())
                    self.assertEqual(direct, direct_parent)
                    self.assertEqual(parent, gate_parent)
                    self.assertEqual(gate.gate_suite_parent(checkout, gate.CHECKOUT_TEST_RUNS), gate_parent)
                with testing_folders.test_run_folder(direct):
                    self.assertEqual(gate.gate_suite_parent(checkout, gate.CHECKOUT_TEST_RUNS), gate_parent)

    def test_gate_module_folders_leave_room_for_unix_sockets(self) -> None:
        config = Path(__file__).resolve().parents[2] / "config"
        guest_copy = Path("/home/guest/build/claude/01234567-89ab-4def-8123-456789abcdef/1")
        guest_home = guest_copy / "target/mac-linux/home"
        cases = (
            (guest_home, Path("/home/guest/build/test-runs/claude/01234567-89ab-4def-8123-456789abcdef/1")),
            (Path("/home/gate-trial"), Path("/tmp/gate-test-runs")),
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config), "HOME": "/home/original", "TMPDIR": "/tmp"}):
            expected = short_socket_address_examples()
            for home, parent in cases:
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    self.assertEqual(short_socket_address_examples(), expected)
                    for module in (parent / "g-abcdefgh/m0001", parent / "nested/t-abcdefgh/m0001"):
                        with (self.subTest(home=home, module=module),
                              mock.patch.dict(os.environ, {"TMPDIR": str(module)})):
                            self.assertEqual(short_socket_address_examples(), expected)
            longest = max(len(os.fsencode(address)) + 1 for address in expected)
            self.assertLess(longest, 104)

    def test_only_gate_storage_and_guest_isolation_name_the_old_roots(self) -> None:
        memory, gate_key, root_reader = _OLD_MEMORY_ROOT, _OLD_GATE_KEY, _OLD_ROOT_READER
        checkout = Path(__file__).resolve().parents[2]
        gate_storage = {
            ("config/build_folders.conf", f"{gate_key}={memory}"),
            ("scripts/lib/build_folders.py", f"def {root_reader}() -> Path:"),
            ("scripts/lib/build_folders.py", f'return Path(folder_publication.folder_settings().text("{gate_key}"))'),
            ("scripts/disks/cleanup_old_folders.py",
             f'text = conf.read_or_repository("build_folders").value("{gate_key}", str, default="")'),
        }
        guest_key = f"{gate_key}.mac-linux"
        folder_settings = conf.settings((checkout / "config/build_folders.conf").read_text(encoding="utf-8"))
        guest_parent = {
            ("config/build_folders.conf", f"{guest_key}={folder_settings[guest_key].value}"),
            ("scripts/lib/build_folders.py",
             'f"' + gate_key + '.{target}", Path, recover_invalid=False, host_override=conf.HostOverride.IGNORED)'),
            ("scripts/lib/build_folders.py",
             'if "' + gate_key + '.mac-linux" not in settings.keys():'),
            ("scripts/lib/test_build_folders.py",
             '_ = write_config_fixture(config, f"' + gate_key + '.mac-linux={gate}\\n")'),
        }
        # Keep these mounts for sandbox isolation.
        guest_isolation = {
            ("scripts/lib/test_container.py", f'_PRIVATE_TEMP_PATHS = ("/tmp", "/var/tmp", "{memory}")'),
            ("scripts/build_targets/mac_linux.py",
             f"'--proc', '/proc', '--bind', str(tmp), str(TEMP), '--tmpfs', '{memory}',"),
            ("scripts/direct/closed_copy.py",
             f'binds = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "{memory}", "--tmpfs", "/tmp",'),
            ("scripts/build_targets/test_mac_linux.py",
             f"'--proc', '/proc', '--bind', os.environ['TMPDIR'], '/tmp', '--tmpfs', '{memory}',"),
            ("scripts/build_targets/test_mac_linux.py",
             f"assert os.stat('{memory}').st_dev != shm_device, 'The suite {memory} must have its own file system.'"),
            ("scripts/build_targets/test_mac_linux.py",
             f"Path('{memory}/suite-output').write_text('shared memory output')"),
            ("scripts/build_targets/test_mac_linux.py", f"str(os.stat('{memory}').st_dev),"),
        }
        # Keep this mount for the removal sandbox.
        removal_isolation = {
            ("scripts/lint/test_removal_bwrap.py",
             f"# Restore the fixture when the private /dev hides a fixture under {memory}."),
            ("scripts/lib/removal_bwrap_test_support.py",
             f'LINUX_PRIVATE_PATHS = tuple(Path(name) for name in ("/home", "/tmp", "/build", "/session", "{memory}", "/var/tmp"))'),
        }
        cleanup_fixtures = {
            ("scripts/disks/test_cleanup_old_folders.py",
             r'f"roots.build={self.build}\n' + gate_key
             + r'={self.gate}\n# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n"'),
        }
        # List 542 tip B removes these fixture lines with the key.
        main_fixtures = {
            ("scripts/lint/test_memory_test_support.py",
             r'_ = path.write_bytes(b"roots.build=/build\nroots.build.natedev=/build/other\n' + gate_key
             + r'=/tmp/fixture\n")'),
            ("scripts/lint/test_memory_test_support.py",
             r'f"roots.build={root}/build\nroots.build.natedev={root}/build\n' + gate_key + r'=/tmp/fixture\n",'),
            ("scripts/lib/conf_fixture.py", f'"{gate_key}={memory}' + r'\n"'),
            ("scripts/aws_target/test_cloud_gate.py",
             "_ = write_config_fixture(conf.path('build_folders'), f'" + gate_key + r"={gate_jobs}\n')"),
            ("scripts/aws_target/test_cloud_gate.py",
             "_ = write_config_fixture(self.repo / 'config/build_folders.conf', f'" + gate_key + r"={gate_jobs}\n')"),
        }
        # Keep these lines: they name the memory root as a temporary root, not as a gate root.
        memory_mentions = {
            ("scripts/lint/memory_test_support.py",
             'temporary_roots = {Path(path).resolve() for path in (tempfile.gettempdir(), "/tmp", "/var/tmp", "'
             + memory + '")}'),
            ("scripts/lint/test_sweep.py",
             "# Each subtest removes its folder at its end. Kept, the fallocate files of all subtests fill "
             + memory + "."),
            ("scripts/production/test_gate_default_placement.py", "MEMORY_ROOT = '" + memory + "'"),
            # List 2673: the scratch sweep lists idle hand folders in the memory root.
            ("scripts/lint/tmp_sweep.py", 'MEMORY_ROOT = "' + memory + '"'),
            # List 6148: a Mac run can return files to the memory root, but not to a device path.
            ("scripts/mac_test/named_paths.py",
             'return any(path.is_relative_to(root) for root in ("/dev", "/proc", "/sys")) and not path.is_relative_to("'
             + memory + '")'),
            # List 780: a fixture finds each use of a left-out file by its access time, which this folder records.
            ("scripts/lib/helper_tree_test_support.py", 'TRAP_ROOT = Path("' + memory + '")'),
        }
        # bob, List 542 choice c: the AWS gate box keeps its suites in memory until nate answers.
        aws_box = {
            ("scripts/aws_target/gate_box.py",
             f"suite_location = gate_runner.GateBoxParent(build_folders.{root_reader}())"),
            # List 6634: a Cargo test run keeps its temporary files in memory.
            ("scripts/aws_target/cargo_box.py", f"memory_root = build_folders.{root_reader}()"),
            ("scripts/aws_target/test_cargo_box.py", "MEMORY_ROOT = '" + memory + "'"),
            ("scripts/aws_target/test_gate_box.py",
             r"'from pathlib import Path\ndef " + root_reader + r'(): return Path("/fixture/gate-root")\n' + "')"),
            ("scripts/aws_target/test_aws_trial.py",
             r"""f'roots.system={root}\nroots.build={root / "build"}\n""" + gate_key + r"""={root / "gate"}\n'"""),
        }
        # List 806: the test reads the shared memory files of test Chrome; it names no gate root.
        chrome_mentions = {("scripts/review_links/test_browser_test_support.py", 'DEV_SHM = "' + memory + '/"')}
        # The List 527 migration reads the configured root to find retained gate fixtures.
        word_migration = {
            ("scripts/production/migrate_gate_words.py", f"gate_root = build_folders.{root_reader}().resolve()"),
            ("scripts/production/test_migrate_gate_words.py",
             f'mock.patch.object(build_folders, "{root_reader}", return_value=gate)):'),
        }
        # Standalone gate operations use the configured root for publication locks.
        gate_publication = {
            ("scripts/lib/build_folders.py", f'if "{gate_key}" in folder_publication.folder_settings().keys():'),
            ("scripts/lib/build_folders.py", f"root = {root_reader}().resolve()"),
            ("scripts/lib/test_build_folders.py", '_ = write_config_fixture(config, f"' + gate_key + r'={gate}\n")'),
        }
        # L365: the fixed build folder fixtures and the scratch root list name the gate root.
        fixed_folders = {
            ("scripts/build_queue/test_mac_run.py",
             '+ f"' + gate_key + '={self.root / \'gate\'}\\nforms.build.mac=per-repository\\n")'),
            ("scripts/mac_test/test_offload.py",
             '+ f"' + gate_key + '={home / \'gate.fixture\'}\\n")'),
            ("scripts/build_targets/test_mac_linux.py",
             "hidden = Path(self.enterContext(tempfile.TemporaryDirectory(dir='" + memory + "')))"),
            ("scripts/build_targets/test_mac_linux.py",
             "shared = Path(self.enterContext(tempfile.TemporaryDirectory(dir='" + memory + "')))"),
            ("scripts/lib/build_folders.py",
             'for key in ("roots.scratch", "roots.copies", "roots.temporary", "' + gate_key + '", "roots.workspace"):'),
            ("scripts/lib/build_copies_test_support.py",
             gate_key + "={root / 'gate'}"),
            ("scripts/lib/build_copies_test_support.py",
             'replaced_prefixes = tuple(f"{key}." for key in keys if key != "' + gate_key + '")'),
            ("scripts/worktree/test_worktrees.py",
             '+ f"' + gate_key + '={self.root / \'gate\'}\\n"'),
        }
        allowed = (gate_storage | guest_parent | guest_isolation | removal_isolation | cleanup_fixtures
                   | main_fixtures | memory_mentions | aws_box | chrome_mentions | fixed_folders
                   | word_migration | gate_publication)
        self.assertCountEqual(old_root_references(checkout), allowed)

    def test_old_root_scan_ignores_untracked_fixture_files(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = root / "checkout"
        checkout.mkdir()
        environment = fixture_git_environment(root)
        setting = f"{_OLD_GATE_KEY}={_OLD_MEMORY_ROOT}"
        _ = (checkout / "tracked.conf").write_text(setting + "\n")
        for arguments in (("init", "-q"), ("add", "--", "tracked.conf")):
            _ = subprocess.run(["git", *arguments], cwd=checkout, env=environment, check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        fixture = checkout / "temporary/fixture-config"
        fixture.mkdir(parents=True)
        _ = (fixture / "build_folders.conf").write_text(setting + "\n")
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(old_root_references(checkout), [("tracked.conf", setting)])

    def test_old_root_scan_finds_keys_in_parts(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = root / "checkout"
        checkout.mkdir()
        environment = fixture_git_environment(root)
        path = checkout / "reader.py"
        key = _OLD_GATE_KEY
        joined = repr(key)
        field = '''f"roots.{'gate'}"'''
        first_field = '''f"{'ro'}ots.gate"'''
        cases = (
            ('"roots." + "gate"', ["'roots.' + 'gate'"]),
            ('"ro" "ots.gate"', [joined]),
            ('"roots."  # first part\n    r"gate"', [joined]),
            ('("roots.") \\\n    + "gate"', ["'roots.' + 'gate'"]),
            (r'"\x72oots.gate"', [joined]),
            (r'"roots.\u0067ate"', [joined]),
            (field, [field]),
            (first_field, [first_field]),
            (f'""\n    "{key}"', [f'"{key}")', joined]),
        )
        path.touch()
        for arguments in (("init", "-q"), ("add", "--", path.name)):
            _ = subprocess.run(["git", *arguments], cwd=checkout, env=environment, check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        with mock.patch.dict(os.environ, environment, clear=True):
            # Check each spelling alone so that another spelling cannot trigger the parse.
            for expression, expected in cases:
                with self.subTest(expression=expression):
                    _ = path.write_text(f'settings.text("roots.other_gate")\nsettings.text({expression})\n')
                    self.assertEqual(old_root_references(checkout), [(path.name, value) for value in expected])

    def _remove_finished_build_output(self) -> None:
        from scripts.lib import finished_output
        from scripts.lib.removal_bwrap_test_support import proved_build_output
        from scripts.lint import sweep
        from scripts.lint.memory_test_support import config_environment, write_config_fixture

        with tempfile.TemporaryDirectory(prefix="gate-key-probe-") as folder:
            root = Path(folder).resolve()
            build = root / "build"
            worktrees = root / "worktrees"
            (worktrees / "sample").mkdir(parents=True)
            output = build / "sample" / "worker" / "done"
            output.mkdir(parents=True)
            (output / ".rustc_info.json").touch()
            environment = config_environment(root / "settings")
            key = removal_guard.PATH_TEMPLATES_KEY
            template = f"{build}/<repo>/<unit>/<short>"
            _ = write_config_fixture(Path(environment["CONF_DIR"]) / "build_folders.conf",
                                     f"roots.workspace={worktrees}\n{key}.{conf.local_host_key_name()}={template}\n")
            staff_file = root / "staff.json"
            _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
            names = removal_guard.KnownNames(frozenset(("sample",)), frozenset(("worker",)))
            with (mock.patch.dict(os.environ, {**environment, "HOME": str(root), "WORKTREES_STATE_DIR": str(root / "state")}),
                  isolated_staff_file(staff_file, environment),
                  build_folders.use_build_root(build),
                  mock.patch.object(sweep, "form_folder_use", return_value=""),
                  mock.patch.object(sweep, "record_target_deletes"),
                  mock.patch.object(removal_approval, "approval_fault", return_value=""),
                  proved_build_output(),
                  mock.patch.object(finished_output, "record_sweep_removal", return_value=True)):
                guard = removal_guard.read(build_top=build, names=names)
                with guard.check(output) as checked:
                    row = removal_guard.ListedEntry(
                        removal_guard.Tool.BUILD, output, output, 0, removal_guard.UnknownMaker.NO_EVIDENCE,
                        finished_output.FINISHED_REASON, removal_guard.fingerprint(output, checked), time.time_ns(),
                    )
                self.assertIsInstance(sweep.remove_listed_output(row, guard), removal_guard.Removed)
                self.assertFalse(output.exists())

    def _remove_mirror_fetch_output(self) -> None:
        from scripts.lint.memory_test_support import config_environment
        from scripts.mac_test import floor_claims

        with tempfile.TemporaryDirectory(prefix="gate-key-probe-") as folder:
            root = Path(folder).resolve()
            tree = root / "mirrors" / "sample"
            tree.mkdir(parents=True)
            output = tree / "target"
            output.mkdir()
            environment = config_environment(root / "settings")
            with (floor_claims.mirror_lock_path(tree).open("a+b") as lease,
                  mock.patch.dict(os.environ, {**environment, "HOME": str(root),
                                               floor_claims.MIRROR_LEASE_FDS: str(lease.fileno())}),
                  chdir(tree)):
                copies.clear_mirror_fetch_folder(output.name)
            self.assertFalse(output.exists())

    def _remove_verify_temporary_folder(self) -> None:
        from scripts.direct import verify_temp
        from scripts.lib.fork_test_support import forked_main
        from scripts.lint.memory_test_support import config_environment

        with tempfile.TemporaryDirectory(prefix="gate-key-probe-") as folder:
            root = Path(folder).resolve()
            target = root / "verify"
            target.mkdir()
            environment = {**os.environ, **config_environment(root / "settings"), "HOME": str(root), "TMPDIR": str(root)}

            def remove() -> int:
                with target.with_suffix(".lock").open("a+b") as lock:
                    _ = os.dup2(lock.fileno(), 0)
                    verify_temp.remove(target)
                return 0

            result = forked_main(remove, ["verify-temp"], environment, root, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(target.exists())

    def _remove_guest_gate_folder(self) -> None:
        from scripts.lint.memory_test_support import config_environment

        with tempfile.TemporaryDirectory(prefix="gate-key-probe-") as folder:
            root = Path(folder).resolve()
            guest = root / "guest"
            target = guest / "gate"
            target.mkdir(parents=True)
            status = guest.stat()
            environment = config_environment(root / "settings")
            with (mock.patch.dict(os.environ, {**environment, "HOME": str(root)}),
                  build_folders.verified_guest_removal_root(guest, (status.st_dev, status.st_ino))):
                self.assertTrue(build_folders.remove_build_folder(target))
            self.assertFalse(target.exists())

    def test_removal_entry_points_do_not_read_the_legacy_gate_key(self) -> None:
        from scripts.worktree import worktrees

        review_cases = {
            "fixed folder protection": "lib.test_build_folders.FolderFormTests.test_rows_198_199_temporary_sweep_keeps_former_fixed_folders",
            "Linux floor review": "lint.test_sweep.FloorTests.test_floor_keeps_output_changed_after_the_unlocked_scan",
            "unit lock refusal": "copies.test_copies.GoneUnitLockTests.test_remove_copy_keeps_all_locks_when_a_new_entry_appears",
            "Mac smoke mount refusal": "mac_test.test_mac_queue_run.QueueRunTests.test_clear_smoke_bundle_keeps_a_directory_with_a_nested_mount",
            "scratch parent replacement": "lib.test_scratch.ScratchTests.test_removal_keeps_the_sidecars_and_record_in_a_replacement_parent",
        }
        cases: dict[str, str | Callable[[], None]] = {
            "build folder removal": "lib.test_build_folders.BuildFolderTests.test_removal_accepts_a_configured_root_alias",
            "build folder cleanup": "lib.test_build_folders.BuildFolderTests.test_context_removes_nonempty_read_only_subfolders",
            "saved build folder removal": "lib.test_build_folders.BuildFolderTests.test_a_sweep_recovers_a_staged_tree_with_a_mode_zero_child",
            "build folder pairs": "lib.test_build_folders.BuildFolderTests.test_release_removed_folder_only_releases_a_free_pair_for_an_absent_path",
            "numbered copies": "lib.test_build_copies.BuildCopiesTests.test_remove_numbered_copy_removes_a_free_copy_and_its_worktree_entry",
            "saved numbered copies": "lib.test_build_copies.BuildCopiesTests.test_saved_copy_removal_finishes_after_the_registration_is_unlinked",
            "test run and unit parents": "lib.test_build_copies.BuildCopiesTests.test_copies_remove_copy_clears_named_pairs_and_ended_test_runs",
            "unit locks": "copies.test_copies.GoneUnitLockTests.test_remove_copy_removes_the_gone_units_three_lock_forms",
            "standing copies and workspaces": "copies.test_copies.StandingTests.test_owner_removal_covers_repositories_and_editable_copies",
            "scratch checkouts and Git registration": "lib.test_scratch.ScratchTests.test_worktree_registration_cleanup_holds_the_transient_lease",
            "absent scratch checkout recovery": "lib.test_scratch.ScratchTests.test_absent_sources_finish_cargo_recovery_before_task_evidence",
            "run scratch cleanup": "direct.test_remove_run_scratch.RemoveRunScratchTests.test_a_worktree_the_source_cannot_remove_is_deleted_and_the_source_pruned",
            "mirror removal": "copies.test_review_remote_copies.RemoteEntryTests.test_legacy_mirror_removal_respects_the_shared_floor_lease",
            "mirror receive recovery": "copies.test_review_remote_copies.RemoteEntryTests.test_direct_mac_receive_recovers_a_pending_removal_under_its_own_hold",
            "saved mirror stage recovery": "copies.test_review_remote_copies.RemoteEntryTests.test_receive_recovers_the_mirror_left_by_sigkill_after_staging",
            "mirror fetch cleanup": self._remove_mirror_fetch_output,
            "finished build output": self._remove_finished_build_output,
            "finished numbered copies": "lint.test_sweep_finished.FinishedNumberedCopyTests.test_remove_mode_finishes_a_saved_removal_with_a_recent_use_stamp",
            "finished worktrees": "lint.test_sweep_finished.FinishedWorktreeTests.test_remove_mode_removes_only_the_finished_worktree_and_records_it",
            "Mac floor removal": "lint.test_sweep.MacCullTests.test_floor_removes_the_oldest_idle_output_and_stops_at_the_floor",
            "Mac post-run trim": "lint.test_sweep.MacCullTests.test_post_run_trim_orders_loose_cargo_files_and_reports_remaining_bytes",
            "Linux approved removal": "lint.test_sweep.ReclamationTests.test_an_approved_linux_list_removes_an_eligible_output",
            "style checkout cleanup": "style.test_style_sync.StyleSyncTests.test_lint_cleanup_resumes_after_the_registration_was_removed",
            "worktree move cleanup": "worktree.test_worktrees.WorktreeLifecycleTests.test_managed_move_clears_the_ended_worktree_pair_and_empty_output",
            "Mac smoke cleanup": "mac_test.test_mac_queue_run.QueueRunTests.test_clear_smoke_bundle_recovers_an_upload_after_sigkill",
            "Verify temporary folder cleanup": self._remove_verify_temporary_folder,
            "guest gate folder cleanup": self._remove_guest_gate_folder,
            "gate module cleanup": "test_times.test_module_run.ModuleRunnerFolderTests.test_gate_runner_uses_one_directory_after_a_symlink_and_parent_step",
            "disk cleanup review and apply": "disks.test_cleanup_old_folders.CleanupTests.test_missing_gate_root_keeps_git_storage_and_cleans_an_unrelated_folder",
        }
        deletions = {
            "build folder removal": ("lib/build_folders.py", "_remove_build_folder"),
            "build folder cleanup": ("lib/build_folders.py", "temporary_build_folder"),
            "saved build folder removal": ("lib/build_folders.py", "sweep_temporary_build_folders"),
            "build folder pairs": ("lib/build_folders.py", "release_removed_folder"),
            "numbered copies": ("lib/build_copies.py", "remove_numbered_copy"),
            "saved numbered copies": ("lib/build_copies.py", "_finish_saved_removal"),
            "test run and unit parents": ("lib/build_copies.py", "remove_leftover"),
            "unit locks": ("lib/build_folders.py", "remove_gone_unit_locks"),
            "standing copies and workspaces": ("copies/copies.py", "remove_trees"),
            "scratch checkouts and Git registration": ("lib/scratch.py", "_remove_checked"),
            "absent scratch checkout recovery": ("lib/scratch.py", "finish_removal"),
            "run scratch cleanup": ("lib/scratch.py", "remove_marked"),
            "mirror removal": ("copies/copies.py", "remove_leased_mirror"),
            "mirror receive recovery": ("copies/copies.py", "_remove_mirror_tree"),
            "saved mirror stage recovery": ("copies/copies.py", "recover_mirror_stage"),
            "mirror fetch cleanup": ("copies/copies.py", "clear_mirror_fetch_folder"),
            "finished build output": ("lint/sweep.py", "remove_listed_output"),
            "finished numbered copies": ("lint/sweep.py", "sweep_unused_folders"),
            "finished worktrees": ("lint/sweep.py", "remove_finished_worktree"),
            "Mac floor removal": ("lint/sweep.py", "cull_mac_floor"),
            "Mac post-run trim": ("lint/sweep.py", "remove_mac_trim_group"),
            "Linux approved removal": ("lint/sweep.py", "remove_listed_output"),
            "style checkout cleanup": ("style/style_sync.py", "remove_lint_dir"),
            "worktree move cleanup": ("worktree/worktrees.py", "_move_old_output"),
            "Mac smoke cleanup": ("mac_test/mac_queue_worker.py", "_remove_smoke_upload"),
            "Verify temporary folder cleanup": ("direct/verify_temp.py", "remove"),
            "guest gate folder cleanup": ("lib/build_folders.py", "remove_build_folder"),
            "gate module cleanup": ("test_times/module_run.py", "runner_folder"),
            "disk cleanup review and apply": ("disks/cleanup_old_folders.py", "remove_configured_folder"),
        }
        legacy = "roots." + "gate"
        protection = Path(__file__).resolve().parents[1] / "disks/cleanup_old_folders.py"
        target_root = Path(__file__).resolve().parents[1] / "lib/build_folders.py"
        setting = cast(Callable[[dict[str, conf.Setting], str, conf.HostOverride], conf.Setting], getattr(conf, "_setting"))
        evidence = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gate-key-probe-"))) / "reads"
        readers: set[int] = set()
        scope = ""
        directory = Path(__file__).resolve().parents[1]
        removal_source = ""
        removal_function = ""
        removes_files = False
        rmdir, unlink = os.rmdir, os.unlink
        git = worktrees.git
        self.assertEqual(cases.keys(), deletions.keys())

        def record_deletion() -> None:
            if not removal_source:
                return
            for frame in reversed(traceback.extract_stack()[:-1]):
                if (frame.filename, frame.name) != (removal_source, removal_function):
                    continue
                with evidence.open("a", encoding="utf-8") as report:
                    _ = report.write(f"deleted {frame.lineno}\n")
                return

        def record_rmdir(name: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None) -> None:
            rmdir(name, dir_fd=dir_fd)
            if dir_fd is not None and not removes_files:
                record_deletion()

        def record_unlink(name: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None) -> None:
            unlink(name, dir_fd=dir_fd)
            if dir_fd is not None and removes_files:
                record_deletion()

        def record_git(repo: Path, *arguments: str, check: bool = True,
                       timeout: float | None = None) -> subprocess.CompletedProcess[str]:
            result = git(repo, *arguments, check=check, timeout=timeout)
            if len(arguments) == 3 and arguments[:2] == ("worktree", "remove") and result.returncode == 0:
                self.assertFalse(os.path.lexists(arguments[2]))
                record_deletion()
            return result

        def observe(settings: dict[str, conf.Setting], key: str,
                    host_override: conf.HostOverride = conf.HostOverride.APPLIES) -> conf.Setting:
            pid = os.getpid()
            legacy_read = key == legacy or key.startswith(legacy + ".")
            if legacy_read or pid not in readers:
                stack = traceback.extract_stack()[:-1]
                if not scope or any(frame.name == scope for frame in stack):
                    if legacy_read:
                        caller = next(frame for frame in reversed(stack) if frame.filename != conf.__file__)
                        # A read of an exact build target key is not a legacy read.
                        if (caller.filename, caller.name) not in {(str(protection), "gate_protection_root"),
                                                                  (str(target_root), "configured_target_gate_root")}:
                            with evidence.open("a", encoding="utf-8") as report:
                                _ = report.write(f"{key} at {caller.filename}:{caller.lineno}\n")
                    if pid not in readers:
                        with evidence.open("a", encoding="utf-8") as report:
                            _ = report.write("read\n")
                        readers.add(pid)
            return setting(settings, key, host_override)

        for entry, case in (*cases.items(), *review_cases.items()):
            with self.subTest(entry=entry):
                readers.clear()
                _ = evidence.write_text("")
                # The fixed folder fixture first allocates output. Probe its subsequent sweep.
                scope = "sweep_temporary_build_folders" if entry == "fixed folder protection" else ""
                target = deletions.get(entry)
                removal_source = str(directory / target[0]) if target else ""
                removal_function = target[1] if target else ""
                removes_files = entry in (
                    "build folder pairs", "saved numbered copies", "absent scratch checkout recovery", "Mac post-run trim",
                )
                result = unittest.TestResult()
                output = io.StringIO()
                with (build_folders.independent_publications(),
                      redirect_stdout(output), redirect_stderr(output),
                      mock.patch.object(conf, "_setting", new=observe),
                      mock.patch.object(os, "rmdir", new=record_rmdir),
                      mock.patch.object(os, "unlink", new=record_unlink),
                      mock.patch.object(worktrees, "git", new=record_git)):
                    if isinstance(case, str):
                        suite = unittest.defaultTestLoader.loadTestsFromName("scripts." + case)
                    else:
                        suite = unittest.FunctionTestCase(case)
                    _ = suite.run(result)
                self.assertTrue(result.wasSuccessful(), (result.errors, result.failures, output.getvalue()[-2000:]))
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.skipped, [])
                reads = evidence.read_text().splitlines()
                self.assertIn("read", reads)
                completed = [line for line in reads if line.startswith("deleted ")]
                if target:
                    self.assertTrue(completed, f"no completed deletion in {target}")
                self.assertEqual([line for line in reads if line != "read" and line not in completed], [])

        scope = ""
        values = conf.settings(f"# range: 0..2\n{legacy}=1\n")
        settings = conf.ConfigRead(evidence, evidence, values, repository_allowed=False)
        checks: dict[str, Callable[[], object]] = {
            "value": lambda: settings.value(legacy, str),
            "text": lambda: settings.text(legacy),
            "number": lambda: settings.number(legacy),
            "origin": lambda: settings.origin(legacy, str),
            "values": lambda: settings.values(legacy),
            "bulk": settings.values,
        }
        with mock.patch.object(conf, "_setting", new=observe):
            for reader, check in checks.items():
                with self.subTest(reader=reader):
                    _ = evidence.write_text("")
                    _ = check()
                    self.assertIn(legacy + " at ", evidence.read_text())


class GateModuleOwnerTests(unittest.TestCase):
    def test_aws_trial_uses_the_absolute_worktree_for_the_owner(self) -> None:
        caller = admission_records.QueueCaller("", "impl", "tools")
        with mock.patch.object(admission_records, "request_owner", return_value=caller) as owner:
            self.assertEqual(gate.aws_run_unit(Path(".")), "tools")
        owner.assert_called_once_with(str(Path.cwd().resolve()))

    def test_a_module_with_no_owner_names_the_gate_module(self) -> None:
        for inherited, owner in (({}, {"CLAUDE_SESSION_NAME": gate.GATE_MODULE_OWNER}),
                                 ({"BUILDLOG_OWNER_STAFF_ID": "impl-id"}, {"BUILDLOG_OWNER_STAFF_ID": "impl-id"})):
            with self.subTest(inherited=inherited), tempfile.TemporaryDirectory() as temporary:
                environment = gate.test_module_environment(Path(temporary), {"PATH": os.defpath, **inherited})
                self.assertEqual({name: environment[name] for name in admission_records.OWNER_VARIABLES
                                  if environment.get(name)}, owner)

    def test_a_module_gets_private_roots_over_inherited_live_roots(self) -> None:
        live = {"SHOWRUNNER_STATE_DIR": str(Path.home() / ".local/state/showrunner"),
                "SESSION_TEMP_ROOT": "/session"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).absolute()
            environment = gate.test_module_environment(root, {"PATH": os.defpath, **live})
            self.assertEqual(environment["SHOWRUNNER_STATE_DIR"], str(root / "showrunner-state"))
            self.assertEqual(environment["SESSION_TEMP_ROOT"], str(root / "session"))
            self.assertFalse((root / "showrunner-state").exists())

    def test_a_module_reads_the_settings_of_the_checkout_unless_the_caller_selects_a_folder(self) -> None:
        checkout = str(Path(gate.__file__).resolve().parents[2] / "config")
        for caller, folder in (({}, checkout), ({"CONF_DIR": "/fixture/config"}, "/fixture/config")):
            with self.subTest(caller=caller), tempfile.TemporaryDirectory() as temporary:
                environment = gate.test_module_environment(Path(temporary), {"PATH": os.defpath, **caller})
                self.assertEqual(environment["CONF_DIR"], folder)

    def test_a_module_uses_its_own_run_folder_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary).resolve()
            for index, outer in enumerate(({}, {testing_folders.RUN_FOLDER_ENV: str(parent / "outer")})):
                with self.subTest(outer=outer):
                    module = parent / f"module-{index}"
                    module.mkdir()
                    environment = gate.test_module_environment(
                        module, {"XDG_STATE_HOME": str(parent / "caller-state"), **outer})
                    # The runner consumes the module lease before loading tests.
                    del environment[build_folders.GATE_MODULE_FOLDER_ENV]
                    self.assertEqual(environment[build_folders.GATE_MODULE_TEMP_DIR], str(module))
                    self.assertEqual(environment.get(testing_folders.RUN_FOLDER_ENV), str(module))
                    self.assertEqual(environment["XDG_STATE_HOME"], str(module / "state"))

            with self.subTest(module="replaced with a link"):
                live = parent / "live"
                module = live / "module"
                peer = live / "peer"
                module.mkdir(parents=True)
                peer.mkdir()
                alias = parent / "alias"
                alias.symlink_to(live, target_is_directory=True)
                configuration = parent / "config"
                write_private_build_roots(configuration / "build_folders.conf", parent / "fixture-build", host_name())
                with mock.patch.dict(os.environ, {build_folders.TEST_LIVE_BUILD_ROOT_ENV: str(live)}):
                    environment = gate.test_module_environment(alias / module.name,
                                                               {**os.environ, "CONF_DIR": str(configuration)})
                del environment[build_folders.GATE_MODULE_FOLDER_ENV]
                markers = (build_folders.GATE_MODULE_TEMP_DIR, testing_folders.RUN_FOLDER_ENV)
                probe = """from pathlib import Path
import sys
from scripts.lib import build_folders
with build_folders.build_folder_use(Path(sys.argv[1])):
    print("module access")
"""
                command = [sys.executable, "-S", "-c", probe, str(alias / module.name)]
                for marker in markers:
                    self.assertEqual(environment[marker], str(module))
                result = subprocess.run(command, env=environment, capture_output=True, text=True,
                                        timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "module access\n")
                _ = module.rename(live / "former")
                module.symlink_to(peer, target_is_directory=True)
                for marker in markers:
                    with self.subTest(marker=marker):
                        child = {name: value for name, value in environment.items() if name not in markers or name == marker}
                        refused = subprocess.run(command, env=child, capture_output=True, text=True,
                                                 timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                        self.assertIn("LiveBuildRootInTest", refused.stderr)

    def test_gate_child_does_not_inherit_placement_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = root / "scripts" / "lib" / "py"
            shim.parent.mkdir(parents=True)
            shim.touch()
            environment = {"PATH": os.defpath, "BUILDLOG_PLACEMENT_FILE": "/fixture/placement",
                           "BUILDLOG_PLACEMENT_EPISODE": "fixture-episode",
                           "BUILDLOG_PLACEMENT_SIDECAR": "/fixture/placement.cgroup"}
            with mock.patch.object(subprocess, "Popen") as start:
                job = gate.start_gate_job("hooks", Path("test_fixture.py"), (), root, environment, root / "module.log")
            job.output.close()
            child = cast(dict[str, str], start.call_args.kwargs["env"])
        self.assertEqual(child["PATH"], os.defpath)
        self.assertFalse(child.keys() & (environment.keys() - {"PATH"}))


# A tree of five processes: this Python, a child that one of its threads starts, and a shell with two children.
PROCESS_TREE_FIXTURE = """
import subprocess, sys, threading, time
started = threading.Event()
def worker():
    _ = subprocess.Popen(["sleep", "60"])
    started.set()
    time.sleep(60)
threading.Thread(target=worker, daemon=True).start()
_ = started.wait(60)
_ = subprocess.Popen(["sh", "-c", 'sleep 60 & sleep 60 & : > "$1"; wait', "sh", sys.argv[1]])
time.sleep(60)
"""


@unittest.skipUnless(Path("/proc/self/task").is_dir(), "The process tree reads /proc")
class GateProcessTreeTests(unittest.TestCase):
    @contextmanager
    def ready_process_tree(self, fixture: ManagedProcess[bytes] | ManagedProcess[str],
                           ready: Path) -> Generator[None]:
        with fixture:
            wait_until(lambda: ready.exists() or fixture.poll() is not None, ready.parent, processes=(fixture,))
            self.assertIsNone(fixture.poll(), "The fixture exited before readiness.")
            yield

    def test_the_children_walk_finds_the_same_tree_as_the_full_scan(self) -> None:
        self.assertTrue(gate._children_files_exist())  # pyright: ignore[reportPrivateUsage]
        with tempfile.TemporaryDirectory() as temporary:
            ready = Path(temporary) / "ready"
            fixture = launch([sys.executable, "-c", PROCESS_TREE_FIXTURE, str(ready)])
            with self.ready_process_tree(fixture, ready):
                roots = {os.getpid(), fixture.pid}
                walked = gate.process_tree(roots)
                with mock.patch.object(gate, "_children_files_exist", return_value=False):
                    scanned = gate.process_tree(roots)
                self.assertEqual(walked, scanned)
                self.assertEqual(len(walked[fixture.pid]), 5)
                self.assertLessEqual(walked[fixture.pid], walked[os.getpid()])
                self.assertGreater(gate.process_memory_mib({fixture.pid})[fixture.pid], 0)
                pss = gate.process_pss_mib(fixture.pid)
                self.assertGreater(pss, 0)
                self.assertLessEqual(pss, gate.process_memory_mib({fixture.pid})[fixture.pid])

    def test_pss_counts_shared_swap_and_falls_back_only_for_an_unreadable_process(self) -> None:
        def rollup(path: Path) -> str:
            if path.parent.name == "1":
                return "Pss: 1024 kB\nPss_Anon: 512 kB\nSwap: 2048 kB\nSwapPss: 256 kB\n"
            if path.parent.name == "2":
                raise PermissionError
            raise FileNotFoundError

        with (mock.patch.object(gate, "process_tree", return_value={1: {1, 2, 3}}),
              mock.patch.object(Path, "read_text", rollup),
              mock.patch.object(gate, "resident_pages", return_value=1) as resident,
              mock.patch.object(gate, "swapped_kib", return_value=512) as swapped):
            self.assertEqual(gate.process_pss_mib(1), 1.75 + os.sysconf("SC_PAGE_SIZE") / (1 << 20))
        resident.assert_called_once_with(2)
        swapped.assert_called_once_with(2)

    def test_readiness_failure_stops_the_children_of_an_exited_fixture(self) -> None:
        command = """
import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=sys.stdin)
print(child.pid, flush=True)
sys.exit(7)
"""
        read_fd, write_fd = os.pipe()
        with tempfile.TemporaryDirectory() as temporary, os.fdopen(write_fd, "wb"), os.fdopen(read_fd, "rb") as stdin:
            fixture = launch([sys.executable, "-c", command], stdin=stdin, stdout=subprocess.PIPE, text=True)
            self.addCleanup(fixture.close)
            assert fixture.stdout is not None
            self.assertTrue(select.select([fixture.stdout], [], [], 10)[0], "The fixture did not report the child PID.")
            descriptor = os.pidfd_open(int(cast(str, fixture.stdout.readline())))
            try:
                self.assertFalse(select.select([descriptor], [], [], 0)[0], "The fixture child already exited.")
                with self.assertRaisesRegex(AssertionError, "The fixture exited before readiness"), \
                     self.ready_process_tree(fixture, Path(temporary) / "ready"):
                    self.fail("The fixture did not reach readiness.")
                self.assertEqual(fixture.returncode, 7)
                self.assertTrue(select.select([descriptor], [], [], 3)[0], "The fixture child survived cleanup.")
            finally:
                os.close(descriptor)


class GateBytecodeTests(unittest.TestCase):
    def test_compile_writes_hash_checked_files_beside_sources_including_tests(self) -> None:
        for case in ("ordinary", "syntax error", "environment prefix"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary) / "repo"
                folder = repo / "scripts/lib"
                folder.mkdir(parents=True)
                source, test = folder / "helper.py", folder / "test_helper.py"
                _ = source.write_text("VALUE = 1\n")
                _ = test.write_text("VALUE = 2\n")
                if case == "syntax error":
                    # The walk visits scripts before lib. All three sources share one chunk.
                    _ = (repo / "scripts/broken.py").write_text("BROKEN_VALUE =\n")
                prefix = Path(temporary) / "environment"
                environment = {"PYTHONPYCACHEPREFIX": str(prefix)} if case == "environment prefix" else {}
                previous = sys.pycache_prefix
                inherited = Path(temporary) / "inherited"
                with (mock.patch.object(sys, "pycache_prefix", str(inherited)), mock.patch.dict(os.environ, environment),
                      tempfile.TemporaryFile(mode="w+") as output, redirect_stdout(output), redirect_stderr(output)):
                    saved = os.dup(1), os.dup(2)
                    try:
                        _ = os.dup2(output.fileno(), 1)
                        _ = os.dup2(output.fileno(), 2)
                        gate.compile_bytecode(repo)
                    finally:
                        for descriptor, original in enumerate(saved, 1):
                            _ = os.dup2(original, descriptor)
                            os.close(original)
                    _ = output.seek(0)
                    self.assertEqual(output.read(), "")
                    self.assertEqual(sys.pycache_prefix, str(inherited))
                self.assertEqual(sys.pycache_prefix, previous)
                self.assertFalse(inherited.exists())
                self.assertEqual(list(prefix.rglob("*.pyc")), [])
                compiled = [folder / "__pycache__" / f"{path.stem}.{sys.implementation.cache_tag}.pyc"
                            for path in (source, test)]
                self.assertCountEqual(repo.rglob("*.pyc"), compiled)
                for path, cache in zip((source, test), compiled, strict=True):
                    header = cache.read_bytes()[:16]
                    self.assertEqual(header[:4], importlib.util.MAGIC_NUMBER)
                    # Flags 3 tell Python to check the source hash at each import.
                    self.assertEqual(int.from_bytes(header[4:8], "little"), 3)
                    self.assertEqual(header[8:], importlib.util.source_hash(path.read_bytes()))

    def test_a_second_compile_keeps_current_files_and_compiles_changed_and_stale_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            (repo / "scripts/lib").mkdir(parents=True)
            sources = {name: repo / f"scripts/lib/{name}.py" for name in ("unchanged", "changed", "timestamp", "magic")}
            for name, source in sources.items():
                _ = source.write_text(f"NAME = {name!r}\n")
            gate.compile_bytecode(repo)
            compiled = {name: Path(importlib.util.cache_from_source(str(source), optimization=""))
                        for name, source in sources.items()}
            current = compiled["unchanged"].stat()
            with mock.patch.object(sys, "flags", mock.Mock(optimize=1)):
                gate.compile_bytecode(repo)
            kept = compiled["unchanged"].stat()
            self.assertEqual((kept.st_ino, kept.st_ctime_ns), (current.st_ino, current.st_ctime_ns))
            _ = sources["changed"].write_text("NAME = 'changed again'\n")
            _ = py_compile.compile(str(sources["timestamp"]), str(compiled["timestamp"]), doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
            magic = compiled["magic"].read_bytes()
            _ = compiled["magic"].write_bytes(bytes(4) + magic[4:])
            before = {name: compiled[name].stat() for name in sources}
            gate.compile_bytecode(repo)
            after = {name: compiled[name].stat() for name in sources}
            self.assertEqual((after["unchanged"].st_ino, after["unchanged"].st_ctime_ns),
                             (before["unchanged"].st_ino, before["unchanged"].st_ctime_ns))
            for name in ("changed", "timestamp", "magic"):
                with self.subTest(source=name):
                    self.assertNotEqual(after[name].st_ino, before[name].st_ino)
                    header = compiled[name].read_bytes()[:16]
                    self.assertEqual(header[:4], importlib.util.MAGIC_NUMBER)
                    # Flags 3 mark a file that checks the hash of its source at each import.
                    self.assertEqual(int.from_bytes(header[4:8], "little"), 3)
                    self.assertEqual(header[8:], importlib.util.source_hash(sources[name].read_bytes()))

    @unittest.skipUnless(sys.platform == "linux", "Linux gives each worker a parent death signal.")
    def test_pool_workers_exit_when_the_compiler_receives_sigkill(self) -> None:
        # The supervisor owns the compiler. Block each worker when it opens its first source.
        setup = """
import os, signal, sys
os.environ["GATE_PARENT_PID"] = str(os.getppid())
def block_source(event: str, args: tuple[object, ...]) -> None:
    if event == "open" and args[0] in sys.argv[1:]:
        print(os.getpid(), flush=True)
        signal.pause()
sys.addaudithook(block_source)
"""
        with tempfile.TemporaryDirectory() as temporary:
            paths = [Path(temporary) / f"module{index}.py" for index in range(9)]
            for path in paths:
                _ = path.write_text("VALUE = 1\n")
            with launch([sys.executable, "-I", "-S", "-c", setup + gate.COMPILE_BYTECODE, *map(str, paths)],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE) as compiler:
                assert compiler.stdin is not None and compiler.stdout is not None
                _ = compiler.stdin.write(b"\0".join(map(os.fsencode, paths)))
                compiler.stdin.close()
                self.assertTrue(select.select([compiler.stdout], [], [], 10)[0], "No worker opened a source.")
                worker = int(cast(bytes, compiler.stdout.readline()))
                workers = gate.process_tree({compiler.pid})[compiler.pid] - {compiler.pid}
                self.assertIn(worker, workers)
                descriptors = [os.pidfd_open(pid) for pid in workers]
                try:
                    compiler.kill()
                    for descriptor in descriptors:
                        self.assertTrue(select.select([descriptor], [], [], 3)[0], "A worker survived the compiler.")
                finally:
                    for descriptor in descriptors:
                        os.close(descriptor)

    def test_compile_writes_nothing_in_a_git_checkout_that_does_not_ignore_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            _ = subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "scripts/lib").mkdir(parents=True)
            _ = (repo / "scripts/lib/helper.py").write_text("VALUE = 1\n")
            gate.compile_bytecode(repo)
            self.assertEqual(list(repo.rglob("__pycache__")), [])
            _ = (repo / ".gitignore").write_text("__pycache__/\n")
            gate.compile_bytecode(repo)
            self.assertEqual([path.name for path in repo.rglob("*.pyc")], [f"helper.{sys.implementation.cache_tag}.pyc"])

    def test_compile_writes_nothing_without_a_git_command(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {"PATH": temporary}):
            repo = Path(temporary)
            (repo / "scripts/lib").mkdir(parents=True)
            _ = (repo / "scripts/lib/helper.py").write_text("VALUE = 1\n")
            gate.compile_bytecode(repo)
            self.assertEqual(list(repo.rglob("__pycache__")), [])


class DirectGatePlacementTests(unittest.TestCase):
    def test_direct_checkpoint_and_nightly_exclude_aws(self) -> None:
        for arguments in (("--types-only",), ("--checkpoint", "fixture")):
            command = ("gate.py", *arguments)
            args = gate.GateArguments(command=command)
            with (self.subTest(arguments=arguments), mock.patch.object(first_step, "gate_targets",
                  return_value=placement.GateTargets(("claude-aws", "natedev", "mac-linux"), ()))):
                self.assertEqual(gate.gate_placement_targets(args, Path.cwd()), placement.GateTargets(
                    ("natedev", "mac-linux"), (("aws", gate.DIRECT_GATE_TARGETS_ONLY),)))
            with (self.subTest(arguments=arguments), mock.patch.object(first_step, "gate_targets",
                  return_value=placement.GateTargets(("claude-aws",), ())),
                  self.assertRaisesRegex(gate.GateAssignmentRefused, "Direct gates require natedev or mac-linux")):
                _ = gate.gate_placement_targets(args, Path.cwd())

    def test_direct_gate_refuses_an_aws_assignment(self) -> None:
        with (mock.patch.dict(os.environ, {"BUILDLOG_PLACEMENT_FILE": "fixture"}, clear=True),
              mock.patch.object(gate, "current_gate_placement", return_value=placed("aws")),
              mock.patch.object(gate, "run_tests_only") as run, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(gate.main(["--tests-only"]), 1)
        self.assertIn("A direct gate cannot take an AWS assignment", errors.getvalue())
        run.assert_not_called()

    def checkout(self, folder: str) -> Path:
        source = Path(folder).resolve()
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True)
        _ = subprocess.run(["git", "-C", str(source), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                            "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                            "commit", "-qm", "Fixture", "--allow-empty"], check=True)
        return source

    def admission(self, source: Path, command: tuple[str, ...], *, target: str = "mac-linux"
                  ) -> first_step.FirstStepAdmission:
        key = treekey.tree_key(str(source))
        start = admission_records.process_start_time(os.getpid())
        assert key is not None and start is not None
        owner = placement.SubmittingOwner(host_name(), os.getpid(), start)
        assignment = replace(placed(target).assignment, owner=owner,
                             source_key=execution_identity.SourceKeyKnown(key))
        grant = admission_wire.Assignment(assignment)
        position = CopyQueuePosition(assignment.episode, assignment.since)
        profile = admission_records.ProgramProfile("gate", str(source), str(source),
            admission_records.HistoryPeakSizing(1, admission_records.FirstProgramPeak(1), 0))
        constraints = placement.PlacementConstraints(assignment.source_key, command, str(source), "", assignment.session,
            (placement.PlacementCandidate(assignment.destination),))
        request = admission_wire.PlacementRequest(position.episode, assignment.owner, position.since, profile, constraints)
        path = source / ".git" / "assignment.json"
        admission_client.write_assignment(path, grant)
        return first_step.FirstStepAdmission(position, first_step.OwnedGatePlacement(grant, request), path)

    def placement_status(self, admitted: first_step.FirstStepAdmission) -> admission_wire.PlacementStatusReply:
        assignment = admission_wire.read_assignment(admitted.assignment_file).assignment
        status = admission_wire.KnownPlacementStatus(assignment, placement.CurrentAssignment(), placement.NoProviderClaim())
        return admission_wire.PlacementStatusReply(status)

    def run_affected_gate(self, source: Path, arguments: tuple[str, ...], *, status: int | None = None,
                          detail: str = "", folder_cleanup_error: str = "") -> int:
        script = "scripts/production/gate.py"
        (source / script).parent.mkdir(parents=True, exist_ok=True)
        # Keep the fixture launcher out of the placement source key.
        _ = (source / ".git/info/exclude").write_text(f"/{script}\n")
        repository = Path(__file__).resolve().parents[2]
        _ = (source / script).write_text(dedent(f"""\
            import sys
            sys.path.insert(0, {str(repository)!r})
            from scripts.production.gate_handoff_test_support import run_affected_gate_fixture

            raise SystemExit(run_affected_gate_fixture(
                {status!r}, {detail!r}, folder_cleanup_error={folder_cleanup_error!r}))
            """))
        events = source / GATE_EVENTS
        events.unlink(missing_ok=True)
        command = [sys.executable, "-B", script, *arguments]
        with (mock.patch.object(copies, "caller_owner", return_value="fixture"),
              mock.patch.object(copies, "requested_source", return_value=nullcontext(source)),
              mock.patch.object(copies, "standing", return_value=nullcontext(source)),
              tempfile.TemporaryFile(mode="w+") as diagnostic, redirect_stderr(diagnostic)):
            saved_stderr = os.dup(2)
            try:
                _ = os.dup2(diagnostic.fileno(), 2)
                code = copies.main(["run", "--repo", str(source), "--commit", "HEAD", "--", *command])
            finally:
                _ = os.dup2(saved_stderr, 2)
                os.close(saved_stderr)
            _ = diagnostic.seek(0)
            errors = diagnostic.read()
        _ = sys.stderr.write(errors)
        self.assertIn("child finished", events.read_text().splitlines() if events.exists() else [], errors)
        return code

    def run_prepared_attempt(self, source: Path, arguments: tuple[str, ...],
                             admission: first_step.FirstStepAdmission) -> subprocess.CompletedProcess[str]:
        admission.handoff(source)

        def launch() -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, prepared_gate_main(arguments))

        result = admission.run_gate(launch)
        if result.stderr:
            _ = sys.stderr.write(result.stderr)
        return result

    def test_prepared_gate_requests_settlement_without_replacement(self) -> None:
        for flag, mode in (("--tests-only", gate.SuiteMode.GATE), ("--affected", gate.SuiteMode.TARGETED)):
            for blocked in (False, True):
                with self.subTest(flag=flag, blocked=blocked), tempfile.TemporaryDirectory() as folder:
                    source = self.checkout(folder)
                    arguments = (flag, "--repo", str(source))
                    admitted = self.admission(source, ("gate.py", *arguments))
                    original = admission_wire.read_assignment(admitted.assignment_file).assignment
                    @contextmanager
                    def admit(_command: Sequence[str], checkout: Path, *,
                              targets: placement.GateTargets,
                              place_unnamed_gate: bool = True,
                              **_options: object) -> Generator[first_step.FirstStepAdmission]:
                        self.assertEqual(checkout, source)
                        self.assertEqual(targets.names, ("mac-linux",))
                        self.assertTrue(place_unnamed_gate)
                        self.assertEqual(admission_client.caller_step_plan(), admission_records.StepPlan(1, 1))
                        record_gate_event(source, "admit")
                        try:
                            yield admitted
                        finally:
                            record_gate_event(source, "close")

                    def run(_args: gate.GateArguments, selected_mode: gate.SuiteMode, target: gate.GateTarget) -> int:
                        self.assertIs(selected_mode, mode)
                        self.assertEqual(os.environ["BUILDLOG_PLACEMENT_FILE"], str(admitted.assignment_file))
                        self.assertEqual(target, gate.MacLinuxAssignment(original))
                        record_gate_event(source, "guest")
                        raise gate.GateSettlementPending("fixture guest did not confirm its end")

                    def settle(request: admission_wire.SettlementRequest) -> None:
                        self.assertEqual(request.assignment, original)
                        record_gate_event(source, "settle")
                        if blocked:
                            raise admission_wire.AdmissionUnavailable("fixture settlement failure")

                    def cancel(_request: admission_wire.CancelPlacement) -> admission_wire.Ok:
                        record_gate_event(source, "close")
                        return admission_wire.Ok()

                    with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                          mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                          mock.patch.object(admission_client, "request_settlement", side_effect=settle),
                          mock.patch.object(queue_place, "wait_for_placement") as again,
                          mock.patch.object(gate, "run_tests_only", side_effect=run),
                          redirect_stderr(io.StringIO()) as errors):
                        if flag == "--affected":
                            with (mock.patch.object(first_step, "gate_targets",
                                                    return_value=gate_names(("mac-linux",))),
                                  mock.patch.object(first_step, "admitted_run", side_effect=admit)):
                                status = self.run_affected_gate(source, arguments, status=GATE_UNSETTLED_LAUNCH_STATUS,
                                    detail="fixture guest did not confirm its end",
                                    folder_cleanup_error="fixture test folder cleanup failed" if blocked else "")
                            expected = ["admit", "guest", "child finished"]
                        else:
                            with mock.patch.object(admission_client, "cancel_placement", side_effect=cancel):
                                status = self.run_prepared_attempt(source, arguments, admitted).returncode
                                admitted.close()
                            expected = ["guest"]
                        self.assertEqual(status, GATE_UNSETTLED_LAUNCH_STATUS, errors.getvalue())
                    events = (source / GATE_EVENTS).read_text().splitlines()
                    self.assertEqual(events, [*expected, "settle", "close"])
                    again.assert_not_called()
                    self.assertIn("fixture guest did not confirm its end", errors.getvalue())
                    if blocked:
                        self.assertIn("Gate placement blocked during launch settlement. fixture settlement failure",
                                      errors.getvalue())
                        if flag == "--affected":
                            self.assertIn("Gate cleanup failed. fixture test folder cleanup failed", errors.getvalue())

    def test_unproven_guest_end_requests_settlement_through_run_gate(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--tests-only", "--repo", str(source))
            admitted = self.admission(source, ("gate.py", *arguments), target="mac-linux")
            assignment = admission_wire.read_assignment(admitted.assignment_file).assignment
            armed = mac_linux.ArmedGuestAttempt("fixture-arm", "f" * 32, "boot-id", 10, "user", "/fixture")
            failure = mac_linux.GuestEndUnproven("fixture guest end remains unproven", armed)
            with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(conf, "read", return_value=mock.Mock(value=mock.Mock(return_value=True))),
                  mock.patch.object(gate, "read_gate_checkout", return_value=("fixture-tree", set())),
                  mock.patch.object(gate, "gate_recovery", return_value=nullcontext()),
                  mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(copies, "source_owner", return_value=""),
                  mock.patch.object(mac_linux, "route", side_effect=failure),
                  mock.patch.object(admission_client, "request_settlement",
                                    side_effect=admission_wire.AdmissionUnavailable("fixture settlement failure")) as settle,
                  redirect_stderr(io.StringIO()) as errors):
                result = self.run_prepared_attempt(source, arguments, admitted)
                self.assertEqual(result.returncode, GATE_UNSETTLED_LAUNCH_STATUS)
            settle.assert_called_once_with(admission_wire.SettlementRequest(assignment))
            self.assertIn(str(failure), errors.getvalue())
            self.assertIn("Gate placement blocked during launch settlement. fixture settlement failure", errors.getvalue())

    def test_prepared_tests_only_keeps_exit_79_after_retry_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--tests-only", "--repo", str(source))
            admitted = self.admission(source, ("gate.py", *arguments), target="mac-linux")
            assignment = admission_wire.read_assignment(admitted.assignment_file).assignment
            failure = admission_wire.ClaimFailure("fixture", assignment, "fixture prelaunch refusal")
            with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(first_step, "read_gate_claim_failure", return_value=failure),
                  mock.patch.object(admission_client, "claim_failure",
                                    side_effect=admission_wire.AdmissionUnavailable("fixture retry refusal")) as retry,
                  mock.patch.object(gate, "run_tests_only", return_value=GATE_PRELAUNCH_REFUSED_STATUS) as run,
                  redirect_stderr(io.StringIO()) as errors):
                result = self.run_prepared_attempt(source, arguments, admitted)
                self.assertEqual(result.returncode, GATE_PRELAUNCH_REFUSED_STATUS, errors.getvalue())
                self.assertIn("Gate placement blocked. fixture retry refusal", errors.getvalue())
            retry.assert_called_once_with(failure)
            run.assert_called_once()

    def test_prepared_gate_retries_an_aws_decline_on_its_original_queue_request(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--tests-only", "--repo", str(source))
            admitted = self.admission(source, ("gate.py", *arguments), target="claude-aws")
            owned = admitted.grant
            assert isinstance(owned, first_step.OwnedGatePlacement)
            aws = owned.grant.assignment
            backup = replace(aws, attempt="replacement", destination=placed("natedev").assignment.destination)
            request = replace(owned.request, constraints=replace(owned.request.constraints,
                candidates=(*owned.request.constraints.candidates, placement.PlacementCandidate(backup.destination))))
            admitted.grant = replace(owned, request=request)
            reason = "The fixture scaler cannot start now"
            claim = placement.assigned_claim_reference(aws)
            settled = admission_wire.DispatchStatus(aws, placement.ClosedAssignment(reason),
                placement.PermissionAvailable(), retry=placement.RetryAt(0))

            def run(_args: gate.GateArguments, _mode: gate.SuiteMode, target: gate.GateTarget) -> int:
                if isinstance(target, gate.AwsGateAssignment):
                    gate.write_gate_claim_failure(admission_wire.ClaimFailure("fixture", target.assignment, reason, claim))
                    raise gate.AwsGateTookNoRun(reason)
                self.assertEqual(target, "natedev")
                return 0

            def current(_episode: str, _attempt: str) -> admission_wire.PlacementStatusReply:
                return self.placement_status(admitted)

            with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(first_step, "_placement_grant", return_value=admission_wire.Assignment(backup)) as place,
                  mock.patch.object(admission_client, "placement_status", side_effect=current),
                  mock.patch.object(admission_client, "claim_failure", return_value=settled) as decline,
                  mock.patch.object(gate, "run_tests_only", side_effect=run) as run_tests,
                  redirect_stderr(io.StringIO()) as errors):
                result = self.run_prepared_attempt(source, arguments, admitted)
                self.assertEqual(result.returncode, 0, errors.getvalue())
            decline.assert_called_once_with(admission_wire.ClaimFailure("fixture", aws, reason, claim))
            place.assert_called_once_with(request)
            self.assertEqual(run_tests.call_count, 2)

    def test_resumed_prepared_gate_retries_an_aws_decline_on_its_original_queue_request(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--tests-only", "--repo", str(source))
            admitted = self.admission(source, ("gate.py", *arguments), target="claude-aws")
            owned = admitted.grant
            assert isinstance(owned, first_step.OwnedGatePlacement)
            aws = owned.grant.assignment
            backup = replace(aws, attempt="replacement", destination=placed("natedev").assignment.destination)
            request = replace(owned.request, constraints=replace(owned.request.constraints,
                candidates=(*owned.request.constraints.candidates, placement.PlacementCandidate(backup.destination))))
            admitted.grant = replace(owned, request=request)
            reason = "The fixture scaler cannot start now"
            failure = admission_wire.ClaimFailure("fixture", aws, reason, placement.assigned_claim_reference(aws))
            settled = admission_wire.DispatchStatus(aws, placement.ClosedAssignment(reason),
                placement.PermissionAvailable(), retry=placement.RetryAt(0))

            def run(_args: gate.GateArguments, _mode: gate.SuiteMode, target: gate.GateTarget) -> int:
                if isinstance(target, gate.AwsGateAssignment):
                    if waits.WAIT_RESUME_ENV not in os.environ:
                        raise SystemExit("fixture wait")
                    gate.write_gate_claim_failure(failure)
                    raise gate.AwsGateTookNoRun(reason)
                self.assertEqual(target, "natedev")
                return 0

            def status(_episode: str, _attempt: str) -> admission_wire.PlacementStatusReply:
                return self.placement_status(admitted)

            environment = {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"], "BUILDLOG_PREPARED_COPY": str(source)}
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                  mock.patch.object(first_step, "gate_targets", return_value=gate_names(("claude-aws", "natedev"))),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit,
                  mock.patch.object(first_step, "_placement_grant", return_value=admission_wire.Assignment(backup)) as place,
                  mock.patch.object(admission_client, "placement_status", side_effect=status),
                  mock.patch.object(admission_client, "claim_failure", return_value=settled) as decline,
                  mock.patch.object(admission_client, "cancel_placement") as cancel,
                  mock.patch.object(gate, "run_tests_only", side_effect=run) as run_tests):
                with self.assertRaisesRegex(SystemExit, "fixture wait"):
                    _ = gate.main(arguments)
                os.environ[waits.WAIT_RESUME_ENV] = str(source / "controller.json")
                self.assertEqual(gate.main(arguments), 0)
            admit.assert_called_once()
            decline.assert_called_once_with(failure)
            place.assert_called_once_with(request)
            cancel.assert_called_once()
            self.assertEqual(run_tests.call_count, 3)

    def test_resumed_prepared_gate_keeps_fast_track_imports(self) -> None:
        path = "scripts/hooks/fixture.py"
        imports = json.dumps([path])
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            environment = {"BUILDLOG_PREPARED_COPY": str(source), FAST_TRACK_IMPORTS: imports}
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                  mock.patch.object(gate, "checked_gate_target", return_value=gate.LocalGateTarget("fixture")),
                  mock.patch.object(gate, "run_tests_only", return_value=0) as run):
                arguments = ("--tests-only", "--repo", str(source))
                self.assertEqual(gate.main(arguments), 0)
                self.assertEqual(os.environ[FAST_TRACK_IMPORTS], imports)
                os.environ[waits.WAIT_RESUME_ENV] = str(source / "controller.json")
                self.assertEqual(gate.main(arguments), 0)
                self.assertEqual(os.environ[FAST_TRACK_IMPORTS], imports)
            actual = [cast(gate.GateArguments, call.args[0]).imports for call in run.call_args_list]
            self.assertEqual(actual, [(path,), (path,)])

    def test_resumed_nightly_uses_the_types_only_request(self) -> None:
        from scripts.aws_target import cloud_gate_run

        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            (source / "scripts").mkdir()
            followup = ("gate.py", "--types-only", "--merge-branch", "main")
            args = gate.GateArguments(command=followup, gate_job=gate_job_for_command(followup),
                                      types_only=True, merge_branch="main", prepared_copy=True)
            admitted = self.admission(source, followup, target="claude-aws")
            first = placed("aws").assignment
            second = admission_wire.read_assignment(admitted.assignment_file).assignment
            check = gate.GateJobResult("types", "basedpyright", 0, 1, "", kind=gate.GateJobKind.TYPE_CHECK)
            tree = gate.checked_git(source, "rev-parse", "HEAD^{tree}")
            candidates = gate_names(("claude-aws",))

            with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(gate, "checked_gate_target", return_value=gate.AwsGateAssignment(first)) as first_target,
                  mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                  mock.patch.object(gate, "gate_state_dir", return_value=source / ".git"),
                  mock.patch("scripts.build_targets.gate_targets.is_claude_gate_source", return_value=True),
                  mock.patch.object(first_step, "gate_targets", return_value=candidates),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit,
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(admission_client, "cancel_placement") as cancel,
                  mock.patch.object(cloud_gate_run, "working_tree", return_value=(tree, set())),
                  mock.patch.object(cloud_gate_run, "route", side_effect=(SystemExit("fixture wait"), gate.GateRun((check,), 1, 0))) as route):
                with self.assertRaisesRegex(SystemExit, "fixture wait"):
                    _ = gate.type_check(args, source, lambda: gate.NO_GATE_ASSIGNMENT)
                os.environ[waits.WAIT_RESUME_ENV] = str(source / "controller.json")
                self.assertEqual(gate.type_check(args, source, lambda: gate.AwsGateAssignment(second)), 0)

            admit.assert_called_once_with(followup, source, targets=candidates, no_handoff=False)
            first_target.assert_not_called()
            cancel.assert_called_once()
            self.assertEqual(route.call_count, 2)
            self.assertEqual([call.kwargs["assignment"] for call in route.call_args_list], [second, second])
            self.assertEqual([call.kwargs["selected"] for call in route.call_args_list],
                             [gate.TreeSelection((), tree), gate.TreeSelection((), tree)])

    def test_gate_recovery_keeps_placement_status_when_finish_fails(self) -> None:
        checkpoint = ["--merge-branch", "main", "--unit-branch", "fixture", "--checkpoint", "tip",
                      "--previous-checkpoint", "base", "--unit", "fixture", "--phase", "1"]
        for arguments in (checkpoint, ["--tests-only"]):
            for status, refusal in (
                (GATE_PRELAUNCH_REFUSED_STATUS, gate.MacLinuxTookNoRun("fixture guest took no run")),
                (GATE_UNSETTLED_LAUNCH_STATUS, gate.GateSettlementPending("fixture guest end is unproven")),
            ):
                with (self.subTest(arguments=arguments, status=status), tempfile.TemporaryDirectory() as directory,
                      mock.patch.dict(os.environ, {"BUILDLOG_PLACEMENT_FILE": str(Path(directory) / "assignment")}),
                      mock.patch.object(gate, "current_gate_placement", return_value=placed("mac-linux")),
                      mock.patch.object(gate, "gate_state_dir", return_value=Path(directory)),
                      mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                      mock.patch.object(copies, "source_owner", return_value=""),
                      mock.patch.object(gate, "gate_production", return_value=Path(directory)),
                      mock.patch.object(gate, "merge_checkpoint", side_effect=refusal),
                      mock.patch.object(gate, "run_gate_suites", side_effect=refusal),
                      mock.patch.object(gate.GateRecovery, "finish",
                                        side_effect=PermissionError("fixture recovery cleanup failed")) as finish,
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(gate.main(arguments), status, errors.getvalue())
                    finish.assert_called_once()
                    self.assertIn(str(refusal), errors.getvalue())
                    self.assertIn("fixture recovery cleanup failed", errors.getvalue())

    def test_direct_affected_gate_keeps_placement_status_through_folder_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--affected", "--repo", str(source))
            for status, failed_cleanup in ((GATE_PRELAUNCH_REFUSED_STATUS, ""),
                                           (GATE_PRELAUNCH_REFUSED_STATUS, "folder"),
                                           (GATE_UNSETTLED_LAUNCH_STATUS, "folder"),
                                           (GATE_PRELAUNCH_REFUSED_STATUS, "admission")):
                with self.subTest(status=status, failed_cleanup=failed_cleanup):
                    admitted = self.admission(source, ("gate.py", *arguments))
                    owned = admitted.grant
                    assert isinstance(owned, first_step.OwnedGatePlacement)
                    cleanup_error = (PermissionError("fixture admission cleanup failed")
                                     if failed_cleanup == "admission" else None)
                    detail = ("fixture guest took no run" if status == GATE_PRELAUNCH_REFUSED_STATUS
                              else "fixture guest end remains unproven")
                    with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                          mock.patch.object(first_step, "gate_targets",
                              return_value=gate_names(("mac-linux",))),
                          mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(source / ".git")),
                          mock.patch.object(first_step, "_gate_request", return_value=owned.request),
                          mock.patch.object(first_step, "_placement_grant", return_value=owned.grant),
                          mock.patch.object(admission_client, "cancel_placement", side_effect=cleanup_error) as cancel,
                          mock.patch.object(admission_client, "request_settlement",
                                            side_effect=admission_wire.AdmissionUnavailable("fixture settlement failure")),
                          redirect_stderr(io.StringIO()) as errors):
                        result = self.run_affected_gate(source, arguments, status=status, detail=detail,
                            folder_cleanup_error="fixture folder cleanup failed" if failed_cleanup == "folder" else "")
                    self.assertEqual(result, status, errors.getvalue())
                    cancel.assert_called_once()
                    self.assertIn(detail, errors.getvalue())
                    if failed_cleanup:
                        self.assertIn(f"fixture {failed_cleanup} cleanup failed", errors.getvalue())

    def test_named_gate_refuses_an_inherited_assignment_for_a_different_source(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            test = source / "scripts/lib/test_fixture.py"
            test.parent.mkdir(parents=True)
            test.touch()
            path = source / ".git" / "assignment.json"
            key = treekey.tree_key(str(source))
            assert key is not None
            owner = placement.SubmittingOwner(host_name(), os.getpid(), "fixture-start")
            assignment = replace(placed("natedev").assignment, owner=owner,
                                 source_key=execution_identity.SourceKeyKnown(key))
            identity = build_hold.ProcessIdentity(owner.pid, owner.start_time)
            grant = admission_wire.Assignment(assignment)
            admission_client.write_assignment(path, grant)
            inherited = first_step.FirstStepAdmission(CopyQueuePosition(assignment.episode, assignment.since),
                                                       first_step.InheritedGatePlacement(grant), path)
            _ = (source / "edit.txt").write_text("Changed since placement.\n")
            response = admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
                assignment, placement.CurrentAssignment(), placement.NoProviderClaim()))
            for flag in ("--tests-only", "--affected"):
                with self.subTest(flag=flag):
                    arguments = (flag, "--module", "lib/test_fixture.py", "--repo", str(source / ".." / source.name))
                    with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"],
                                                       "BUILDLOG_PLACEMENT_FILE": str(path),
                                                       "BUILDLOG_PLACEMENT_EPISODE": assignment.episode}, clear=True),
                          mock.patch.object(build_hold, "caller_processes", return_value=frozenset({identity})),
                          mock.patch.object(admission_client, "placement_status", return_value=response),
                          mock.patch.object(gate, "test_run_folder", return_value=nullcontext()),
                          mock.patch.object(gate, "run_tests_only", return_value=0) as run,
                          redirect_stderr(io.StringIO()) as errors):
                        if flag == "--affected":
                            with (mock.patch.object(first_step, "gate_targets", return_value=gate_names(("natedev",))),
                                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(inherited))):
                                result = self.run_affected_gate(source, arguments)
                        else:
                            result = gate.main(arguments)
                        self.assertEqual(result, 1)
                    self.assertIn("source does not match", errors.getvalue())
                    run.assert_not_called()

    def test_direct_gate_refuses_a_missing_module_before_admission(self) -> None:
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
              mock.patch.object(first_step, "admitted_run") as admit,
              mock.patch.object(gate, "run_tests_only") as run,
              redirect_stderr(io.StringIO()) as errors):
            source = self.checkout(folder)
            status = gate.main(["--tests-only", "--repo", str(source), "--module", "lib/test_missing.py"])
        self.assertEqual(status, 1)
        self.assertIn("--module 'lib/test_missing.py' does not name a test module", errors.getvalue())
        admit.assert_not_called()
        run.assert_not_called()

    def test_prepared_gate_accepts_a_symlinked_module_that_discovery_accepts(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source = base / "checkout"
            shared = base / "sibling/test_shared.py"
            shared.parent.mkdir()
            shared.touch()
            module = "lib/test_shared.py"
            link = source / "scripts" / module
            link.parent.mkdir(parents=True)
            link.symlink_to(shared)
            self.assertEqual(discover_test_modules(source), [("lib", link)])
            with (mock.patch.dict(os.environ, {}, clear=True),
                  mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
                  mock.patch.object(gate, "run_tests_only", return_value=0) as run):
                self.assertEqual(prepared_gate_main(["--tests-only", "--repo", str(source), "--module", module]), 0)
            args, mode, target = cast(tuple[gate.GateArguments, gate.SuiteMode, gate.GateTarget], run.call_args.args)
            self.assertEqual((args.modules, mode, target), ([module], gate.SuiteMode.GATE, "natedev"))

    def test_prepared_gate_refuses_an_assignment_for_a_different_source(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            arguments = ("--tests-only", "--repo", str(source / ".." / source.name))
            admitted = self.admission(source, ("gate.py", *arguments))
            _ = (source / "edit.txt").write_text("Changed since placement.\n")
            with (mock.patch.dict(os.environ, {**CHECKOUT_SETTINGS, "PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(treekey, "read_tree_key", wraps=treekey.read_tree_key) as key,
                  mock.patch.object(gate, "run_tests_only", return_value=0) as run,
                  redirect_stderr(io.StringIO()) as errors):
                admitted.handoff(source)
                self.assertEqual(prepared_gate_main(arguments), 1)
            key.assert_called_once_with(str(source))
            self.assertIn("source does not match", errors.getvalue())
            run.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()

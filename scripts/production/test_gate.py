"""Gate checkpoint contracts."""

from __future__ import annotations

import ast
from scripts.build_queue import admission_client, admission_records, admission_wire, execution_identity, first_step, placement, queue_place
from scripts.build_queue.admission_jobs import StepJob
from scripts.build_targets.gate_targets import caller_gate_targets

from scripts.agents import remote
from scripts.build_hold import build_hold
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

import unittest
import fcntl

import io
import importlib.util
import json
import os
import py_compile
from pathlib import Path
import re
import resource
import select
import shlex
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
import time
import traceback
from collections.abc import Callable, Generator, Sequence
from typing import IO, cast, final, override
from contextlib import AbstractContextManager, ExitStack, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, tzinfo
from unittest import mock
from scripts.build_targets import mac_linux
from scripts.buildlog import treekey
from scripts.buildlog.store import host_name
from scripts.direct.wait_for_test_state import wait_until
from scripts.copies import caller_env, copies
from scripts.lib import folder_publication
from scripts.lib import removal_approval
from scripts.lib import (build_folders, conf, conf_fixture, output_sweep_request, process_group, removal_guard, scratch,
                         session_folder, testing_folders, waiting_rows, waits)
from scripts.lib.build_copies import CopyQueuePosition
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.build_steps import (
    GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, gate_job_for_command,
)
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.process_start import Gone, Started, Zombie, process_start
from scripts.lib.socket_test_support import short_socket_address_examples
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_review, gate, promotion, staff
from scripts.build_queue.step_estimator import read_measures
from scripts.production.gate_modules import FAST_TRACK_IMPORTS, GateRefused, discover_test_modules
from scripts.production.test_change_review import ProducerFixture
from scripts.production.staff_test_support import (
    build_fixture_sessions, fixture_member, fixture_unit_location, isolated_source_readers, isolated_staff_file, source_environment,
)
from scripts.production.gate_handoff_test_support import GATE_EVENTS, record_gate_event
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.gate_test_support import (
    fixture_type_folders, prepared_gate_main,
    FIXTURE_FOLDERS, MergeGateFixture, SUITE_MODULE, gate_suites, write_nightly_child_program,
)
from scripts.production.test_gate_default_placement import placed
from scripts.test_times.gate_record import GateTimeLimit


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
        if path.suffix == ".py" and root_prefix in source and gate_name in source:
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

    def test_only_legacy_move_and_guest_isolation_name_the_old_roots(self) -> None:
        memory, gate_key, root_reader = _OLD_MEMORY_ROOT, _OLD_GATE_KEY, _OLD_ROOT_READER
        checkout = Path(__file__).resolve().parents[2]
        # List 542 tip B removes these lines.
        move_worker = {
            ("config/build_folders.conf", f"{gate_key}={memory}"),
            ("scripts/lib/build_folders.py", f"def {root_reader}() -> Path:"),
            ("scripts/lib/build_folders.py", f'return Path(folder_publication.folder_settings().text("{gate_key}"))'),
            ("scripts/disks/cleanup_old_folders.py",
             f"gate = build_folders.{root_reader}() if mode is CleanupMode.MOVE_GATE_GIT else gate_protection_root()"),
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
        # List 542 tip B removes these lines.
        move_fixtures = {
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
        }
        # bob, List 542 choice c: the AWS gate box keeps its suites in memory until nate answers.
        aws_box = {
            ("scripts/aws_target/gate_box.py",
             f"suite_location = gate_runner.GateBoxParent(build_folders.{root_reader}())"),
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
        allowed = (move_worker | guest_parent | guest_isolation | removal_isolation | move_fixtures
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

    def _remove_finished_build_output(self) -> None:
        from scripts.lib import finished_output
        from scripts.lint import sweep
        from scripts.lint.memory_test_support import config_environment, write_config_fixture

        with tempfile.TemporaryDirectory(prefix="gate-key-probe-") as folder:
            root = Path(folder).resolve()
            build = root / "build"
            worktrees = root / "worktrees"
            (worktrees / "sample").mkdir(parents=True)
            output = build / "sample" / "worker" / "done"
            output.mkdir(parents=True)
            (output / "artifact").touch()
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

        def record_git(repo: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            result = git(repo, *arguments, check=check)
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
    def test_compile_writes_hash_checked_files_beside_the_sources_and_skips_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            (repo / "scripts/lib").mkdir(parents=True)
            source, test = repo / "scripts/lib/helper.py", repo / "scripts/lib/test_helper.py"
            _ = source.write_text("VALUE = 1\n")
            _ = test.write_text("VALUE = 2\n")
            previous = sys.pycache_prefix
            with mock.patch.object(sys, "pycache_prefix", str(Path(temporary) / "inherited")):
                gate.compile_bytecode(repo)
                self.assertEqual(sys.pycache_prefix, str(Path(temporary) / "inherited"))
            self.assertEqual(sys.pycache_prefix, previous)
            self.assertFalse((Path(temporary) / "inherited").exists())
            compiled = source.parent / "__pycache__" / f"helper.{sys.implementation.cache_tag}.pyc"
            # Flags 3 mark a file that checks the hash of its source at each import.
            self.assertEqual(int.from_bytes(compiled.read_bytes()[4:8], "little"), 3)
            self.assertEqual(list(repo.rglob("*.pyc")), [compiled])

    def test_a_second_compile_keeps_current_files_and_compiles_changed_and_stale_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary) / "repo"
            (repo / "scripts/lib").mkdir(parents=True)
            sources = {name: repo / f"scripts/lib/{name}.py" for name in ("unchanged", "changed", "timestamp", "magic")}
            for name, source in sources.items():
                _ = source.write_text(f"NAME = {name!r}\n")
            gate.compile_bytecode(repo)
            compiled = {name: Path(importlib.util.cache_from_source(str(source))) for name, source in sources.items()}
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
        for arguments in (("--nightly",), ("--checkpoint", "fixture")):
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

                    with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
                          mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                          mock.patch.object(admission_client, "request_settlement", side_effect=settle),
                          mock.patch.object(queue_place, "wait_for_placement") as again,
                          mock.patch.object(gate, "run_tests_only", side_effect=run),
                          redirect_stderr(io.StringIO()) as errors):
                        if flag == "--affected":
                            with (mock.patch.object(first_step, "gate_targets",
                                                    return_value=caller_gate_targets(("mac-linux",))),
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
            with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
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
            with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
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

            with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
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

            environment = {"PATH": os.environ["PATH"], "BUILDLOG_PREPARED_COPY": str(source)}
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                  mock.patch.object(first_step, "gate_targets", return_value=caller_gate_targets(("claude-aws", "natedev"))),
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

    def test_resumed_nightly_uses_the_types_only_request_and_keeps_its_tests(self) -> None:
        from scripts.aws_target import cloud_gate_run

        with tempfile.TemporaryDirectory() as folder:
            source = self.checkout(folder)
            (source / "scripts").mkdir()
            commit = gate.checked_git(source, "rev-parse", "HEAD")
            command = ("gate.py", "--nightly", "--merge-branch", "main", "--nightly-copy-commit", commit)
            args = gate.GateArguments(command=command, gate_job=gate_job_for_command(command), nightly=True,
                                      merge_branch="main", nightly_copy_commit=commit)
            followup = ("gate.py", "--types-only", "--merge-branch", "main")
            admitted = self.admission(source, followup, target="claude-aws")
            first = placed("aws").assignment
            second = admission_wire.read_assignment(admitted.assignment_file).assignment
            test = gate.GateJobResult("fixture", "test_fixture.py", 0, 1, "")
            check = gate.GateJobResult("types", "basedpyright", 0, 1, "", kind=gate.GateJobKind.TYPE_CHECK)
            tree = gate.checked_git(source, "rev-parse", "HEAD^{tree}")
            candidates = caller_gate_targets(("claude-aws",))

            with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(gate, "checked_gate_target", return_value=gate.AwsGateAssignment(first)) as first_target,
                  mock.patch.object(gate, "nightly_owner", return_value="fixture"),
                  mock.patch.object(gate, "gate_state_dir", return_value=source / ".git"),
                  mock.patch.object(gate, "_sweep_nightly_build_folders"),
                  mock.patch.object(gate, "record_main_red") as record,
                  mock.patch("scripts.build_targets.gate_targets.is_claude_gate_source", return_value=True),
                  mock.patch.object(first_step, "gate_targets", return_value=candidates),
                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(admitted)) as admit,
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(admission_client, "cancel_placement") as cancel,
                  mock.patch.object(cloud_gate_run, "working_tree", return_value=(tree, set())),
                  mock.patch.object(cloud_gate_run, "route", side_effect=(gate.GateRun((test,), 1, 0),
                      SystemExit("fixture wait"), gate.GateRun((check,), 1, 0))) as route):
                with self.assertRaisesRegex(SystemExit, "fixture wait"):
                    _ = gate.nightly(args, source)
                os.environ[waits.WAIT_RESUME_ENV] = str(source / "controller.json")
                self.assertEqual(gate.nightly(args, source), 0)

            admit.assert_called_once_with(followup, source, targets=candidates, inherit_placement=False)
            first_target.assert_called_once()
            cancel.assert_called_once()
            self.assertEqual(route.call_count, 3)
            self.assertEqual([call.kwargs["assignment"] for call in route.call_args_list], [first, second, second])
            self.assertEqual([call.kwargs["selected"] for call in route.call_args_list],
                             [gate.ALL_MODULES, gate.TreeSelection((), tree), gate.TreeSelection((), tree)])
            record.assert_called_once()
            run = cast(gate.GateRun, record.call_args.args[1])
            self.assertEqual([(job.suite, job.module) for job in run.jobs],
                             [(test.suite, test.module), (check.suite, check.module)])

    def test_wrapped_nightly_places_the_fetched_checkout(self) -> None:
        from scripts.production import nightly_run

        with (tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as fetched,
              tempfile.TemporaryDirectory() as git_config):
            environment = fixture_git_environment(Path(git_config))
            with mock.patch.dict(os.environ, environment, clear=True):
                source = self.checkout(folder)
                checkout = self.checkout(fetched)
            _ = (checkout / "change").write_text("New nightly content\n")
            commit = commit_repository(checkout, "Fetched", "change", env=environment)
            _ = subprocess.run(["git", "-C", folder, "fetch", str(checkout), f"{commit}:refs/remotes/origin/main"],
                               env=environment, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            script = checkout / "scripts/production/gate.py"
            script.parent.mkdir(parents=True)
            script.touch()
            shim = checkout / "scripts/lib/py"
            shim.parent.mkdir()
            shim.touch()
            arguments = ("--nightly", "--merge-branch", "main", "--unit", "fixture", "--repo", str(source))
            launcher = ("scripts/production/gate.py", *arguments)
            with mock.patch.dict(os.environ, environment, clear=True):
                old = self.admission(source, launcher)
                new = self.admission(checkout, ("gate.py", *arguments))
            previous = admission_wire.read_assignment(old.assignment_file).assignment
            owned = new.grant
            assert isinstance(owned, first_step.OwnedGatePlacement)
            targets = caller_gate_targets(("mac-linux",))

            def standing(_unit: str, repo: Path, policy: copies.SourcePolicy, **_options: object) -> nullcontext[Path]:
                self.assertEqual(repo, source)
                if policy == copies.CommittedSource(copies.commit_at(source, "HEAD")):
                    return nullcontext(source)
                self.assertEqual(policy, copies.CommittedSource(commit))
                return nullcontext(checkout)

            def launch(command: Sequence[str], *, env: dict[str, str], **_options: object) -> subprocess.CompletedProcess[str]:
                with mock.patch.dict(os.environ, env, clear=True):
                    return subprocess.CompletedProcess(command, gate.main(command[1:]))

            def launch_prepared(command: Sequence[str], *, environment: dict[str, str],
                                **_options: object) -> subprocess.CompletedProcess[str]:
                return launch(command, env=environment)

            def child(command: Sequence[str], repo: Path, startup: gate.NightlyChild, *,
                      prepared: bool) -> subprocess.CompletedProcess[str]:
                self.assertTrue(prepared)
                self.assertEqual(repo, checkout)
                self.assertEqual(command[-4:], ["--repo", str(checkout), "--nightly-copy-commit", commit])
                self.assertEqual(os.environ["BUILDLOG_PLACEMENT_FILE"], str(new.assignment_file))
                startup.state = gate.NightlyChildState.OWNED
                return subprocess.CompletedProcess(command, 0)

            with (mock.patch.dict(os.environ, {**environment,
                                                "BUILDLOG_PLACEMENT_FILE": str(old.assignment_file),
                                                "BUILDLOG_PLACEMENT_EPISODE": previous.episode}, clear=True),
                  mock.patch.object(gate, "nightly_git"), mock.patch.object(scratch, "copy_lock", return_value=nullcontext()),
                  mock.patch.object(copies, "standing", side_effect=standing),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(source)),
                  mock.patch.object(copies, "caller_owner", return_value="fixture"),
                  mock.patch.object(copies, "launch_command", side_effect=launch),
                  mock.patch.object(copies, "run_prepared_gate", side_effect=launch_prepared),
                  mock.patch.object(first_step, "gate_targets", return_value=targets),
                  mock.patch.object(first_step, "_gate_request", return_value=owned.request) as request,
                  mock.patch.object(first_step, "_placement_grant", return_value=owned.grant),
                  mock.patch.object(build_folders, "tool_folder", return_value=nullcontext(new.assignment_file.parent)),
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(old)),
                  mock.patch.object(admission_client, "cancel_placement"),
                  mock.patch.object(gate, "run_nightly_child", side_effect=child) as run, ExitStack() as reports):
                _ = reports.enter_context(mock.patch.object(gate, "_sweep_nightly_build_folders"))
                not_run = reports.enter_context(mock.patch.object(nightly_run, "tell_not_run"))
                for entry, replaces in (("run", ()), ("gate-step", ()), ("run", ("142:315", "182:425"))):
                    with self.subTest(entry=entry, replaces=replaces):
                        request.reset_mock()
                        run.reset_mock()
                        not_run.reset_mock()
                        args = copies.CopyArguments(repo=folder, replaces=list(replaces))
                        if entry == "gate-step":
                            status = copies.run_gate_step(args, launcher)
                        else:
                            status = copies.run_copy(args, launcher, copies.CommittedSource("HEAD"), copies.NO_MERGE)
                        self.assertEqual(status, 0)
                        request.assert_called_once()
                        self.assertEqual(request.call_args.args[:3], (("gate.py", *arguments), checkout, targets))
                        expected = (admission_wire.RunIdentity(142, "315"),
                                    admission_wire.RunIdentity(182, "425")) if replaces else ()
                        self.assertEqual(request.call_args.args[-1], expected)
                        run.assert_called_once()
                        not_run.assert_not_called()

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
                    with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
                          mock.patch.object(first_step, "gate_targets",
                              return_value=caller_gate_targets(("mac-linux",))),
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
                    with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"], "BUILDLOG_PLACEMENT_FILE": str(path),
                                                       "BUILDLOG_PLACEMENT_EPISODE": assignment.episode}, clear=True),
                          mock.patch.object(build_hold, "caller_processes", return_value=frozenset({identity})),
                          mock.patch.object(admission_client, "placement_status", return_value=response),
                          mock.patch.object(gate, "test_run_folder", return_value=nullcontext()),
                          mock.patch.object(gate, "run_tests_only", return_value=0) as run,
                          redirect_stderr(io.StringIO()) as errors):
                        if flag == "--affected":
                            with (mock.patch.object(first_step, "gate_targets", return_value=caller_gate_targets(("natedev",))),
                                  mock.patch.object(first_step, "admitted_run", return_value=nullcontext(inherited))):
                                result = self.run_affected_gate(source, arguments)
                        else:
                            result = gate.main(arguments)
                        self.assertEqual(result, 1)
                    self.assertIn("source does not match", errors.getvalue())
                    run.assert_not_called()

    def test_direct_gate_refuses_a_missing_module_before_admission(self) -> None:
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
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
            with (mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True),
                  mock.patch.object(admission_client, "placement_status", return_value=self.placement_status(admitted)),
                  mock.patch.object(treekey, "tree_key_read", wraps=treekey.tree_key_read) as key,
                  mock.patch.object(gate, "run_tests_only", return_value=0) as run,
                  redirect_stderr(io.StringIO()) as errors):
                admitted.handoff(source)
                self.assertEqual(prepared_gate_main(arguments), 1)
            key.assert_called_once_with(str(source))
            self.assertIn("source does not match", errors.getvalue())
            run.assert_not_called()


@final
class MergeGateCheckpointTests(MergeGateFixture):
    @override
    def bind_fixture(self, root: Path) -> None:
        super().bind_fixture(root)
        self.environment = {
            **fixture_git_environment(root.parent),
            **{key: value for key, value in self.environment.items() if not key.startswith("GIT_")},
            "GIT_CONFIG_SYSTEM": os.devnull,
            "SHOWRUNNER_STATE_DIR": str(Path(self.environment["HOME"]) / ".local/state/showrunner"),
        }

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", self.environment))
        _ = fixture_member("showrunner", name="unrelated")
        _ = fixture_member("showrunner", name="quiet", doc=staff.LiveDoc(remote.local_machine(), self.quiet_production))
        environment = source_environment(self.root / "staff-sources")
        environment["NOTIFIER_STATE_DIR"] = self.environment["NOTIFIER_STATE_DIR"]
        self.environment.update(environment)
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(isolated_source_readers())
        # List 2607: the fixture changes go on List items L1 and L2 of this test's List.
        fixture_list_items(self.environment, 1, 2, 3, 4)

    def review_producer(self, doc: Path) -> staff.StaffId:
        """Give the checkpoint unit a private staff record and a `.unit.toml` whose plan names its checkpoints."""
        self.write(self.unit / ".unit.toml", 'plan = "docs/plans/fixture.md"\nresponsibilities = []\n')
        exclude = Path(self.git(self.unit, "rev-parse", "--git-path", "info/exclude"))
        exclude = exclude if exclude.is_absolute() else self.unit / exclude
        self.write(exclude, (exclude.read_text() if exclude.exists() else "") + ".unit.toml\n")
        runner = fixture_member("showrunner", name="fixture-showrunner", runtime_id=staff.caller_identity(),
                                doc=staff.LiveDoc(remote.local_machine(), doc))
        self.environment.update(build_fixture_sessions(runner.current_session))
        self.environment["CLAUDE_CODE_SESSION_ID"] = runner.current_session
        unit = fixture_unit_location(runner, "fixture", self.unit)
        return unit.id

    def install_rollback_prepare_hook(self, body: str) -> Path:
        hook = self.checkout / ".git/hooks/reference-transaction"
        marker = self.checkout / ".git/rollback-prepare"
        # Git runs the hook for each phase of each ref update; sh skips the phases the check ignores.
        program = hook.with_name("reference-transaction.py")
        self.write(hook, f'#!/bin/sh\n[ "$1" = prepared ] || exit 0\nexec {shlex.quote(sys.executable)} '
                   + f'{shlex.quote(str(program))} "$@"\n')
        self.write(program, f'''import sys
from pathlib import Path

rows = [line.split() for line in sys.stdin]
merge = next((old for old, new, ref in rows
              if new == {self.base!r} and ref in ("HEAD", "refs/heads/integration")), "")
if sys.argv[1] != "prepared" or not merge:
    raise SystemExit(0)
Path({str(marker)!r}).write_text(merge)
{body}
''')
        hook.chmod(0o755)
        return marker

    def test_checkout_holds_a_shared_copy_lock_through_suites_and_releases_it_on_error(self) -> None:
        copies = self.root / "copies"
        checkout = copies / "show-maker" / "21-gate"
        checkout.parent.mkdir(parents=True)
        _ = self.git(self.checkout, "clone", str(self.checkout), str(checkout))
        self.environment["SCRATCH_COPIES_ROOT"] = str(copies)
        with mock.patch.dict(os.environ, self.environment):
            commit = self.git(checkout, "rev-parse", "HEAD")
            scratch.register_copy(checkout, task="gate:fixture", owner_unit="fixture",
                                  source_path=str(self.checkout), source_commit=commit,
                                  copy_commit=commit, target_mode="none", seed_source="", borrows_from="")
        observed: list[Path] = []

        def suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            self.assertEqual(repo, checkout)
            with scratch.busy_path(repo).open("a") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
            observed.append(repo)
            raise GateRefused("injected suite stop")

        with mock.patch.object(gate, "run_suites", side_effect=suites):
            result = self.run_gate("--tests-only", "--checkout", str(checkout))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("injected suite stop", result.stderr)
        self.assertEqual(observed, [checkout])
        excludes = (checkout / ".git/info/exclude").read_text().splitlines()
        self.assertEqual(excludes.count("/.claude-busy"), 1)
        self.assertEqual(excludes.count("/.scratch.json"), 1)
        with scratch.busy_path(checkout).open("a") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_checkpoint_names_its_unit_before_admission_and_suites(self) -> None:
        observed: list[str] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append(os.environ[admission_records.BUILDLOG_UNIT])
            return gate.GateRun((), 0, 0, tests_reused=True)

        @contextmanager
        def admit(command: Sequence[str], source: Path, *, targets: placement.GateTargets,
                  no_handoff: bool) -> Generator[object]:
            self.assertEqual(command[0], 'gate.py')
            self.assertEqual(source, self.checkout)
            self.assertEqual(targets.names, ("natedev",))
            self.assertTrue(no_handoff)
            self.assertEqual(os.environ[admission_records.BUILDLOG_UNIT], "fixture")
            self.assertEqual(self.git(source, 'rev-parse', 'HEAD^2'), self.checkpoint)
            yield mock.Mock(spec=first_step.FirstStepAdmission, grant=first_step.InheritedGatePlacement(assignment))

        assignment = placed('natedev')
        with (mock.patch.object(gate, "run_suites", side_effect=suites),
              mock.patch.object(first_step, "gate_targets",
                  return_value=caller_gate_targets(("natedev",))),
              mock.patch.object(first_step, 'admitted_run', side_effect=admit) as admitted,
              mock.patch.object(gate, 'current_gate_placement', side_effect=[gate.NO_GATE_ASSIGNMENT, assignment])):
            result = self.run_gate()
        admitted.assert_called_once()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, ["fixture"])

    def test_direct_checkpoint_gate_submits_its_recorded_delivery_item(self) -> None:
        fixture_list_items(self.environment, 2467)
        checkpoint = self.checkpoint_commit(
            "Checkpoint work\n\nChange-Review: none — fixture\nChange-Review-Item: L2467")
        self.environment.update(copies.item_environment(admission_records.MISSING_ITEM))
        expected = admission_records.ItemRecord("L2467", "DELIVERY_RECORD")
        assignment = placed("natedev")

        @contextmanager
        def admit(*_arguments: object, **_options: object) -> Generator[object]:
            self.assertEqual(copies.inherited_job_item(), expected)
            yield mock.Mock(spec=first_step.FirstStepAdmission, grant=first_step.InheritedGatePlacement(assignment))

        def suites(*_arguments: object, **_options: object) -> gate.GateRun:
            self.assertEqual(copies.inherited_job_item(), expected)
            return gate.GateRun((), 0, 0, tests_reused=True)

        with (mock.patch.object(gate, "run_suites", side_effect=suites) as run,
              mock.patch.object(first_step, "gate_targets", return_value=caller_gate_targets(("natedev",))),
              mock.patch.object(first_step, "admitted_run", side_effect=admit) as admitted,
              mock.patch.object(gate, "current_gate_placement", side_effect=[gate.NO_GATE_ASSIGNMENT, assignment])):
            result = self.run_gate("--phase", "2", checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        admitted.assert_called_once()
        run.assert_called_once()
        self.assertIn("Change-Review-Item: L2467", self.git(self.checkout, "log", "-1", "--format=%B"))

    def test_natedev_type_check_uses_the_configured_node_heap(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        _ = write_config_fixture(config, "type_checker_heap_mib=7168\n")
        checker = self.bin / "node-options-checker"
        self.write(checker, '#!/bin/sh\nprintf "%s\\n" "$NODE_OPTIONS" "0 errors, 0 warnings, 0 notes"\n')
        checker.chmod(0o755)
        self.environment["GATE_BASEDPYRIGHT"] = str(checker)
        self.environment["NODE_OPTIONS"] = "--no-warnings"

        result = self.run_gate("--types-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("\n  --no-warnings --max-old-space-size=7168\n", result.stdout)

    def test_natedev_type_reservation_covers_the_configured_node_heap(self) -> None:
        config = Path(self.environment["CONF_DIR"]) / "gate.conf"
        _ = write_config_fixture(config, "type_checker_heap_mib=7168\n")
        peaks = Path(self.environment["GATE_STATE_DIR"]) / "types_peak_mib.json"
        gate.save_measures(peaks, {"scripts": 4500.0})

        with mock.patch.object(gate.SampledRSSAdmission, "reserve", autospec=True,
                               side_effect=gate.SampledRSSAdmission.reserve) as reserve:
            result = self.run_gate("--types-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call.args[2] for call in reserve.call_args_list],
                         [7424] * len(fixture_type_folders(self.suites)))

    def test_only_a_main_checkpoint_push_submits_the_sweep(self) -> None:
        def publish_legacy(args: gate.GateArguments) -> Path:
            args.legacy_direct_main = args.merge_branch == "main"
            return self.quiet_production

        for branch, checkout in (("integration", self.checkout), ("main", self.main)):
            with (self.subTest(branch=branch),
                  mock.patch.object(gate, "gate_production", side_effect=publish_legacy),
                  mock.patch.object(gate, "run_gate_suites", return_value=gate.GateRun((), 0, 0, tests_reused=True)),
                  mock.patch.object(output_sweep_request, "submit_unused_folder_sweep") as submit):
                result = self.run_gate("--repo", str(checkout), "--merge-branch", branch)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.git(self.origin, "rev-parse", branch), self.git(checkout, "rev-parse", "HEAD"))
                if branch == "main":
                    submit.assert_called_once_with(checkout)
                else:
                    submit.assert_not_called()

    def test_the_gate_and_a_tests_only_run_name_an_owner_with_no_session(self) -> None:
        # A gate under systemd, or with no session, still names who started its queue requests.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        self.environment.update(dict.fromkeys(admission_records.OWNER_VARIABLES, ""))
        with mock.patch.dict(os.environ, dict.fromkeys(admission_records.OWNER_VARIABLES, "")), \
             mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(admission_records, "family_owner",
                               return_value=admission_records.OwnerNotGiven("systemd · run-p1-i2.service")):
            merge = self.run_gate()
            tests_only = self.run_gate("--tests-only")
            self.assertFalse(admission_records.owner_given(os.environ))
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        self.assertEqual(tests_only.returncode, 0, tests_only.stdout + tests_only.stderr)
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "fixture"}, {"CLAUDE_SESSION_NAME": "verify"}])

    def test_a_tests_only_run_with_a_given_owner_does_not_read_the_copy_record(self) -> None:
        # A bad copy record never refuses a run whose caller gave an owner.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        given = {**dict.fromkeys(admission_records.OWNER_VARIABLES, ""), "CLAUDE_SESSION_NAME": "nightly"}
        self.environment.update(given)
        with mock.patch.dict(os.environ, given), mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(copies, "source_owner", side_effect=admission_records.CopyError("bad copy record")):
            result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, [{"CLAUDE_SESSION_NAME": "nightly"}])

    def test_a_tests_only_run_from_a_terminal_keeps_the_terminal_owner(self) -> None:
        # The terminal family names the owner, so the copy record does not replace it.
        observed: list[dict[str, str]] = []

        def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            observed.append({name: os.environ[name] for name in admission_records.OWNER_VARIABLES
                             if os.environ.get(name)})
            return gate.GateRun((), 0, 0, tests_reused=True)

        unset: dict[str, str] = dict.fromkeys(admission_records.OWNER_VARIABLES, "")
        self.environment.update(unset)
        with mock.patch.dict(os.environ, unset), mock.patch.object(gate, "run_suites", side_effect=suites), \
             mock.patch.object(admission_records, "family_owner", return_value=admission_records.TERMINAL_OWNER), \
             mock.patch.object(copies, "source_owner", return_value="verify"):
            result = self.run_gate("--tests-only")
            owner = admission_records.request_owner("")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(observed, [{}])
        assert isinstance(owner, admission_records.QueueCaller)
        self.assertEqual(owner.name, "terminal")

    def test_checkpoint_restores_the_unit_after_success_and_failure(self) -> None:
        checkpoint = gate.merge_checkpoint
        for previous in (None, "previous"):
            for outcome in ("pass", "red", "exception"):
                with self.subTest(previous=previous, outcome=outcome):
                    if previous is None:
                        _ = self.environment.pop(admission_records.BUILDLOG_UNIT, None)
                    else:
                        self.environment[admission_records.BUILDLOG_UNIT] = previous
                    restored: list[str | None] = []

                    def suites(_repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                        self.assertEqual(os.environ.get(admission_records.BUILDLOG_UNIT), "fixture")
                        if outcome == "exception":
                            raise GateRefused("injected suite failure")
                        return gate.GateRun(
                            (gate.GateJobResult("hooks", "test_first.py", int(outcome == "red"), 0, "fixture"),),
                            0, 0, tests_reused=True)

                    def merge(arguments: gate.GateArguments, target: str | gate.NoGateAssignment) -> int:
                        self.assertEqual(arguments.gate_job, StepJob("integrate", unit="fixture", branch="integration"))
                        try:
                            return checkpoint(arguments, target)
                        finally:
                            restored.append(os.environ.get(admission_records.BUILDLOG_UNIT))

                    with mock.patch.object(gate, "run_suites", side_effect=suites), \
                         mock.patch.object(gate, "merge_checkpoint", side_effect=merge):
                        result = self.run_gate()
                    self.assertEqual(result.returncode == 0, outcome == "pass", result.stdout + result.stderr)
                    self.assertEqual(restored, [previous])

    def test_legacy_checkout_merge_and_rollback_wait_for_review_publication(self) -> None:
        flock = fcntl.flock
        for operation in ("merge", "rollback"):
            state = self.state / operation
            with self.subTest(operation=operation), mock.patch.dict(self.environment, XDG_STATE_HOME=str(state)):
                checkout = self.root / f"legacy-{operation}"
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    lock_path = waiting_rows.journal_path().with_suffix(".lock")
                lock_path.parent.mkdir(parents=True)
                with lock_path.open("a") as publisher:
                    inode = os.fstat(publisher.fileno())
                    blocked_at: list[str] = []
                    expected = self.base
                    if operation == "merge":
                        flock(publisher, fcntl.LOCK_SH)

                    def fail_suites(repo: Path, **options: object) -> gate.GateRun:
                        nonlocal expected
                        self.assertEqual(options["source"], "checkpoint")
                        if operation == "rollback":
                            expected = self.git(repo, "rev-parse", "HEAD")
                            self.assertNotEqual(expected, self.base)
                            flock(publisher, fcntl.LOCK_SH)
                        raise GateRefused("fixture suite failure")

                    def observe_lock(lock: int | IO[str], mode: int) -> None:
                        descriptor = lock if isinstance(lock, int) else lock.fileno()
                        if mode == fcntl.LOCK_EX and os.path.samestat(os.fstat(descriptor), inode):
                            try:
                                flock(descriptor, mode | fcntl.LOCK_NB)
                            except BlockingIOError:
                                blocked_at.append(self.git(checkout, "rev-parse", "HEAD"))
                                flock(publisher, fcntl.LOCK_UN)
                            else:
                                return
                        flock(descriptor, mode)

                    with (mock.patch.object(gate, "run_gate_suites", side_effect=fail_suites),
                          mock.patch.object(fcntl, "flock", observe_lock)):
                        result = self.run_gate("--repo", str(checkout))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("fixture suite failure; merge undone, not pushed", result.stderr)
                self.assertEqual(blocked_at, [expected])
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.base)
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                self.assert_not_pushed()

    def test_rollback_and_recovery_keep_a_commit_made_during_the_suites(self) -> None:
        for change in ("commit", "amend"):
            state = self.state / change
            with self.subTest(change=change), mock.patch.dict(self.environment, GATE_STATE_DIR=str(state)):
                checkout = self.root / change
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                file = checkout / "concurrent.txt"
                changed_head = ""

                def suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                    nonlocal changed_head
                    self.assertEqual(repo, checkout)
                    self.write(file, "concurrent change\n")
                    _ = self.git(repo, "add", file.name)
                    commit_args = ("--amend", "--no-edit") if change == "amend" else ("-m", "concurrent change")
                    _ = self.git(repo, "commit", *commit_args)
                    changed_head = self.git(repo, "rev-parse", "HEAD")
                    return gate.GateRun((), 0, 0, tests_reused=True)

                with mock.patch.object(gate, "run_gate_suites", side_effect=suites):
                    result = self.run_gate("--repo", str(checkout))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), changed_head)
                self.assertIn(f"rollback kept HEAD {changed_head}", result.stderr)
                self.assertEqual(file.read_text(), "concurrent change\n")

                with mock.patch.dict(os.environ, self.environment, clear=True), \
                        mock.patch.object(gate, "process_start", return_value=Gone()):
                    with self.assertRaisesRegex(GateRefused, f"rollback kept HEAD {changed_head}"):
                        directory = gate.gate_run_directory(checkout)
                        gate.recover_gate_directory(directory, own_directory=directory)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), changed_head)
                self.assertEqual(file.read_text(), "concurrent change\n")
                self.assert_not_pushed()

    def test_rollback_keeps_a_commit_made_before_rollback_starts(self) -> None:
        file = self.checkout / "concurrent.txt"
        changed_head = ""

        def fail_after_commit(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
            nonlocal changed_head
            self.write(file, "concurrent change\n")
            changed_head = self.commit(repo, "concurrent change")
            raise GateRefused("fixture suite failure")

        with mock.patch.object(gate, "run_gate_suites", side_effect=fail_after_commit):
            result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), changed_head)
        self.assertIn(changed_head, result.stderr)
        self.assertEqual(file.read_text(), "concurrent change\n")
        self.assertEqual((self.checkout / "unit.txt").read_text(), "checkpoint\n")
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")

        with mock.patch.dict(os.environ, self.environment, clear=True), \
                mock.patch.object(gate, "process_start", return_value=Gone()):
            with self.assertRaisesRegex(GateRefused, f"rollback kept HEAD {changed_head}"):
                directory = gate.gate_run_directory(self.checkout)
                gate.recover_gate_directory(directory, own_directory=directory)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), changed_head)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assert_not_pushed()

    def test_rollback_restores_the_index_before_a_competing_commit_can_land(self) -> None:
        hook = self.checkout / ".git/hooks/reference-transaction"
        attempts = self.checkout / ".git/rollback-commit-attempts"
        self.write(hook, f'''#!/bin/sh
matches=$(awk '$2 == "{self.base}" && ($3 == "HEAD" || $3 == "refs/heads/integration") {{ print $3 }}')
case "$1" in
prepared|committed)
    if [ -n "$matches" ]; then
        git commit --allow-empty -qm 'concurrent change' >/dev/null 2>&1
        printf '%s %s\\n' "$1" "$?" >> .git/rollback-commit-attempts
    fi
    ;;
esac
exit 0
''')
        hook.chmod(0o755)

        with mock.patch.object(gate, "run_gate_suites", side_effect=GateRefused("fixture suite failure")):
            result = self.run_gate()

        self.assertEqual(attempts.read_text().splitlines(), ["prepared 128", "committed 0"])
        self.assertEqual(self.git(self.checkout, "ls-tree", "HEAD", "--", "unit.txt"), "",
                         "The competing commit contains the rejected checkpoint.")
        self.assertEqual(self.git(self.checkout, "ls-files", "--", "unit.txt"), "")
        self.assertFalse((self.checkout / "unit.txt").exists())
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s"), "concurrent change")
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD^"), self.base)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("merge undone, not pushed", result.stderr)
        self.assert_not_pushed()

    def test_rollback_completes_when_the_prepare_hook_writes_large_diagnostics(self) -> None:
        marker = self.install_rollback_prepare_hook('sys.stderr.write("x" * (256 * 1024) + "\\n")')
        result = self.run_gate(own_process=True, preamble='''\
def fail_suites(*args, **kwargs):
    raise gate.GateRefused("fixture suite failure")

gate.run_gate_suites = fail_suites
''')
        self.assertTrue(marker.is_file(), result.stderr[-512:])
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertEqual(result.returncode, 1, result.stderr[-512:])
        self.assertIn("fixture suite failure; merge undone, not pushed", result.stderr[-512:])
        self.assert_not_pushed()

    def test_rollback_refusal_includes_the_prepare_hook_diagnostic(self) -> None:
        message = "fixture prepare hook refused rollback"
        marker = self.install_rollback_prepare_hook(f"print({message!r}, file=sys.stderr)\nraise SystemExit(1)")
        with mock.patch.object(gate, "run_gate_suites", side_effect=GateRefused("fixture suite failure")):
            result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(marker.is_file(), result.stderr)
        self.assertIn(message, result.stderr)
        self.assertIn("cannot prepare the rollback ref transaction", result.stderr)
        merged = marker.read_text()
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, self.base, self.checkpoint])
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assert_not_pushed()

    def test_recovery_finishes_rollback_on_either_side_of_the_ref_commit(self) -> None:
        hold = gate.hold_rollback_head
        for when in ("before", "after"):
            state = self.state / when
            with self.subTest(when=when), mock.patch.dict(self.environment, GATE_STATE_DIR=str(state)):
                checkout = self.root / f"rollback-{when}"
                _ = self.git(self.root, "clone", "-q", "--branch", "integration", str(self.origin), str(checkout))
                merged = ""
                injected = False

                def fail_suites(repo: Path, *_arguments: object, **_keywords: object) -> gate.GateRun:
                    nonlocal merged
                    merged = self.git(repo, "rev-parse", "HEAD")
                    raise GateRefused("fixture suite failure")

                @contextmanager
                def interrupt_ref_commit(repo: Path, baseline: str, head: str) -> Generator[None]:
                    nonlocal injected
                    with hold(repo, baseline, head):
                        yield
                        if when == "before":
                            injected = True
                            raise KeyboardInterrupt("fixture stop before the ref commit")
                    injected = True
                    raise KeyboardInterrupt("fixture stop after the ref commit")

                with mock.patch.object(gate, "run_gate_suites", side_effect=fail_suites), \
                        mock.patch.object(gate, "hold_rollback_head", side_effect=interrupt_ref_commit):
                    result = self.run_gate("--repo", str(checkout))
                self.assertTrue(injected)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"fixture stop {when} the ref commit", result.stderr)
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), merged if when == "before" else self.base)
                self.assertEqual(self.git(checkout, "ls-files", "--", "unit.txt"), "")
                self.assertFalse((checkout / "unit.txt").exists())

                with mock.patch.dict(os.environ, self.environment, clear=True), \
                        mock.patch.object(gate, "process_start", return_value=Gone()):
                    directory = gate.gate_run_directory(checkout)
                    self.assertEqual(len(list(directory.glob("*.json"))), 1)
                    gate.recover_gate_directory(directory, own_directory=directory)
                    self.assertEqual(list(directory.glob("*.json")), [])
                self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), self.base)
                self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
                self.assert_not_pushed()

    def test_checkpoint_uses_default_sigterm_for_recovery(self) -> None:
        def run(_args: gate.GateArguments, _target: gate.GateTarget) -> int:
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
            return 0

        with (mock.patch.object(gate, "checked_gate_target", return_value=gate.NO_GATE_ASSIGNMENT),
              mock.patch.object(gate, "run_gate_command", side_effect=run)):
            result = gate.main(["--repo", str(self.checkout), "--merge-branch", "integration",
                                "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint,
                                "--previous-checkpoint", self.base, "--unit", "fixture", "--phase", "1"])
        self.assertEqual(result, 0)

    def test_unsettled_checkpoint_keeps_exit_80_and_the_baseline_when_rollback_fails(self) -> None:
        pending = gate.GateSettlementPending("fixture launch remains unproven")
        with (mock.patch.object(gate, "current_gate_placement", return_value=placed("mac-linux")),
              mock.patch.object(gate, "run_gate_suites", side_effect=pending) as run,
              mock.patch.object(gate, "rollback_merge", side_effect=OSError("fixture rollback failed")) as rollback):
            result = self.run_gate()
        run.assert_called_once()
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        rollback.assert_called_once_with(self.checkout, self.base, checkpoint=self.checkpoint,
                                         recorded_merge=merged, recovery=mock.ANY)
        self.assertEqual(result.returncode, GATE_UNSETTLED_LAUNCH_STATUS, result.stdout + result.stderr)
        self.assertIn(str(pending), result.stderr)
        self.assertIn("fixture rollback failed", result.stderr)
        with mock.patch.dict(os.environ, self.environment):
            records = list(gate.gate_run_directory(self.checkout).glob("*.json"))
        self.assertEqual(len(records), 1)
        saved = cast(dict[str, object], json.loads(records[0].read_text()))
        self.assertEqual(saved["rollback"], self.base)
        self.assert_not_pushed()

    def test_unsettled_checkpoint_keeps_exit_80_when_admission_cleanup_fails(self) -> None:
        pending = gate.GateSettlementPending("fixture launch remains unproven")
        profile = admission_records.ProgramProfile("gate", str(self.checkout), str(self.checkout),
            admission_records.HistoryPeakSizing(1, admission_records.FirstProgramPeak(1), 0))
        grant = placed("mac-linux")
        assignment = grant.assignment
        constraints = placement.PlacementConstraints(assignment.source_key, ("gate.py",), str(self.checkout),
            "", assignment.session, (placement.PlacementCandidate(assignment.destination),))
        request = admission_wire.PlacementRequest(assignment.episode, assignment.owner, assignment.since,
                                                 profile, constraints)

        @contextmanager
        def admit() -> Generator[first_step.FirstStepAdmission]:
            try:
                position = CopyQueuePosition(assignment.episode, assignment.since)
                yield first_step.FirstStepAdmission(position, first_step.OwnedGatePlacement(grant, request),
                                                   self.root / "assignment.json")
            finally:
                raise OSError("fixture admission cleanup failed")

        with (mock.patch.object(gate, "current_gate_placement", side_effect=[gate.NO_GATE_ASSIGNMENT, grant]),
              mock.patch.object(first_step, "gate_targets",
                  return_value=caller_gate_targets(("mac-linux",))),
              mock.patch.object(first_step, "admitted_run", return_value=admit()),
              mock.patch.object(admission_client, "request_settlement"),
              mock.patch.object(gate, "run_gate_suites", side_effect=pending) as run):
            result = self.run_gate()
        self.assertEqual(result.returncode, GATE_UNSETTLED_LAUNCH_STATUS, result.stdout + result.stderr)
        self.assertIn(str(pending), result.stderr)
        self.assertIn("fixture admission cleanup failed", result.stderr)
        run.assert_called_once()
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_checkpoint_retries_its_merge_after_a_stop_before_push(self) -> None:
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected stop before push")):
            stopped = self.run_gate()
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("injected stop before push", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertNotEqual(merged, self.base)
        self.assert_not_pushed()
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), merged)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, self.base, self.checkpoint])

    def test_checkpoint_retry_refuses_a_remote_rewound_below_its_base(self) -> None:
        self.write(self.checkout / "published.txt", "published code\n")
        published = self.commit(self.checkout, "published non-doc change")
        _ = self.git(self.checkout, "push", "origin", "integration")
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected stop before push")):
            stopped = self.run_gate()
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("injected stop before push", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [merged, published, self.checkpoint])
        _ = self.git(self.origin, "update-ref", "refs/heads/integration", self.base, published)

        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("merge HEAD differs from origin merge branch", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), self.base)

    def test_the_gate_fetches_main_before_the_first_delivery_record(self) -> None:
        from scripts.production import merge_records

        calls: list[str] = []
        fetch, record = gate.fetch_branches, merge_records.record_delivery

        def fetched(repo: Path, *branches: str) -> None:
            calls.extend(f"fetch {branch}" for branch in branches)
            fetch(repo, *branches)

        def recorded(*arguments: object, **options: object) -> object:
            calls.append("record")
            return record(*arguments, **options)  # pyright: ignore[reportArgumentType]

        with (mock.patch.object(gate, "fetch_branches", side_effect=fetched),
              mock.patch.object(merge_records, "record_delivery", side_effect=recorded)):
            result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(calls.index("fetch main"), calls.index("record"), calls)

    def test_checkpoint_retry_refuses_a_recorded_merge_for_another_checkpoint(self) -> None:
        with mock.patch.object(promotion, "push_integration", side_effect=GateRefused("injected push failure")):
            stopped = self.run_gate()
        self.assertIn("injected push failure", stopped.stderr)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.write(self.unit / "next.txt", "next checkpoint\n")
        checkpoint = self.commit(self.unit, "next checkpoint")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
        self.assert_not_pushed()

    @gate_suites("folder_from_the_checkout")
    def test_a_folder_without_a_registry_entry_runs_and_is_reported(self) -> None:
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_all_modules_started()
        self.assertRegex(result.stdout, r"(?m)^folder_from_the_checkout: OK \d+\.\d+s$")
        self.assertEqual(self.pass_records()[0]["suites"], ["folder_from_the_checkout"])

    def test_natedev_import_failure_fails_the_prepared_gate(self) -> None:
        path = "scripts/hooks/broken.py"
        self.write(self.checkout / path, 'raise RuntimeError("fixture import failure")\n')
        with (mock.patch.dict(self.environment, {"BUILDLOG_PREPARED_COPY": str(self.checkout),
                                                 FAST_TRACK_IMPORTS: json.dumps([path]),
                                                 "GATE_PYTHON": sys.executable}),
              mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
              mock.patch.object(gate, "current_gate_placement", return_value=placed("natedev"))):
            result = self.run_gate("--tests-only")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"Python import failed: {path}", output)
        self.assertIn("RuntimeError: fixture import failure", output)
        self.assert_gate_released()

    @gate_suites("alpha", "beta", "gamma")
    def test_guest_report_prints_failure_tails_and_pending_modules(self) -> None:
        now = 0.0
        machine = gate.WholeMachine(rerun_failed_modules=True, report_pending_jobs=True)

        def start(suite: str, path: Path, _argv: Sequence[str], _repo: Path,
                  _environment: dict[str, str], log: Path) -> gate.RunningGateJob:
            nonlocal now
            self.assertIn(suite, ("alpha", "beta"))
            process = cast(subprocess.Popen[str], mock.Mock(spec=subprocess.Popen, pid=987654321,
                                                            returncode=1 if suite == "alpha" else None))
            self.write(log, f"{suite} fixture failure output\n")
            if suite == "beta":
                now = 10.0
            return gate.RunningGateJob(suite, path, process, now, 0, log.open("r+"), log, path.name)

        def stop(jobs: Sequence[gate.RunningGateJob]) -> None:
            for job in jobs:
                job.process.returncode = -signal.SIGTERM

        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(time, "sleep"),
              mock.patch.object(os, "cpu_count", return_value=1),
              mock.patch.object(gate, "start_gate_job", side_effect=start),
              mock.patch.object(gate, "stop_gate_jobs", side_effect=stop),
              mock.patch.object(os, "wait4", return_value=(0, 0, resource.getrusage(resource.RUSAGE_SELF))),
              mock.patch.object(process_group, "send_process_group"),
              redirect_stdout(io.StringIO()) as output):
            run = gate.run_suites(self.checkout, machine=machine, time_limit=GateTimeLimit(10))

        self.assertFalse(run.passed)
        self.assertEqual({job.suite: job.returncode for job in run.jobs}, {"alpha": 1, "beta": -15, "gamma": 124})
        self.assertIn("alpha fixture failure output", run.time_limit_report)
        self.assertIn("beta fixture failure output", run.time_limit_report)
        lines = output.getvalue().splitlines()
        failure = lines.index("  alpha fixture failure output")
        self.assertLess(failure, lines.index("Starting module: beta/test_first.py"))
        self.assertIn("  beta fixture failure output", lines)
        pending = lines.index("--- gamma/test_first.py exit=124 ---")
        self.assertEqual(lines[pending + 1], "  did not start before the time limit")
        self.assertEqual(lines.count("  did not start before the time limit"), 1, lines)

    @gate_suites("hooks")
    def test_gate_module_uses_private_temp_and_drops_the_caller_session(self) -> None:
        caller = {
            "BASH_ENV": "/session/caller/shell-env",
            "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1",
            "CLAUDE_CODE_SESSION_ID": "caller",
            "CLAUDE_SESSION_FOLDER": "/session/caller",
            "HERDR_PANE_ID": "caller-pane",
            "SESSION_TEMP_ROOT": "/session",
            "SESSION_FORMER_ROOT": "/session/former",
            "TMP": "/session/caller",
            "TEMP": "/session/caller",
        }
        self.write(self.checkout / "scripts/hooks/test_first.py", dedent("""\
            import os
            from pathlib import Path
            import tempfile
            import unittest

            class ModuleEnvironmentTest(unittest.TestCase):
                def test_private_environment(self):
                    for name in ("BASH_ENV", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE", "CLAUDE_CODE_SESSION_ID",
                                 "CLAUDE_SESSION_FOLDER", "HERDR_PANE_ID", "TMP", "TEMP"):
                        self.assertNotIn(name, os.environ)
                    root = Path(os.environ["TMPDIR"]).resolve()
                    self.assertEqual(root, Path(os.environ["GATE_MODULE_TEMP_DIR"]))
                    self.assertEqual(root, Path(tempfile.gettempdir()).resolve())
                    self.assertTrue(root.is_relative_to(Path(os.environ["GATE_FIXTURE_TMP"]).resolve()))
                    self.assertEqual(Path(os.environ["SESSION_TEMP_ROOT"]).resolve(), root / "session")
                    self.assertEqual(Path(os.environ["SESSION_FORMER_ROOT"]).resolve(), root / "former-session")
                    (Path(os.environ["GATE_TEST_STATE"]) / "environment-checked").touch()
            """))
        with mock.patch.dict(self.environment, caller):
            result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.state / "environment-checked").is_file())

    def test_module_folders_are_removed_after_success_and_preparation_error(self) -> None:
        prepare = gate.test_module_environment
        for fails in (False, True):
            with self.subTest(raises=fails):
                folders: list[Path] = []

                def prepare_module(root: Path, environment: dict[str, str]) -> dict[str, str]:
                    folders.append(root)
                    self.assertTrue(root.is_dir())
                    if fails:
                        raise RuntimeError("module preparation failed")
                    prepared = prepare(root, {**environment, "HERDR_BIN": "/host/herdr"})
                    self.assertEqual(prepared["HERDR_BIN"], MISSING_HERDR_BIN)
                    return prepared

                with mock.patch.object(gate, "test_module_environment", side_effect=prepare_module):
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "module preparation failed"):
                            _ = self.run_gate("--tests-only", "--full")
                    else:
                        result = self.run_gate("--tests-only", "--full")
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(folders)
                self.assertTrue(all(not folder.exists() for folder in folders), folders)

    def test_finished_module_keeps_a_held_child_folder(self) -> None:
        prepare = gate.test_module_environment
        children: list[Path] = []

        def hold_child(root: Path, environment: dict[str, str]) -> dict[str, str]:
            child = root / "active-child"
            child.mkdir()
            lock = self.enterContext((root / "active-child.lock").open("wb"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            children.append(child)
            return prepare(root, environment)

        with mock.patch.object(gate, "test_module_environment", side_effect=hold_child):
            result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(children)
        self.assertTrue(all(child.is_dir() for child in children), children)

    def test_nested_modules_run_and_retry_from_their_own_folder_under_the_top_suite(self) -> None:
        nested = self.checkout / "scripts" / "hooks" / "tests" / "test_first.py"
        self.write(nested, SUITE_MODULE)
        _ = self.commit(self.checkout, "nested test fixture")
        self.write(self.state / "fail-first-hooks", "fail")
        result = self.run_gate("--tests-only", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        starts = [(row["suite"], row["module"]) for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual(starts, [("hooks", "test_first.py"), ("hooks", "tests/test_first.py")] * 2)
        self.assertIn("Rerun alone: hooks/tests/test_first.py passed", result.stdout)
        self.assertIn("Rerun alone: hooks/test_first.py passed", result.stdout)
        self.assertRegex(result.stdout, r"(?m)^hooks: OK \d+\.\d+s$")
        self.assertNotRegex(result.stdout, r"(?m)^tests:")
        launches = [call for call in self.calls() if call["tool"] == "suite-python"]
        runner = str(self.checkout / "scripts/test_times/module_run.py")
        # Each rerun names the failed test after the module's own folder and file.
        self.assertCountEqual([call["args"] for call in launches],
                              [[runner, str(folder), nested.name, *failed]
                               for folder in (nested.parent, nested.parent.parent)
                               for failed in ((), ("FixtureTest.test_gate_fixture",))])
        self.assertTrue(all(call["cwd"] == str(self.checkout) for call in launches))
        timings = read_measures(self.state / "runner" / "module_seconds.json")
        self.assertEqual(set(timings), {"hooks/test_first.py", "hooks/tests/test_first.py"})
        self.assertEqual(self.pass_records()[0]["suites"], ["hooks"])

    def test_gate_ignores_the_inherited_module_folder_for_placement(self) -> None:
        temporary = self.fixture_root.parent
        parent = temporary / "gate-test-runs"
        existing = parent / "inherited-module"
        existing.mkdir(parents=True)
        for inherited in (temporary / "missing-module", existing, self.root):
            with (self.subTest(inherited=inherited),
                  mock.patch.dict(self.environment, {build_folders.GATE_MODULE_TEMP_DIR: str(inherited)}),
                  mock.patch.object(gate, "gate_temporary", wraps=gate.gate_temporary) as allocate):
                self.clear_gate_events()
                result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                allocate.assert_called_once_with(mock.ANY, "g", parent)
                self.assert_all_modules_started()
        self.assertTrue(existing.is_dir())

    @gate_suites("hooks", "message")
    def test_gate_and_affected_modules_use_the_checkout_test_runs(self) -> None:
        prepare = gate.test_module_environment
        output = self.root / "build/fixture/verify/deadbeef"
        output.mkdir(parents=True)
        (self.checkout / "target").symlink_to(output, target_is_directory=True)
        expected = self.root / "build/test-runs/fixture/verify/deadbeef"
        gate_root = self.fixture_root.parent
        inherited_run = gate_root / "test-runs/test-run-abcdefgh"
        inherited_run.mkdir(parents=True)
        deep_tmpdir = gate_root / "gate-invocation-abcdefghijklmnopqrstuvwxyz"
        deep_tmpdir.mkdir()
        caller_state = str(self.root / "caller-state")
        for flag in ("--tests-only", "--affected"):
            for inherited in (gate_root, inherited_run, deep_tmpdir):
                with self.subTest(mode=flag, inherited=inherited):
                    self.clear_gate_events()
                    job_folders: list[Path] = []

                    def prepare_module(root: Path, environment: dict[str, str]) -> dict[str, str]:
                        self.assertEqual(environment["XDG_STATE_HOME"], caller_state)
                        job_folders.append(root)
                        return prepare(root, environment)

                    environment = {"TMPDIR": str(inherited), "XDG_STATE_HOME": caller_state,
                                   "BUILDLOG_PREPARED_COPY": str(self.checkout)}
                    with (mock.patch.dict(self.environment, environment),
                          mock.patch.object(caller_env, "take_prepared_gate_handoff", return_value=True),
                          mock.patch.object(gate, "checked_gate_target", return_value="natedev"),
                          mock.patch.object(gate, "test_module_environment", side_effect=prepare_module)):
                        result = self.run_gate(flag, "--module", "hooks/test_first.py", "--module", "message/test_first.py")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_all_modules_started()
                    self.assertCountEqual([root.name for root in job_folders], ["m0001", "m0002"])
                    for root in job_folders:
                        self.assertEqual(root.parent.parent, expected)
                        self.assertRegex(root.parent.name, r"^[gt]-[a-z0-9_]{8}$")
                        self.assertFalse(root.exists())

    @gate_suites("hooks")
    def test_box_gate_suite_and_module_use_the_selected_root(self) -> None:
        root = self.root / "box-gate"
        root.mkdir()
        made: list[Path] = []
        cleaned: set[Path] = set()
        mkdir = os.mkdir
        removal_hold = build_folders.hold_removal_names

        def check_hold(path: Path) -> None:
            name = build_folders.PublicationName(root, path)
            with (build_folders.host_publications(),
                  self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((name,), borrow=False)):
                self.fail(f"{path} can move during gate allocation or removal")

        def check_creation(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                           mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            name = os.fsdecode(path)
            if dir_fd is not None and (re.fullmatch(r"g-[a-z0-9_]{8}", name) or name == "m0001"):
                folder = root / name if name.startswith("g-") else made[0] / name
                check_hold(folder)
                made.append(folder)
            mkdir(path, mode, dir_fd=dir_fd)

        @contextmanager
        def check_cleanup(path: Path, parent: build_folders.AuthorizedRemovalParent, *stages: Path,
                          gate: Path | None = None, wait: bool = False) -> Generator[None]:
            with removal_hold(path, parent, *stages, gate=gate, wait=wait):
                if path in made:
                    self.assertEqual(parent.root, root)
                    check_hold(path)
                    cleaned.add(path)
                yield

        with (mock.patch.dict(os.environ, self.environment),
              conf_fixture.host_account_home(self.root / "home"),
              mock.patch.object(os, "mkdir", check_creation),
              mock.patch.object(build_folders, "hold_removal_names", check_cleanup)):
            run = gate.run_suites(self.checkout, machine=gate.WholeMachine(),
                                  suite_location=gate.GateBoxParent(root))
        self.assertTrue(run.passed, run.jobs)
        self.assertEqual(len(made), 2)
        self.assertEqual(cleaned, set(made))
        self.assertTrue(all(not path.exists() for path in made))

    def test_folders_without_test_modules_and_cached_files_are_not_suites(self) -> None:
        scripts = self.checkout / "scripts"
        self.write(scripts / "empty" / "helper.py", "raise AssertionError('helper was run')\n")
        self.write(scripts / "cached" / "__pycache__" / "test_cached.py",
                   "raise AssertionError('cached test was run')\n")
        (scripts / "empty" / "test_directory.py").mkdir()
        _ = self.commit(self.checkout, "non-test folder fixture")
        result = self.run_gate("--tests-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_all_modules_started()
        self.assertNotRegex(result.stdout, r"(?m)^(?:empty|cached|__pycache__):")
        self.assertEqual(self.pass_records()[0]["suites"], ["hooks"])

    @gate_suites()
    def test_an_empty_test_list_is_refused_before_any_job_runs(self) -> None:
        result = self.run_gate("--tests-only")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the test list is empty", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.module_events(), [])

    def test_dirty_merge_checkout_is_refused_without_destroying_changes(self) -> None:
        self.write(self.checkout / "subject.txt", "uncommitted\n")
        self.assert_refused_before_gate(self.run_gate())
        self.assertEqual((self.checkout / "subject.txt").read_text(), "uncommitted\n")
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)

    def test_untracked_showrunner_log_does_not_block_the_gate(self) -> None:
        self.write(self.checkout / "docs" / "plans" / "build-followups-log.md", "log\n")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.checkout / "docs" / "plans" / "build-followups-log.md").read_text(), "log\n")

    def test_merge_refuses_type_check_options_before_any_suite_runs(self) -> None:
        result = self.run_gate("--type-dirs", "scripts")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unrecognized arguments: --type-dirs scripts", result.stderr)
        self.assertEqual(self.module_events(), [])
        self.assert_not_pushed()
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)

    def test_merge_checkout_ahead_of_origin_is_refused(self) -> None:
        self.write(self.checkout / "local.txt", "local\n")
        local = self.commit(self.checkout, "unpublished merge work")
        self.assert_refused_before_gate(self.run_gate())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), local)

    def test_a_local_production_doc_commit_goes_out_with_the_merge(self) -> None:
        # agents retire, add_unit and promote_showrunner leave their doc commit to the next merge push.
        self.write(self.checkout / "local.txt", "retired\n")
        local = self.commit(self.checkout, "production(fixture): retire alpha")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Local doc commit goes out with this merge: {local[:12]}", result.stdout)
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), head)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [head, local, self.checkpoint])

    def test_a_red_gate_keeps_the_local_production_doc_commit(self) -> None:
        self.write(self.checkout / "local.txt", "retired\n")
        local = self.commit(self.checkout, "production(fixture): retire alpha")
        self.write(self.state / "modify-tracked", "modify")
        result = self.run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), local)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_undoes_the_merge(self) -> None:
        cause = "the guest did not arm the run: fixture SSH refused the connection"
        with mock.patch.object(gate, "run_gate_suites",
                               side_effect=gate.MacLinuxTookNoRun(f"Mac Linux guest took no run: {cause}")):
            result = self.run_gate()
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines()[-2:],
                         ["Merge undone. The merge was not pushed.", f"Mac Linux guest took no run: {cause}"])
        self.assertNotIn("REFUSED", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_keeps_its_status_when_rollback_fails(self) -> None:
        refusal = "Mac Linux guest took no run: fixture SSH refused the connection"
        with (mock.patch.object(gate, "run_gate_suites", side_effect=gate.MacLinuxTookNoRun(refusal)),
              mock.patch.object(gate, "rollback_merge", side_effect=OSError("fixture rollback failed")) as rollback):
            result = self.run_gate()
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        rollback.assert_called_once_with(self.checkout, self.base, checkpoint=self.checkpoint,
                                         recorded_merge=merged, recovery=mock.ANY)
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertIn(refusal, result.stderr)
        self.assertIn("fixture rollback failed", result.stderr)
        self.assertNotIn("merge undone", result.stderr)
        self.assert_not_pushed()

    def test_a_mac_linux_guest_that_took_no_run_keeps_the_recovery_record_when_save_fails(self) -> None:
        save = gate.GateRecovery.save

        def fail_cleanup_save(recovery: gate.GateRecovery) -> None:
            if recovery.rollback_head and not recovery.rollback:
                raise OSError("fixture recovery save failed")
            save(recovery)

        refusal = gate.MacLinuxTookNoRun("Mac Linux guest took no run: fixture SSH refused the connection")
        with (mock.patch.object(gate, "run_gate_suites", side_effect=refusal),
              mock.patch.object(gate.GateRecovery, "save", new=fail_cleanup_save)):
            result = self.run_gate()
        self.assertEqual(result.returncode, MAC_LINUX_PRELAUNCH_REFUSED_STATUS, result.stdout + result.stderr)
        self.assertIn("fixture recovery save failed", result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        with mock.patch.dict(os.environ, self.environment):
            records = list(gate.gate_run_directory(self.checkout).glob("*.json"))
        self.assertEqual(len(records), 1, "The gate must keep the recovery record.")
        saved = cast(dict[str, object], json.loads(records[0].read_text()))
        self.assertEqual(saved["rollback"], self.base)

    def test_merge_checkout_behind_origin_is_refused(self) -> None:
        _ = self.git(self.unit, "push", "origin", "HEAD:integration")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), self.checkpoint)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.calls(), [])

    def test_wrong_checkout_branch_is_refused(self) -> None:
        _ = self.git(self.checkout, "checkout", "-b", "wrong-branch")
        self.assert_refused_before_gate(self.run_gate())

    def test_checkpoint_not_on_remote_unit_branch_is_refused(self) -> None:
        self.write(self.unit / "unpublished.txt", "unpublished\n")
        unpublished = self.commit(self.unit, "unpublished checkpoint")
        self.assert_refused_before_gate(self.run_gate(checkpoint=unpublished))

    def test_missing_checkpoint_is_refused(self) -> None:
        self.assert_refused_before_gate(self.run_gate(checkpoint="does-not-exist"))

    def test_missing_previous_checkpoint_is_refused(self) -> None:
        self.assert_refused_before_gate(self.run_gate(previous="does-not-exist"))

    def test_previous_checkpoint_must_be_an_ancestor(self) -> None:
        self.write(self.unit / "later.txt", "later\n")
        later = self.commit(self.unit, "later checkpoint")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        self.assert_refused_before_gate(self.run_gate(previous=later))

    def test_conflict_aborts_merge_and_names_conflicting_files(self) -> None:
        self.write(self.unit / "subject.txt", "unit version\n")
        self.checkpoint = self.commit(self.unit, "unit conflict")
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        self.write(self.checkout / "subject.txt", "merge version\n")
        self.base = self.commit(self.checkout, "merge conflict")
        _ = self.git(self.checkout, "push", "origin", "integration")
        result = self.run_gate(previous=self.git(self.unit, "rev-parse", "HEAD~1"))
        self.assert_refused_before_gate(result)
        self.assertIn("subject.txt", result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assertFalse((self.checkout / ".git" / "MERGE_HEAD").exists())

    def test_a_checkpoint_without_a_change_review_line_is_refused_before_the_merge(self) -> None:
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades")
        result = self.run_gate(checkpoint=checkpoint)
        self.assert_refused_before_gate(result)
        self.assertIn("commits without a Change-Review line:", result.stderr)
        self.assertIn("checkpoint(fixture): grid fades: no Change-Review line", result.stderr)
        self.assertIn(change_review.HELD_NEXT_STEP, result.stderr)

    def test_a_test_only_tip_passes_without_a_change_review_line(self) -> None:
        self.write(self.unit / "scripts" / "hooks" / "test_added.py", SUITE_MODULE)
        checkpoint = self.commit(self.unit, "Add a test", fixture_trailer=False)
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(checkpoint, self.git(self.origin, "rev-list", "integration"))

    def test_a_visible_checkpoint_without_an_image_is_refused_before_the_merge(self) -> None:
        line = "Change-Review: The grid fades | Open Hana | The grid appears"
        self.write(self.unit / "visible.txt", line)
        with mock.patch.dict(self.environment, {"GIT_COMMITTER_DATE": "2026-11-16T00:00:00-05:00",
                                               "GIT_AUTHOR_DATE": "2026-10-15T12:00:00-04:00"}):
            checkpoint = self.commit(self.unit, "checkpoint(fixture): grid fades\n\n" + line)
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        result = self.run_gate(checkpoint=checkpoint)
        self.assert_refused_before_gate(result)
        self.assertIn(checkpoint[:8] + " checkpoint(fixture): grid fades:", result.stderr)
        self.assertIn("has no image", result.stderr)
        self.assertIn("change_review.py image --image <png>", result.stderr)
        self.assertIn(line, result.stderr)

    def test_a_green_merge_adds_one_row_per_visible_change_to_the_named_list(self) -> None:
        review, doc = self.review_list()
        original = review.read_bytes()
        producer = self.review_producer(doc)
        member = staff.snapshot().by_id(producer)
        assert member is not None and isinstance(member.parent, staff.ReportsTo)
        production = member.parent.id
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef\n"
                                            + "Change-Review: none — the gate script")
        # The row carries today in the user's zone, as the gate reads it; a run across midnight may take either day.
        with mock.patch.dict(os.environ, self.environment, clear=True):
            before = change_review.today()
            result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
            days = {before.isoformat(), change_review.today().isoformat()}
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        merged = self.git(self.checkout, "rev-parse", "--short=8", "HEAD")
        written = review.read_text(encoding="utf-8").splitlines()[-1]
        rows = {f"| C8 | The grid fades gently | {day} · {merged} | not yet | Run `hana` in a natedev terminal. You see: The grid lines fade out farther away | {production} | {producer} | 012345abcdef | L2 |" for day in days}
        self.assertRegex(written, r"^\| C8 \| [^|]+ \| \d{4}-\d\d-\d\d \d\d:\d\d · ")
        self.assertIn(re.sub(r" \d\d:\d\d · ", " · ", written, count=1), rows)
        self.assertIn(f"Change review: {written}", result.stdout)
        self.assertNotIn("drift", result.stderr)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        for explicit_checkout in (True, False):
            with self.subTest(promote_only=True, explicit_checkout=explicit_checkout):
                _ = review.write_bytes(original)
                promoted = self.run_promote_only("--production", "fixture-showrunner",
                                                 explicit_checkout=explicit_checkout)
                self.assertEqual(promoted.returncode, 0, promoted.stdout + promoted.stderr)
                promoted_rows = change_review.pending(review)
                self.assertEqual([row["Change"] for row in promoted_rows], ["old", "The grid fades gently"])
                self.assertEqual(promoted_rows[-1]["Producer"], producer)
                self.assertEqual(promoted_rows[-1]["Production"], production)

    def test_a_change_row_uses_the_user_date_when_utc_has_the_next_date(self) -> None:
        review, doc = self.review_list()
        _ = self.review_producer(doc)
        checkpoint = self.checkpoint_commit("checkpoint(fixture): date\n\n"
                                            + "Change-Review: The date follows the user zone | Read | The local date | image 012345abcdef")
        instant = datetime(2026, 11, 4, 1, tzinfo=UTC)

        def now(zone: tzinfo | None = None) -> datetime:
            return instant.astimezone(zone) if zone is not None else instant.replace(tzinfo=None)

        self.environment["USER_ZONE"] = "America/New_York"
        with mock.patch.object(change_review, "datetime", mock.Mock(wraps=datetime, now=now)):
            result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(change_review.pending(review)[-1]["Merged"].split(" · ")[0], "2026-11-03 20:00")

    def test_without_production_the_calling_showrunners_list_takes_the_rows(self) -> None:
        review, doc = self.review_list()
        producer = self.review_producer(doc)
        runner = staff.by_id(producer)
        assert runner is not None and isinstance(runner.parent, staff.ReportsTo)
        owner = staff.by_id(runner.parent.id)
        assert owner is not None
        self.environment["CODEX_THREAD_ID"] = owner.current_session
        timer = Path(self.environment["NOTIFIER_STATE_DIR"]) / f"showrunner-{runner.parent.id}"
        timer.mkdir(parents=True)
        self.write(timer / "conf", f"TARGET=session:{runner.parent.id}\n"
                   + f"CHECK=bash /scripts/production/production_check.sh {runner.parent.id}\n")
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef\n"
                                            + "Change-Review: The sky dims | Run `hana` in a natedev terminal | The sky turns darker | image 012345abcdef")
        result = self.run_gate("--promote", checkpoint=checkpoint, callers_production=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Change review: 2 row(s) added to {review}: C8–C9", result.stdout)
        self.assertEqual([line.split(" | ")[1] for line in review.read_text(encoding="utf-8").splitlines()[-2:]],
                         ["The grid fades gently", "The sky dims"])
        self.assertEqual([row[change_review.PRODUCER] for row in change_review.pending(review)
                          if row["#"] in {"C8", "C9"}], [producer, producer])

    def test_a_gate_that_finds_no_production_is_refused_before_the_merge(self) -> None:
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\n"
                                            + "Change-Review: The grid fades gently | Run `hana` in a natedev terminal | The grid lines fade out farther away | image 012345abcdef")
        result = self.run_gate(checkpoint=checkpoint, callers_production=True)
        self.assert_refused_before_gate(result)
        self.assertIn("pass --production <name>: the gate adds this merge's change-review rows to its list",
                      result.stderr)

    def test_a_production_without_a_list_refuses_the_merge_and_names_the_fix(self) -> None:
        """Opus read tip 2c, point 1: no Change review line is no off switch; main does not move."""
        doc = self.checkout / "production.md"
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{doc.name}\n")
        self.write(doc, "# Production\n")
        _ = self.review_producer(doc)
        main = self.git(self.origin, "rev-parse", "main")
        checkpoint = self.checkpoint_commit("checkpoint(fixture): grid fades\n\nChange-Review: none — the gate script")
        result = self.run_gate("--promote", "--production", "fixture-showrunner", checkpoint=checkpoint)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("a change for an item and no change list for", result.stdout + result.stderr)
        self.assertIn("Fix: give", result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), main)


    @gate_suites(*FIXTURE_FOLDERS)
    def test_green_gate_pushes_no_ff_merge_with_subject_body_and_all_modules(self) -> None:
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        head = self.git(self.checkout, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), head)
        notifications = [call["args"] for call in self.calls() if call["tool"] == "style_sync.py"]
        self.assertEqual(notifications, [["notify", "--repo-dir", str(self.checkout), "--branch", "integration", "--tip", head]])
        self.assertEqual((self.state / "notified-tip").read_text(), head)
        self.assertEqual(self.git(self.checkout, "rev-list", "--parents", "-n", "1", "HEAD").split(),
                         [head, self.base, self.checkpoint])
        message = self.git(self.checkout, "log", "-1", "--format=%B")
        self.assertIn(f"Merge fixture l2 ({self.checkpoint}) into integration", message)
        self.assertIn("Fixture checkpoint gate.", message)
        starts = [row for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual([(row["suite"], row["module"]) for row in starts],
                              [(suite, "test_first.py") for suite in self.suites] + ([("lib", "test_second.py")] if "lib" in self.suites else []))
        self.assertEqual(len({row["pid"] for row in starts}), self.module_count)
        self.assertEqual(len({row["tmpdir"] for row in starts}), self.module_count)
        self.assertTrue(all(not Path(row["tmpdir"]).exists() for row in starts))
        self.assertEqual([call for call in self.calls() if call["tool"] == "basedpyright"], [])
        for suite in self.suites:
            self.assertRegex(result.stdout, rf"(?m)^{suite}: OK \d+\.\d+s$")
        peak = re.search(r"peak memory: ([\d.]+) GiB", result.stdout)
        self.assertIsNotNone(peak, result.stdout)
        assert peak is not None
        self.assertGreater(float(peak.group(1)), 0)
        self.assertRegex(result.stdout, r"(?m)^Largest module peak: [\d.]+ GiB \(sampled memory\); module: (?:\w+/test_\w+\.py|\(not sampled\))$")
        launches = [call for call in self.calls() if call["tool"] == "suite-python"]
        self.assertEqual(len(launches), self.module_count)
        runner = str(self.checkout / "scripts/test_times/module_run.py")
        expected = [[runner, str(self.checkout / "scripts" / suite), "test_first.py"] for suite in self.suites]
        if "lib" in self.suites:
            expected.append([runner, str(self.checkout / "scripts/lib"), "test_second.py"])
        self.assertCountEqual([call["args"] for call in launches], expected)
        for call in launches:
            self.assertEqual(call["cwd"], str(self.checkout))
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        self.assertFalse(any(call["tool"] == "ssh" for call in self.calls()))

    def test_rejected_push_never_notifies_style(self) -> None:
        self.write(self.origin / "hooks/pre-receive", "#!/bin/sh\nexit 1\n")
        (self.origin / "hooks/pre-receive").chmod(0o755)
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_not_pushed()
        self.assertFalse(any(call["tool"] == "style_sync.py" for call in self.calls()))

    def test_style_notification_failure_keeps_the_green_merge_successful(self) -> None:
        self.write(self.state / "notify-fails", "fail")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("style sync: exit 1", result.stdout)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "integration"))

    def test_notification_value_error_keeps_the_completed_merge_successful(self) -> None:
        original_notify = gate.notify_style

        def malformed_notification(repo: Path, branch: str, tip: str) -> None:
            with mock.patch("scripts.production.gate.subprocess.run",
                            side_effect=ValueError("invalid production")):
                original_notify(repo, branch, tip)

        arguments = ["--repo", str(self.checkout), "--merge-branch", "integration",
                     "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint,
                     "--previous-checkpoint", self.base, "--unit", "fixture", "--phase", "l2",
                     "--body", "Fixture checkpoint gate.",
                     "--main-repo", str(self.main),
                     "--ssh", str(self.bin / "ssh"), "--production", "quiet"]
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.environment, clear=True), mock.patch.object(
            gate, "notify_style", side_effect=malformed_notification,
        ), redirect_stdout(output):
            code = gate.main(arguments)
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("style sync: invalid production", output.getvalue())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "integration"))


@final
class NightlyCheckoutTests(MergeGateFixture):
    def test_nightly_runs_the_fetched_copy_or_reports_a_start_failure(self) -> None:
        module = self.checkout / "scripts/production/nightly_fixture.py"
        self.write(module, 'RESULT = "result from the fetched commit"\n')
        script = self.checkout / "scripts/production/gate.py"
        fetched = dedent("""\
            import os
            from scripts.production.nightly_fixture import RESULT

            with os.fdopen(int(os.environ["CLAUDE_NIGHTLY_START_FD"]), "wb", buffering=0) as confirm:
                confirm.write(b"1")
            print(RESULT)
            raise SystemExit(7)
            """)
        old_parser = dedent("""\
            import argparse

            parser = argparse.ArgumentParser()
            parser.add_argument("--nightly", action="store_true")
            for name in ("repo", "merge-branch", "unit-branch", "checkpoint", "previous-checkpoint",
                         "unit", "phase", "body", "main-repo", "ssh", "production"):
                parser.add_argument(f"--{name}")
            parser.parse_args()
            """)
        shim = self.checkout / "scripts/lib/py"
        normal_shim = shim.read_text()
        preamble = dedent(f"""\
            from contextlib import contextmanager
            from scripts.copies import copies
            from scripts.production import nightly_run, showrunners

            showrunners.NOTIFIER_STATE_DIR = Path(os.environ["NOTIFIER_STATE_DIR"])
            showrunners.SHOWRUNNER_STATE_DIR = Path(os.environ["SHOWRUNNER_STATE_DIR"])
            standing = copies.standing
            tell = nightly_run.tell_not_run

            def observe_notice(branch, production, reason):
                print("Fixture notice reason:", reason)
                tell(branch, production, reason)

            @contextmanager
            def change_source_after_copy(*args, **kwargs):
                with standing(*args, **kwargs) as clone:
                    Path({str(module)!r}).write_text('RESULT = "result from the promoted source"\\n')
                    yield clone

            copies.standing = change_source_after_copy
            nightly_run.tell_not_run = observe_notice
            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            """)
        cases = (
            ("started", 7, "result from the fetched commit"),
            ("permission", 1, "Permission denied"),
            ("shim", 127, "status 127 before it confirmed startup"),
            ("parser", 2, "status 2 before it confirmed startup"),
        )
        for stage, status, detail in cases:
            with self.subTest(stage=stage):
                self.write(script, old_parser if stage == "parser" else fetched)
                self.write(shim, "#!/bin/sh\nexit 127\n" if stage == "shim" else normal_shim)
                shim.chmod(0o644 if stage == "permission" else 0o755)
                _ = self.commit(self.checkout, "Set up the nightly child")
                _ = self.git(self.checkout, "push", "origin", "integration")
                result = self.run_gate("--nightly", own_process=True, preamble=preamble)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, status, output)
                self.assertIn(detail, output)
                if stage == "started":
                    self.assertNotIn("result from the promoted source", output)
                    self.assertNotIn("Nightly notice:", output)
                    self.assertNotIn("Fixture build folder sweep", output)
                else:
                    self.assertEqual(output.count("Nightly notice:"), 1, output)
                    self.assertEqual(output.count("Fixture build folder sweep"), 1, output)
                if stage == "parser":
                    self.assertIn("unrecognized arguments: --nightly-copy-commit", output)

    def test_nightly_child_refuses_a_different_head(self) -> None:
        write_nightly_child_program(self.checkout, dedent("""\
            from scripts.production import nightly_run

            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            nightly_run.tell_not_run = lambda *args: print("Fixture child notice")
            raise SystemExit(gate.main())
            """))
        base = self.commit(self.checkout, "Add the nightly child fixture")
        self.write(self.checkout / "subject.txt", "fetched\n")
        checkpoint = self.commit(self.checkout, "Set the nightly checkpoint")
        _ = self.git(self.checkout, "push", "origin", "integration")
        preamble = dedent(f"""\
            from contextlib import contextmanager
            from scripts.copies import copies
            from scripts.production import nightly_run, showrunners

            showrunners.NOTIFIER_STATE_DIR = Path(os.environ["NOTIFIER_STATE_DIR"])
            showrunners.SHOWRUNNER_STATE_DIR = Path(os.environ["SHOWRUNNER_STATE_DIR"])
            standing = copies.standing
            tell = nightly_run.tell_not_run

            def observe_notice(branch, production, reason):
                print("Fixture notice reason:", reason)
                tell(branch, production, reason)

            @contextmanager
            def change_head_after_copy(*args, **kwargs):
                with standing(*args, **kwargs) as clone:
                    gate.checked_git(clone, "reset", "--hard", {base!r})
                    yield clone

            copies.standing = change_head_after_copy
            nightly_run.tell_not_run = observe_notice
            gate._sweep_nightly_build_folders = lambda: print("Fixture build folder sweep")
            """)
        result = self.run_gate("--nightly", "--checkout", str(self.unit), own_process=True, preamble=preamble)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"Nightly checkout HEAD is {base}, expected {checkpoint}", output)
        self.assertEqual(output.count("Nightly notice:"), 1, output)
        self.assertIn("status 1 before it confirmed startup", output)
        self.assertNotIn("Fixture child notice", output)
        self.assertEqual(output.count("Fixture build folder sweep"), 1, output)
        self.assertEqual(self.module_events(), [])


@final
class GateRecoveryTests(MergeGateFixture):
    def test_recovery_skips_record_removed_during_owner_check(self) -> None:
        directory = self.root / "recovery"
        directory.mkdir()
        pool = self.root / "tokens"
        os.mkfifo(pool)
        descriptor = os.open(pool, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, descriptor)
        status = os.fstat(descriptor)
        token = gate.HeldGateToken(str(pool), status.st_dev, status.st_ino, b"t".hex())
        recovery = gate.GateRecovery(directory / "owner.json", str(self.checkout), 5_000_001, "owner",
                                     tokens=[token])
        recovery.save()

        def finish_owner(_pid: int) -> Gone:
            _ = os.write(descriptor, b"t")
            recovery.finish()
            return Gone()

        with (mock.patch.object(gate, "process_start", side_effect=finish_owner) as read_start,
              mock.patch.dict(os.environ, self.environment)):
            gate.recover_gate_directory(directory, own_directory=directory)

        read_start.assert_called_once_with(recovery.pid)
        self.assertFalse(recovery.path.exists())
        self.assertEqual(os.read(descriptor, 2), b"t")

    @gate_suites("hooks", "lib")
    def test_tests_only_sigterm_at_job_loop_back_jumps(self) -> None:
        lifeline = self.state / "held-module-lifeline"
        self.enterContext(process_group.fixture_process_lifeline(lifeline))
        runner = self.bin / "held-module"
        self.write(runner, f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(lifeline)!r}).read_bytes()\n")
        runner.chmod(0o700)
        environment = {**self.environment, "GATE_PYTHON": str(runner)}
        with mock.patch.dict(os.environ, environment):
            records = gate.gate_run_directory(self.checkout)

        for sig, has_pending in ((signal.SIGTERM, False), (signal.SIGTERM, True), (signal.SIGHUP, False)):
            with self.subTest(sig=sig, has_pending=has_pending):
                folder_file = self.state / "signal-gate-folder"
                folder_file.unlink(missing_ok=True)
                preamble = dedent(f'''\
                    import dis
                    import inspect

                    run_suites = gate.run_suites
                    stop_jobs = gate.stop_gate_jobs
                    loop = gate._run_suites
                    lines, first = inspect.getsourcelines(loop)
                    line = first + next(i for i, text in enumerate(lines) if text.strip() == "while pending or running:")
                    jumps = [i.offset for i in dis.get_instructions(loop)
                             if i.positions.lineno == line and "JUMP" in i.opname
                             and isinstance(i.argval, int) and i.argval < i.offset]
                    assert 1 <= len(jumps) <= 2, jumps
                    target = jumps[0] if {has_pending} else jumps[-1]

                    def run_one_job_at_a_time(*args, **options):
                        return run_suites(*args, max_running_jobs=1, **options)

                    def report_stop(jobs):
                        print(f"stop_gate_jobs ran with {{len(jobs)}} job", flush=True)
                        stop_jobs(jobs)

                    def trace(frame, event, _argument):
                        if frame.f_code is not loop.__code__:
                            return None
                        frame.f_trace_opcodes = True
                        if event == "opcode" and frame.f_lasti == target and frame.f_locals["running"]:
                            assert bool(frame.f_locals["pending"]) == {has_pending}
                            Path({str(folder_file)!r}).write_text(str(frame.f_locals["temporary"]))
                            sys.settrace(None)
                            print(f"{sig.name} at loop back jump {{target}}", flush=True)
                            signal.raise_signal(signal.{sig.name})
                        return trace

                    gate.run_suites = run_one_job_at_a_time
                    gate.stop_gate_jobs = report_stop
                    sys.settrace(trace)
                ''')
                command = [*self.gate_command(preamble=preamble), "--tests-only", "--repo", str(self.checkout),
                           "--module", "hooks/test_first.py"]
                if has_pending:
                    command.extend(("--module", "lib/test_first.py"))
                with subprocess.Popen(command, cwd=self.root, env=environment, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                    try:
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertIn(f"{sig.name} at loop back jump", output, output + errors)
                self.assertEqual(process.returncode, -sig, output + errors)
                if sig is signal.SIGHUP:
                    self.assertNotIn("stop_gate_jobs ran", output, output + errors)
                    continue
                self.assertIn("stop_gate_jobs ran with 1 job", output, output + errors)
                self.assertEqual(list(records.glob(f"{process.pid}-*.json")), [])
                self.assertFalse(Path(folder_file.read_text()).exists(), output + errors)

    def test_tests_only_sigterm_closes_the_active_record(self) -> None:
        self.write(self.state / "hold-module", "hold")
        ready = self.state / "module-held"
        with mock.patch.dict(os.environ, self.environment):
            records = gate.gate_run_directory(self.checkout)
        member_file = self.state / "child-pid"
        confirming = self.state / "confirming-member"
        confirmed = self.state / "member-ended"
        cases = ("normal", "leader wait")
        if sys.platform == "linux":
            cases += ("live member", "live thread")
        cases += ("log collection",)
        for case in cases:
            with self.subTest(case=case):
                ready.unlink(missing_ok=True)
                confirming.unlink(missing_ok=True)
                confirmed.unlink(missing_ok=True)
                (self.state / "stop-steps").unlink(missing_ok=True)
                environment = self.environment
                preamble = ""
                if case == "leader wait":
                    preamble = dedent('''\
                        from dataclasses import replace
                        import resource

                        state = Path(os.environ["GATE_TEST_STATE"])
                        wait4 = os.wait4
                        send = gate.signal_gate_group
                        reap = gate.reap_stopped_gate_jobs
                        config = gate.admission_records.read_memory_config()
                        leader = None

                        def stop_group(group, number):
                            global leader
                            if number == signal.SIGTERM:
                                leader = group
                                (state / "stalled-leader").write_text(str(group))
                            send(group, number)

                        def wait_for_leader(pid, options):
                            if pid != leader:
                                return wait4(pid, options)
                            assert options == os.WNOHANG
                            return 0, 0, resource.getrusage(resource.RUSAGE_CHILDREN)

                        def reap_with_stalled_leader(jobs):
                            try:
                                reap(jobs)
                            except gate.GateRefused as error:
                                (state / "stalled-leader-refusal").write_text(str(error))
                                raise

                        gate.os.wait4 = wait_for_leader
                        gate.signal_gate_group = stop_group
                        gate.reap_stopped_gate_jobs = reap_with_stalled_leader
                        gate.admission_records.read_memory_config = lambda **options: replace(config, program_stop_seconds=0.1)
                    ''')
                elif case in ("live member", "live thread"):
                    # The normal module supervisor reaps the child before the leader exits.
                    runner = self.bin / "module-with-live-member"
                    self.write(runner, f"#!{sys.executable}\n" + dedent(f'''\
                        import ctypes
                        import os
                        from pathlib import Path
                        import signal
                        import threading
                        import time

                        def announce_member():
                            state = Path(os.environ["GATE_TEST_STATE"])
                            (state / "child-pid").write_text(str(os.getpid()))
                            staging = state / "module-held.tmp"
                            staging.write_text(str(os.getpgrp()))
                            staging.replace(state / "module-held")

                        if os.fork() == 0:
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                            signal.alarm({TEST_HANG_GUARD_SECS})
                            if {case == "live thread"}:
                                def run_thread():
                                    stat = Path("/proc/self/stat")
                                    while stat.read_bytes().rsplit(b")", 1)[1].split()[0] != b"Z":
                                        time.sleep(0.01)
                                    announce_member()
                                    signal.pause()

                                threading.Thread(target=run_thread).start()
                                ctypes.CDLL(None).pthread_exit(None)
                            announce_member()
                        signal.alarm({TEST_HANG_GUARD_SECS})
                        signal.pause()
                    '''))
                    runner.chmod(0o700)
                    environment = {**environment, "GATE_PYTHON": str(runner)}
                    preamble = dedent('''\
                        from scripts.direct.wait_for_test_state import wait_until
                        state = Path(os.environ["GATE_TEST_STATE"])
                        send = gate.process_group.send_process_group
                        open_pidfd = os.pidfd_open

                        def send_group(group, number):
                            if number != signal.SIGKILL or group != int((state / "module-held").read_text()):
                                send(group, number)

                        def open_member(pid):
                            descriptor = open_pidfd(pid)
                            if pid == int((state / "child-pid").read_text()):
                                (state / "confirming-member").touch()
                                wait_until(lambda: (state / "member-ended").exists(), state)
                            return descriptor

                        gate.process_group.send_process_group = send_group
                        gate.os.pidfd_open = open_member
                        confirm = gate.confirm_gate_groups_stopped
                        stop = gate.stop_gate_jobs

                        def note(line):
                            with (state / "stop-steps").open("a") as steps:
                                steps.write(line + "\\n")

                        def member_state():
                            try:
                                fields = (Path("/proc") / (state / "child-pid").read_text() / "stat").read_bytes()
                                return fields.rsplit(b")", 1)[1].split()[:3]
                            except OSError as error:
                                return repr(error)

                        def stop_jobs(jobs):
                            note(f"stop_gate_jobs {[job.process.pid for job in jobs]}")
                            stop(jobs)

                        def confirm_groups(groups, **options):
                            for group in groups:
                                try:
                                    send(group, 0)
                                    found = "alive"
                                except OSError as error:
                                    found = repr(error)
                                note(f"confirm group {group}: killpg 0 {found}; member {member_state()}")
                            confirm(groups, **options)
                            note("confirm returned")

                        gate.stop_gate_jobs = stop_jobs
                        gate.confirm_gate_groups_stopped = confirm_groups
                    ''')
                elif case == "log collection":
                    (self.state / "hold-module").unlink()
                    preamble = dedent('''\
                        finish_job = gate.finish_gate_job
                        read_text = Path.read_text
                        stop_jobs = gate.stop_gate_jobs
                        signal_group = gate.signal_gate_group
                        retired_group = None

                        def interrupt_log_read(path, *args, **options):
                            global retired_group
                            caller = sys._getframe(1)
                            if caller.f_code is finish_job.__code__:
                                job = caller.f_locals["job"]
                                if path == job.log:
                                    assert job.process.returncode == 0
                                    retired_group = job.process.pid
                                    print("SIGTERM during log collection", flush=True)
                                    signal.raise_signal(signal.SIGTERM)
                            return read_text(path, *args, **options)

                        def report_cleanup(jobs):
                            print(f"Cleanup groups: {[job.process.pid for job in jobs]}", flush=True)
                            stop_jobs(jobs)

                        def report_signal(group, number):
                            if group == retired_group:
                                print(f"Cleanup tried to send {number.name} to retired group {group}", flush=True)
                                return
                            signal_group(group, number)

                        Path.read_text = interrupt_log_read
                        gate.stop_gate_jobs = report_cleanup
                        gate.signal_gate_group = report_signal
                    ''')
                command = [*self.gate_command(preamble=preamble), "--tests-only", "--repo", str(self.checkout),
                           "--module", "hooks/test_first.py"]
                with subprocess.Popen(command, cwd=self.root, env=environment, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                    member_fd = -1
                    try:
                        if case != "log collection":
                            wait_until(lambda: ready.exists() or process.poll() is not None, self.state, processes=(process,))
                            self.assertTrue(ready.is_file())
                            self.assertEqual(len(list(records.glob(f"{process.pid}-*.json"))), 1)
                        if case in ("live member", "live thread"):
                            member = int(member_file.read_text())
                            leader = int(ready.read_text())
                            member_fd = os.pidfd_open(member)
                            self.assertEqual(os.getpgid(member), leader)
                            process.send_signal(signal.SIGTERM)
                            wait_until(lambda: confirming.exists() or process.poll() is not None,
                                       self.state, processes=(process,))
                            if not confirming.is_file():
                                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                                steps = self.state / "stop-steps"
                                seen = steps.read_text() if steps.exists() else "no stop step ran\n"
                                self.fail(f"The gate exited before checking the member.\n{seen}{output}{errors}")
                            self.assertIsInstance(process_start(leader), Gone)
                            if case == "live thread":
                                self.assertIsInstance(process_start(member), Zombie)
                                self.assertEqual(select.select([member_fd], [], [], 0)[0], [])
                            else:
                                self.assertIsInstance(process_start(member), Started)
                            path, = records.glob(f"{process.pid}-*.json")
                            saved = cast(dict[str, object], json.loads(path.read_text()))
                            self.assertIn(str(leader), cast(dict[str, str], saved["groups"]))
                            signal.pidfd_send_signal(member_fd, signal.SIGKILL)
                            self.assertTrue(select.select([member_fd], [], [], TEST_HANG_GUARD_SECS)[0])
                            confirmed.touch()
                        elif case != "log collection":
                            process.send_signal(signal.SIGTERM)
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(process.returncode, -signal.SIGTERM, output + errors)
                        if case == "leader wait":
                            leader = (self.state / "stalled-leader").read_text()
                            self.assertIn("module leaders did not stop", (self.state / "stalled-leader-refusal").read_text())
                            path, = records.glob(f"{process.pid}-*.json")
                            saved = cast(dict[str, object], json.loads(path.read_text()))
                            self.assertIn(leader, cast(dict[str, str], saved["groups"]))
                            path.unlink()
                        else:
                            self.assertEqual(list(records.glob(f"{process.pid}-*.json")), [])
                        if case == "log collection":
                            self.assertIn("SIGTERM during log collection", output, output + errors)
                            self.assertIn("Cleanup groups: []", output, output + errors)
                            self.assertNotIn("to retired group", output, output + errors)
                    finally:
                        if member_fd >= 0:
                            with suppress(ProcessLookupError):
                                signal.pidfd_send_signal(member_fd, signal.SIGKILL)
                            os.close(member_fd)
                        if process.poll() is None:
                            process.kill()
                            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_recovery_reports_every_refusal_in_its_own_directory(self) -> None:
        directory = self.root / "recovery"
        directory.mkdir()
        unreadable = GateRefused("cannot recover gate 5000001: start is unreadable")
        rollback = gate.RollbackRecoveryRefused("gate recovery kept the rollback record")
        refusals = {directory / "a.json": unreadable, directory / "b.json": rollback}
        for path in refusals:
            self.write(path, "{}")

        def refuse(path: Path) -> None:
            raise refusals[path]

        with (mock.patch.object(gate, "recover_gate_record", side_effect=refuse) as recover,
              self.assertRaises(GateRefused) as refused):
            gate.recover_gate_directory(directory, own_directory=directory)
        self.assertEqual(recover.call_count, 2)
        self.assertIs(type(refused.exception), GateRefused)
        self.assertEqual(str(refused.exception), f"{unreadable}\n{rollback}")

    def test_tests_only_recovers_unfinished_record_and_keeps_finished_record(self) -> None:
        with mock.patch.dict(os.environ, self.environment):
            directory = gate.gate_run_directory(self.checkout)
        directory.mkdir(parents=True)
        unfinished = gate.GateRecovery(directory / "unfinished.json", str(self.checkout), 5_000_001, "dead-owner")
        unfinished.save()
        folder = self.root / "retained"
        canary = folder / "canary"
        self.write(canary, "fixture data")
        finished = gate.GateRecovery(directory / "finished.json", str(self.checkout), 5_000_002, "dead-owner",
                                     folders=[str(folder)], finished=True)
        finished.save()
        saved = finished.path.read_text()

        result = self.run_gate("--tests-only", "--module", "hooks/test_first.py")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(directory.glob("*.json")), [finished.path])
        self.assertEqual(finished.path.read_text(), saved)
        self.assertEqual(canary.read_text(), "fixture data")
        self.assertNotIn(str(folder), result.stderr)


class LiveConfigTripwireTests(unittest.TestCase):
    def test_live_config_violation_uses_the_nonrerunnable_tripwire(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folders = self.enterContext(ExitStack())
        spec = build_folders.BuildFolderSpec(kind="tool", parent=root, purpose="job", suffix_length=0)
        job_root = folders.enter_context(build_folders.temporary_build_folder(spec))
        marker = job_root / "live-config-writes"
        _ = marker.write_text("/fixture/config/console.conf\n")
        log = job_root / "output.log"
        process = cast(subprocess.Popen[str], mock.Mock(spec=subprocess.Popen))
        job = gate.RunningGateJob("hooks", Path("test_fixture.py"), process, time.monotonic(),
                                  time.time(), log.open("w+"), log, "test_fixture.py", folder_cleanup=folders)
        self.addCleanup(job.output.close)
        with mock.patch.object(gate, "kill_job_group"):
            result = gate.finish_gate_job(job, 0)
        self.assertTrue(result.tripwire_tripped)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a test attempted to write live configuration at /fixture/config/console.conf", result.output)
        self.assertFalse(job_root.exists())


if __name__ == "__main__":
    _ = unittest.main()


class MergeGateProducerTests(ProducerFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        environment = source_environment(self.root / "staff-sources")
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(isolated_source_readers())

    def test_record_changes_writes_the_checkpoint_units_staff_id(self) -> None:
        merged = self.merge()
        gate.record_changes(self.repo, self.listing, self.doc, "main")
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], self.unit.id)
        assert isinstance(self.unit.parent, staff.ReportsTo)
        self.assertEqual(change_review.pending(self.listing)[0]["Production"], self.unit.parent.id)

        with self.subTest(producer="recorded before the unit leaves staff"):
            before = self.listing.read_bytes()
            _ = self.listing.unlink()
            record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != self.unit.id))
            with mock.patch.object(staff, "snapshot", return_value=record):
                gate.record_changes(self.repo, self.listing, self.doc, "main",
                    known_producer=change_review.KnownMergeProducer(merged, self.unit.id))
            self.assertEqual(change_review.pending(self.listing)[0]["Producer"], self.unit.id)
            self.assertEqual(self.listing.read_bytes(), before)

    def test_record_changes_keeps_an_unknown_producer_empty_and_prints_one_named_note(self) -> None:
        record = staff.StaffSnapshot(tuple(row for row in staff.snapshot().rows if row.id != self.unit.id))
        output = io.StringIO()
        with (mock.patch.object(staff, "snapshot", return_value=record), redirect_stdout(output)):
            _ = self.merge()
            gate.record_changes(self.repo, self.listing, self.doc,
                                      "main")
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], "")
        notes = [line for line in output.getvalue().splitlines() if line.startswith("change review: no staff row")]
        self.assertEqual(len(notes), 1)
        self.assertIn("old-branch", notes[0])

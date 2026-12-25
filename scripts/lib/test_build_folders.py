"""Build folder allocation preserves parent, ownership, and cleanup rules."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Collection, Generator, Sequence
from datetime import datetime, timezone
import os
import errno
import fcntl
import io
import json
import select
import shlex
import signal
import shutil
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from uuid import uuid4
from typing import ClassVar, Never, cast, final, override
from unittest import mock
from contextlib import AbstractContextManager, ExitStack, chdir, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context, ContextVar
from dataclasses import replace

from scripts.build_hold import cargo_folder
from scripts.copies.copies_test_support import copy_fixture_snapshot
from scripts.direct import verify_temp
from scripts.lib import process_supervisor
from scripts.worktree import worktrees
from scripts.lib.process_supervisor import launch
from scripts.lib.sigint_test_support import with_default_sigint
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.buildlog.store import host_name
from scripts.lib import (build_folder_lock, build_folders as folders, conf, conf_fixture, conf_reads, copy_record, folder_publication, git_files,
                         process_group, removal_guard, scratch, testing_folders, testing_marker, unit_runs)
from scripts.lib.build_copies_test_support import fixture_live_build_root, write_private_build_roots
from scripts.lib.boot_identity import boot_identity
from scripts.lib.process_start import Started, process_start
from scripts.lint.memory_test_support import ADMISSION_CONFIG_FIXTURE, FixtureConfigValues, config_environment, write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file


def _recorded_identities(record: Path) -> dict[str, list[int | str]]:
    """Read the root record without the boot identity that a tmpfs root adds."""
    fields = cast(dict[str, list[int | str]], json.loads(record.read_text()))
    return {key: value[:2] for key, value in fields.items()}


def _release_folder(path: Path) -> None:
    release = cast(Callable[[Path], None], getattr(folders, "_release_build_folder"))
    release(path)


class ChildPublicationTests(unittest.TestCase):
    def test_mover_call_scan_checks_for_publication_descriptors(self) -> None:
        # Keep this list in step with the lease P3 mover inventory.
        movers = (
            "agents/detached_runs.py", "agents/shutdown.py", "copies/copies.py", "disks/cleanup_old_folders.py",
            "lib/build_copies.py", "lib/build_copy_wait.py", "lib/build_folders.py", "lib/finished_output.py", "lib/land_main.py",
            "lib/removal_guard.py", "lib/scratch.py", "lib/session_folder.py", "lib/session_move.py",
            "lint/folder_audit.py", "lint/sweep.py", "mac_test/mac_queue_run.py", "mac_test/mac_queue_worker.py",
            "mac_test/offload.py", "production/migrate_gate_words.py", "production/unit_move.py",
            "test_times/module_run.py", "worktree/worktree_links.py", "worktree/worktrees.py",
        )
        wrappers = {"checked_git_child", "child_publication_descriptors", "hold_publication_names"}
        mutations = {"branch", "checkout", "clean", "clone", "fetch", "merge", "read-tree", "update-ref"}
        worktree_mutations = {"add", "lock", "move", "prune", "remove", "repair", "unlock"}
        indirect = {
            "agents/shutdown.py": {"retirement_run"},
            "copies/copies.py": {"git", "_private_index_git", "launch_command", "mirror_run",
                                "run_mirror_receiver", "start", "start_prepared_gate"},
            "lib/build_copies.py": {"_git"},
            "lib/build_folders.py": {"_create_build_folder", "create_verify_pin", "git", "run_build_command"},
            "lib/land_main.py": {"run_git", "run_hook"},
            "mac_test/mac_queue_run.py": {"run_callback"},
            "mac_test/mac_queue_worker.py": {"run_smoke_copy", "run_smoke_folder", "run_smoke_work",
                                             "recover_smoke_folder"},
            "mac_test/offload.py": {"capture"},
            "production/unit_move.py": {"_write_git"},
            "worktree/worktrees.py": {"git"},
        }
        scripts = Path(__file__).resolve().parents[1]
        explicit_writes = {"_create_build_folder", "create_verify_pin", "_remove_worktree_registration"}
        for file in movers:
            tree = ast.parse((scripts / file).read_text())
            parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

            def ancestors(node: ast.AST) -> Generator[ast.AST]:
                while node in parents:
                    node = parents[node]
                    yield node

            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                call = ast.unparse(node.func)
                if call not in {"subprocess.run", "subprocess.Popen", "git_rescue.rescue",
                                "process_supervisor.run", "process_supervisor.launch"}:
                    continue
                first = node.args[0]
                words = [item.value for item in first.elts
                         if isinstance(item, ast.Constant) and isinstance(item.value, str)] if isinstance(
                             first, (ast.List, ast.Tuple)) else []
                function = next((parent for parent in ancestors(node) if isinstance(parent, ast.FunctionDef)), None)
                dynamic = function is not None and function.name in indirect.get(file, set())
                if file == "mac_test/offload.py" and call != "subprocess.Popen":
                    dynamic = False
                literal = bool(words and (
                    words[0] in {"cp", "rsync", "tar"}
                    or words[0] == "git" and (mutations.intersection(words[1:])
                                              or "worktree" in words and worktree_mutations.intersection(words))
                ))
                shell = dynamic and bool(words and ("-c" in words or "cleanup-copy" in words))
                if not (call == "git_rescue.rescue" or literal or shell
                        or dynamic and (not words or isinstance(first, (ast.List, ast.Tuple))
                                       and any(isinstance(arg, ast.Starred) for arg in first.elts))):
                    continue

                inherited = next((keyword.value for keyword in node.keywords if keyword.arg == "pass_fds"), None)
                used: set[str] = set()
                if inherited is not None:
                    used.update(item.id for item in ast.walk(inherited) if isinstance(item, ast.Name))
                for parent in ancestors(node):
                    if isinstance(parent, (ast.FunctionDef, ast.With)):
                        for assignment in ast.walk(parent):
                            if isinstance(assignment, ast.Assign) and any(
                                isinstance(target, ast.Name) and target.id in used for target in assignment.targets
                            ):
                                used.update(item.id for item in ast.walk(assignment.value) if isinstance(item, ast.Name))
                supplied: set[str] = set()
                for parent in ancestors(node):
                    targets: list[ast.AST] = []
                    if isinstance(parent, ast.With):
                        for item in parent.items:
                            if (item.optional_vars is not None
                                    and (isinstance(item.context_expr, ast.Call)
                                         and ast.unparse(item.context_expr.func).split(".")[-1] in wrappers)):
                                if (function is not None and function.name in explicit_writes
                                        and item.context_expr.args and ast.unparse(item.context_expr.args[0]) == "()"):
                                    continue
                                targets.append(item.optional_vars)
                    if isinstance(parent, ast.FunctionDef):
                        for statement in ast.walk(parent):
                            if (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)
                                    and ast.unparse(statement.value.func).split(".")[-1]
                                    == "command_publication_descriptors"):
                                targets.extend(statement.targets)
                    if file == "mac_test/mac_queue_run.py" and isinstance(parent, ast.FunctionDef):
                        for assignment in ast.walk(parent):
                            if isinstance(assignment, ast.Assign) and any(
                                isinstance(item, ast.Call) and ast.unparse(item.func).split(".")[-1] in wrappers
                                for item in ast.walk(assignment.value)
                            ):
                                targets.extend(assignment.targets)
                    supplied.update(item.id for target in targets for item in ast.walk(target) if isinstance(item, ast.Name))
                self.assertTrue(used & supplied, f"{file}:{node.lineno}: pass the shared publication descriptors to {call}")

    def test_indirect_shell_launch_passes_a_descriptor_for_each_changed_prefix(self) -> None:
        from scripts.copies import copies
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cwd = root / "worktrees/checkout"
        output = root / "build/project/main"
        stage = root / "scratch/output"
        for path in (cwd, output, stage):
            path.mkdir(parents=True)
        _ = write_config_fixture(root / "build_folders.conf",
                                 f"roots.build={root / 'build'}\nroots.build.natedev={root / 'build'}\n")
        _ = write_config_fixture(root / "scratch.conf")
        environment = {"HOME": str(root), "CONF_DIR": str(root), copy_record.ROOT_ENV: str(root / "scratch"),
                       "CARGO_TARGET_DIR": str(output), "COPIES_STEP_OUTPUT": str(stage)}
        command = ("sh", "-c", "exit 0")

        def check(start: Callable[[], process_supervisor.ManagedProcess[str]]) -> int:
            with mock.patch.object(process_supervisor, "launch", side_effect=inspect_child):
                _ = start()
            return 0

        def inspect_child(argv: Sequence[str], *, pass_fds: tuple[int, ...], **_options: object) -> object:
            self.assertEqual(argv, command)
            for path in (cwd, stage):
                require_prefix_before_legacy(path)
                with folders.independent_publications(), self.assertRaises(folders.PublicationNameHeld):
                    with folders.hold_publication_names((), shared=folders.path_change_names((path,))):
                        pass
            state = folder_publication.publication_state(tuple(name.root for name in names))
            for name in names:
                key = folder_publication.verify_publication_name(name).key
                digest = folder_publication.publication_digest((str(key.root), *key.components))
                lock = state / "prefixes" / (digest + ".lock")
                self.assertTrue(any(os.path.samestat(lock.stat(), os.fstat(fd)) for fd in pass_fds), name.path)
            for descriptor in pass_fds:
                _ = os.fstat(descriptor)
            return mock.MagicMock(spec=process_supervisor.ManagedProcess, pid=os.getpid())

        with (mock.patch.dict(os.environ, environment), folders.independent_publications(),
              mock.patch("socket.gethostname", return_value="natedev"),
              mock.patch.object(copies, "wait_command_child", check)):
            names = folders.path_change_names((cwd, stage))
            with folders.hold_publication_names((), shared=names), self.assertRaisesRegex(ValueError, "every changed name"):
                _ = copies.launch_command(command, cwd=cwd, pass_fds=(), env=environment, text=True)
            with folders.hold_publication_names(names):
                result = copies.launch_command(command, cwd=cwd, pass_fds=(), env=environment, text=True)
                gate = copies.run_prepared_gate(command, cwd=cwd, descriptors=(), environment=environment)
                self.assertEqual((result.returncode, gate.returncode), (0, 0))

    def test_build_launcher_refuses_an_empty_or_inactive_publication_hold(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = root / "checkout"
        path.mkdir()
        command = ("true",)
        environment = {"HOME": str(root), "CONF_DIR": str(root), copy_record.ROOT_ENV: str(root)}
        with mock.patch.dict(os.environ, environment), folders.independent_publications():
            with folders.hold_path_changes((path,)) as hold:
                with mock.patch.object(subprocess, "Popen") as start:
                    with self.assertRaisesRegex(ValueError, "active publication hold"):
                        _ = folders.run_build_command(command, path=path, environment=environment, pass_fds=(),
                                                      publication=folders.EmptyPublicationHold())
                    start.assert_not_called()
            with self.assertRaisesRegex(ValueError, "every changed name"):
                _ = folders.run_build_command(command, path=path, environment=environment, pass_fds=(), publication=hold)


class FolderFormTests(unittest.TestCase):
    root: Path = Path()
    config: Path = Path()

    def test_gate_suite_folders_in_live_test_runs_use_the_account_state(self) -> None:
        live = Path("/fixture-live")
        gate = live / folders.TEST_RUNS_NAME / "claude" / "wednesday" / "1"
        main = live / folders.TEST_RUNS_NAME / "claude" / "main"
        cases = {
            gate: True, gate / "g-abc": True, gate / ".removing-1-ab": True, main / "t-abc": True,
            gate / "g-abc" / "fixture": False, main / "t-abc" / "fixture": False,
            live / folders.TEST_RUNS_NAME / "claude" / "wednesday" / "x" / "g-abc": True,
            live / folders.TEST_RUNS_NAME / "a" / "b" / "c" / "d" / "g-abc": False,
            live / "claude" / "wednesday" / "1" / "target" / folders.TEST_RUNS_NAME / "run" / "fixture": False,
        }
        with mock.patch.object(folder_publication, "live_build_root", return_value=live):
            for path, expected in cases.items():
                with self.subTest(path=str(path)):
                    self.assertEqual(folder_publication.paths_are_live_test_runs((path,)), expected)

    def test_affected_gate_can_publish_modules_only_in_its_own_suite(self) -> None:
        _ = write_config_fixture(self.config)
        write_private_build_roots(self.config, self.root, "natedev")
        live = self.root / "build"
        parent = live / folders.TEST_RUNS_NAME / "claude" / "verify" / "2"
        outer_run = parent / "r-affected"
        outer_run.mkdir(parents=True)
        suite = folders.GateSuiteFolder("t-", folders.ExplicitBuildParent(parent))
        # The gate keeps the host folder policy after CONF_DIR leaves its environment.
        host_settings = folder_publication.folder_settings()
        with (mock.patch.object(folder_publication, "folder_settings", return_value=host_settings), mock.patch.dict(os.environ),
              folders.mark_test_run_folder(outer_run), conf_fixture.host_account_home(self.root),
              mock.patch.object(folder_publication, "live_build_root", return_value=live),
              mock.patch.object(folder_publication, "private_publication_tree",
                                side_effect={outer_run: outer_run}.get)):
            _ = os.environ.pop("CONF_DIR")
            with folders.temporary_build_folder(suite) as suite_path:
                module = folders.BuildFolderSpec(kind="tool", parent=suite_path, purpose="m0001", suffix_length=0)
                with folders.temporary_build_folder(module) as module_path:
                    self.assertTrue(module_path.is_dir())
                    for fixture_path in (outer_run / "m0001", parent / "t-other" / "m0001", module_path / "fixture"):
                        with self.subTest(fixture_path=fixture_path), self.assertRaises(folders.LiveBuildRootInTest):
                            _ = folder_publication.publication_state((live,), paths=(fixture_path,))
                self.assertFalse(module_path.exists())
            self.assertFalse(suite_path.exists())
            with self.assertRaises(folders.LiveBuildRootInTest):
                _ = folder_publication.publication_state((live,), paths=(module_path,))

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = self.root / "build_folders.conf"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(self.root),
            "HOME": str(self.root),
            copy_record.ROOT_ENV: str(self.root / "scratch"),
            copy_record.COPIES_ENV: str(self.root / "legacy-workspaces"),
            scratch.HOLDS_ENV: str(self.root / "holds.json"),
            "BUILD_HOLD_DIR": str(self.root / "holders"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        })))
        _ = os.environ.pop(folders.TEST_LIVE_BUILD_ROOT_ENV, None)
        _ = cast(object, self.enterContext(mock.patch("socket.gethostname", return_value="natedev")))
        self.write_config()
        _ = write_config_fixture(self.root / "copies.conf", "git_timeout_seconds=10\n")

    def test_cargo_refuses_a_held_assignment_before_opening_the_output_lock(self) -> None:
        checkout = self.root / "checkout"
        checkout.mkdir()
        output = folders.build_root() / "repo/unit/output"
        workspace = cargo_folder.CargoWorkspace(checkout, str(self.root), checkout, checkout)
        with (folders.hold_publication_names(folders.publication_names((output,))),
              mock.patch.object(cargo_folder, "_workspace", return_value=workspace),
              mock.patch.object(cargo_folder, "assigned_output", return_value=cargo_folder.LinkedOutput(output)),
              ExitStack() as locks):
            with self.assertRaises(folders.PublicationNameHeld):
                _ = Context().run(cargo_folder.check_step, ["check"], checkout, locks, {}, enforce=True)
        self.assertFalse(output.parent.exists())
        self.assertFalse(os.path.lexists(checkout / "target"))

    def test_verify_refuses_a_held_assignment_before_restoring_output(self) -> None:
        checkout = self.root / "checkout"
        checkout.mkdir()
        output = folders.build_root() / "repo/unit/output"
        target = checkout / "target"
        target.symlink_to(output)
        with (folders.hold_publication_names(folders.publication_names((output,))),
              mock.patch.object(worktrees, "worktree_output", return_value=worktrees.output_record("repo", "unit", "output")),
              mock.patch.object(worktrees, "checked_output", return_value=output)):
            with self.assertRaises(folders.PublicationNameHeld):
                _ = Context().run(verify_temp.restore_output, checkout)
        self.assertEqual(target.readlink(), output)
        self.assertFalse(output.parent.exists())

    def test_case_variants_share_existing_ancestor_lock(self) -> None:
        root = self.root / "output"
        (root / "Repo" / "Unit").mkdir(parents=True)
        original_open = os.open

        def casefold_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if dir_fd is not None and path in {"repo", "unit"}:
                path = str(path).capitalize()
            return original_open(path, flags, mode, dir_fd=dir_fd)

        existing = (root / "Repo" / "Unit").stat()
        verify = folder_publication.verify_publication_name
        variant = folders.PublicationName(root, root / "repo" / "unit" / "new")
        with (mock.patch.object(folder_publication, "publication_case_sensitive", return_value=False),
              mock.patch.object(os, "open", side_effect=casefold_open)):
            checked = verify(variant)
            self.assertEqual(checked.ancestor, variant.path.parent)
            self.assertEqual((checked.device, checked.inode), (existing.st_dev, existing.st_ino))
            with folders.hold_publication_names((folders.PublicationName(root, root / "Repo" / "Unit"),)):
                with self.assertRaises(BlockingIOError):
                    with folders.hold_publication_names((variant,), borrow=False):
                        self.fail("the unit prefix is held")

    def test_case_variants_contend_before_leaf_creation(self) -> None:
        root = self.root / "output"
        root.mkdir()
        leaf = root / "Repo" / "Unit" / "Leaf"
        variant = root / "repo" / "unit" / "leaf"
        with mock.patch.object(folder_publication, "publication_case_sensitive", return_value=False):
            with folders.hold_publication_names((folders.PublicationName(root, leaf),)):
                with self.assertRaises(BlockingIOError):
                    with folders.hold_publication_names((folders.PublicationName(root, variant),), borrow=False):
                        self.fail("the leaf prefix is held")
                self.assertFalse(leaf.exists())
                self.assertFalse(variant.exists())

    def test_callers_with_different_homes_contend_for_the_same_publication_name(self) -> None:
        root = self.root / "output"
        root.mkdir()
        names = (folders.PublicationName(root, root / "repo"),)
        home = self.root / "account-home"
        home.mkdir()
        alias = self.root / "home-alias"
        alias.symlink_to(home)
        account = pwd.struct_passwd(("fixture", "", os.getuid(), os.getgid(), "", str(home), ""))
        with (mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
              mock.patch.object(pwd, "getpwuid", return_value=account)):
            with folders.hold_publication_names(names):
                with mock.patch.dict(os.environ, {"HOME": str(alias)}):
                    with self.assertRaises(folders.PublicationNameHeld):
                        with folders.hold_publication_names(names, borrow=False):
                            self.fail("the first caller holds the publication name")
        record, = (home / ".local/state/build-publication").glob("*/roots.json")
        info = root.stat()
        self.assertEqual(_recorded_identities(record), {str(root): [info.st_dev, info.st_ino]})

    def test_private_config_with_live_build_root_uses_account_publication_state(self) -> None:
        home = self.root / "account-home"
        home.mkdir()
        account = pwd.struct_passwd(("fixture", "", os.getuid(), os.getgid(), "", str(home), ""))
        root = Path("/build").resolve()
        _ = write_config_fixture(self.config, f"roots.build={root}\nroots.build.natedev={root}\n"
                                 + f"roots.workspace={self.root / 'worktrees'}\n")
        names = (folders.PublicationName(root, root / "publication-test"),)
        with (mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
              mock.patch.object(pwd, "getpwuid", return_value=account)):
            with folders.hold_publication_names(names):
                pending = folders.reserve_publication(uuid4(), "adopt unit", names, names[0])
                with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
                    self.assertEqual(folders.publication_names((names[0].path,)), names)
                    with self.assertRaises(folders.PublicationNameHeld):
                        with folders.hold_publication_names(names, borrow=False):
                            self.fail("the account holds the publication name")
                    self.assertEqual(folders.publication_proof(pending.operation, pending.purpose, names[0], names), pending)
                    with mock.patch.dict(os.environ, {folders.GATE_MODULE_TEMP_DIR: str(self.root / "run")}):
                        with self.assertRaises(folders.LiveBuildRootInTest):
                            with folders.hold_publication_names(names, borrow=False):
                                self.fail("the run cannot publish to the live root")
            with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
                self.assertEqual(folders.pending_publication(pending.purpose, names), pending)
                self.assertIn(str(pending.operation), folders.publication_removal_use(names))
        self.assertFalse((self.root / folders.FIXTURE_PUBLICATION_DIR).exists())

    @unittest.skipUnless(sys.platform == "linux", "Linux bind mounts have distinct mount IDs.")
    def test_publication_refuses_live_roots_bind_mounted_under_a_fixture(self) -> None:
        live = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        mounted = self.root / "mounted"
        mounted.mkdir()
        (live / "output").mkdir()
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            self.fail("the publication mount test requires bwrap")
        probe = """
import os
from pathlib import Path
from unittest.mock import patch
from scripts.lib import folder_publication

fixture = Path(os.environ['CONF_DIR'])
state = folder_publication.publication_state
assert state((fixture / 'private',)).is_relative_to(fixture)
for root in (fixture / 'mounted', fixture / 'mounted' / 'output'):
    with patch.object(folder_publication, 'account_publication_state', side_effect=AssertionError('used account state')):
        try:
            state((root,))
        except ValueError as error:
            assert 'crosses a mount' in str(error), error
        else:
            raise AssertionError(f'{root}: a bind mount received private publication state')
"""
        result = subprocess.run([bwrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
                                 "--proc", "/proc", "--ro-bind", str(live), str(mounted),
                                 sys.executable, "-B", "-c", probe], env={**os.environ, "CONF_DIR": str(self.root)},
                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_account_recovery_ignores_an_invalid_private_journal(self) -> None:
        home = self.root / "account-home"
        home.mkdir()
        account = pwd.struct_passwd(("fixture", "", os.getuid(), os.getgid(), "", str(home), ""))
        root = Path("/build").resolve()
        names = (folders.PublicationName(root, root / "publication-test"),)
        fixture_root = self.root / "fixture"
        fixture_root.mkdir()
        fixture_names = (folders.PublicationName(fixture_root, fixture_root / "publication-test"),)
        with (mock.patch.dict(os.environ, {"HOME": str(home), "CONF_DIR": str(self.root)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
              mock.patch.object(pwd, "getpwuid", return_value=account)):
            with folders.hold_publication_names(fixture_names):
                invalid = folders.reserve_publication(uuid4(), "adopt unit", fixture_names, fixture_names[0])
            journal, = (self.root / folders.FIXTURE_PUBLICATION_DIR).glob(f"*/*/pending/{invalid.operation}.json")
            _ = journal.write_text("{}", encoding="utf-8")
            with folders.hold_publication_names(names):
                saved = folders.reserve_publication(uuid4(), "adopt unit", names, names[0])
            self.assertEqual(folders.pending_publication(saved.purpose, names), saved)
            with self.assertRaisesRegex(ValueError, "invalid staff publication journal"):
                _ = folders.pending_publication(invalid.purpose, fixture_names)

    def test_publication_hold_requires_state_only_for_locked_names(self) -> None:
        name = folders.PublicationName(self.root, self.root / "output")
        with folders.hold_publication_names(()) as empty:
            self.assertIsInstance(empty, folders.EmptyPublicationHold)
            with self.assertRaisesRegex(ValueError, "outside its outer hold"), folders.hold_publication_names((name,)):
                self.fail("the empty hold cannot lend a lock")
        with folders.hold_publication_names((name,)) as locked:
            assert isinstance(locked, folders.LockedPublicationHold)
            self.assertTrue(locked.state.is_dir())
            with self.assertRaisesRegex(ValueError, "requires protected names"):
                _ = replace(locked, keys=frozenset(), descriptors=())

    def test_cleared_environment_keeps_the_inherited_publication_state_private(self) -> None:
        output = self.root / "output"
        output.mkdir()
        run = self.root / "test-run"
        names = (folders.PublicationName(output, output / "repo"),)
        with (mock.patch.dict(os.environ, {"HOME": str(self.root)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", str(run)),
              mock.patch.object(pwd, "getpwuid") as lookup):
            with folders.hold_publication_names(names):
                record, = (run / folders.FIXTURE_PUBLICATION_DIR).glob("*/*/roots.json")
                self.assertTrue(record.is_file())
            lookup.assert_not_called()

    def test_marked_fixtures_cannot_lock_the_same_outside_root(self) -> None:
        other = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # The outside root must not share the private tree of the test run, which can hold the whole TMPDIR.
        with mock.patch.dict(os.environ):
            del os.environ["CONF_DIR"]
            root = Path(self.enterContext(shared_socket_directory())).resolve()
        names = (folders.PublicationName(root, root / "repo"),)
        for fixture in (self.root, other):
            config = fixture / "configuration"
            config.mkdir()
            environment = {"HOME": str(fixture), "CONF_DIR": str(config), folders.GATE_MODULE_TEMP_DIR: str(fixture)}
            with (self.subTest(fixture=fixture), mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
                  mock.patch.object(folder_publication, "_publication_inherited_run", None),
                  mock.patch.object(pwd, "getpwuid", side_effect=AssertionError("test reached the account")),
                  self.assertRaises(folders.LiveBuildRootInTest), folders.hold_publication_names(names)):
                self.fail("a fixture cannot publish to a separate tree")
            self.assertFalse((config / folders.FIXTURE_PUBLICATION_DIR).exists())
        self.assertFalse((root / folders.FIXTURE_PUBLICATION_DIR).exists())

    def test_fixture_snapshot_excludes_publication_state(self) -> None:
        case = self.root / "case"
        config = case / "config"
        output = case / "output"
        output.mkdir(parents=True)
        config.mkdir()
        _ = shutil.copy2(self.config, config / self.config.name)
        names = (folders.PublicationName(output, output / "repo"),)
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config),
                                          folders.GATE_MODULE_TEMP_DIR: str(self.root / "run")}):
            state = folder_publication.publication_state
            with folders.hold_publication_names(names):
                saved = state((output,)) / "roots.json"
                self.assertTrue(saved.is_file())
                pending = folders.reserve_publication(uuid4(), "adopt unit", names, names[0])
                self.assertIn(str(pending.operation), folders.publication_removal_use(names))
            seed = self.root / "seed"
            copy_fixture_snapshot(case, seed)
            self.assertFalse((seed / "config" / folders.FIXTURE_PUBLICATION_DIR).exists())
            _ = case.rename(self.root / "old-case")
            copy_fixture_snapshot(seed, case)

            restored = state((output,)) / "roots.json"
            self.assertFalse(restored.exists())
            with folders.hold_publication_names(names):
                info = output.stat()
                self.assertEqual(_recorded_identities(restored), {str(output): [info.st_dev, info.st_ino]})
                self.assertEqual(folders.publication_removal_use(names), "")

    def test_gate_restore_excludes_saved_publication_state(self) -> None:
        from scripts.production.gate_test_support import MergeGateFixture, restore_seed

        case = self.root / "case"
        config = case / "config"
        config.mkdir(parents=True)
        output = case / "build"
        output.mkdir()
        (case / "tools/bin").mkdir(parents=True)

        @final
        class SnapshotFixture(MergeGateFixture):
            fixture_root: ClassVar[Path] = case

        names = (folders.PublicationName(output, output / "repo"),)
        publication = config / folders.FIXTURE_PUBLICATION_DIR
        seed = self.root / "seed"
        seed_publication = seed / publication.relative_to(case)
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
            with folders.hold_publication_names(names):
                saved = folders.reserve_publication(uuid4(), "adopt unit", names, names[0])
                self.assertIn(str(saved.operation), folders.publication_removal_use(names))
            SnapshotFixture().save_fixture_seed(seed)
            self.assertFalse(seed_publication.exists())
            # An older seed can still contain publication state.
            _ = shutil.copytree(publication, seed_publication)
            _ = case.rename(self.root / "old-case")
            restore_seed(seed, case)

            self.assertFalse(publication.exists())
            with folders.hold_publication_names(names):
                record, = publication.glob("*/*/roots.json")
                info = output.stat()
                self.assertEqual(_recorded_identities(record), {str(output): [info.st_dev, info.st_ino]})
                self.assertEqual(folders.publication_removal_use(names), "")

    def test_gate_child_without_run_markers_shares_the_fixture_publication_state(self) -> None:
        output = self.root / "output"
        output.mkdir()
        home = self.root / "home"
        home.mkdir()
        names = (folders.PublicationName(output, output / "repo"),)
        environment = {"HOME": str(home), "CONF_DIR": str(self.root), "GATE_FIXTURE_TMP": str(self.root)}
        with (mock.patch.dict(os.environ, {**environment, folders.GATE_MODULE_TEMP_DIR: str(self.root / "run")},
                              clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=True),
              mock.patch.object(pwd, "getpwuid") as lookup):
            with folders.hold_publication_names(names):
                with mock.patch.dict(os.environ, environment, clear=True):
                    with self.assertRaises(folders.PublicationNameHeld):
                        with folders.hold_publication_names(names, borrow=False):
                            self.fail("the parent holds the publication name")
            lookup.assert_not_called()

    def test_gate_without_a_private_run_refuses_before_reading_the_account_home(self) -> None:
        output = self.root / "output"
        output.mkdir()
        names = (folders.PublicationName(output, output / "repo"),)
        with (mock.patch.dict(os.environ, {"HOME": str(self.root)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=True),
              mock.patch.object(pwd, "getpwuid") as lookup):
            with self.assertRaisesRegex(folders.LiveBuildRootInTest, "publication requires a private test run"):
                with folders.hold_publication_names(names):
                    self.fail("the gate has no private publication state")
            lookup.assert_not_called()

    def test_private_home_without_private_config_cannot_use_account_publication_state(self) -> None:
        account_home = self.root / "account-home"
        account = pwd.struct_passwd(("fixture", "", os.getuid(), os.getgid(), "", str(account_home), ""))
        state = folder_publication.publication_state
        with (mock.patch.dict(os.environ, {"HOME": str(self.root)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
              mock.patch.object(pwd, "getpwuid", return_value=account)):
            with self.assertRaisesRegex(folders.LiveBuildRootInTest, "HOME differs from the process account home"):
                _ = state(())

    def test_restored_gate_case_uses_its_private_config_for_publication_state(self) -> None:
        cases = self.root / "cases"
        case = cases / "case"
        root = case / "build"
        home = case / "home"
        config = case / "config"
        names = (folders.PublicationName(root, root / "repo"),)
        root.mkdir(parents=True)
        home.mkdir()
        config.mkdir()
        with mock.patch.dict(os.environ, {"GATE_FIXTURE_TMP": str(cases), "HOME": str(home),
                                          "CONF_DIR": str(config),
                                          folders.GATE_MODULE_TEMP_DIR: str(self.root / "gate-state")}):
            state = folder_publication.publication_state
            with folders.hold_publication_names(names):
                record = state((root,)) / "roots.json"
                self.assertTrue(record.is_file())
            _ = case.rename(cases / "old-case")
            self.assertFalse(record.exists())
            root.mkdir(parents=True)
            home.mkdir()
            config.mkdir()
            with folders.hold_publication_names(names):
                record = state((root,)) / "roots.json"
                info = root.stat()
                self.assertEqual(_recorded_identities(record), {str(root): [info.st_dev, info.st_ino]})

    def test_a_gate_box_keeps_its_host_record_in_the_box_home(self) -> None:
        box_home = self.root / "box-home"
        with folders.use_box_publication_home(box_home), folders.host_publications():
            state = folder_publication.publication_state((self.root / "gate",))
        self.assertTrue(state.is_relative_to(box_home.resolve() / ".local/state/build-publication"))

    def test_a_removed_root_no_longer_blocks_an_overlapping_root(self) -> None:
        outer = self.root / "outer"
        inner = outer / "inner"
        inner.mkdir(parents=True)
        with folders.independent_publications():
            with folders.hold_publication_names((folders.PublicationName(inner, inner / "repo"),)):
                pass
            with (self.assertRaisesRegex(ValueError, "overlaps a recorded root"),
                  folders.hold_publication_names((folders.PublicationName(outer, outer / "repo"),))):
                self.fail("the live inner root did not block the outer root")
            inner.rmdir()
            with folders.hold_publication_names((folders.PublicationName(outer, outer / "repo"),)):
                self.assertTrue(outer.is_dir())

    def test_prune_roots_drops_only_a_missing_root_with_no_held_name(self) -> None:
        # List 2635: a dry run writes nothing. A present root and a missing root with a held name stay.
        present, gone, held = (self.root / name for name in ("present", "gone", "held"))
        ours = {str(present), str(gone), str(held)}
        for root in (present, gone, held):
            root.mkdir()
        with folders.independent_publications():
            for root in (present, gone, held):
                with folders.hold_publication_names((folders.PublicationName(root, root / "repo"),)):
                    pass
            state = folder_publication.publication_state((present,))
            record = state / "roots.json"
            gone.rmdir()
            with folders.hold_publication_names((folders.PublicationName(held, held / "repo"),)):
                held.rmdir()
                before = record.read_bytes()
                verdicts = folder_publication.prune_missing_roots(state, apply=False)
                self.assertEqual(record.read_bytes(), before)
                self.assertEqual({verdict.root: (verdict.dropped, verdict.reason)
                                  for verdict in verdicts if verdict.root in ours}, {
                    str(present): (False, "present"),
                    str(gone): (True, "missing; no held name"),
                    str(held): (False, "missing; a name under it is held")})
                _ = folder_publication.prune_missing_roots(state, apply=True)
                self.assertEqual(ours & set(_recorded_identities(record)), {str(present), str(held)})
            _ = folder_publication.prune_missing_roots(state, apply=True)
            self.assertEqual(ours & set(_recorded_identities(record)), {str(present)})

    def test_publication_root_change_preserves_the_prior_namespace(self) -> None:
        root = self.root / "output"
        root.mkdir()
        names = (folders.PublicationName(root, root / "repo"),)
        with folders.independent_publications():
            with folders.hold_publication_names(names):
                pass
            original = root.rename(self.root / "old-output")
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "publication root identity changed") as refused:
                with folders.hold_publication_names(names):
                    self.fail("the prior root still owns the publication namespace")
            self.assertIn("Restore the original root", str(refused.exception))
            root.rmdir()
            _ = original.rename(root)
            with folders.hold_publication_names(names):
                self.assertTrue(root.is_dir())

    def test_a_tmpfs_root_record_from_an_earlier_boot_gives_way(self) -> None:
        root = self.root / "memory"
        root.mkdir()
        names = (folders.PublicationName(root, root / "repo"),)
        with (folders.independent_publications(),
              mock.patch.object(folder_publication, "_memory_root_boot", return_value="boot-a"),
              mock.patch.object(folder_publication, "_current_boot", return_value="boot-a") as current):
            with folders.hold_publication_names(names):
                pass
            _ = root.rename(self.root / "old-memory")
            root.mkdir()
            with (self.assertRaisesRegex(ValueError, "publication root identity changed"),
                  folders.hold_publication_names(names)):
                self.fail("a changed tmpfs root in the same boot was accepted")
            current.return_value = "boot-b"
            with folders.hold_publication_names(names):
                self.assertTrue(root.is_dir())

    def test_inherited_publication_refuses_a_replaced_root_or_checkout(self) -> None:
        for replace_root in (True, False):
            root = self.root / ("root-change" if replace_root else "checkout-change")
            checkout = root / "checkout"
            checkout.mkdir(parents=True)
            replaced = root if replace_root else checkout
            expected = "publication root identity changed" if replace_root else "publication checkout changed"
            with (self.subTest(replace_root=replace_root),
                  mock.patch.dict(os.environ, {"SCRATCH_ROOT": str(root)}),
                  folders.independent_publications(), folders.hold_path_changes((checkout,)) as hold,
                  folders.pin_publication_checkout(checkout) as pin):
                _ = replaced.rename(replaced.with_suffix(".old"))
                checkout.mkdir(parents=True)
                with self.assertRaisesRegex(folders.CommandPublicationRefused, expected):
                    _ = folders.inherited_publication_hold((checkout,), (*hold.descriptors, pin))

    def test_inherited_publication_checks_ownership_without_taking_a_lock(self) -> None:
        root = self.root / "handoff"
        checkout = root / "checkout"
        checkout.mkdir(parents=True)
        with (mock.patch.dict(os.environ, {"SCRATCH_ROOT": str(root)}),
              folders.independent_publications(), folders.hold_path_changes((checkout,)) as hold,
              folders.pin_publication_checkout(checkout) as pin, ExitStack() as descriptors):
            _root_lock, lock = hold.descriptors
            opened_path = cast(Callable[[int, Path], Path], getattr(folders, "_open_directory_path"))
            unlocked = os.open(opened_path(lock, checkout), os.O_RDWR)
            _ = descriptors.callback(os.close, unlocked)
            with mock.patch.object(fcntl, "flock", side_effect=AssertionError("handoff tried to take a lock")):
                self.assertEqual(folders.inherited_publication_hold((checkout,), (lock, pin)).keys, hold.keys)
                self.assertFalse(folders.inherited_publication_hold((checkout,), (unlocked, pin)).keys)

    @unittest.skipUnless(sys.platform == "linux", "Linux exposes current flock ownership in fdinfo")
    def test_inherited_publication_refuses_a_released_lock(self) -> None:
        root = self.root / "handoff"
        checkout = root / "checkout"
        checkout.mkdir(parents=True)
        with (mock.patch.dict(os.environ, {"SCRATCH_ROOT": str(root)}),
              folders.independent_publications(), ExitStack() as descriptors):
            with folders.hold_path_changes((checkout,)) as hold:
                _root_lock, lock = hold.descriptors
                released = os.dup(lock)
                _ = descriptors.callback(os.close, released)
                fcntl.flock(released, fcntl.LOCK_UN)
            with folders.hold_path_changes((checkout,)), folders.pin_publication_checkout(checkout) as pin:
                self.assertFalse(folders.inherited_publication_hold((checkout,), (released, pin)).keys)

    def test_unsettled_publication_protects_the_saved_name_after_release(self) -> None:
        root = self.root / "output"
        leaf = root / "repo" / "unit" / "leaf"
        leaf.mkdir(parents=True)
        name = folders.PublicationName(root, leaf)
        names = (name,)
        operation = uuid4()
        with (mock.patch.dict(os.environ, {"HOME": str(self.root), "CONF_DIR": str(self.root)}, clear=True),
              mock.patch.object(folder_publication, "active_test_run_folder", return_value=None),
              mock.patch.object(folder_publication, "_publication_inherited_run", None),
              mock.patch("scripts.lib.python_startup.runtime_test_proof.within_test_limit", return_value=False),
              mock.patch.object(pwd, "getpwuid", side_effect=AssertionError("fixture reached account publication state"))):
            with folders.hold_publication_names(names):
                pending = folders.reserve_publication(operation, "adopt unit", names, name)
            with folders.hold_publication_names(names):
                self.assertIn(str(operation), folders.publication_removal_use(names))
                folders.settle_publication(pending)
                self.assertEqual(folders.publication_removal_use(names), "")

    def test_publication_recovery_refuses_a_redirected_journal_directory(self) -> None:
        root = self.root / "output"
        root.mkdir()
        name = folders.PublicationName(root, root / "repo")
        names = (name,)
        with folders.hold_publication_names(names) as hold:
            assert isinstance(hold, folders.LockedPublicationHold)
            reservation = folders.reserve_publication(uuid4(), "adopt unit", names, name)
            pending = hold.state / "pending"
            redirected = pending.rename(self.root / "redirected")
            journal = redirected / f"{reservation.operation}.json"
            original = journal.read_bytes()
            pending.symlink_to(redirected, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "invalid staff publication journal directory"):
                _ = folders.pending_publication(reservation.purpose, names, operation=reservation.operation)
            with self.assertRaisesRegex(ValueError, "invalid staff publication journal directory"):
                _ = folders.publication_proof(reservation.operation, reservation.purpose, name, names)
            with self.assertRaisesRegex(ValueError, "invalid staff publication journal directory"):
                folders.settle_publication(reservation)
            self.assertEqual(journal.read_bytes(), original)

    def test_publication_settlement_uses_the_open_directory_after_replacement(self) -> None:
        root = self.root / "output"
        root.mkdir()
        name = folders.PublicationName(root, root / "repo")
        names = (name,)
        outside = self.root / "outside"
        outside.mkdir()
        real_unlink = os.unlink
        with folders.hold_publication_names(names) as hold:
            assert isinstance(hold, folders.LockedPublicationHold)
            reservation = folders.reserve_publication(uuid4(), "adopt unit", names, name)
            pending = hold.state / "pending"
            moved = hold.state / "moved-pending"
            journal = pending / f"{reservation.operation}.json"
            original = journal.read_bytes()
            outside_journal = outside / journal.name
            _ = outside_journal.write_bytes(original)

            def replace_before_unlink(path: str | Path, *, dir_fd: int | None = None) -> None:
                if Path(path).name == journal.name:
                    _ = pending.rename(moved)
                    pending.symlink_to(outside, target_is_directory=True)
                real_unlink(path, dir_fd=dir_fd)

            with (mock.patch.object(os, "unlink", side_effect=replace_before_unlink),
                  self.assertRaisesRegex(ValueError, "staff publication journal directory changed")):
                folders.settle_publication(reservation)

            self.assertEqual((moved / journal.name).read_bytes(), original)
            self.assertEqual(outside_journal.read_bytes(), original)

    def test_publication_operations_check_the_live_pending_directory(self) -> None:
        cases = (
            ("reserve", "mkdir", "after", 1),
            ("reserve", "open directory", "after", 1),
            ("reserve", "open temporary", "after", 1),
            ("reserve", "sync file", "after", 1),
            ("reserve", "link", "before", 1),
            ("reserve", "link", "after", 1),
            ("reserve", "unlink temporary", "after", 1),
            ("reserve", "sync directory", "after", 1),
            ("reuse", "index", "after", 1),
            ("settle", "open journal", "after", 1),
            ("settle", "unlink journal", "before", 1),
            ("settle", "unlink journal", "after", 1),
            ("settle", "sync directory", "after", 1),
            ("index", "generation", "after", 1),
            ("index", "parse", "before", 1),
            ("index", "generation", "after", 2),
            ("cached index", "generation", "after", 1),
            ("lookup by purpose", "parse", "before", 1),
            ("lookup by ID", "open journal", "after", 1),
            ("lookup with no match", "open journal", "before", 1),
            ("proof", "open journal", "after", 1),
        )
        for number, (operation, step, when, occurrence) in enumerate(cases):
            with self.subTest(operation=operation, step=step, when=when, occurrence=occurrence):
                case = self.root / f"case-{number}"
                root = case / "output"
                root.mkdir(parents=True)
                _ = shutil.copyfile(self.config, case / self.config.name)
                with (mock.patch.dict(os.environ, {"CONF_DIR": str(case)}),
                      folders.hold_publication_names((name := folders.PublicationName(root, root / "repo"),)) as hold):
                    assert isinstance(hold, folders.LockedPublicationHold)
                    names = (name,)
                    purpose = "adopt unit"
                    operation_id = uuid4()
                    reservation = (None if operation == "reserve" else
                                   folders.reserve_publication(operation_id, purpose, names, name))
                    pending = hold.state / "pending"
                    moved = hold.state / "moved-pending"
                    journal = pending / f"{operation_id}.json"
                    original = journal.read_bytes() if reservation is not None else b""
                    if operation == "cached index":
                        self.assertIn(str(operation_id), folders.publication_removal_use(names))

                    owner, attribute = {
                        "mkdir": (os, "mkdir"),
                        "open directory": (os, "open"),
                        "open journal": (os, "open"),
                        "open temporary": (os, "open"),
                        "sync file": (os, "fsync"),
                        "sync directory": (os, "fsync"),
                        "link": (os, "link"),
                        "unlink temporary": (os, "unlink"),
                        "unlink journal": (os, "unlink"),
                        "generation": (folders, "_pending_generation"),
                        "index": (folders, "_read_publication_index"),
                        "parse": (folders.PendingPublicationIndex, "read"),
                    }[step]
                    perform = cast(Callable[..., object], getattr(owner, attribute))
                    seen = 0

                    def move_pending() -> None:
                        _ = pending.rename(moved)
                        pending.mkdir()

                    def intercept(first: object, *args: object, **kwargs: object) -> object:
                        nonlocal seen
                        match step:
                            case "mkdir" | "open directory":
                                selected = first == pending.name
                            case "open journal" | "unlink journal":
                                selected = isinstance(first, str) and first.endswith(".json")
                            case "open temporary" | "unlink temporary":
                                selected = isinstance(first, str) and first.endswith(".tmp")
                            case "sync file" | "sync directory":
                                assert isinstance(first, int)
                                selected = stat.S_ISDIR(os.fstat(first).st_mode) == (step == "sync directory")
                            case _:
                                selected = True
                        if selected:
                            seen += 1
                        move = selected and seen == occurrence
                        if move and when == "before":
                            move_pending()
                        result = perform(first, *args, **kwargs)
                        if move and when == "after":
                            move_pending()
                        return result

                    refused = False
                    try:
                        with mock.patch.object(owner, attribute, side_effect=intercept):
                            match operation:
                                case "reserve" | "reuse":
                                    _ = folders.reserve_publication(operation_id, purpose, names, name)
                                case "settle":
                                    assert reservation is not None
                                    folders.settle_publication(reservation)
                                case "index" | "cached index":
                                    _ = folders.publication_removal_use(names)
                                case "proof":
                                    _ = folders.publication_proof(operation_id, purpose, name, names)
                                case "lookup by purpose":
                                    _ = folders.pending_publication(purpose, names)
                                case "lookup by ID":
                                    _ = folders.pending_publication(purpose, names, operation=operation_id)
                                case _:
                                    _ = folders.pending_publication(purpose, names, operation=uuid4())
                    except ValueError as error:
                        self.assertRegex(str(error), "staff publication journal directory changed")
                        refused = True

                    self.assertTrue(moved.is_dir())
                    if operation == "reserve":
                        self.assertEqual(list(moved.iterdir()), [])
                        if refused:
                            self.assertFalse(journal.exists())
                        else:
                            self.assertIn(str(operation_id), folders.publication_removal_use(names))
                    else:
                        self.assertTrue(refused)
                        self.assertEqual((moved / journal.name).read_bytes(), original)
                        self.assertFalse(journal.exists())

    def test_a_new_process_indexes_original_and_staged_names_and_refuses_an_unreadable_journal(self) -> None:
        root = self.root / "output"
        original = root / "repo/unit/original"
        staged = root / "repo/unit/.saved-stage"
        original.mkdir(parents=True)
        staged.mkdir()
        names = (folders.PublicationName(root, original), folders.PublicationName(root, staged))
        with folders.hold_publication_names(names):
            pending = folders.reserve_publication(uuid4(), "adopt unit", names, names[0])
        check = """
from pathlib import Path
import socket
import sys
from scripts.lib import build_folders as folders
socket.gethostname = lambda: "natedev"
root, original, staged = map(Path, sys.argv[1:])
for path in (original, staged, original.parent, staged / "child"):
    print(folders.publication_removal_use((folders.PublicationName(root, path),)))
"""
        command = [sys.executable, "-c", check, str(root), str(original), str(staged)]
        recovered = subprocess.run(command, capture_output=True, text=True, check=True, timeout=15)
        self.assertEqual(len(recovered.stdout.splitlines()), 4)
        for line in recovered.stdout.splitlines():
            self.assertIn(str(pending.operation), line)
        journal, = (self.root / folders.FIXTURE_PUBLICATION_DIR).glob(f"*/*/pending/{pending.operation}.json")
        _ = journal.with_name(f"{uuid4()}.json").write_text("invalid recovery state")
        refused = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("JSONDecodeError", refused.stderr)

    def test_publication_index_uses_the_open_directory_during_state_replacement(self) -> None:
        root = self.root / "output"
        root.mkdir()
        name = folders.PublicationName(root, root / "repo")
        names = (name,)
        with folders.hold_publication_names(names) as hold:
            assert isinstance(hold, folders.LockedPublicationHold)
            state = hold.state
            reservation = folders.reserve_publication(uuid4(), "adopt unit", names, name)
            replacement = state.with_name("replacement-state")
            (replacement / "pending").mkdir(parents=True)
            saved = state.with_name("saved-state")
            read = cast(Callable[..., folders.PendingPublicationIndex], folders.PendingPublicationIndex.read)

            def read_with_replaced_state(*args: object) -> folders.PendingPublicationIndex:
                _ = state.rename(saved)
                _ = replacement.rename(state)
                try:
                    return read(*args)
                finally:
                    _ = state.rename(replacement)
                    _ = saved.rename(state)

            with mock.patch.object(folders.PendingPublicationIndex, "read", side_effect=read_with_replaced_state) as parse:
                self.assertIn(str(reservation.operation), folders.publication_removal_use(names))
            parse.assert_called_once()

    def test_cached_publication_index_refuses_an_edited_journal(self) -> None:
        root = self.root / "output"
        root.mkdir()
        name = folders.PublicationName(root, root / "repo")
        names = (name,)
        with folders.hold_publication_names(names):
            pending = folders.reserve_publication(uuid4(), "adopt unit", names, name)
        self.assertIn(str(pending.operation), folders.publication_removal_use(names))
        journal, = (self.root / folders.FIXTURE_PUBLICATION_DIR).glob(f"*/*/pending/{pending.operation}.json")
        before = journal.parent.stat()
        _ = journal.write_text("invalid recovery state")
        self.assertEqual(journal.parent.stat().st_mtime_ns, before.st_mtime_ns)
        with self.assertRaises(json.JSONDecodeError):
            _ = folders.publication_removal_use(names)

    def write_config(self, *, alias: str = "claude", machine_root: str = "disk") -> None:
        _ = self.config.write_text(
            "roots.workspace=~/worktrees\nroots.build=~/build\nroots.session=~/session\nroots.session.natedev=~/session\n"
            + f"roots.build.natedev=~/{machine_root}\nrepo_word.claude_commands={alias}\n"
            + "forms.build.natedev=per-unit\nforms.build.mac=per-repository\n"
            + "# whole: 1..\nfolders.unused_days=2\n# range: 0..60\nlocks.probe_wait_seconds=0.25\n"
            + "# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n"
            + "# one of: report, remove\nremoval.mode=report\n",
            encoding="utf-8",
        )

    def set_origin(self, url: str) -> None:
        _ = subprocess.run(
            ["git", "-C", str(self.root), "config", "remote.origin.url", url],
            check=True, capture_output=True, timeout=10,
        )

    def init_repository(self) -> None:
        _ = subprocess.run(
            ["git", "init", "-q", str(self.root)], check=True, capture_output=True, timeout=10,
        )

    def empty_staff_file(self) -> None:
        from scripts.lint import tmp_sweep

        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode())
        _ = self.enterContext(isolated_staff_file(staff_file, {}))
        _ = self.enterContext(mock.patch.object(
            tmp_sweep, "removal_process_paths", return_value=tmp_sweep.ProcessUsesKnown([])))

    def test_repo_word_reads_the_origin_and_current_alias(self) -> None:
        self.init_repository()
        for url, word in (
            ("https://example.invalid/example/hana.git", "hana"),
            ("ssh://git@example.invalid:2222/example/bevy_brp.git/", "bevy_brp"),
            ("git@example.invalid:project.git", "project"),
            ("git@[::1]:example/cargo-liner.git", "cargo-liner"),
            ("file:///source/local.git", "local"),
            ("/source/repo.with.dots.git", "repo.with.dots"),
            ("git@example.invalid:example/MixedCase.git", "MixedCase"),
        ):
            with self.subTest(url=url):
                self.set_origin(url)
                self.assertEqual(folders.repo_word(self.root), word)
        self.set_origin("git@example.invalid:tools/claude_commands.git")
        self.assertEqual(folders.repo_word(self.root), "claude")
        self.write_config(alias="tools")
        self.assertEqual(folders.repo_word(self.root), "tools")

    def test_repo_word_refuses_missing_or_invalid_names(self) -> None:
        self.init_repository()
        with self.assertRaisesRegex(folders.InvalidFolderForm, "Git could not read the origin URL: .*origin"):
            _ = folders.repo_word(self.root)
        self.set_origin("https://example.invalid/")
        with self.assertRaises(folders.InvalidFolderForm):
            _ = folders.repo_word(self.root)
        self.set_origin("https://example.invalid/claude_commands.git")
        self.write_config(alias="../tools")
        with self.assertRaises(folders.InvalidFolderForm):
            _ = folders.repo_word(self.root)

    def test_repo_word_uses_the_configured_git_timeout(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout="git@example.invalid:team/widget.git\n")) as git:
            self.assertEqual(folders.repo_word(self.root), "widget")
        self.assertEqual(git.call_args.kwargs["timeout"], 10)
        _ = write_config_fixture(self.root / ".claude/config/copies.conf", "git_timeout_seconds=15\n")
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            del os.environ["CONF_DIR"]
            self.assertEqual(folders.repository_git_timeout(), 15)

    def test_repo_word_reports_git_timeout_and_invalid_timeout_setting(self) -> None:
        timeout = subprocess.TimeoutExpired("git", 10, stderr=b"waiting for Git config\n")
        with (mock.patch.object(subprocess, "run", side_effect=timeout),
              self.assertRaisesRegex(folders.InvalidFolderForm,
                                     "Git timed out after 10 s while reading the origin URL: waiting for Git config")):
            _ = folders.repo_word(self.root)
        with (mock.patch("scripts.buildlog.repository.repository_git_timeout",
                         side_effect=ValueError("invalid git_timeout_seconds")),
              mock.patch.object(subprocess, "run") as git,
              self.assertRaisesRegex(folders.InvalidFolderForm, "Git timeout setting.*invalid git_timeout_seconds")):
            _ = folders.repo_word(self.root)
        git.assert_not_called()

    def test_held_copy_reports_kernel_identity_and_missing_or_partial_lease(self) -> None:
        from scripts.lib import build_copies, process_start

        self.init_repository()
        self.set_origin("git@example.invalid:team/claude_commands.git")
        _ = subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "first"],
                           check=True, capture_output=True, timeout=10)
        with build_copies.take_copy(self.root, "HEAD", showrunner="tools", unit="proof",
                                   work="test", purpose="test all") as copied:
            self.assertEqual(copied.path, folders.copy_path("claude", "proof", 1))
            lease, = folders.held_folder_leases()
            self.assertIsInstance(lease, folders.KnownFolderLease)
            assert isinstance(lease, folders.KnownFolderLease)
            self.assertEqual(lease.pid, os.getpid())
            started = process_start.process_start(lease.pid)
            self.assertIsInstance(started, process_start.Started)
            assert isinstance(started, process_start.Started)
            self.assertEqual(lease.process_start, started.start)
            self.assertEqual(lease.repository, "claude")
            self.assertEqual(lease.unit, "proof")
            self.assertLessEqual(lease.start_time, lease.last_use)
            sidecar = folders.lease_path(copied.path)
            saved = sidecar.read_text()
            try:
                sidecar.unlink()
                self.assertEqual([type(row) for row in folders.held_folder_leases()], [folders.UnknownFolderLease])
                _ = sidecar.write_text('{"pid": 1}\n')
                self.assertEqual([type(row) for row in folders.held_folder_leases()], [folders.UnknownFolderLease])
            finally:
                _ = sidecar.write_text(saved)
        self.assertEqual(list(folders.held_folder_leases()), [])

    def test_numbered_copy_holds_the_checkout_and_git_store_before_source_claims(self) -> None:
        from scripts.lib import build_copies
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        source = self.root / "worktrees/widget"
        source.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True, timeout=10)
        _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin",
                            "git@example.invalid:team/widget.git"], check=True, timeout=10)
        revision = commit_repository(source, "source", allow_empty=True)
        destination = folders.copy_path("widget", "proof", 1)
        claim = folders.git_source_claims
        observed: list[Path] = []

        @contextmanager
        def check(path: Path) -> Generator[tuple[int, ...]]:
            require_prefix_before_legacy(source / ".git", destination)
            observed.append(path)
            with claim(path) as descriptors:
                yield descriptors

        with (mock.patch.object(folders, "git_source_claims", check),
              build_copies.take_copy(source, revision, showrunner="tools", unit="proof", work="test",
                                     purpose="test lock order") as copy):
            self.assertEqual(copy.path, destination)
        self.assertIn(source, observed)

    def test_build_and_smoke_shell_children_receive_the_publication_descriptors(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy
        from scripts.mac_test import mac_queue_worker

        directory = self.root / "worktrees/widget"
        output = folders.build_root() / "widget/main"
        status = self.root / "scratch/smoke/status"
        directory.mkdir(parents=True)
        output.mkdir(parents=True)
        _ = write_config_fixture(self.root / "scratch.conf")
        names = (directory,)
        command = ["sh", "-c", "exit 0"]

        class ShellChild:
            args: Sequence[str] = command

            def __enter__(self) -> ShellChild:
                return self

            def __exit__(self, *_error: object) -> None:
                pass

            def communicate(self, *_args: object, **_options: object) -> tuple[None, None]:
                return None, None

            def poll(self) -> int:
                return 0

        def check_launch(argv: Sequence[str], *, pass_fds: tuple[int, ...], **_options: object) -> object:
            self.assertEqual(argv, command)
            require_prefix_before_legacy(*names)
            held = folders.held_publication_descriptors()
            self.assertTrue(held)
            self.assertEqual(pass_fds, held)
            for descriptor in pass_fds:
                _ = os.fstat(descriptor)
            return ShellChild()

        with (mock.patch.object(subprocess, "Popen", check_launch),
              mock.patch.object(folders, "_finish_build_command", return_value=0)):
            environment = {**os.environ, "CARGO_TARGET_DIR": str(output)}
            self.assertEqual(folders.run_build_command(command, path=directory, environment=environment, pass_fds=()), 0)
            names = (status.parent,)
            with (mock.patch.object(mac_queue_worker, "smoke_status_path", return_value=status),
                  mock.patch.object(mac_queue_worker, "smoke_folder_record", return_value=self.root / "absent"),
                  mock.patch.object(scratch, "maker", return_value="fixture"),
                  mock.patch.dict(os.environ, {"MAC_PLACEMENT": "fixture/1"})):
                self.assertEqual(mac_queue_worker.run_smoke_copy(command), 0)
        self.assertEqual(status.read_text(), "0\n")

    def test_git_worktree_lock_and_unlock_receive_the_registration_descriptor(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy
        from scripts.production import unit_move

        source = self.root / "worktrees/widget"
        source.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True, timeout=10)
        revision = commit_repository(source, "source", allow_empty=True)
        checkout = source.with_name("linked")
        _ = subprocess.run(["git", "-C", str(source), "worktree", "add", "--detach", str(checkout), revision],
                           check=True, capture_output=True, timeout=10)
        registration = git_files.at(checkout).git_dir
        real_run = process_supervisor.run
        calls: list[str] = []

        def check(command: list[str], *, timeout: float, pass_fds: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
            require_prefix_before_legacy(registration)
            self.assertEqual(pass_fds, folders.held_publication_descriptors())
            calls.append(command[4])
            return real_run(command, pass_fds=pass_fds, timeout=timeout)

        _ = write_config_fixture(self.root / "production.conf")
        with mock.patch.object(process_supervisor, "run", check):
            _ = unit_move.git(checkout, "worktree", "lock", str(checkout))
            self.assertTrue((registration / "locked").exists())
            _ = unit_move.git(checkout, "worktree", "unlock", str(checkout))
        self.assertEqual(calls, ["lock", "unlock"])
        self.assertFalse((registration / "locked").exists())

    def released_copy(self) -> Path:
        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        revision = commit_repository(self.root, "source", allow_empty=True)
        spec = folders.BuildFolderSpec(kind="copy", parent=folders.build_root(), suffix_length=0,
                                       repository="widget", unit="proof", number=1,
                                       copy_checkout=folders.CopyCheckout(self.root, revision))
        with folders.copy_build_folder(spec) as copy:
            self.assertIs(folders.folder_lease_fields(copy)["ready"], False)
        return copy

    def test_overlapping_inventories_share_a_released_copy_lock(self) -> None:
        copy = self.released_copy()
        current = build_folder_lock.lock_current
        second: list[folders.HeldFolderLease] = []

        def overlap(path: Path, directory: int, descriptor: int) -> bool:
            self.assertEqual(path, copy)
            with mock.patch.object(build_folder_lock, "lock_current", current):
                second.extend(folders.held_folder_leases())
            return current(path, directory, descriptor)

        with mock.patch.object(build_folder_lock, "lock_current", side_effect=overlap) as first:
            self.assertEqual(list(folders.held_folder_leases()), [])
            first.assert_called_once()
        self.assertEqual(second, [])

    def test_inventory_reads_the_new_owner_after_the_probe_wait(self) -> None:
        copy = self.released_copy()
        record = folders.folder_lease_fields(copy)
        record.update(released=False, commit="b" * 40)
        take = build_folder_lock.take_lock
        configured = folder_publication.probe_timing(wait=True)

        def publish(descriptor: int, mode: int, timing: build_folder_lock.ProbeTiming) -> bool:
            if timing == configured:
                _ = folders.lease_path(copy).write_text(json.dumps(record))
            return take(descriptor, mode, timing)

        with copy.with_suffix(".lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(build_folder_lock, "take_lock", side_effect=publish):
                owner, = folders.held_folder_leases()
            self.assertIsInstance(owner, folders.KnownFolderLease)
            assert isinstance(owner, folders.KnownFolderLease)
            self.assertEqual(owner.commit, record["commit"])

    def test_busy_copy_with_a_persistent_released_record_stays_unknown(self) -> None:
        copy = self.released_copy()
        with copy.with_suffix(".lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lease, = folders.held_folder_leases()
            self.assertIsInstance(lease, folders.UnknownFolderLease)
            self.assertEqual(lease.path, copy)

    def test_free_build_copy_without_a_prepared_source_has_no_held_lease(self) -> None:
        copy = self.released_copy()
        fields = folders.folder_lease_fields(copy)
        self.assertIs(fields["released"], True)
        self.assertIs(fields["ready"], False)
        self.assertEqual(list(folders.held_folder_leases()), [])
        with folders.numbered_copy_use_lease(copy) as use:
            self.assertIsInstance(use, folders.NumberedCopyUseRefused)

    def test_numbered_folder_without_copy_metadata_stays_out_of_copy_inventories(self) -> None:
        root = folders.build_root()
        (root / "copies-1689" / "python-objects" / "10").mkdir(parents=True)
        self.assertEqual(list(folders.held_folder_leases()), [])
        self.assertEqual(list(folders.copy_folders(root)), [])
        self.assertEqual(list(folders.numbered_copy_records()), [])

    def test_a_damaged_lease_is_unknown_only_while_its_copy_is_held(self) -> None:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / "source.txt").write_text("source")
        revision = commit_repository(self.root, "source", "source.txt")
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                   work="test", purpose="test hold") as copy:
            lease = folders.lease_path(copy.path)
        self.assertEqual(list(folders.held_folder_leases()), [])
        with copy.path.with_suffix(".lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lease.unlink()
            lease.symlink_to(self.root / "missing-lease")
            unreadable, = folders.held_folder_leases()
            self.assertIsInstance(unreadable, folders.UnknownFolderLease)
            self.assertEqual(unreadable.path, copy.path)
            lease.unlink()
            for fields in ("", "{invalid", '{"pid": 1}'):
                with self.subTest(fields=fields):
                    if fields:
                        _ = lease.write_text(fields)
                    with mock.patch.object(folder_publication, "folder_settings",
                                           wraps=folder_publication.folder_settings) as settings:
                        state, = folders.held_folder_leases()
                    self.assertIsInstance(state, folders.UnknownFolderLease)
                    self.assertEqual(state.path, copy.path)
                    settings.assert_called_once()
        self.assertEqual(list(folders.held_folder_leases()), [])

    def test_lease_inventory_checks_the_lock_when_the_copy_folder_is_absent(self) -> None:
        path = folders.copy_path("claude", "proof", 1)
        path.parent.mkdir(parents=True)
        (path.parent / "10").mkdir()
        sidecar = folders.lease_path(path)
        now = datetime.now(timezone.utc)
        started = process_start(os.getpid())
        assert isinstance(started, Started)
        owner = folders.KnownFolderLease(path, os.getpid(), started.start, now, "proof", "claude", "a" * 40, now)
        lock = path.with_suffix(".lock")
        with lock.open("xb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            build_folder_lock.mark_lock(descriptor.fileno())
            with self.subTest(lock="held before checkout and lease creation"):
                allocating, = folders.held_folder_leases()
                self.assertIsInstance(allocating, folders.UnknownFolderLease)
                self.assertEqual(allocating.path, path)
            _ = sidecar.write_text(json.dumps({
                "pid": owner.pid, "process_start": owner.process_start, "start_time": now.isoformat(),
                "last_use": now.isoformat(), "unit": owner.unit, "repository": owner.repository,
                "commit": owner.commit, "released": False, "ready": False,
            }))
            with self.subTest(lock="held"):
                self.assertEqual(list(folders.held_folder_leases()), [owner])
        with self.subTest(lock="free"):
            self.assertEqual(list(folders.held_folder_leases()), [])
        self.assertTrue(lock.is_file())
        self.assertTrue(sidecar.is_file())

    def test_copy_resize_keeps_the_target_hold_before_removal_and_at_recreation(self) -> None:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / "source.txt").write_text("source")
        revision = commit_repository(self.root, "source", "source.txt")
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="test size") as copy:
            target = copy.cargo_dir
            stage = folders.removal_stage_path(target)
            _ = (target / "old-output").write_text("output")
            open_lock = build_folder_lock.open_lock
            mkdir = os.mkdir
            observations: list[str] = []

            def require_holds() -> None:
                for path in (target, stage):
                    name = folders.PublicationName(folders.build_root().resolve(), path)
                    with self.assertRaises(folders.PublicationNameHeld), folders.hold_publication_names(
                            (name,), borrow=False):
                        self.fail(f"{path}: no removal hold.")

            def check_before_lock(path: Path, directory: int, *, create: bool) -> int:
                if path == target:
                    require_holds()
                    observations.append("target lock")
                return open_lock(path, directory, create=create)

            def check_recreation(path: str | bytes | Path, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
                if path == target.name or path == target:
                    require_holds()
                    self.assertIsNotNone(dir_fd)
                    observations.append("target mkdir")
                mkdir(path, mode, dir_fd=dir_fd)

            with (mock.patch.object(folders, "removal_stage_path", return_value=stage),
                  mock.patch.object(build_folder_lock, "open_lock", side_effect=check_before_lock),
                  mock.patch.object(os, "mkdir", side_effect=check_recreation),
                  redirect_stdout(io.StringIO())):
                build_copies.limit_copy_size(copy, 0)
            self.assertIn("target lock", observations[:-1])
            self.assertEqual(observations[-1:], ["target mkdir"])
            self.assertEqual(list(target.iterdir()), [])

    def test_reuse_retains_a_copy_with_a_changed_git_back_pointer(self) -> None:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / "source.txt").write_text("source")
        revision = commit_repository(self.root, "source", "source.txt")

        def take() -> AbstractContextManager[build_copies.LeasedCopy]:
            return build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                         work="test", purpose="test reuse")

        with take() as first:
            git = git_files.at(first.path).git_dir
        pointer = git / "gitdir"
        _ = pointer.write_text(str(self.root / ".git") + "\n")
        index_lock = git / "index.lock"
        index_lock.touch()
        with take() as second:
            self.assertEqual(second.number, 2)
        self.assertTrue(first.path.exists())
        self.assertTrue(index_lock.exists())

    def test_interrupted_preparation_keeps_the_copy_eligible_for_expiry(self) -> None:
        self.empty_staff_file()
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = write_config_fixture(self.root / "scratch.conf", "repo_depth=3\n")
        _ = (self.root / "source.txt").write_text("source")
        revision = commit_repository(self.root, "source", "source.txt")

        def take(unit: str) -> AbstractContextManager[build_copies.LeasedCopy]:
            return build_copies.take_copy(self.root, revision, showrunner="tools", unit=unit,
                                         work="test", purpose="test preparation")

        for existing in (False, True):
            with self.subTest(existing=existing):
                unit = "existing" if existing else "new"
                path = folders.copy_path("widget", unit, 1)
                if existing:
                    with take(unit) as first:
                        self.assertEqual(first.path, path)
                    module, name = build_copies, "_exclude_copy_target"
                else:
                    module, name = folders, "_copy_identity_fields"
                before = folders.numbered_copy_record(path)
                failure = mock.patch.object(module, name, side_effect=OSError("interrupted"))
                with failure, self.assertRaisesRegex(OSError, "interrupted"), take(unit):
                    self.fail("the interrupted copy was ready")
                fields = folders.folder_lease_fields(path)
                self.assertIs(fields["ready"], False)
                source = folders.numbered_copy_record(path)
                self.assertIsInstance(source, folders.NumberedCopySource)
                if existing:
                    self.assertEqual(before, source)
                else:
                    self.assertNotIn("git_directory", fields)
                    self.assertFalse((path / folders.COPY_USE_STAMP).exists())
                with folders.numbered_copy_use_lease(path) as unreadied:
                    self.assertIsInstance(unreadied, folders.NumberedCopyUseRefused)
                self.assertTrue(folders.expired_folder(path, cutoff=time.time() + 1))
                self.assertTrue(path.exists())

    def test_sweep_retains_a_nested_mount_or_unreadable_table(self) -> None:
        from scripts.lint import sweep

        path = folders.main_output_path("widget")
        nested = path / "mount with spaces"
        nested.mkdir(parents=True)
        stamp = path / folders.COPY_USE_STAMP
        stamp.touch()
        os.utime(stamp, (0, 0))
        _ = (self.root / "lint.conf").write_text("sweep_max_tree_depth=2\n")
        lint = conf.read("lint")
        for platform, reader in (("linux", "linux_mount_points"), ("darwin", "mac_mount_points")):
            for points in ((Path("/"), nested), (), OSError("mount table unavailable")):
                with (self.subTest(platform=platform, points=points),
                      mock.patch("scripts.lib.build_folders.sys.platform", platform),
                      mock.patch.object(folder_publication, reader) as read):
                    if isinstance(points, OSError):
                        read.side_effect = points
                    else:
                        read.return_value = points
                    self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=lint), 0)
                    self.assertTrue(nested.is_dir())

    def test_removal_keeps_a_numbered_copy_with_a_keep_file_and_no_lock(self) -> None:
        copy = folders.copy_path("claude", "proof", 1)
        copy.mkdir(parents=True)
        marker = folders.copy_keep_file(copy)
        _ = marker.write_text("checkout exit is unconfirmed")

        with folders.folder_removal_lease(copy) as lease:
            self.assertIsInstance(lease, folders.RefusedRemovalLease)
        self.assertFalse(folders.remove_build_folder(copy, transient_lock=True))
        self.assertFalse(copy.with_suffix(".lock").exists())
        self.assertFalse(folders.remove_build_folder(copy.parent))
        self.assertTrue(copy.is_dir())
        self.assertEqual(marker.read_text(), "checkout exit is unconfirmed")

        marker.unlink()
        self.assertTrue(folders.remove_build_folder(copy.parent))

    def test_removal_keeps_the_existing_keep_file_refusal_reasons(self) -> None:
        copy = folders.copy_path("claude", "proof", 1)
        copy.mkdir(parents=True)
        _ = folders.copy_keep_file(copy).write_text("checkout exit is unconfirmed")
        with self.assertRaisesRegex(PermissionError, "the folder is protected"):
            folders.remove_folder(copy)
        with self.assertRaisesRegex(PermissionError, "the cleanup kept the folder"):
            folders.remove_folder(copy.parent)
        self.assertTrue(copy.is_dir())

    def test_copy_with_an_unreadable_lock_is_unknown(self) -> None:
        path = folders.copy_path("claude", "proof", 1)
        path.mkdir(parents=True)
        path.with_suffix(".lock").symlink_to(self.root / "absent")
        lease, = folders.held_folder_leases()
        self.assertIsInstance(lease, folders.UnknownFolderLease)
        self.assertEqual(lease.path, path)

    def test_copy_reuses_an_existing_number_before_a_gap_and_keeps_output(self) -> None:
        self.empty_staff_file()
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")

        def commit(text: str) -> str:
            _ = (self.root / "version.txt").write_text(text)
            command = ["git", "-C", str(self.root)]
            _ = subprocess.run([*command, "add", "version.txt"], check=True, capture_output=True, timeout=10)
            _ = subprocess.run([*command, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "commit", "-qm", text], check=True, capture_output=True, timeout=10)
            return subprocess.run([*command, "rev-parse", "HEAD"], check=True, capture_output=True,
                                  text=True, timeout=10).stdout.strip()

        first = commit("one")
        second = commit("two")

        def take(revision: str) -> AbstractContextManager[build_copies.LeasedCopy]:
            return build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                         work="test", purpose="test all")

        with take(first) as one, take(first) as two:
            self.assertEqual((one.number, two.number), (1, 2))
            _ = (two.cargo_dir / "artifact").write_text("keep")
        self.assertTrue(folders.expired_folder(one.path, cutoff=time.time() + 10))
        self.assertTrue(one.path.is_dir())
        _ = subprocess.run(["git", "worktree", "remove", "--force", str(one.path)],
                           cwd=self.root, check=True, capture_output=True)
        folders.lease_path(one.path).unlink()
        one.path.with_suffix(".lock").unlink()
        with take(second) as reused:
            self.assertEqual(reused.path, two.path)
            self.assertEqual((reused.path / "version.txt").read_text(), "two")
            self.assertEqual((reused.cargo_dir / "artifact").read_text(), "keep")
            with take(second) as gap:
                self.assertEqual(gap.number, 1)
                self.assertEqual(gap.env["CARGO_TARGET_DIR"], str(gap.cargo_dir))
                self.assertEqual(gap.env["CARGO_BUILD_BUILD_DIR"], str(gap.cargo_dir))

    def test_natedev_uses_the_legacy_scratch_override(self) -> None:
        with self.config.open("a", encoding="utf-8") as config:
            _ = config.write("roots.scratch=~/scratch\nroots.scratch.natedev=~/legacy-scratch\n")
        with mock.patch.dict(os.environ):
            _ = os.environ.pop(copy_record.ROOT_ENV)
            self.assertEqual(copy_record.root(), self.root / "legacy-scratch")

    def test_report_is_the_default_folder_check(self) -> None:
        config = self.root / "defaults/build_folders.conf"
        config.parent.mkdir()
        _ = write_config_fixture(config)
        self.assertEqual(conf.read(config).text("folders.check"), "report")

    def test_mark_folder_use_stamps_main_and_worktree_output(self) -> None:
        for path in (folders.main_output_path("widget"), folders.output_path("widget", "unit", "tests")):
            path.mkdir(parents=True)
            clock = path / folders.COPY_USE_STAMP
            now = time.time() - 1
            with folders.folder_removal_lease(path, create=True):
                folders.mark_folder_use(path)
            self.assertGreater(clock.stat().st_mtime, now)

    def test_numbered_copy_record_and_envrc_require_the_original_checkout(self) -> None:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / ".envrc").write_text("export FIXTURE=one\n")
        revision = commit_repository(self.root, "source", ".envrc")
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="test envrc") as copy:
            record = folders.numbered_copy_record(copy.path)
            assert isinstance(record, folders.NumberedCopySource)
            self.assertEqual((record.source, record.commit), (self.root, revision))
            with folders.numbered_copy_use_lease(copy.path) as reader:
                assert isinstance(reader, folders.NumberedCopyUseLease)
                self.assertEqual(reader.source, record)
                self.assertTrue(reader.pass_fds)
            with self.assertRaisesRegex(build_copies.BuildFolderInUse, "claim lock"), (
                    build_copies.claim_unused_build_folder(copy.path)):
                self.fail("The claim admitted an active copy")
            envrc = copy.path / ".envrc"
            self.assertEqual(folders.numbered_copy_envrc(envrc, trusted_source=lambda source: source == self.root),
                             folders.NumberedCopyEnvrc.TRUSTED)
            self.assertEqual(folders.numbered_copy_envrc(envrc, trusted_source=lambda _: False),
                             folders.NumberedCopyEnvrc.NEEDS_APPROVAL)
            _ = envrc.write_text("export FIXTURE=changed\n")
            self.assertEqual(folders.numbered_copy_envrc(envrc, trusted_source=lambda _: True),
                             folders.NumberedCopyEnvrc.NEEDS_APPROVAL)
            envrc.unlink()
            envrc.symlink_to(self.root / ".envrc")
            self.assertEqual(folders.numbered_copy_envrc(envrc, trusted_source=lambda _: True),
                             folders.NumberedCopyEnvrc.NEEDS_APPROVAL)
        _ = copy.path.rename(copy.path.with_name("old"))
        copy.path.mkdir()
        self.assertIsInstance(folders.numbered_copy_record(copy.path), folders.UnreadableNumberedCopySource)
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "identity changed"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a replacement folder")

    def keep_test_copy(self) -> folders.KeptCopy:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / "source.txt").write_text("checkout\n")
        revision = commit_repository(self.root, "source", "source.txt")
        reason = "cleanup could not confirm process exit"
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="test recheck") as copy:
            marker = folders.copy_keep_file(copy.path)
            _ = marker.write_text(f" {reason}\n")
        timestamp = 1_700_000_000
        os.utime(marker, (timestamp, timestamp))
        return folders.KeptCopy(copy.path, reason, datetime.fromtimestamp(timestamp, timezone.utc))

    def test_clear_kept_copy_stays_out_of_inventory_and_removal(self) -> None:
        from scripts.hana_instances import hana_instances
        from scripts.lib import build_copies
        from scripts.lint import folder_audit, tmp_sweep
        from scripts.production import staff

        copy = self.keep_test_copy()
        root = folders.build_root()
        marker = folders.copy_keep_file(copy.path)
        lease = folders.lease_path(copy.path)
        before = (marker.read_bytes(), marker.stat().st_mtime_ns, lease.read_bytes(), lease.stat().st_mtime_ns)
        uses = hana_instances.CheckoutUsesKnown((copy.path,), tmp_sweep.ProcessUsesKnown([]))
        scan = hana_instances.CheckoutScan([], [], uses)
        check = hana_instances.check_checkout

        def check_while_locked(path: Path, reading: hana_instances.CheckoutScan) -> folders.KeptCopyCheck:
            self.assertEqual(build_folder_lock.probe(path, root, lambda: build_folder_lock.NO_WAIT), "held")
            return check(path, reading)

        with (mock.patch.object(hana_instances, "check_checkout", side_effect=check_while_locked),
              mock.patch.object(hana_instances, "collect_processes", side_effect=AssertionError("read the process table")),
              mock.patch.object(folder_audit, "process_uses", side_effect=AssertionError("scanned process paths"))):
            row, = folders.kept_build_copies(root)
            self.assertEqual(row, copy)
            self.assertEqual(folders.recheck_kept_copy(row, scan), folders.Clear())
        self.assertEqual(build_folder_lock.probe(copy.path, root, lambda: build_folder_lock.NO_WAIT), "free")
        with mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())):
            self.assertNotIn(copy.path, [row.path for row in build_copies.unused_build_folders(root)])
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "has a keep file"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a kept copy")
        prepare = mock.Mock(side_effect=AssertionError("the kept copy reached preparation"))
        self.assertFalse(folders.remove_build_folder(copy.path, temporary=False, wait=False, prepare=prepare))
        prepare.assert_not_called()
        self.assertTrue(copy.path.is_dir())
        self.assertEqual((marker.read_bytes(), marker.stat().st_mtime_ns, lease.read_bytes(), lease.stat().st_mtime_ns), before)

    def test_kept_copy_refuses_a_closed_inherited_number_that_its_lock_reuses(self) -> None:
        copy = self.keep_test_copy()
        with folders.copy_keep_file(copy.path).open() as marker:
            stale = fcntl.fcntl(marker, fcntl.F_DUPFD, 200)
        os.close(stale)
        open_lock = build_folder_lock.open_lock
        reused: list[int] = []

        def reuse_number(path: Path, directory: int, *, create: bool, exclusive: bool = False) -> int:
            descriptor = open_lock(path, directory, create=create, exclusive=exclusive)
            if path != copy.path:
                return descriptor
            reused.append(os.dup2(descriptor, stale))
            os.close(descriptor)
            return stale

        with (mock.patch.dict(os.environ, {folders.NUMBERED_COPY_LOCK_ENV: str(stale)}),
              mock.patch.object(build_folder_lock, "open_lock", side_effect=reuse_number),
              folders.numbered_copy_use_lease(copy.path) as use):
            self.assertEqual(use, folders.NumberedCopyUseRefused(f"{copy.path}: no available numbered copy source"))
        self.assertEqual(reused, [stale])

    def test_kept_copy_recheck_reports_a_process_in_the_checkout(self) -> None:
        from scripts.hana_instances import hana_instances
        from scripts.lint import tmp_sweep

        copy = self.keep_test_copy()
        processes = tmp_sweep.ProcessUsesKnown([(str(copy.path / "work"), 123, tmp_sweep.WORKS_IN)])
        scan = hana_instances.CheckoutScan([], [], hana_instances.CheckoutUsesKnown((copy.path,), processes))
        self.assertEqual(folders.recheck_kept_copy(copy, scan), folders.NotClear("a process still uses the checkout"))

    def test_kept_copy_recheck_reports_an_unreadable_scan(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        scan = hana_instances.CheckoutScan([], [], hana_instances.CheckoutUsesUnavailable((copy.path,), "unreadable scan"))
        self.assertEqual(folders.recheck_kept_copy(copy, scan), folders.CheckFailed("unreadable scan"))

    def test_kept_copy_recheck_reports_a_held_lock_without_waiting(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        with (build_folder_lock.hold_named_lock(copy.path, folders.build_root(), mode=fcntl.LOCK_EX,
                                              create=False, busy=BlockingIOError(), changed=ValueError()),
              mock.patch.object(hana_instances, "check_checkout", side_effect=AssertionError("checked a busy copy"))):
            row, = folders.kept_build_copies(folders.build_root())
            self.assertEqual(row, copy)
            self.assertEqual(folders.recheck_kept_copy(row, hana_instances.CheckoutScan([], [])),
                             folders.CheckFailed("the folder lock is held"))

    def test_kept_copy_recheck_refuses_a_replaced_parent(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        parent = copy.path.parent
        take_lock = build_folder_lock.take_lock

        def replace_parent(descriptor: int, mode: int, timing: build_folder_lock.ProbeTiming) -> bool:
            acquired = take_lock(descriptor, mode, timing)
            _ = parent.rename(parent.with_name("old-parent"))
            parent.mkdir()
            return acquired

        with (mock.patch.object(build_folder_lock, "take_lock", side_effect=replace_parent),
              mock.patch.object(hana_instances, "check_checkout") as check):
            self.assertEqual(folders.recheck_kept_copy(copy, hana_instances.CheckoutScan([], [])),
                             folders.CheckFailed("the kept copy parent changed"))
        check.assert_not_called()

    def test_kept_copy_listing_skips_an_empty_keep_file(self) -> None:
        copy = self.keep_test_copy()
        root = folders.build_root()
        self.assertEqual(folders.kept_build_copies(root), [copy])
        _ = folders.copy_keep_file(copy.path).write_text("")
        self.assertEqual(folders.build_folder_state(copy.path), "free")
        self.assertEqual(folders.kept_build_copies(root), [])

    def test_kept_copy_open_detects_truncation_in_listing_and_recheck(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        root = folders.build_root()
        marker = folders.copy_keep_file(copy.path)
        timestamp = copy.kept_since.timestamp()
        _ = marker.write_text(" \n")
        os.utime(marker, (timestamp, timestamp))
        row, = folders.kept_build_copies(root)
        self.assertEqual(row, folders.KeptCopy(copy.path, "", copy.kept_since))
        original_open = os.open

        def open_fixture(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == marker.name:
                self.assertGreater(marker.stat().st_size, 0)
                _ = marker.write_text("")
                os.utime(marker, (timestamp, timestamp))
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (mock.patch.object(os, "open", side_effect=open_fixture),
              mock.patch.object(hana_instances, "check_checkout", return_value=folders.Clear()) as check):
            with self.subTest(operation="listing"):
                self.assertEqual(folders.kept_build_copies(root), [])
            _ = marker.write_text(" \n")
            with self.subTest(operation="recheck"):
                result = folders.recheck_kept_copy(row, hana_instances.CheckoutScan([], []))
                self.assertIsInstance(result, folders.CheckFailed)
                check.assert_not_called()

    def test_kept_copy_read_error_stays_in_listing_and_fails_recheck(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        marker = folders.copy_keep_file(copy.path)
        _ = marker.write_bytes(b"\xff\n")
        timestamp = copy.kept_since.timestamp()
        os.utime(marker, (timestamp, timestamp))

        row, = folders.kept_build_copies(folders.build_root())
        self.assertEqual((row.path, row.kept_since), (copy.path, copy.kept_since))
        self.assertIn("the keep file could not be read", row.reason)
        self.assertIn("utf-8", row.reason)
        self.assertEqual(folders.build_folder_state(copy.path), "kept")
        with mock.patch.object(hana_instances, "check_checkout", return_value=folders.Clear()) as check:
            result = folders.recheck_kept_copy(row, hana_instances.CheckoutScan([], []))
        self.assertEqual(result, folders.CheckFailed(row.reason.removeprefix("the keep file could not be read: ")))
        check.assert_not_called()
        self.assertEqual(marker.read_bytes(), b"\xff\n")

    def test_kept_copy_listing_reports_denied_keep_file_open(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        marker = folders.copy_keep_file(copy.path)
        original_open = os.open
        error = PermissionError(errno.EACCES, "permission denied", marker.name)

        def open_fixture(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == marker.name:
                self.assertIsNotNone(dir_fd)
                self.assertTrue(flags & os.O_NOFOLLOW)
                raise error
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (mock.patch.object(os, "open", side_effect=open_fixture),
              mock.patch.object(hana_instances, "check_checkout") as check):
            row, = folders.kept_build_copies(folders.build_root())
            self.assertEqual(row, folders.KeptCopy(copy.path, f"the keep file could not be read: {error}", copy.kept_since))
            self.assertEqual(folders.build_folder_state(copy.path), "kept")
            self.assertEqual(folders.recheck_kept_copy(row, hana_instances.CheckoutScan([], [])),
                             folders.CheckFailed(str(error)))
        check.assert_not_called()

    def test_kept_copy_reports_hard_link_without_opening_it(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        root = folders.build_root()
        marker = folders.copy_keep_file(copy.path)
        protected = root / "cargo" / "protected"
        protected.parent.mkdir()
        _ = protected.write_text("protected data\n")
        timestamp = copy.kept_since.timestamp()
        os.utime(protected, (timestamp, timestamp))
        marker.unlink()
        os.link(protected, marker)
        original_open = os.open

        def guarded_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == marker.name or path == marker:
                info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
                self.assertLessEqual(info.st_nlink, 1, "opened a keep file with more than one link")
            return original_open(path, flags, mode, dir_fd=dir_fd)

        reason = f"{marker}: the keep file must be a regular file with one link"
        with (mock.patch.object(os, "open", side_effect=guarded_open),
              mock.patch.object(hana_instances, "check_checkout") as check):
            row, = folders.kept_build_copies(root)
            self.assertEqual(row, folders.KeptCopy(copy.path, reason, copy.kept_since))
            self.assertEqual(folders.recheck_kept_copy(row, hana_instances.CheckoutScan([], [])),
                             folders.CheckFailed(reason))
        check.assert_not_called()

    def test_kept_copy_detects_hard_link_added_during_open(self) -> None:
        from scripts.hana_instances import hana_instances

        copy = self.keep_test_copy()
        root = folders.build_root()
        marker = folders.copy_keep_file(copy.path)
        protected = root / "cargo" / "protected"
        protected.parent.mkdir()
        original_open = os.open

        def open_fixture(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            descriptor = original_open(path, flags, mode, dir_fd=dir_fd)
            if path == marker.name:
                os.link(marker, protected)
            return descriptor

        reason = f"{marker}: the keep file must be a regular file with one link"
        with (mock.patch.object(os, "open", side_effect=open_fixture),
              mock.patch.object(hana_instances, "check_checkout", return_value=folders.Clear()) as check):
            row, = folders.kept_build_copies(root)
            self.assertEqual(row, folders.KeptCopy(copy.path, reason, copy.kept_since))
            protected.unlink()
            self.assertEqual(folders.recheck_kept_copy(copy, hana_instances.CheckoutScan([], [])),
                             folders.CheckFailed(reason))
        check.assert_not_called()

    def test_numbered_copy_scan_skips_only_folders_that_stay_absent(self) -> None:
        from scripts.lib import build_copies

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        revision = commit_repository(self.root, "source", allow_empty=True)
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="scan") as copy:
            pass
        record = folders.numbered_copy_record(copy.path)
        assert isinstance(record, folders.NumberedCopySource)
        root = folders.build_root()
        lstat = Path.lstat
        scandir = os.scandir
        cases = [(step, outcome) for step in ("repository", "unit", "numbers")
                 for outcome in ("gone", "present again")]
        cases.append(("repository", "denied"))
        for index, (step, outcome) in enumerate(cases):
            with self.subTest(step=step, outcome=outcome):
                folder = root / f"copies-source-{index}"
                if step != "repository":
                    folder /= "unit"
                folder.mkdir(parents=True, exist_ok=True)
                errors: list[FileNotFoundError] = []

                def remove_folder(read: Callable[[Path], object]) -> Never:
                    folder.rmdir()
                    try:
                        _ = read(folder)
                    except FileNotFoundError as error:
                        errors.append(error)
                        if outcome == "present again":
                            folder.mkdir()
                        raise
                    self.fail("The scan read the deleted folder")

                def check(path: Path) -> os.stat_result:
                    if path == folder:
                        if errors and outcome == "denied":
                            raise PermissionError(path)
                        if not errors and step != "numbers":
                            remove_folder(lstat)
                    return lstat(path)

                def scan(path: Path) -> object:
                    if path == folder and step == "numbers":
                        remove_folder(scandir)
                    return scandir(path)

                with mock.patch.object(Path, "lstat", check), mock.patch.object(os, "scandir", scan):
                    records = list(folders.numbered_copy_records())
                self.assertEqual(len(errors), 1)
                if outcome == "gone":
                    self.assertEqual(records, [record])
                else:
                    self.assertCountEqual(records, [record, folders.UnreadableNumberedCopySource(folder, str(errors[0]))])

    def test_kept_copy_and_unit_walks_share_temporary_folder_rules(self) -> None:
        root = folders.build_root()
        repo = root / "widget"
        temporary_repo = root / "p-keptabcd"
        temporary_unit = repo / "p-keptabcd"
        ordinary = repo / "p-ordinary"
        units = (temporary_repo / "unit", temporary_unit, ordinary)
        for unit in units:
            copy = unit / "1"
            copy.mkdir(parents=True)
            _ = folders.copy_keep_file(copy).write_text("cleanup failed\n")
        for temporary in (temporary_repo, temporary_unit):
            folders.lease_path(temporary).symlink_to(temporary / "missing")

        self.assertEqual(list(folders.copy_unit_folders(root)), [ordinary])
        self.assertEqual([row.path for row in folders.kept_build_copies(root)], [ordinary / "1"])

    def test_kept_copy_listing_skips_protected_folders_and_links(self) -> None:
        copy = self.keep_test_copy()
        root = folders.build_root()
        hanadocs = self.root / "rust" / "hanadocs"
        cargo = root / "cargo"
        old = root / "old-saved"
        for protected in (hanadocs, cargo, old):
            (protected / "hidden" / "1").mkdir(parents=True)
            _ = (protected / "hidden" / "1.keep").write_text("protected\n")
        (root / "source-link").symlink_to(hanadocs)
        (copy.path.parent.parent / "unit-link").symlink_to(hanadocs)
        copy_link = copy.path.with_name("2")
        copy_link.symlink_to(hanadocs)
        _ = (copy.path.parent / "2.keep").write_text("copy link\n")
        (copy.path.parent / "3").mkdir()
        (copy.path.parent / "3.keep").symlink_to(hanadocs / "hidden" / "1.keep")
        original_stat, original_open = os.stat, os.open
        unit_directory = copy_link.parent.stat()

        def is_copy_link(path: int | str | Path, dir_fd: int | None) -> bool:
            if isinstance(path, int):
                return False
            checked = Path(path)
            return checked == copy_link or (checked.parts == (copy_link.name,) and dir_fd is not None
                                            and os.path.samestat(os.fstat(dir_fd), unit_directory))

        def verify_path(path: int | str | Path) -> None:
            if isinstance(path, int):
                return
            relative = Path(path)
            self.assertFalse({"hanadocs", "cargo", "old-saved", "source-link", "unit-link", "3.keep"}
                             .intersection(relative.parts), str(path))

        def guarded_stat(path: int | str | Path, *, dir_fd: int | None = None,
                         follow_symlinks: bool = True) -> os.stat_result:
            verify_path(path)
            if is_copy_link(path, dir_fd):
                self.assertFalse(follow_symlinks)
            return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        def guarded_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            verify_path(path)
            self.assertFalse(is_copy_link(path, dir_fd))
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (mock.patch.object(os, "stat", side_effect=guarded_stat),
              mock.patch.object(os, "open", side_effect=guarded_open),
              mock.patch.object(build_folder_lock, "take_lock", side_effect=AssertionError("the listing took a lock"))):
            self.assertEqual(folders.kept_build_copies(root), [copy])

    def test_unused_copy_inventory_skips_excluded_roots_before_stat(self) -> None:
        from scripts.lib import build_copies
        from scripts.production import staff

        root = self.root / "inventory"
        excluded = [root / name for name in ("cargo", "old-saved", "paths", "hana-ci")]
        for path in excluded:
            (path / "unit" / "1").mkdir(parents=True)
        original_lstat = os.lstat

        def guarded_lstat(path: Path | str, *, dir_fd: int | None = None) -> os.stat_result:
            self.assertFalse(any(Path(path).is_relative_to(protected) for protected in excluded), str(path))
            return original_lstat(path, dir_fd=dir_fd)

        with (mock.patch.object(os, "lstat", side_effect=guarded_lstat),
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
            self.assertEqual(build_copies.unused_build_folders(root), [])

    def test_copy_removal_keeps_borrowers_and_resumes_after_git_deletes_the_checkout(self) -> None:
        from scripts.lib import build_copies
        from scripts.lint import sweep

        self.init_repository()
        self.set_origin("git@example.invalid:team/widget.git")
        _ = (self.root / "source.txt").write_text("checkout\n")
        revision = commit_repository(self.root, "source", "source.txt")
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="test removal") as copy:
            _ = (copy.cargo_dir / "warm").write_text("warm")
        record = folders.numbered_copy_record(copy.path)
        assert isinstance(record, folders.NumberedCopySource)
        borrower = copy_record.copies_root() / "widget-legacy/borrower"
        borrower.mkdir(parents=True)
        _ = (borrower / copy_record.RECORD).write_text(json.dumps({
            "task": "gate:borrower", "borrows_from": str(copy.path / ".git"),
        }))
        with self.assertRaisesRegex(build_copies.BuildFolderInUse, "still uses its git objects"), (
                build_copies.claim_unused_build_folder(copy.path)):
            self.fail("The claim admitted a copy with a borrower")
        self.assertTrue((copy.cargo_dir / "warm").exists())
        shutil.rmtree(borrower)

        with folders.folder_removal_lease(copy.path):
            folders.mark_numbered_copy_removal(record)
            shutil.rmtree(copy.path)
        self.assertTrue(record.git_directory.is_dir())
        pending, = folders.numbered_copy_records()
        self.assertIsInstance(pending, folders.NumberedCopyRemovalPending)
        with build_copies.take_copy(self.root, revision, showrunner="tools", unit="proof",
                                    work="test", purpose="test removal") as other:
            self.assertEqual(other.number, 2)
        _ = (self.root / "lint.conf").write_text("sweep_max_tree_depth=2\n")
        lint = conf.read("lint")
        self.assertEqual(sweep.sweep_unused_folders(True, now=time.time(), lint_settings=lint), 0)
        self.assertTrue(record.git_directory.is_dir())
        self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=lint), 0)
        self.assertTrue(record.git_directory.exists())
        self.assertTrue(folders.lease_path(copy.path).exists())
        self.assertTrue(other.path.is_dir())

    def test_unused_temporary_object_layouts_require_review(self) -> None:
        from scripts.lib import build_copies
        from scripts.production import staff

        root = folders.build_root()
        layouts = {
            root / "p-packtest": Path("nested/pack"),
            root / "p-hashtest": Path("nested/ab") / ("c" * 38),
            root / "p-loosetst": Path("nested") / ("d" * 62),
            root / "p-fullhash": Path("nested") / ("E" * 64),
        }
        for path, layout in layouts.items():
            entry = path / layout
            if entry.name == "pack":
                entry.mkdir(parents=True)
            else:
                entry.parent.mkdir(parents=True)
                _ = entry.write_bytes(b"object data")
            _ = folders.lease_path(path).write_text(json.dumps({"pid": os.getpid()}))
            with folders.folder_removal_lease(path, create=True):
                pass

        with (mock.patch.object(os, "kill", side_effect=ProcessLookupError),
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
            rows = build_copies.unused_build_folders(root)
            self.assertEqual({row.path for row in rows}, set(layouts))
            for row in rows:
                with self.subTest(layout=layouts[row.path]):
                    self.assertTrue(row.review_only)
                    self.assertEqual(row.reason, git_files.GIT_STORAGE_REASON)
                    with self.assertRaisesRegex(build_copies.BuildFolderReviewOnly, row.reason), (
                            build_copies.claim_unused_build_folder(row.path)):
                        self.fail("The claim admitted a temporary folder with an object layout")

    def test_unused_pass_keeps_live_copies_ci_and_other_top_entries(self) -> None:
        self.empty_staff_file()
        from scripts.lint import sweep

        lint = self.root / "lint.conf"
        _ = lint.write_text("sweep_max_tree_depth=2\n")
        now = 300000.0
        main = folders.main_output_path("widget")
        old = folders.output_path("widget", "gone", "old")
        recent = folders.output_path("widget", "active", "recent")
        busy = folders.copy_path("widget", "active", 1)
        ci = folders.ci_path("widget", 1)
        unexpected = folders.build_root() / "unexpected"
        odd = folders.build_root() / "odd"
        outside = self.root / "outside"
        outside.mkdir()
        for path in (main, old, recent, busy, ci, unexpected):
            path.mkdir(parents=True)
            stamp = path / folders.COPY_USE_STAMP
            stamp.touch()
            os.utime(stamp, (0, 0) if path != recent else (now, now))
        odd.symlink_to(outside, target_is_directory=True)
        with busy.with_suffix(".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            settings = conf.read(lint)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(sweep.sweep_unused_folders(False, now=now, lint_settings=settings), 0)
            self.assertIn(f"kept for a manual removal list: {main}", output.getvalue())
            self.assertIn(f"kept for a manual removal list: {old}", output.getvalue())
            for path in (recent, busy, ci, unexpected, odd):
                self.assertNotIn(f"kept for a manual removal list: {path}", output.getvalue())
        self.assertTrue(main.is_dir())
        self.assertTrue(old.is_dir())
        for kept in (recent, busy, ci, unexpected, outside):
            self.assertTrue(kept.is_dir())

    def test_paths_use_the_current_roots(self) -> None:
        self.assertEqual(folders.worktree_path("hana", "demo", "try-2"),
                         self.root / "worktrees/hana/demo/try-2")
        self.assertEqual(folders.unit_folder("hana", "demo"), self.root / "disk/hana/demo")
        self.assertEqual(folders.output_path("hana", "demo", "try-2"), self.root / "disk/hana/demo/try-2")
        self.assertEqual(folders.copy_path("hana", "demo", 1), self.root / "disk/hana/demo/1")
        self.assertEqual(folders.main_output_path("hana"), self.root / "disk/hana/main")
        self.assertEqual(folders.ci_path("hana", 2), self.root / "disk/hana/ci/2")
        self.write_config(machine_root="new-disk")
        self.assertEqual(folders.unit_folder("hana", "demo"), self.root / "new-disk/hana/demo")
        self.assertIsInstance(folders.parse_form(self.root / "disk/hana/demo/try-2"), folders.OutsideFolderLayout)

    def test_gate_root_uses_the_exact_target_key(self) -> None:
        key = "roots." + "gate"
        root = self.root / "guest-gates"
        _ = self.config.write_text(f"{key}=/unused\n{key}.nixos=/other\n"
                                   + f"{key}.mac-linux={root}\n{key}.mac-linux.nixos=/wrong\n")
        with mock.patch("socket.gethostname", return_value="nixos"):
            self.assertEqual(folders.configured_target_gate_root("mac-linux"), root)

    def test_gate_root_refuses_a_missing_target_key(self) -> None:
        key = "roots." + "gate"
        _ = self.config.write_text(f"{key}=/unused\n{key}.nixos=/other\n"
                                   + f"{key}.mac-linux.nixos=/wrong\n")
        with (mock.patch("socket.gethostname", return_value="nixos"),
              self.assertRaisesRegex(conf.Unusable, rf"{key}\.mac-linux=.*missing")):
            _ = folders.configured_target_gate_root("mac-linux")

    def test_build_folder_form_reads_the_named_machine(self) -> None:
        self.assertIsInstance(folders.build_folder_form("natedev"), folders.PerUnitBuildFolders)
        self.assertEqual(folders.build_folder_form("mac"), folders.FixedRepositoryBuildFolders("mac"))

    def test_fixed_repository_allocator_refuses_an_unknown_form(self) -> None:
        _ = self.config.write_text(self.config.read_text().replace("per-repository", "pooled"), encoding="utf-8")
        with self.assertRaisesRegex(folders.InvalidFolderForm, "forms.build.mac.*pooled"):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted an unknown form.")
        self.assertFalse((self.root / "disk").exists())

    def test_fixed_repository_allocator_refuses_a_missing_machine(self) -> None:
        _ = self.config.write_text(self.config.read_text().replace("forms.build.mac=per-repository\n", ""),
                                   encoding="utf-8")
        with self.assertRaisesRegex(folders.InvalidFolderForm, "forms.build.mac.*missing"):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted a missing machine.")
        self.assertFalse((self.root / "disk").exists())

    def test_generic_allocator_refuses_a_raw_fixed_repository_spec(self) -> None:
        _ = self.config.write_text(self.config.read_text().replace("per-repository", "pooled"), encoding="utf-8")
        spec = folders.BuildFolderSpec(kind="fixed-repository", parent=self.root / "disk",
                                       repository="hana", machine="mac", suffix_length=0)
        with self.assertRaisesRegex(folders.InvalidFolderForm, "configured build folder form"):
            _ = folders.create_build_folder(spec)
        self.assertFalse(spec.parent.exists())

    def test_fixed_repository_allocator_refuses_an_unlinked_lock(self) -> None:
        with mock.patch.object(build_folder_lock, "lock_current", return_value=False) as current:
            with self.assertRaisesRegex(BlockingIOError, "lock changed"):
                with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                    self.fail("The allocator accepted a stale descriptor.")
        current.assert_called_once()
        self.assertFalse((self.root / "disk/hana/mac").exists())

    def test_fixed_repository_allocator_holds_and_reuses_the_mac_folder(self) -> None:
        with mock.patch("socket.gethostname", return_value="Nates-MacBook-Pro-2023.local"):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo") as path:
                self.assertEqual(path, self.root / "build/hana/mac")
                self.assertTrue(path.is_dir())
                self.assertEqual(build_folder_lock.probe(path, path.parent, lambda: build_folder_lock.NO_WAIT), "held")
                fields = folders.folder_lease_fields(path)
                self.assertEqual((fields["machine"], fields["repository"], fields["unit"]), ("mac", "hana", "demo"))
                with self.assertRaises(BlockingIOError):
                    with folders.fixed_repository_build_folder("hana", machine="mac", unit="verify"):
                        self.fail("A second unit acquired the held folder.")
                _ = (path / "proof").write_text("saved", encoding="utf-8")
            self.assertEqual(folders.build_folder_state(path), "free")
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="verify") as reused:
                self.assertEqual(reused, path)
                self.assertEqual((reused / "proof").read_text(encoding="utf-8"), "saved")
                self.assertEqual(folders.folder_lease_fields(reused)["unit"], "verify")

        live = self.root / "disk"
        target = self.root / "checkout/target"
        (target.parent / ".git").mkdir(parents=True)
        gate_root = self.root / "gate"
        gate_root.mkdir()
        gate_run = Path(self.enterContext(tempfile.TemporaryDirectory(dir=gate_root))).resolve()

        for run in (target / "test-runs" / "r1", gate_run):
            with (self.subTest(run=run), folders.mark_test_run_folder(run),
                  mock.patch.object(folder_publication, "_template_build_root", return_value=str(live)),
                  mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(target), "GATE_STATE_DIR": str(gate_root)})):
                with folders.fixed_repository_build_folder("example", machine="mac", unit="demo") as private:
                    self.assertEqual(private, run / "build/example/mac")
                with self.assertRaises(folders.FixedBuildFolderRemovalRefused):
                    folders.require_no_fixed_build_folders(private)
                (private.parent / ".git").mkdir()
                with self.assertRaisesRegex(folders.InvalidFixedBuildRoot, "inside a Git checkout"):
                    _ = folders.check_fixed_repository_placement("example", machine="mac")

    def test_configured_fixed_folder_refusal_names_the_rules_without_a_lease(self) -> None:
        fixed = folders.build_root() / "hana/mac"
        fixed.mkdir(parents=True)
        self.assertFalse(folders.lease_path(fixed).exists())
        reason = f"{fixed}: cannot remove a fixed build folder: the build folder rules configure it"
        for target in (fixed, fixed.parent):
            with self.subTest(target=target):
                with self.assertRaises(folders.FixedBuildFolderRemovalRefused) as refusal:
                    folders.require_no_fixed_build_folders(target)
                self.assertEqual(str(refusal.exception), reason)
                with folders.folder_removal_lease(target, children=True, wait=False) as lease:
                    self.assertEqual(lease, folders.FixedFolderRemovalLeaseRefused(reason))

    def test_fixed_build_root_refuses_a_checkout_ancestor(self) -> None:
        checkout = self.root / "checkout"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        self.write_config(machine_root="checkout/build")
        with self.assertRaisesRegex(folders.InvalidFolderForm, "inside a Git checkout"):
            _ = folders.build_root(form=folders.FixedRepositoryBuildFolders("mac"))
        with self.assertRaisesRegex(folders.InvalidFolderForm, "inside a Git checkout"):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted a build root inside a checkout.")
        with (mock.patch.object(folders, "build_root", return_value=checkout / "build"),
              self.assertRaisesRegex(folders.InvalidFolderForm, "inside a Git checkout")):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted an unchecked build root.")
        self.assertFalse((checkout / "build").exists())

    def test_fixed_build_root_refuses_a_cargo_output_ancestor(self) -> None:
        output = self.root / "cargo-output"
        output.mkdir()
        self.write_config(machine_root="cargo-output/build")
        with (mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(output)}),
              self.assertRaisesRegex(folders.InvalidFolderForm, "inside a Cargo target directory")):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted a build root inside a Cargo target directory.")
        self.assertFalse((output / "build").exists())

    def test_f1_placement_refuses_a_git_checkout_at_the_fixed_path(self) -> None:
        checkout = folders.build_root() / "hana/mac"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        with self.assertRaisesRegex(folders.InvalidFixedBuildRoot, "inside a Git checkout"):
            with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo"):
                self.fail("The allocator accepted an unrelated Git checkout")
        self.assertFalse(folders.lease_path(checkout).exists())
        self.assertTrue((checkout / ".git/HEAD").is_file())

    def test_f7_placement_uses_the_volume_case_rule(self) -> None:
        root = folders.build_root()
        root.mkdir()
        with self.config.open("a") as output:
            _ = output.write(f"roots.copies={root.with_name(root.name.upper()) / 'copies'}\n")
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(os, "pathconf", return_value=0),
              self.assertRaisesRegex(folders.InvalidFixedBuildRoot, "contains a scratch root")):
            _ = folders.build_root(form=folders.FixedRepositoryBuildFolders("mac"))
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(os, "pathconf", return_value=1)):
            self.assertEqual(folders.build_root(form=folders.FixedRepositoryBuildFolders("mac")), root)

    def test_f7_cargo_target_name_uses_the_volume_case_rule(self) -> None:
        self.write_config(machine_root="TARGET/build")
        form = folders.FixedRepositoryBuildFolders("mac")
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(os, "pathconf", return_value=0),
              self.assertRaisesRegex(folders.InvalidFixedBuildRoot, "inside a Cargo target directory")):
            _ = folders.build_root(form=form)
        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(os, "pathconf", return_value=1)):
            self.assertEqual(folders.build_root(form=form), self.root / "TARGET/build")

    def test_placement_refuses_overlap_with_each_configured_root(self) -> None:
        root = folders.build_root()
        initial = self.config.read_text()
        for key in ("scratch", "session", "copies", "workspace", "temporary", "gate"):
            for location in (root.parent, root / key):
                with self.subTest(key=key, location=location):
                    values = [line for line in initial.splitlines() if not line.startswith(f"roots.{key}")]
                    _ = self.config.write_text("\n".join([*values, f"roots.{key}={location}", ""]))
                    with (mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": ""}),
                          self.assertRaisesRegex(folders.InvalidFixedBuildRoot, "scratch root")):
                        _ = folders.build_root(form=folders.FixedRepositoryBuildFolders("mac"))

    def test_rows_198_199_temporary_sweep_keeps_former_fixed_folders(self) -> None:
        with self.config.open("a", encoding="utf-8") as output:
            for name in ("gate", "system", "scratch", "copies"):
                _ = output.write(f"roots.{name}={self.root / name}\n")
        for staged in (False, True):
            with self.subTest(staged=staged):
                former = self.root / f"former-{staged}"
                with mock.patch.object(folders, "build_root", return_value=former):
                    with folders.fixed_repository_build_folder("hana", machine="mac", unit="demo") as fixed:
                        _ = (fixed / "proof").write_text("fixed output")
                sweep_root = self.root / f"sweep-{staged}"
                sweep_root.mkdir()
                name = ".removing-123-0123456789abcdef" if staged else "output"
                outer = sweep_root / name
                _ = former.rename(outer)
                with build_folder_lock.folder_parent(outer, sweep_root, create=False) as parent:
                    descriptor = build_folder_lock.open_lock(outer, parent, create=True)
                    try:
                        build_folder_lock.mark_lock(descriptor)
                    finally:
                        os.close(descriptor)

                folders.sweep_temporary_build_folders(sweep_root, wait=False)

                self.assertEqual((outer / fixed.relative_to(former) / "proof").read_text(), "fixed output")

        live = self.root / "disk"
        live.mkdir()
        run = self.root / "run"
        private = run / "build/example/mac"
        private.mkdir(parents=True)
        with (folders.mark_test_run_folder(run),
              mock.patch.object(folder_publication, "_template_build_root", return_value=str(live))):
            with mock.patch.object(os, "open", wraps=os.open) as opened:
                rules = folders.FixedFolderRemovalRules.read()
            with self.subTest(path="live root"):
                self.assertNotIn(live, [call.args[0] for call in opened.call_args_list])
                self.assertFalse(rules.configured(live / "example/mac"))
            with self.subTest(path="private fixed folder"):
                self.assertTrue(rules.configured(private))
                with self.assertRaises(folders.FixedBuildFolderRemovalRefused):
                    folders.require_no_fixed_build_folders(private)

    def test_mac_uses_the_common_build_root(self) -> None:
        with mock.patch("socket.gethostname", return_value="Nates-MacBook-Pro-2023.local"):
            path = folders.output_path("hana", "demo", "mac")
            self.assertEqual(path, self.root / "build/hana/demo/mac")
            self.assertEqual(folders.parse_form(path), folders.WorktreeOutput("hana", "demo", "mac"))

    def test_ci_folders_list_only_numbered_directories_in_number_order(self) -> None:
        self.assertEqual(folders.ci_folders("hana"), [])
        parent = self.root / "disk/hana/ci"
        for name in ("10", "2", "0", "03", "-1", "３", "old"):
            (parent / name).mkdir(parents=True)
        (parent / "4").touch()
        (parent / "5").symlink_to(parent / "2", target_is_directory=True)
        (parent / "6.lock").touch()
        self.assertEqual(folders.ci_folders("hana"), [(2, parent / "2"), (10, parent / "10")])

        live = self.root / "disk"
        for linked in (False, True):
            run = live / folders.TEST_RUNS_NAME / f"r{int(linked)}"
            run.mkdir(parents=True)
            private = run / "build"
            with (self.subTest(linked=linked), folders.mark_test_run_folder(run),
                  mock.patch.object(folder_publication, "_template_build_root", return_value=str(live))):
                if not linked:
                    ci = private / "hana/ci/7"
                    ci.mkdir(parents=True)
                    self.assertEqual(folders.build_root(), private)
                    self.assertEqual(folders.ci_folders("hana"), [(7, ci)])
                    continue
                private.symlink_to(live, target_is_directory=True)
                readers: dict[str, Callable[[], object]] = {
                    "root": folders.build_root,
                    "CI": lambda: folders.ci_folders("hana"),
                    "removal scan": folders.FixedFolderRemovalRules.read,
                }
                with mock.patch.object(os, "open", wraps=os.open) as opened:
                    for operation, read in readers.items():
                        with self.subTest(operation=operation), self.assertRaises(folders.LiveBuildRootInTest):
                            _ = read()
                    with (self.subTest(operation="claim"), self.assertRaises(folders.LiveBuildRootInTest),
                          folders.build_folder_creation(run / "review-changes")):
                        pass
                with self.subTest(operation="live access"):
                    opened_paths = [call.args[0] for call in opened.call_args_list]
                    self.assertNotIn(private, opened_paths)
                    self.assertNotIn(live, opened_paths)
                    self.assertNotIn(live / ".build-claim-locks", list(live.iterdir()))

    def test_paths_refuse_invalid_components_and_numbers(self) -> None:
        for name in ("", ".", "..", "parent/child", "/absolute", "bad\x00name", "probe.lock", "probe.lease.json"):
            with self.subTest(name=name):
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.main_output_path(name)
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.unit_folder("hana", name)
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.output_path("hana", "demo", name)
        for unit in ("main", "ci"):
            with self.subTest(unit=unit), self.assertRaises(folders.InvalidFolderForm):
                _ = folders.worktree_path("hana", unit, "demo")
        for name in ("3", "03", "0"):
            with self.subTest(name=name), self.assertRaises(folders.InvalidFolderForm):
                _ = folders.output_path("hana", "demo", name)
        for number in (0, -1, True):
            with self.subTest(number=number):
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.copy_path("hana", "demo", number)
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.ci_path("hana", number)

    def test_removal_keeps_the_build_root_and_a_repository_owned_by_another_user(self) -> None:
        root = folders.build_root()
        repository = root / "hana"
        repository.mkdir(parents=True)
        self.assertFalse(folders.may_remove_build_path(root))
        self.assertTrue(folders.may_remove_build_path(repository))
        with mock.patch.object(os, "geteuid", return_value=repository.stat().st_uid + 1):
            self.assertFalse(folders.may_remove_build_path(repository))
            self.assertFalse(folders.remove_build_folder(repository))
        self.assertTrue(repository.is_dir())

        run = self.root / "run"
        private = run / "build"
        claims = private / ".build-claim-locks"
        claims.mkdir(parents=True)
        with (folders.mark_test_run_folder(run),
              mock.patch.object(folder_publication, "_template_build_root", return_value=str(root))):
            with self.subTest(path="private root and claim tree"):
                self.assertFalse(folders.may_remove_build_path(private))
                self.assertFalse(folders.may_remove_build_path(claims))
            with self.subTest(path="private allocation"):
                output = private / "example/demo/output"
                with folders.build_folder_creation(output):
                    output.mkdir(parents=True)
                    with (self.assertRaises(folders.BuildFolderClaimHeld),
                          folders.build_folder_claim_lock(output, private, exclusive=True, create=False)):
                        self.fail("A second caller acquired the held claim.")

        home = self.root / "account"
        live = home / "build"
        live.mkdir(parents=True)
        parent = self.root / "private-runs"
        parent.mkdir()
        _ = write_config_fixture(self.config, "roots.build=~/build\nroots.build.natedev=~/build\n")
        with mock.patch.dict(os.environ, {"HOME": str(home), folders.TEST_LIVE_BUILD_ROOT_ENV: str(live)}):
            with testing_folders.test_run_folder(testing_folders.PreparedTestRunsParent(parent)):
                for path in (home, live):
                    with self.subTest(protected=path):
                        self.assertFalse(folders.may_remove_build_path(path))
            self.assertEqual(list(parent.iterdir()), [])

    def test_parse_form_recognizes_only_complete_forms(self) -> None:
        forms: dict[Path, folders.FolderForm] = {
            folders.output_path("hana", "demo", "try-2"): folders.WorktreeOutput("hana", "demo", "try-2"),
            folders.copy_path("hana", "demo", 2): folders.BuildCopy("hana", "demo", 2),
            folders.main_output_path("hana"): folders.MainOutput("hana"),
            folders.ci_path("hana", 3): folders.CiOutput("hana", 3),
        }
        for path, form in forms.items():
            with self.subTest(path=path):
                self.assertEqual(folders.parse_form(path), form)
                self.assertIsInstance(folders.parse_form(path / "target"), folders.InvalidFolderComponents)
        for relative in ("", "hana", "hana/demo", "hana/ci", "hana/ci/name", "hana/ci/0",
                         "hana/demo/01", "hana-demo/2", "hana/demo/probe.lock", "hana/demo/probe.lease.json",
                         "hana/demo/probe.lease.json.0123456789abcdef.tmp"):
            with self.subTest(relative=relative):
                self.assertIsInstance(folders.parse_form(self.root / "disk" / relative), folders.InvalidFolderComponents)
        self.assertIsInstance(folders.parse_form(self.root / "outside/hana/demo/2"), folders.OutsideFolderLayout)

    def test_parse_form_resolves_the_root_and_the_path(self) -> None:
        physical = self.root / "physical"
        target = physical / "hana/demo/work"
        target.mkdir(parents=True)
        (self.root / "disk").symlink_to(physical, target_is_directory=True)
        source_link = self.root / "target"
        source_link.symlink_to(target, target_is_directory=True)
        self.assertEqual(folders.parse_form(source_link), folders.WorktreeOutput("hana", "demo", "work"))

        escape = physical / "hana/demo/escape"
        escape.symlink_to(self.root / "outside/hana/demo/work", target_is_directory=True)
        self.assertIsInstance(folders.parse_form(escape), folders.OutsideFolderLayout)
        loop = physical / "hana/demo/loop"
        loop.symlink_to(loop, target_is_directory=True)
        result = folders.parse_form(loop)
        assert isinstance(result, folders.UnverifiedFolderPath), result
        self.assertEqual(result.error.errno, errno.ELOOP)
        for name in ("work.lock", "work.lease.json", "work.lease.json.0123456789abcdef.tmp"):
            with self.subTest(name=name):
                sidecar = physical / "hana/demo" / name
                sidecar.symlink_to(target, target_is_directory=True)
                self.assertIsInstance(folders.parse_form(sidecar), folders.InvalidFolderComponents)
                with self.assertRaises(folders.InvalidFolderForm):
                    _ = folders.output_path("hana", "demo", name)


class BuildFolderTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        private = Path(tempfile.mkdtemp(prefix="build-folders-fixture-")).resolve()
        self.addCleanup(shutil.rmtree, private)
        self.root = private / "case"
        self.root.mkdir()
        config = Path(self.enterContext(tempfile.TemporaryDirectory(dir=private)))
        environment = fixture_git_environment(private)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment,
            **config_environment(config), "TMPDIR": str(self.root), copy_record.ROOT_ENV: str(self.root / "scratch"),
            copy_record.COPIES_ENV: str(self.root / "copies"),
            scratch.HOLDS_ENV: str(self.root / "holds.json"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "",
        }, clear=True)))
        _ = os.environ.pop(folders.TEST_LIVE_BUILD_ROOT_ENV, None)
        _ = write_config_fixture(config / "build_folders.conf",
            "patterns.temporary={repository}/{owner}-{purpose}-{suffix}\npatterns.gate={purpose}-{suffix}\n"
            + "patterns.standing={repository}/{owner}-gate{suffix}\n"
            + "patterns.target={purpose}\n"
            + "patterns.scratch={purpose}-{suffix}\npatterns.legacy-unique={purpose}{suffix}\n"
            + "patterns.legacy-stable={purpose}\nnames.repository_key_length=8\n"
            + "patterns.tool={purpose}{suffix}\npatterns.named={showrunner}-{unit}/{work}-{purpose}\n"
            + "prefixes.verify-hold=verify-hold.{owner}.\nprefixes.admit-test=admit-test-\n")
        write_private_build_roots(config / "build_folders.conf", private, host_name())
        _ = write_config_fixture(config / "scratch.conf", "suffix_length=6\n")

    def test_command_folder_retains_its_checkout_hold(self) -> None:
        parent = self.root / "scratch"
        parent.mkdir()
        with folders.independent_publications():
            with folders.tool_folder("copies-source", parent) as path:
                self.assertFalse(folders.held_publication_descriptors())
            allocation = folders.AllocateCommandFolder()
            with folders.tool_folder("copies-source", parent, command_use=allocation) as path:
                hold = folders.command_publication_hold((path,))
                self.assertTrue(hold.descriptors)
            self.assertFalse(folders.held_publication_descriptors())
            self.assertFalse(path.exists())

    def test_command_launchers_refuse_a_symlink_cargo_output(self) -> None:
        from scripts.copies import copies

        root = folders.build_root()
        checkout = root / "checkout"
        destination = root / "project/target"
        checkout.mkdir(parents=True)
        destination.mkdir(parents=True)
        target = checkout / "target"
        target.symlink_to(destination, target_is_directory=True)
        environment = {"CARGO_TARGET_DIR": str(target)}
        command = ("true",)
        with (folders.independent_publications(), folders.hold_path_changes((checkout,)),
              mock.patch.object(subprocess, "Popen") as start,
              mock.patch.object(process_supervisor, "launch") as start_managed):
            with self.assertRaisesRegex(ValueError, "Cargo output path uses a symbolic link"):
                _ = folders.run_build_command(command, path=checkout, environment=environment, pass_fds=())
            with self.assertRaisesRegex(ValueError, "Cargo output path uses a symbolic link"):
                _ = copies.launch_command(command, cwd=checkout, pass_fds=(), env=environment, text=True)
            with self.assertRaisesRegex(ValueError, "Cargo output path uses a symbolic link"):
                _ = copies.run_prepared_gate(command, cwd=checkout, descriptors=(), environment=environment)
            start.assert_not_called()
            start_managed.assert_not_called()

    def test_build_launcher_leaves_cargo_output_selection_to_the_command(self) -> None:
        from scripts.lint.memory_test_support import require_prefix_before_legacy

        root = folders.build_root()
        checkout = root / "checkout"
        checkout.mkdir(parents=True)
        busy = root / "cargo-output"

        def start(_command: Sequence[str], *, cwd: Path, **_options: object) -> object:
            self.assertEqual(cwd, checkout)
            require_prefix_before_legacy(checkout)
            return object()

        commands = (
            ("cargo", "check", "--config", f'build.build-dir="{busy}"'),
            ("cargo", "check", f"--target-dir={root}"),
            ("cargo", "check", "--target-dir={tree}/../cargo-output"),
        )
        with (folders.independent_publications(), folders.hold_path_changes((busy,)),
              folders.independent_publications(), mock.patch("scripts.lib.descendants.adopt_descendants"),
              mock.patch.object(folders, "_finish_build_command", return_value=0),
              mock.patch.object(subprocess, "Popen", side_effect=start) as launch):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(folders.run_build_command(command, path=checkout, environment={},
                                                               pass_fds=()), 0)
                    self.assertEqual(launch.call_args.args[0], command)

    def test_build_launcher_checks_output_links_after_acquiring_the_checkout_hold(self) -> None:
        path = folders.build_root() / "checkout"
        path.mkdir(parents=True)
        output = path / "output"
        hold_names = folders.hold_publication_names

        @contextmanager
        def add_link(names: Sequence[folders.PublicationName], *, extend: bool) -> Generator[folders.PublicationHold]:
            with hold_names(names, extend=extend) as hold:
                output.symlink_to(path, target_is_directory=True)
                yield hold

        with (folders.independent_publications(), mock.patch.object(folders, "hold_publication_names", add_link),
              mock.patch.object(subprocess, "Popen") as start):
            with self.assertRaisesRegex(folders.CommandPublicationRefused, "Cargo output path uses a symbolic link"):
                _ = folders.run_build_command(("true",), path=path, environment={"CARGO_TARGET_DIR": str(output)},
                                              pass_fds=())
            start.assert_not_called()

    def test_build_launcher_checks_only_the_selected_cargo_target(self) -> None:
        checkout = folders.build_root() / "checkout"
        checkout.mkdir(parents=True)
        selected = checkout / "selected"
        selected.mkdir()
        unused = checkout / "unused"
        unused.symlink_to(selected, target_is_directory=True)
        environment = {"CARGO_TARGET_DIR": str(unused)}
        with (folders.independent_publications(), mock.patch("scripts.lib.descendants.adopt_descendants"),
              mock.patch.object(folders, "_finish_build_command", return_value=0),
              mock.patch.object(subprocess, "Popen") as launch):
            status = folders.run_build_command(("cargo", "check", "--target-dir", str(selected)), path=checkout,
                                               environment=environment, pass_fds=())
            self.assertEqual(status, 0)
            launch.assert_called_once()

    def test_checked_git_child_rejects_replacement_metadata(self) -> None:
        repo = folders.build_root() / "replacement-repo"
        repo.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        _ = commit_repository(repo, "Initial", allow_empty=True)
        metadata = repo / ".git"
        hold = folders.hold_publication_names

        @contextmanager
        def replace_metadata(*args: object, **_kwargs: object) -> Generator[folders.PublicationHold]:
            changes = cast(tuple[folders.PublicationName, ...], args[0])
            with hold(changes, extend=True) as acquired:
                _ = metadata.rename(repo / ".git-former")
                _ = shutil.copytree(repo / ".git-former", metadata)
                yield acquired

        with (mock.patch.object(folders, "hold_publication_names", replace_metadata),
              self.assertRaisesRegex(ValueError, "the Git checkout changed")):
            with folders.checked_git_child(repo, (repo,)):
                self.fail("The child received replacement Git directories.")

    def test_git_read_can_share_the_ancestor_of_held_registration_names(self) -> None:
        repo = folders.build_root() / "fixed-source"
        repo.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        _ = commit_repository(repo, "Initial", allow_empty=True)
        with folders.hold_path_changes((repo / ".git/worktrees", repo / ".git/fixed-stage")):
            with folders.checked_git_child(repo, (), git_changes=(), read_git=True) as (child, descriptors):
                self.assertIsNotNone(child)
                self.assertTrue(descriptors)

    def test_git_reads_of_a_copy_start_take_no_exclusive_hold(self) -> None:
        # Two copies.py runs that start from one checkout read it at the same time (L2887).
        for arguments in (("config", "--null", "--list"), ("config", "--get-regexp", "remote"),
                          ("remote", "get-url", "origin"), ("hash-object", "--no-filters", "--", ".envrc"),
                          ("ls-remote", "origin", "refs/heads/main"), ("cat-file", "-e", "HEAD"), ("show", "-s", "HEAD")):
            with self.subTest(arguments=arguments):
                self.assertTrue(folders.git_read_only(arguments))
        for arguments in (("config", "core.bare", "false"), ("hash-object", "-w", "--", ".envrc"),
                          ("remote", "set-url", "origin", "url"), ("fetch", "-q", "origin")):
            with self.subTest(arguments=arguments):
                self.assertFalse(folders.git_read_only(arguments))

    def test_a_copies_git_change_waits_for_a_short_hold_of_another_run(self) -> None:
        from scripts.copies import copies

        repo = folders.build_root() / "fixed-source"
        repo.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        _ = commit_repository(repo, "Initial", allow_empty=True)
        held, release = threading.Event(), threading.Event()

        def other_run() -> None:
            with folders.hold_path_changes((repo,)):
                held.set()
                _ = release.wait(TEST_HANG_GUARD_SECS)
                time.sleep(0.05)

        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(other_run)
            self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
            release.set()
            _ = copies.git(repo, "config", "copies.wait", "done")
            other.result()
        self.assertEqual(copies.git(repo, "config", "--get", "copies.wait").decode().strip(), "done")

    def test_a_build_copies_git_change_waits_for_a_short_hold_of_another_run(self) -> None:
        from scripts.lib import build_copies

        repo = folders.build_root() / "fixed-source"
        repo.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        _ = commit_repository(repo, "Initial", allow_empty=True)
        git = cast(Callable[..., str], getattr(build_copies, "_git"))
        held, release = threading.Event(), threading.Event()

        def other_run() -> None:
            with folders.hold_path_changes((repo,)):
                held.set()
                _ = release.wait(TEST_HANG_GUARD_SECS)
                time.sleep(0.05)

        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(other_run)
            self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
            release.set()
            _ = git(repo, "config", "copies.wait", "done")
            other.result()
        self.assertEqual(git(repo, "config", "--get", "copies.wait"), "done")

    def command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(Path(folders.__file__)), *arguments],
                              text=True, capture_output=True, timeout=10)

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_pin_checks_its_folder_through_cleanup(self) -> None:
        root = self.root / "session"
        pin = root / "verify-scripts.fixture"
        pin.mkdir(parents=True)
        _ = (pin / ".verify-owner").write_text(f"{os.getpid()}\n")
        info = pin.stat()
        moved = pin.with_name("old-pin")
        name = folders.PublicationName(root, pin)

        def swap_pin(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            with (self.assertRaises(folders.PublicationNameHeld),
                  folders.hold_publication_names((name,), borrow=False)):
                self.fail("the pin was free after its owner mark changed")
            self.assertTrue((pin / ".removing").is_file())
            _ = pin.rename(moved)
            pin.mkdir()
            _ = (pin / "canary").write_text("keep")
            return subprocess.CompletedProcess(["flock"], 0)

        with (mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(root)}),
              mock.patch.object(subprocess, "run", side_effect=swap_pin),
              self.assertRaises(folders.RemovalTreeChanged)):
            folders.remove_verify_pin(pin, os.getpid(), (info.st_dev, info.st_ino))
        self.assertTrue((moved / ".removing").is_file())
        self.assertEqual((pin / "canary").read_text(), "keep")

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_pin_creation_and_detached_handoff_check_the_same_folder(self) -> None:
        import py_compile
        from scripts.lib import verify_script_pin

        repo = self.root / "repo"
        repo.mkdir()
        _ = subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
        for name in ("scripts/direct/verify.sh", "scripts/lib/py"):
            script = repo / name
            script.parent.mkdir(parents=True, exist_ok=True)
            _ = script.write_text("#!/bin/sh\n")
            script.chmod(0o700)
        module = repo / "scripts/lib/build_folders.py"
        _ = module.write_text("origin = __file__\n")
        timed = module.with_name("timed.py")
        _ = timed.write_text("")
        commit = commit_repository(repo, "Add Verify scripts")
        compiled = module.parent / "__pycache__" / f"build_folders.{sys.implementation.cache_tag}.pyc"
        _ = py_compile.compile(str(module), cfile=str(compiled), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        _ = py_compile.compile(str(timed), cfile=str(compiled).replace("build_folders", "timed"), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        original = compiled.read_bytes()
        root = self.root / "session"
        parent = root / "run"
        parent.mkdir(parents=True)
        mkdir = os.mkdir
        created: list[Path] = []

        def check_creation(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                           mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            name = os.fsdecode(path)
            mkdir(path, mode, dir_fd=dir_fd)
            if name.startswith("verify-scripts."):
                pin = parent / name
                created.append(pin)
                with (self.assertRaises(folders.PublicationNameHeld),
                      folders.hold_publication_names((folders.PublicationName(root, pin),), borrow=False)):
                    self.fail("the pin was free at creation")

        with mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(root)}):
            with mock.patch.object(os, "mkdir", check_creation):
                allocation = folders.create_verify_pin(parent, os.getpid(), repo, commit)
            assert allocation is not None
            name, identity = allocation
            pin, = created
            self.assertEqual(pin.name, name)
            linked = pin / compiled.relative_to(repo)
            self.assertEqual(linked.readlink(), compiled)
            self.assertEqual(list(linked.parent.iterdir()), [linked])
            child = subprocess.run(
                [sys.executable, "-ISBv", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import build_folders; print(build_folders.origin)",
                 str(pin / "scripts/lib")],
                cwd=pin, capture_output=True, text=True, check=True, timeout=10)
            self.assertEqual(child.stdout.strip(), str(pin / module.relative_to(repo)))
            self.assertIn(f"code object from '{linked}'", child.stderr)
            proof = verify_script_pin.from_code_root(pin, {
                "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(repo),
                "VERIFY_SCRIPT_COMMIT": commit, "VERIFY_SCRIPT_PIN_IDENTITY": identity,
            })
            assert isinstance(proof, verify_script_pin.VerifyScriptPin)
            retained = pin.with_name("earlier-pin")
            _ = pin.rename(retained)
            pin.mkdir()
            _ = (pin / ".verify-owner").write_text(f"{os.getpid()}\n")
            with self.assertRaises(folders.RemovalTreeChanged):
                proof.take_detached_ownership()
            self.assertTrue((pin / ".verify-owner").is_file())
            self.assertFalse((pin / ".detached").exists())
            (pin / ".verify-owner").unlink()
            pin.rmdir()
            _ = retained.rename(pin)
            proof.take_detached_ownership()
            self.assertTrue((pin / ".detached").is_file())
            self.assertFalse((pin / ".verify-owner").exists())
            proof.remove()
            self.assertFalse(pin.exists())
            self.assertEqual(compiled.read_bytes(), original)

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_extract_keeps_its_prefix_after_the_parent_exits(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        _ = subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
        scripts = repo / "scripts"
        scripts.mkdir()
        (scripts / "fixture").touch()
        commit = commit_repository(repo, "Add a script fixture")
        root = self.root / "session"
        root.mkdir()
        tools = self.root / "bin"
        tools.mkdir()
        resume = self.root / "resume"
        os.mkfifo(resume)
        tar = tools / "tar"
        _ = tar.write_text('#!/bin/sh\nprintf "ready\\n"\nread -r value < "$RESUME_TAR"\n')
        tar.chmod(0o700)
        environment = {**os.environ, "SESSION_TEMP_ROOT": str(root), "RESUME_TAR": str(resume),
                       "PATH": str(tools) + os.pathsep + os.environ["PATH"]}
        gate = os.open(resume, os.O_RDWR)
        self.addCleanup(os.close, gate)
        command = [sys.executable, str(Path(folders.__file__)), "create-verify-pin",
                   str(root), str(os.getpid()), str(repo), commit]
        with subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, text=True) as maker:
            assert maker.stdout is not None
            try:
                self.assertTrue(select.select([maker.stdout], [], [], 10)[0])
                self.assertEqual(maker.stdout.readline(), "ready\n")
                maker.kill()
                _ = maker.wait(timeout=10)
                pin, = root.glob("verify-scripts.*")
                with (mock.patch.dict(os.environ, environment),
                      self.assertRaises(folders.PublicationNameHeld),
                      folders.hold_publication_names((folders.PublicationName(root, pin),), borrow=False)):
                    self.fail("tar lost the prefix when the maker exited")
            finally:
                _ = os.write(gate, b"continue\n")
            self.assertTrue(select.select([maker.stdout], [], [], 10)[0])
            self.assertEqual(maker.stdout.read(), "")

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_and_lint_handoff_remove_the_pin_through_the_checked_helper(self) -> None:
        from scripts.lib.build_steps import shell_functions

        scripts = Path(__file__).resolve().parents[1]
        repo = self.root / "repo"
        direct = repo / "scripts/direct"
        library = repo / "scripts/lib"
        direct.mkdir(parents=True)
        library.mkdir(parents=True)
        root = self.root / "session"
        root.mkdir()
        (root / "lint-sweep").mkdir()
        ready = self.root / "ready"
        os.mkfifo(ready)
        reader = os.open(ready, os.O_RDWR)
        self.addCleanup(os.close, reader)
        verify = direct / "verify.sh"
        functions = shell_functions(scripts / "direct/verify.sh", "finish_verify_script_pin", "verify_scripts_git",
                                    "pin_verify_scripts")
        sweep = shell_functions(scripts / "lint/invoke.sh", "sweep_after_step")
        _ = verify.write_text('#!/bin/bash\nset -e\nVERIFY_START_DIR="${BASH_SOURCE[0]%/*}"\n' + functions + '\n'
            + sweep + '''
if [[ -z "${VERIFY_SCRIPT_PIN:-}" ]]; then
    pin_verify_scripts
    exit 3
fi
pin=$VERIFY_SCRIPT_PIN
VERIFY_OWNED_PIN=$pin
exec 73<"$pin/.sweep-lock"
flock -s 73
finish_verify_script_pin
[[ -f "$pin/.removing" ]]
exec 73<&-
BUILD_HELPER_ROOT="$pin/scripts"
SWEEP_EVERY_S=1
invoke_sweep() { :; }
lint_run_folder() { :; }
lint_remove_run_folder() { :; }
sweep_after_step fixture
''')
        verify.chmod(0o700)
        python = library / "py"
        _ = python.write_text(f'#!/bin/sh\n[ "${{1:-}}" != -IB ] || shift\nexec "{sys.executable}" -ISB "$@"\n')
        python.chmod(0o700)
        _ = (library / "build_folders.py").write_text(f"""\
import os, sys
os.environ['VERIFY_PY_ENTRY'] = {str(scripts / 'lib/build_folders.py')!r}
sys.path.insert(0, {str(scripts.parent)!r})
from scripts.lib import build_folders
status = build_folders.main(sys.argv[1:])
if sys.argv[-2:] == ['--phase', 'sweep']:
    with open(os.environ['PIN_READY'], 'w') as result:
        result.write(f'{{status}}\\n')
raise SystemExit(status)
""")
        _ = subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
        _ = commit_repository(repo, "Add the Verify and lint caller fixture")
        environment = {**os.environ, "SESSION_TEMP_ROOT": str(root), "TMPDIR": str(root),
                       "XDG_RUNTIME_DIR": str(root), "PIN_READY": str(ready), "LINT_SKIP_SWEEP": "0"}
        for key in ("VERIFY_SCRIPT_PIN", "UNIT_RUN_DIR", "UNIT_SESSION_DIR"):
            _ = environment.pop(key, None)
        result = subprocess.run(["bash", str(verify)], cwd=repo, env=environment, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(select.select([reader], [], [], TEST_HANG_GUARD_SECS)[0])
        self.assertEqual(os.read(reader, 128), b"0\n")
        self.assertFalse(list(root.glob("verify-scripts.*")))

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_pin_commands_use_the_shim_with_an_old_python_on_path(self) -> None:
        source = Path(__file__).resolve().parents[1]
        shell = (source / "direct/verify.sh").read_text()
        functions = shell[shell.index("finish_verify_script_pin() {"):
                          shell.index('\nif [[ -n "${VERIFY_SCRIPT_PIN:-}" && "${VERIFY_SCRIPT_PIN##*/}"')]
        repo = self.root / "repo"
        scripts = repo / "scripts"
        direct = scripts / "direct"
        library = scripts / "lib"
        direct.mkdir(parents=True)
        (library / "python_startup").mkdir(parents=True)
        verify = direct / "verify.sh"
        _ = verify.write_text(
            '#!/bin/bash\nVERIFY_START_DIR="${BASH_SOURCE[0]%/*}"\n' + functions
            + 'if [[ -n "${VERIFY_SCRIPT_PIN:-}" ]]; then\n'
            + '    VERIFY_OWNED_PIN="$VERIFY_SCRIPT_PIN"\n    finish_verify_script_pin\n'
            + 'else\n    pin_verify_scripts\nfi\n')
        _ = (library / "python_startup/sitecustomize.py").write_text("def start_process(argv): pass\n")
        _ = shutil.copy2(source / "lib/py", library / "py")
        _ = (library / "build_folders.py").write_text("".join((
            'import os, sys, shutil\nfrom pathlib import Path\n',
            'if sys.argv[1] == "create-verify-pin":\n',
            '    pin = Path(sys.argv[2]) / "verify-scripts.fixture"\n',
            '    shutil.copytree(Path(sys.argv[4]) / "scripts", pin / "scripts")\n',
            '    print(pin.name, "1:2")\n',
            'else:\n',
            '    assert sys.argv[1] == "remove-verify-pin" and sys.argv[4] == "1:2"\n',
            '    shutil.rmtree(sys.argv[2])\n',
            '    Path(os.environ["VERIFY_PIN_RESULT"]).touch()\n',
        )))
        _ = subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
        _ = commit_repository(repo, "Add the shim fixture")
        cache = self.root / "cache"
        (cache / "claude").mkdir(parents=True)
        _ = (cache / "claude/python3-3.12").write_text(sys.executable + "\n")
        tools = self.root / "bin"
        tools.mkdir()
        python = tools / "python3"
        _ = python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o700)
        evidence = self.root / "pin-cleaned"
        env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
               "XDG_CACHE_HOME": str(cache), "VERIFY_PIN_RESULT": str(evidence), "TMPDIR": str(self.root)}
        # A caller's unit run folder would move the pin parent out of this fixture.
        for name in ("CLAUDE_PYTHON", "UNIT_RUN_DIR", "UNIT_SESSION_DIR"):
            _ = env.pop(name, None)
        result = subprocess.run(["bash", str(verify)], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(evidence.is_file(), result.stderr)
        self.assertEqual(list(self.root.glob("verify-scripts.*")), [])

    @unittest.skipUnless(sys.platform == "linux", "Verify pins use Linux flock.")
    def test_verify_cleanup_handoffs_refuse_a_replacement_pin(self) -> None:
        from scripts.lib import verify_script_pin

        for phase, marker in (("setup", ".verify-owner"), ("sweep", ".removing"), ("detached", ".detached")):
            with self.subTest(phase=phase):
                pin = self.root / f"verify-scripts.{phase}"
                pin.mkdir()
                repo = self.root / "repo"
                commit = "a" * 40
                _ = (pin / ".verify-source").write_bytes(os.fsencode(repo) + b"\0" + commit.encode() + b"\0")
                _ = (pin / marker).write_text(f"{os.getpid()}\n")
                info = pin.stat()
                identity = f"{info.st_dev}:{info.st_ino}"
                proof = verify_script_pin.from_code_root(pin, {
                    "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(repo),
                    "VERIFY_SCRIPT_COMMIT": commit, "VERIFY_SCRIPT_PIN_IDENTITY": identity,
                })
                assert isinstance(proof, verify_script_pin.VerifyScriptPin)
                retained = pin.with_name(f"original-{phase}")
                _ = pin.rename(retained)
                pin.mkdir()
                _ = (pin / marker).write_text(f"{os.getpid()}\n")
                _ = (pin / "canary").write_text("keep")
                if phase == "detached":
                    with redirect_stderr(io.StringIO()) as errors:
                        proof.remove()
                    self.assertIn("the Verify pin changed", errors.getvalue())
                else:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(folders.main(
                            ["remove-verify-pin", str(pin), str(os.getpid()), identity, "--phase", phase]), 2)
                self.assertEqual((pin / "canary").read_text(), "keep")
                self.assertTrue((retained / marker).is_file())

    def test_gate_suite_uses_the_checked_mount_for_allocation_and_cleanup(self) -> None:
        gate = self.root / "gate-mount"
        parent = gate / "suite-parent"
        parent.mkdir(parents=True)
        names = (folders.PublicationName(gate, parent),)
        request = folders.GateSuiteFolder("g-", folders.ExplicitBuildParent(parent))
        with (conf_fixture.host_account_home(self.root / "gate-home"),
              mock.patch.object(folders, "gate_module_mount", return_value=gate), ExitStack() as cleanup):
            with folders.host_publications(), folders.hold_publication_names(names, borrow=False):
                with self.assertRaises(folders.PublicationNameHeld), folders.independent_publications():
                    _ = cleanup.enter_context(folders.temporary_build_folder(request))
                self.assertEqual(list(parent.iterdir()), [])
            path = cleanup.enter_context(folders.temporary_build_folder(request))
            with folders.host_publications(), folders.hold_publication_names(names, borrow=False):
                with folders.independent_publications():
                    cleanup.close()
                self.assertTrue(path.is_dir())
            self.assertEqual(folders.build_folder_state(path), "free")

    def test_mac_linux_guest_gate_uses_the_host_prefix_with_a_private_home(self) -> None:
        from scripts.test_times import module_run

        home = self.root / "host-home"
        guest_home = self.root / "guest-home"
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        gate = self.root / "host-gate"
        parent = gate / "test-runs/example"
        parent.mkdir(parents=True)
        _ = write_config_fixture(config, f"roots.gate.mac-linux={gate}\n")
        external_config = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = shutil.copytree(config.parent, external_config, dirs_exist_ok=True)
        names = (folders.PublicationName(gate, parent),)
        info = parent.stat()
        requests = (
            folders.GateSuiteFolder("g-", folders.ExplicitBuildParent(parent)),
            folders.UniqueBuildFolder("gate-recovery-", folders.ExplicitBuildParent(parent)),
        )
        with (mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=str(home))),
              folders.mark_test_run_folder(self.root / "other-run"),
              mock.patch.dict(os.environ, {"HOME": str(home), "CONF_DIR": str(external_config),
                                          folders.GATE_MODULE_TEMP_DIR: ""}),
              folders.host_publications(),
              folders.hold_publication_names(names, borrow=False),
              folders.independent_publications(),
              mock.patch.dict(os.environ, {"HOME": str(guest_home)}),
              folders.verified_guest_removal_root(parent, (info.st_dev, info.st_ino)),
              folders.use_guest_publication_home(home)):
            for request in requests:
                with self.assertRaises(folders.PublicationNameHeld), folders.temporary_build_folder(request):
                    self.fail("the host gate prefix was free during guest allocation")
            with self.assertRaises(folders.PublicationNameHeld):
                folders.make_test_runs_parent(parent / "nested")
            with (self.assertRaises(folders.PublicationNameHeld),
                  module_run.runner_folder(module_run.GateModuleLease(parent), "m0001")):
                self.fail("the host gate prefix was free during module allocation")
        self.assertEqual(list(parent.iterdir()), [])

    def test_test_code_uses_its_fixture_state_under_a_guest_runner(self) -> None:
        runner_home = (self.root / "runner-home").resolve()
        fixture_home = (self.root / "fixture-home").resolve()
        gate = self.root / "gate"
        gate.mkdir()
        fixture = gate / "test-runs/fixture"
        roots = (gate,)
        gate_home = folder_publication.gate_publication_home
        state = folder_publication.publication_state
        token = gate_home.set(runner_home)
        self.addCleanup(gate_home.reset, token)
        info = gate.stat()
        guest_fields = {"GUEST_REMOVAL_ROOT", "GUEST_REMOVAL_IDENTITY", "MAC_LINUX_GUEST_HOME"}
        with (mock.patch.dict(os.environ, {"MAC_LINUX_GUEST_HOME": str(runner_home)}),
              conf_fixture.host_account_home(fixture_home), folders.host_publications(),
              folders.verified_guest_removal_root(gate, (info.st_dev, info.st_ino)),
              folders.use_gate_publication_root(gate)):
            with folders.without_guest_runner_state():
                self.assertTrue(state(roots).is_relative_to(fixture_home))
                # A test path below the runner's gate root uses the fixture roots of the test.
                self.assertIsNone(folders.gate_root_for(fixture))
                self.assertIs(folders.GuestRemovalRoot.from_environment(), folders.NoGuestRemovalRoot.UNSET)
                # A gate that the test starts does not inherit the runner state.
                self.assertEqual(guest_fields & os.environ.keys(), set())
            self.assertTrue(state(roots).is_relative_to(runner_home))
            self.assertEqual(folders.gate_root_for(fixture), gate)
            self.assertEqual(guest_fields & os.environ.keys(), guest_fields)
            self.assertEqual(os.environ["MAC_LINUX_GUEST_HOME"], str(runner_home))

    def test_gate_child_and_mover_use_the_same_lock_with_different_homes(self) -> None:
        gate = self.root / "gate"
        parent = gate / "suite-parent"
        parent.mkdir(parents=True)
        home = self.root / "child-home"
        home.mkdir()
        host_home = self.root / "host-home"
        host_home.mkdir()
        parent_config = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        child_config = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for config in (parent_config, child_config):
            _ = shutil.copytree(os.environ["CONF_DIR"], config, dirs_exist_ok=True)
        command = [
            sys.executable, "-c", """
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import sys
from scripts.lib import build_folders as folders, folder_publication

gate, parent, home = map(Path, sys.argv[1:])
with mock.patch.object(folder_publication.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))):
    with folders.use_gate_publication_root(gate):
        try:
            folders.make_test_runs_parent(parent / "nested")
        except folders.PublicationNameHeld:
            sys.exit(42)
""", str(gate), str(parent), str(host_home)]
        environment = {**os.environ, "HOME": str(home), "CONF_DIR": str(child_config)}
        for key in (folders.TEST_RUN_FOLDER_ENV, folders.GATE_MODULE_TEMP_DIR):
            _ = environment.pop(key, None)
        repository = Path(__file__).resolve().parents[2]
        with (mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=str(host_home))),
              folders.mark_test_run_folder(self.root / "other-run"),
              mock.patch.dict(os.environ, {folders.GATE_MODULE_TEMP_DIR: "", "CONF_DIR": str(parent_config)}),
              folders.authorized_removal_parent(parent, root=gate) as checked,
              folders.hold_removal_names(parent, checked, gate=gate)):
            result = subprocess.run(command, cwd=repository, env=environment, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse((parent / "nested").exists())
        result = subprocess.run(command, cwd=repository, env=environment, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_parent_that_another_run_makes_during_the_wait_is_used(self) -> None:
        parent = self.root / "output/test-runs"
        name = folder_publication.verify_publication_name(folders.PublicationName(self.root, parent))

        def lose_the_race(*_names: object, **_options: object) -> Never:
            parent.mkdir(parents=True)
            raise folders.PublicationNameHeld(name.key)

        with mock.patch.object(folders, "hold_publication_names", side_effect=lose_the_race):
            folders.make_test_runs_parent(parent)
        self.assertTrue(parent.is_dir())

    def test_host_gate_publication_uses_one_lock_with_command_environment(self) -> None:
        gate = self.root / "gate"
        gate.mkdir()
        host_home = self.root / "host-home"
        environment = {
            "HOME": str(self.root / "command-home"),
            "CONF_DIR": str(self.root / "command-config"),
            folders.TEST_RUN_FOLDER_ENV: str(self.root),
            folders.GATE_MODULE_TEMP_DIR: str(self.root),
            "GATE_FIXTURE_TMP": str(self.root),
        }
        names = (folders.PublicationName(gate, gate / "suite"),)
        state = host_home / ".local/state/build-publication"
        with (conf_fixture.host_account_home(host_home),
              folders.host_publications(), folders.hold_publication_names(names, borrow=False) as hold):
            locks = set(state.glob("*/prefixes/*.lock"))
            self.assertEqual(len(locks), 2, "one root lock and one name lock")
            for lock in locks:
                self.assertTrue(any(os.path.samestat(lock.stat(), os.fstat(fd)) for fd in hold.descriptors))
            with (mock.patch.dict(os.environ, environment), self.assertRaises(folders.PublicationNameHeld),
                  folders.hold_publication_names(names, borrow=False)):
                self.fail("the gate acquired a second lock for the same name")
        # The release removes the lock file that no process holds.
        self.assertEqual(list(state.glob("*/prefixes/*.lock")), [])

    def test_standalone_gate_respects_a_configured_root_on_disk(self) -> None:
        from scripts.test_times import module_run

        gate = self.root / "gate-on-disk"
        parent = gate / "test-runs/example"
        parent.mkdir(parents=True)
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(config, f"roots.gate={gate}\n")
        names = (folders.PublicationName(gate, parent),)
        request = folders.GateSuiteFolder("g-", folders.ExplicitBuildParent(parent))
        recovery = folders.UniqueBuildFolder("gate-recovery-", folders.ExplicitBuildParent(parent))
        with (mock.patch.dict(os.environ, {"HOME": str(self.root / "gate-home"),
                                           folders.GATE_MODULE_TEMP_DIR: str(self.root)}),
              conf_fixture.host_account_home(self.root / "gate-home"),
              folders.host_publications(), ExitStack() as cleanup):
            with folders.hold_publication_names(names, borrow=False), folders.independent_publications():
                with self.assertRaises(folders.PublicationNameHeld):
                    folders.make_test_runs_parent(parent / "nested")
                for allocation in (request, recovery):
                    with self.assertRaises(folders.PublicationNameHeld), folders.temporary_build_folder(allocation):
                        self.fail("the gate allocation did not check the host prefix")
                boundary = folders.gate_module_boundary(parent)
                self.assertEqual(boundary, gate)
                assert boundary is not None
                with (folders.use_gate_publication_root(boundary), self.assertRaises(folders.PublicationNameHeld),
                      module_run.runner_folder(module_run.GateModuleLease(parent), "m0001")):
                    self.fail("the gate module did not check the host prefix")
            self.assertEqual(list(parent.iterdir()), [])
            path = cleanup.enter_context(folders.temporary_build_folder(request))
            with folders.hold_publication_names(names, borrow=False), folders.independent_publications():
                cleanup.close()
                self.assertTrue(path.is_dir())
            self.assertTrue(folders.remove_build_folder(path))

    def test_prune_reserves_the_test_run_parent_before_the_legacy_claim(self) -> None:
        root = folders.build_root().resolve()
        copy = folders.copy_path("claude", "test-unit", 1)
        path = root / folders.TEST_RUNS_NAME / "claude/test-unit/1"
        path.mkdir(parents=True)
        parent = folders.CopyTestRunsParent(path, copy, "test-unit")
        with (folders.hold_publication_names(folders.path_change_names((path,)), borrow=False),
              folders.independent_publications(), mock.patch.object(folders, "build_folder_claim_lock") as claim):
            self.assertIs(folders.prune_test_runs_parents(parent), folders.TestRunsParentPrune.BUSY)
        claim.assert_not_called()
        self.assertTrue(path.is_dir())

    def test_temporary_cleanup_releases_the_maker_lock_before_prefix_contention(self) -> None:
        root = folders.build_root()
        parent = root / "ancestor"
        parent.mkdir(parents=True, exist_ok=True)
        request = folders.UniqueBuildFolder("release-", folders.ExplicitBuildParent(parent))
        with ExitStack() as cleanup:
            path = cleanup.enter_context(folders.temporary_build_folder(request))
            hold = folders.hold_removal_names
            checked: list[Path] = []

            @contextmanager
            def check_order(path: Path, parent: folders.AuthorizedRemovalParent,
                            *stages: Path, gate: Path | None = None) -> Generator[None]:
                self.assertEqual(folders.build_folder_state(path), "free")
                checked.append(path)
                with hold(path, parent, *stages, gate=gate):
                    yield

            with (folders.hold_publication_names((folders.PublicationName(root, parent),), borrow=False),
                  folders.independent_publications(), mock.patch.object(folders, "hold_removal_names", check_order)):
                cleanup.close()
            self.assertEqual(checked, [path])
            self.assertTrue(path.is_dir())
            self.assertEqual(folders.build_folder_state(path), "free")

    def test_temporary_cleanup_holds_source_and_stage_through_release(self) -> None:
        root = folders.build_root()
        root.mkdir(parents=True, exist_ok=True)
        request = folders.TestRunFolder(parent=folders.ExplicitBuildParent(root))
        stage = folders.removal_stage_path(root / "placeholder")
        with mock.patch.object(folders, "removal_stage_path", return_value=stage), ExitStack() as cleanup:
            path = cleanup.enter_context(folders.temporary_build_folder(request))
            names = folders.path_change_names((path, stage))
            self.assertEqual(len(names), 2)
            publish = cast(Callable[..., None], getattr(folders, "_publish_lease"))
            seen: list[str] = []

            def check_holds(event: str) -> None:
                for name in names:
                    with (self.assertRaises(folders.PublicationNameHeld),
                          folders.hold_publication_names((name,), borrow=False)):
                        self.fail(f"{name.path} was free during {event}")
                seen.append(event)

            def publish_release(path: Path, directory: int, fields: dict[str, object]) -> None:
                if fields.get("released"):
                    check_holds("release")
                publish(path, directory, fields)

            retire = folders.HeldFolderRemovalLease.retire_removal_metadata

            def retire_sidecars(lease: folders.HeldFolderRemovalLease, *args: object) -> None:
                check_holds("retire")
                retire(lease, cast(folders.AuthorizedRemovalParent, args[0]),
                       cast(dict[str, folders.SidecarIdentity], args[1]))

            # A user of the test run can allocate below the shared source name.
            child = folders.UniqueBuildFolder("child-", folders.ExplicitBuildParent(path))
            child_stage = path / stage.name
            with (mock.patch.object(folders, "removal_stage_path", return_value=child_stage),
                  folders.independent_publications(), folders.temporary_build_folder(child) as folder):
                self.assertTrue(folder.is_dir())
            self.assertFalse(folder.exists())
            with (mock.patch.object(folders, "_publish_lease", publish_release),
                  mock.patch.object(folders.HeldFolderRemovalLease, "retire_removal_metadata", retire_sidecars)):
                cleanup.close()
            self.assertIn("release", seen)
            self.assertIn("retire", seen)
            self.assertFalse(path.exists())

    def test_contended_test_run_release_retries_before_retaining_the_folder(self) -> None:
        root = folders.build_root()
        root.mkdir(parents=True, exist_ok=True)
        request = folders.TestRunFolder(parent=folders.ExplicitBuildParent(root))
        with folders.independent_publications(), ExitStack() as cleanup:
            path = cleanup.enter_context(folders.temporary_build_folder(request))
            child = path / "child"
            child.mkdir()
            publication = folders.hold_publication_names
            original = cast(Callable[..., None], getattr(folders, "_publish_lease"))
            state: list[str] = []

            def check_write(folder: Path, directory: int, record: dict[str, object]) -> None:
                if folder == path and record.get("released") is True:
                    state.append(folders.build_folder_state(path))
                    with (self.assertRaises(folders.PublicationNameHeld),
                          publication((folders.PublicationName(root, path),), borrow=False)):
                        self.fail("the released record has no prefix hold")
                original(folder, directory, record)

            # A child can hold its name while the test run publishes the release.
            with (publication((folders.PublicationName(root, child),), borrow=False),
                  mock.patch.object(folders, "_publish_lease", check_write)):
                cleanup.close()
            self.assertEqual(state, ["free"])
            self.assertTrue(path.is_dir())
            self.assertIs(folders.folder_lease_fields(path)["released"], True)


    def test_a_sandbox_root_uses_the_host_identity_that_the_launcher_saved(self) -> None:
        gate = self.root / "gate"
        parent = gate / "test-runs/example"
        parent.mkdir(parents=True)
        seen, bound = gate.stat(), parent.stat()
        host = folders.HostGateRoot(gate, (seen.st_dev + 1, 1))
        guest = folders.GuestRemovalRoot(parent, (seen.st_dev + 1, bound.st_ino), "bind", host)
        self.assertEqual(guest.publication_root_identity(gate, seen), host.identity)
        # The same file system inside and outside the sandbox keeps the identity that the suite sees.
        same = folders.GuestRemovalRoot(parent, (bound.st_dev, bound.st_ino), "bind", host)
        self.assertEqual(same.publication_root_identity(gate, seen), (seen.st_dev, seen.st_ino))
        self.assertEqual(guest.publication_root_identity(self.root, self.root.stat()),
                         (self.root.stat().st_dev, self.root.stat().st_ino))
        with mock.patch.dict(os.environ, guest.environment()):
            self.assertEqual(folders.GuestRemovalRoot.from_environment(), guest)
        self.assertEqual(folders.HostGateRoot.parse(folders.HostGateRoot(Path("/a:b"), (3, 4)).text()),
                         folders.HostGateRoot(Path("/a:b"), (3, 4)))

    def test_a_build_root_inside_the_guest_root_supports_claims_and_removal(self) -> None:
        build = self.root / "build"
        copy = build / "repo/unit/1"
        copy.mkdir(parents=True)
        info = self.root.stat()
        with (folders.verified_guest_removal_root(self.root, (info.st_dev, info.st_ino)),
              folders.use_build_root(build),
              folders.authorized_removal_parent(copy) as parent):
            with folders.build_folder_claim_lock(copy, build, exclusive=False) as claim:
                self.assertIsNotNone(claim)
                with (self.assertRaisesRegex(folders.BuildFolderClaimHeld, "the build folder claim lock is held"),
                      folders.build_folder_claim_lock(copy, build, exclusive=True, checked_parent=parent)):
                    self.fail("The exclusive claim was accepted while the shared claim was held.")
                self.assertTrue(copy.is_dir())
            with folders.build_folder_claim_lock(copy, build, exclusive=True, checked_parent=parent) as claim:
                self.assertIsNotNone(claim)
                self.assertTrue(folders.remove_build_folder(copy, parent=parent, wait=False))
        self.assertFalse(copy.exists())

    def test_a_guest_path_outside_the_build_root_checks_the_guest_identity(self) -> None:
        guest = self.root / "guest"
        build, candidate = guest / "build", guest / "candidate"
        build.mkdir(parents=True)
        candidate.mkdir()
        info = guest.stat()
        with (folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
              folders.use_build_root(build)):
            with folders.authorized_removal_parent(candidate) as parent:
                self.assertEqual(parent.root, guest)
            _ = guest.rename(self.root / "former-guest")
            candidate.mkdir(parents=True)
            with self.assertRaisesRegex(folders.RemovalTreeChanged, "the guest gate parent changed"):
                with folders.authorized_removal_parent(candidate):
                    self.fail("The changed guest root was accepted.")
        self.assertTrue(candidate.is_dir())

    def test_a_build_root_inside_the_guest_root_checks_the_guest_identity(self) -> None:
        guest = self.root / "guest"
        build = guest / "build"
        candidate = build / "candidate"
        candidate.mkdir(parents=True)
        info = guest.stat()
        with (folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
              folders.use_build_root(build)):
            _ = guest.rename(self.root / "former-guest")
            candidate.mkdir(parents=True)
            with self.assertRaisesRegex(folders.RemovalTreeChanged, "the guest gate parent changed"):
                with folders.authorized_removal_parent(candidate):
                    self.fail("The changed guest root was accepted.")
        self.assertTrue(candidate.is_dir())

    def test_a_build_root_inside_the_guest_root_refuses_an_intermediate_mount(self) -> None:
        guest = self.root / "guest"
        mounted = guest / "mount"
        build = mounted / "build"
        candidate = build / "candidate"
        candidate.mkdir(parents=True)
        info = guest.stat()
        identity = mounted.stat()
        mount_id = removal_guard.mount_id

        def changed_mount(descriptor: int) -> str:
            return "nested mount" if os.path.samestat(identity, os.fstat(descriptor)) else mount_id(descriptor)

        with (folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
              folders.use_build_root(build),
              mock.patch.object(removal_guard, "mount_id", side_effect=changed_mount),
              mock.patch.object(folder_publication, "mac_mount_points", return_value={Path("/"), mounted})):
            with self.assertRaisesRegex(folders.RemovalTreeChanged, "the removal crosses a mount"):
                with folders.authorized_removal_parent(candidate):
                    self.fail("The intermediate mount was accepted.")
        self.assertTrue(candidate.is_dir())

    def test_refuses_a_directory_that_contains_the_configured_build_root(self) -> None:
        ancestor = self.root / "ancestor"
        build = ancestor / "build"
        build.mkdir(parents=True)
        canary = build / "canary"
        _ = canary.write_text("keep")
        with folders.use_build_root(build):
            self.assertFalse(folders.remove_build_folder(ancestor))
        self.assertEqual(canary.read_text(), "keep")

    def test_keeps_a_build_root_moved_under_the_candidate_after_open(self) -> None:
        build = self.root / "build"
        build.mkdir()
        candidate = self.root / "candidate"
        candidate.mkdir()
        _ = (build / "canary").write_text("keep")
        with folders.use_build_root(build), folders.authorized_removal_parent(candidate) as parent:
            moved = build.rename(candidate / "build")
            self.assertFalse(folders.remove_build_folder(candidate, parent=parent))
        self.assertEqual((moved / "canary").read_text(), "keep")

    @unittest.skipUnless(sys.platform == "linux", "Linux identifies same-device mounts by mount ID.")
    def test_nested_removal_authority_preserves_the_outer_mount_checks(self) -> None:
        candidate = self.root / "candidate"
        other = self.root / "other"
        candidate.mkdir()
        other.mkdir()
        canary = candidate / "canary"
        mount = candidate / "mounted"
        _ = canary.write_text("keep")
        mount.touch()
        identity = mount.stat()
        mount_id = removal_guard.mount_id

        def mounted(descriptor: int) -> str:
            return "nested mount" if os.path.samestat(identity, os.fstat(descriptor)) else mount_id(descriptor)

        with (mock.patch.object(folder_publication, "linux_mount_points", return_value={Path("/"), mount}),
              mock.patch.object(removal_guard, "mount_id", side_effect=mounted),
              folders.authorized_removal_parent(candidate) as outer,
              folders.authorized_removal_parent(other)):
            self.assertFalse(folders.remove_build_folder(candidate, parent=outer))
        self.assertEqual(canary.read_text(), "keep")

    @unittest.skipUnless(sys.platform == "linux", "Linux can skip mount probes for regular entries.")
    def test_a_sibling_mount_does_not_add_probes_inside_the_target(self) -> None:
        candidate = self.root / "candidate"
        candidate.mkdir()
        leaf = candidate / "leaf"
        leaf.touch()
        sibling = self.root / "sibling"
        sibling.touch()
        identity = leaf.stat()
        mount_id = removal_guard.mount_id

        def mounted(descriptor: int) -> str:
            self.assertFalse(os.path.samestat(identity, os.fstat(descriptor)))
            return mount_id(descriptor)

        with (mock.patch.object(folder_publication, "linux_mount_points", return_value={Path("/"), sibling}),
              mock.patch.object(removal_guard, "mount_id", side_effect=mounted)):
            self.assertTrue(folders.remove_build_folder(candidate))
        self.assertTrue(sibling.is_file())

    def test_numbered_keep_uses_the_checked_layout_after_a_parent_link_swap(self) -> None:
        build = self.root / "build"
        copy = build / "repo/unit/1"
        copy.mkdir(parents=True)
        marker = folders.copy_keep_file(copy)
        _ = marker.write_text("keep")
        moved = copy.parent.with_name("moved")
        outside = self.root / "outside"
        outside.mkdir()
        with folders.use_build_root(build), folders.authorized_removal_parent(copy) as parent:
            _ = copy.parent.rename(moved)
            copy.parent.symlink_to(outside, target_is_directory=True)
            self.assertFalse(folders.remove_build_folder(copy, parent=parent))
        self.assertEqual((moved / marker.name).read_text(), "keep")
        self.assertTrue((moved / copy.name).is_dir())

    @unittest.skipUnless(sys.platform == "linux", "Linux identifies the mount through the descriptor.")
    def test_owner_evidence_refuses_a_mount_on_the_open_lease_record(self) -> None:
        folder = self.root / "leased"
        folder.mkdir()
        sidecar = folders.lease_path(folder)
        _ = sidecar.write_text('{"pid": 1, "released": true}')
        identity = sidecar.stat()
        observed: list[int] = []
        mount_id = removal_guard.mount_id

        def mounted(descriptor: int) -> str:
            if os.path.samestat(identity, os.fstat(descriptor)):
                observed.append(descriptor)
                return "different mount"
            return mount_id(descriptor)

        with folders.folder_removal_lease(folder, create=True, authorize_removal=True) as lease:
            assert isinstance(lease, folders.AuthorizedFolderRemovalLease)
            reservation = lease.reservation
            assert isinstance(reservation, folders.HeldFolderRemovalLease)
            with mock.patch.object(removal_guard, "mount_id", side_effect=mounted):
                self.assertIs(reservation.owner_state(allow_released=True), folders.LeaseOwnerState.UNKNOWN)
        self.assertEqual(len(observed), 1)

    @unittest.skipUnless(sys.platform == "linux", "Linux reads the mount ID from fdinfo.")
    def test_missing_mount_reader_refuses_removal(self) -> None:
        folder = self.root / "kept"
        folder.mkdir()
        with mock.patch.object(removal_guard, "mount_id", side_effect=FileNotFoundError("fdinfo")):
            self.assertFalse(folders.remove_build_folder(folder))
        self.assertTrue(folder.is_dir())

    def editable_source(self) -> tuple[Path, str, Path]:
        source = self.root / "source"
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True, capture_output=True)
        _ = (source / "source.txt").write_text("committed source\n")
        tip = commit_repository(source, "source")
        bare = self.root / "origin.git"
        _ = subprocess.run(["git", "clone", "--bare", str(source), str(bare)], check=True, capture_output=True)
        return source, tip, bare

    def test_editable_worktrees_keep_new_and_existing_branches(self) -> None:
        source, tip, bare = self.editable_source()
        del bare
        for cli in (False, True):
            for new in (False, True):
                with self.subTest(cli=cli, new=new):
                    branch = f"review-{cli}-{new}"
                    path = self.root / f"editable path {branch}"
                    if not new:
                        _ = subprocess.run(["git", "-C", str(source), "branch", branch, tip], check=True)
                    if cli:
                        flags = (["--new-branch", branch, "--start-point", tip] if new
                                 else ["--existing-branch", branch])
                        result = self.command("editable-repository", "--path", str(path), "--source", str(source), *flags)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), str(path))
                    else:
                        selection = folders.NewWorktreeBranch(branch, tip) if new else folders.ExistingWorktreeBranch(branch)
                        self.assertEqual(folders.create_build_folder(folders.LinkedEditableRepository(path, source, selection)), path)
                    self.assertEqual(subprocess.check_output(["git", "-C", str(path), "branch", "--show-current"], text=True).strip(), branch)
                    self.assertEqual(subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip(), tip)
                    self.assertEqual((path / "source.txt").read_text(), "committed source\n")
                    self.assertEqual(folders.build_folder_state(path), "free")

    def test_detached_editable_worktree_registers_the_requested_commit_and_lock(self) -> None:
        source, tip, _ = self.editable_source()
        _ = (source / "source.txt").write_text("later source\n")
        _ = commit_repository(source, "later")
        path = self.root / "detached gate"
        reason = "checkpoint-gate:fixture"
        request = folders.LinkedEditableRepository(path, source, folders.DetachedWorktreeCommit(tip, reason))

        self.assertEqual(folders.create_build_folder(request), path)

        registered = subprocess.check_output(["git", "-C", str(source), "worktree", "list", "--porcelain"], text=True)
        self.assertIn(f"worktree {path}\nHEAD {tip}\ndetached\nlocked {reason}\n", registered)
        self.assertEqual((path / "source.txt").read_text(), "committed source\n")

    def test_remote_editable_clones_keep_the_ref_and_depth(self) -> None:
        source, tip, bare = self.editable_source()
        _ = (source / "source.txt").write_text("later source\n")
        _ = commit_repository(source, "later")
        _ = subprocess.run(["git", "-C", str(source), "push", str(bare), "main"], check=True, capture_output=True)
        for cli in (False, True):
            with self.subTest(cli=cli):
                path = self.root / f"clone {cli}"
                if cli:
                    result = self.command("editable-repository", "--path", str(path), "--url", bare.as_uri(),
                                          "--ref", "main", "--depth", "1")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(path))
                else:
                    _ = folders.create_build_folder(folders.RemoteEditableRepository(path, bare.as_uri(), "main", 1))
                self.assertEqual((path / "source.txt").read_text(), "later source\n")
                self.assertEqual(subprocess.check_output(["git", "-C", str(path), "rev-list", "--count", "HEAD"], text=True).strip(), "1")
                self.assertNotEqual(subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip(), tip)
                self.assertEqual(folders.build_folder_state(path), "free")

    @unittest.skipUnless(hasattr(os, "fork"), "fork is unavailable")
    def test_editable_git_children_do_not_inherit_the_lease(self) -> None:
        from scripts.lib.process_group import fixture_process_lifeline

        source, tip, bare = self.editable_source()
        real_git = shutil.which("git")
        assert real_git is not None
        commands = self.root / "commands"
        commands.mkdir()
        fake_git = commands / "git"
        _ = fake_git.write_text(f"#!{sys.executable}\n" + """import os, pathlib, sys
arguments = sys.argv[1:]
if arguments[:1] == ['clone'] or arguments[2:4] == ['worktree', 'add']:
    child = os.fork()
    if child == 0:
        sink = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(sink, descriptor)
        os.close(sink)
        with open(os.environ['EDITABLE_GIT_LIFELINE'], 'rb') as control:
            control.read(1)
        os._exit(0)
    pathlib.Path(os.environ['EDITABLE_GIT_CHILD_PID']).write_text(str(child))
os.execv(os.environ['EDITABLE_REAL_GIT'], [os.environ['EDITABLE_REAL_GIT'], *arguments])
""")
        fake_git.chmod(0o755)
        for remote in (False, True):
            with self.subTest(remote=remote):
                path = self.root / f"editable-child-{remote}"
                pid_file = self.root / f"git-child-{remote}.pid"
                lifeline = self.root / f"git-child-{remote}.fifo"
                request: folders.EditableRepositoryRequest = (
                    folders.RemoteEditableRepository(path, bare.as_uri(), "main", 1) if remote else
                    folders.LinkedEditableRepository(path, source, folders.NewWorktreeBranch("child-lease", tip)))
                with fixture_process_lifeline(lifeline):
                    with mock.patch.dict(os.environ, {
                        "PATH": str(commands) + os.pathsep + os.environ["PATH"],
                        "EDITABLE_REAL_GIT": real_git, "EDITABLE_GIT_CHILD_PID": str(pid_file),
                        "EDITABLE_GIT_LIFELINE": str(lifeline),
                    }):
                        self.assertEqual(folders.create_build_folder(request), path)
                    self.assertTrue(pid_file.is_file())
                    os.kill(int(pid_file.read_text()), 0)
                    self.assertEqual((path / "source.txt").read_text(), "committed source\n")
                    self.assertEqual(folders.build_folder_state(path), "free")

    def test_editable_repository_releases_the_lease_while_its_creator_is_alive(self) -> None:
        source, tip, _ = self.editable_source()
        path = self.root / "editable"
        request = folders.LinkedEditableRepository(path, source, folders.NewWorktreeBranch("editable", tip))
        self.assertEqual(folders.create_build_folder(request), path)

        fields = folders.gate_folder_lease_fields(path, path.parent)
        self.assertEqual(fields["pid"], os.getpid())
        self.assertIs(fields["released"], True)
        with folders.hold_move_name(path, self.root) as lease:
            assert isinstance(lease, folders.HeldFolderRemovalLease)
            self.assertIs(lease.owner_state(), folders.LeaseOwnerState.ACTIVE)
            self.assertIs(lease.owner_state(allow_released=True), folders.LeaseOwnerState.ENDED)
            self.assertEqual(set(lease.idle_sidecars()), {path.name + ".lease.json", path.name + ".lock"})

    def test_new_worktree_request_keeps_a_branch_created_by_another_request(self) -> None:
        source, tip, _ = self.editable_source()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        for scenario in ("before", "during"):
            with self.subTest(scenario=scenario):
                branch = f"other-request-{scenario}"
                path = self.root / branch
                if scenario == "before":
                    _ = run(["git", "-C", str(source), "branch", "--", branch, tip], check=True)
                injected: list[str] = []

                def create_other_branch(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    creates_branch = command[:4] == ["git", "-C", str(source), "branch"]
                    adds_worktree = command[:5] == ["git", "-C", str(source), "worktree", "add"]
                    if scenario == "during" and not injected and (creates_branch or adds_worktree):
                        _ = run(["git", "-C", str(source), "branch", "--", branch, tip], check=True)
                        injected.append(branch)
                    return run(command, **options)

                request = folders.LinkedEditableRepository(path, source, folders.NewWorktreeBranch(branch, tip))
                with mock.patch.object(subprocess, "run", side_effect=create_other_branch):
                    with self.assertRaisesRegex(OSError, branch):
                        _ = folders.create_build_folder(request)
                if scenario == "during":
                    self.assertEqual(injected, [branch])
                self.assertTrue(path.is_dir())
                self.assertEqual(list(path.iterdir()), [])
                self.assertEqual(folders.build_folder_state(path), "free")
                self.assertEqual(subprocess.check_output(["git", "-C", str(source), "rev-parse", "--verify",
                                                         f"refs/heads/{branch}"], text=True).strip(), tip)

    def test_editable_creation_refuses_an_occupied_checkout_without_changes(self) -> None:
        source, tip, bare = self.editable_source()
        _ = (source / "source.txt").write_text("keep edits\n")
        _ = (source / "untracked.txt").write_text("keep untracked work\n")
        before = subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"])
        requests: tuple[folders.EditableRepositoryRequest, ...] = (
            folders.LinkedEditableRepository(source, source, folders.NewWorktreeBranch("refused", tip)),
            folders.RemoteEditableRepository(source, bare.as_uri(), "main", 1),
        )
        for request in requests:
            with self.subTest(request=type(request).__name__):
                with self.assertRaisesRegex(FileExistsError, "occupied"):
                    _ = folders.create_build_folder(request)
                self.assertEqual(subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"]), before)
                self.assertEqual((source / "source.txt").read_text(), "keep edits\n")
                self.assertEqual((source / "untracked.txt").read_text(), "keep untracked work\n")
                self.assertEqual(folders.build_folder_state(source), "free")

    def test_failed_editable_clone_can_retry_and_the_linked_checkout_is_retained(self) -> None:
        source, tip, bare = self.editable_source()
        for remote in (False, True):
            with self.subTest(remote=remote):
                path = self.root / f"failed {remote}"
                failed: folders.EditableRepositoryRequest = (
                    folders.RemoteEditableRepository(path, bare.as_uri(), "missing-ref", 1) if remote else
                    folders.LinkedEditableRepository(path, source, folders.NewWorktreeBranch("retry", "missing-ref")))
                with self.assertRaisesRegex(OSError, str(path)) as caught:
                    _ = folders.create_build_folder(failed)
                self.assertIn("missing-ref", str(caught.exception))
                self.assertEqual(path.exists(), not remote)
                self.assertEqual(folders.build_folder_state(path), "free")
                if not remote:
                    self.assertEqual(list(path.iterdir()), [])
                    path = self.root / "linked-retry"
                retry: folders.EditableRepositoryRequest = (
                    folders.RemoteEditableRepository(path, bare.as_uri(), "main", 1) if remote else
                    folders.LinkedEditableRepository(path, source, folders.NewWorktreeBranch("retry", tip)))
                _ = folders.create_build_folder(retry)
                self.assertEqual((path / "source.txt").read_text(), "committed source\n")
                self.assertEqual(folders.build_folder_state(path), "free")

        template = self.root / "template"
        hook = template / "hooks/post-checkout"
        hook.parent.mkdir(parents=True)
        _ = hook.write_text("#!/bin/sh\nprintf 'interrupted checkout work' > recovery.txt\nexit 1\n")
        hook.chmod(0o755)
        path = self.root / "interrupted-clone"
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "init.templateDir",
                                          "GIT_CONFIG_VALUE_0": str(template)}):
            with self.assertRaisesRegex(OSError, str(path)):
                _ = folders.create_build_folder(folders.RemoteEditableRepository(path, bare.as_uri(), "main", 1))
        self.assertFalse(path.exists())
        self.assertEqual(folders.build_folder_state(path), "free")
        recovery = path.with_name(path.name + "-rescues.git")
        self.assertFalse(recovery.exists())
        self.assertFalse(recovery.with_name(recovery.name + ".lock").exists())
        self.assertFalse(recovery.with_name(recovery.name + ".lease.json").exists())

    def test_failed_worktree_creation_retains_the_path_and_branch(self) -> None:
        source, tip, _ = self.editable_source()
        _ = (source / "source.txt").write_text("later source\n")
        later = commit_repository(source, "later")
        hook = source / ".git/hooks/post-checkout"
        for scenario in ("new", "existing", "occupied-branch", "moved"):
            with self.subTest(scenario=scenario):
                branch = f"retry-{scenario}"
                path = self.root / branch
                if scenario in ("existing", "occupied-branch"):
                    _ = subprocess.run(["git", "-C", str(source), "branch", branch, tip], check=True)
                move = f"git update-ref refs/heads/{branch} {later}\n" if scenario == "moved" else ""
                _ = hook.write_text("#!/bin/sh\n" + move + "printf 'checkout failed' >&2\nexit 1\n")
                hook.chmod(0o755)
                selection = (folders.ExistingWorktreeBranch(branch) if scenario == "existing"
                             else folders.NewWorktreeBranch(branch, tip))
                request = folders.LinkedEditableRepository(path, source, selection)
                with self.assertRaisesRegex(OSError, str(path)):
                    _ = folders.create_build_folder(request)
                self.assertTrue(path.is_dir())
                self.assertEqual(folders.build_folder_state(path), "free")
                trees = subprocess.check_output(["git", "-C", str(source), "worktree", "list", "--porcelain"], text=True)
                self.assertEqual(str(path) in trees, scenario != "occupied-branch")
                actual = subprocess.check_output(
                    ["git", "-C", str(source), "rev-parse", "--verify", f"refs/heads/{branch}"], text=True)
                self.assertEqual(actual.strip(), later if scenario == "moved" else tip)

    def test_failed_clone_without_head_removes_its_folder_and_preserves_the_git_error(self) -> None:
        _, _, bare = self.editable_source()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                path = self.root / f"incomplete-clone-{timeout}"
                failure = (subprocess.TimeoutExpired(["git", "clone"], 1, stderr=b"clone interrupted") if timeout else
                           subprocess.CalledProcessError(1, ["git", "clone"], stderr="clone interrupted"))

                def interrupt(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                    if command[:2] == ["git", "clone"]:
                        _ = run(["git", "init", "-q", str(path)], check=True, capture_output=True, text=True)
                        raise failure
                    return run(command, **options)

                request = folders.RemoteEditableRepository(path, bare.as_uri(), "main", 1)
                with mock.patch.object(subprocess, "run", side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, "clone interrupted") as caught:
                        _ = folders.create_build_folder(request)
                self.assertIs(caught.exception.__cause__, failure)
                self.assertIn(str(path), str(caught.exception))
                self.assertFalse(path.exists())
                self.assertFalse(path.with_name(path.name + ".lock").exists())
                self.assertFalse(path.with_name(path.name + ".lease.json").exists())
                self.assertFalse(path.with_name(path.name + "-rescues.git").exists())
                self.assertEqual(folders.create_build_folder(request), path)

    def test_existing_worktree_branch_rejects_commits_tags_and_missing_names_before_allocation(self) -> None:
        source, tip, _ = self.editable_source()
        _ = subprocess.run(["git", "-C", str(source), "tag", "saved", tip], check=True)
        for name in (tip, "saved", "missing"):
            for cli in (False, True):
                with self.subTest(name=name, cli=cli):
                    path = self.root / f"refused-{name}-{cli}"
                    if cli:
                        result = self.command("editable-repository", "--path", str(path), "--source", str(source),
                                              "--existing-branch", name)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(name, result.stderr)
                    else:
                        request = folders.LinkedEditableRepository(path, source, folders.ExistingWorktreeBranch(name))
                        with self.assertRaisesRegex(ValueError, name):
                            _ = folders.create_build_folder(request)
                    self.assertFalse(path.exists())
                    self.assertFalse(path.with_name(path.name + ".lock").exists())
                    self.assertFalse(path.with_name(path.name + ".lease.json").exists())

    def test_configured_scratch_root_reads_a_changed_file_at_use(self) -> None:
        settings = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        lines = settings.read_text(encoding="utf-8").splitlines()

        def configure(root: Path) -> None:
            text = "\n".join(f"roots.scratch={root}" if line.startswith("roots.scratch=") else line for line in lines)
            _ = settings.write_text(text + "\n", encoding="utf-8")

        with mock.patch.dict(os.environ):
            del os.environ[copy_record.ROOT_ENV]
            configure(self.root / "first")
            self.assertEqual(copy_record.root(), self.root / "first")
            self.assertEqual(copy_record.root(), self.root / "first")
            configure(self.root / "second-root")
            self.assertEqual(copy_record.root(), self.root / "second-root")

    def test_cli_remove_cleans_free_records_and_keeps_a_held_folder(self) -> None:
        allocated = self.command("unique", "--prefix", "remove-cli-")
        self.assertEqual(allocated.returncode, 0, allocated.stderr)
        path = Path(allocated.stdout.strip())
        _ = (path / "output").write_text("temporary output")
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = self.command("remove", str(path))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(path.exists())
                self.assertFalse(path.with_name(path.name + ".lease.json").exists())
                self.assertFalse(path.with_name(path.name + ".lock").exists())
        held = folders.create_build_folder(folders.UniqueBuildFolder("held-remove-cli-"))
        self.addCleanup(_release_folder, held)
        _ = (held / "output").write_text("held output")
        result = self.command("remove", str(held))
        self.assertEqual((result.returncode, result.stderr), (1, f"build folders: {held}: the folder lock is held\n"))
        self.assertEqual((held / "output").read_text(), "held output")
        self.assertTrue(held.with_name(held.name + ".lease.json").is_file())
        self.assertTrue(held.with_name(held.name + ".lock").is_file())
        _release_folder(held)
        result = self.command("remove", str(held))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(held.exists())
        self.assertFalse(held.with_name(held.name + ".lease.json").exists())
        self.assertFalse(held.with_name(held.name + ".lock").exists())
        local = folders.create_build_folder(folders.UniqueBuildFolder("local-remove-cli-"))
        self.addCleanup(_release_folder, local)
        self.assertEqual(folders.main(["remove", str(local)]), 0)
        self.assertFalse(local.exists())
        self.assertFalse(local.with_name(local.name + ".lease.json").exists())
        self.assertFalse(local.with_name(local.name + ".lock").exists())
        with self.assertRaises(StopIteration):
            _ = folders.build_folder_lock_fd(local)

    def assert_cli_keeps_numbered_copy(self, *, dirty: bool) -> None:
        from scripts.lib import build_copies

        source, tip, bare = self.editable_source()
        _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", str(bare)],
                           check=True, capture_output=True)
        with build_copies.take_copy(source, tip, showrunner="tools", unit="proof",
                                    work="test", purpose="test CLI removal") as copy:
            path = copy.path
        self.assertEqual(folders.build_folder_state(path), "free")
        self.assertIsInstance(folders.numbered_copy_record(path), folders.NumberedCopySource)

        nested = path / "work" / "draft"
        targets = [path]
        if dirty:
            nested.mkdir(parents=True)
            _ = (nested / "draft.txt").write_text("Uncommitted work.\n")
            targets.append(nested)

        def git_status() -> str:
            return subprocess.check_output(["git", "-C", str(path), "status", "--porcelain"], text=True)

        before = git_status()
        self.assertEqual(bool(before), dirty, before)
        removal = f"Use copies.py remove --copy {shlex.quote(str(path))} for a numbered build copy."
        for target in targets:
            with self.subTest(target=target):
                result = self.command("remove", str(target))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, f"build folders: {target}: {removal}\n")
                self.assertTrue(target.is_dir())
                self.assertEqual(git_status(), before)
        if dirty:
            self.assertEqual((nested / "draft.txt").read_text(), "Uncommitted work.\n")

    def test_cli_remove_keeps_a_numbered_copy_with_uncommitted_work(self) -> None:
        self.assert_cli_keeps_numbered_copy(dirty=True)

    def test_cli_remove_keeps_a_clean_numbered_copy(self) -> None:
        self.assert_cli_keeps_numbered_copy(dirty=False)

    def test_cli_call_releases_the_locks_it_took_and_keeps_the_callers(self) -> None:
        kept = folders.create_build_folder(folders.UniqueBuildFolder("kept-cli-"))
        self.addCleanup(_release_folder, kept)
        locks = cast(dict[int, Path], getattr(folders, "_locks"))
        before = dict(locks)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(folders.main(["unique", "--prefix", "main-cli-"]), 0)
        created = Path(output.getvalue().strip())
        self.assertTrue(created.is_dir())
        self.assertEqual(locks, before)
        self.assertEqual(folders.build_folder_state(created), "free")
        self.assertEqual(folders.build_folder_state(kept), "held")
        self.assertEqual(folders.main(["remove", str(created)]), 0)
        self.assertFalse(created.exists())

    def test_mkdir_collision_preserves_the_other_creators_folder(self) -> None:
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=1,
                                       repository="repo", owner="unit", purpose="race", suffix="fixed")
        path = folders.build_folder_path(spec)
        mkdir = os.mkdir

        def collision(name: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            mkdir(name, mode, dir_fd=dir_fd)
            if name == path.name:
                _ = (path / "keep").write_text("another creator")
                raise FileExistsError(name)

        with mock.patch.object(os, "mkdir", side_effect=collision):
            with self.assertRaises(FileExistsError):
                _ = folders.create_build_folder(spec)
        self.assertEqual((path / "keep").read_text(), "another creator")
        self.assertTrue(path.with_name(path.name + ".lock").is_file())
        self.assertEqual(json.loads(path.with_name(path.name + ".lease.json").read_text())["purpose"], "race")
        self.assertEqual(folders.build_folder_state(path), "free")

    def test_stable_lease_stays_complete_when_publication_stops(self) -> None:
        request = folders.StableOwnerFolder("lease-owner", folders.ExplicitBuildParent(self.root))
        path = folders.create_build_folder(request)
        self.addCleanup(_release_folder, path)
        lease = path.with_name(path.name + ".lease.json")
        before = lease.read_text()
        for target in ("json.dumps", "os.replace"):
            with self.subTest(target=target):
                with mock.patch(target, side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        _ = folders.create_build_folder(request)
                self.assertEqual(lease.read_text(), before)
                self.assertEqual(set(self.root.iterdir()), {path, lease, path.with_name(path.name + ".lock")})
        self.assertTrue(path.is_dir())
        self.assertTrue(path.with_name(path.name + ".lock").is_file())
        self.assertEqual(lease.read_text(), before)
        self.assertEqual(json.loads(lease.read_text())["pid"], os.getpid())
        self.assertEqual(folders.build_folder_state(path), "held")

    def test_gate_suite_lease_records_the_owner_and_directory_identity(self) -> None:
        samestat = os.path.samestat
        checked: list[Path] = []

        def check_order(created: os.stat_result, current: os.stat_result) -> bool:
            if stat.S_ISDIR(current.st_mode):
                for entry in self.root.glob("g-*"):
                    if samestat(current, entry.stat()):
                        read_owner.assert_any_call(os.getpid())
                        checked.append(entry)
            return samestat(created, current)

        with (mock.patch("scripts.lib.process_start.process_start", wraps=process_start) as read_owner,
              mock.patch.object(os.path, "samestat", side_effect=check_order)):
            request = folders.GateSuiteFolder("g-", folders.ExplicitBuildParent(self.root))
            with folders.temporary_build_folder(request) as path:
                self.assertIn(path, checked)
                status = path.stat()
                start = process_start(os.getpid())
                assert isinstance(start, Started)
                lease = folders.lease_path(path)
                fields = cast(dict[str, object], json.loads(lease.read_text()))
                self.assertEqual(fields["pid"], os.getpid())
                self.assertEqual(fields["process_start"], start.start)
                if sys.platform == "darwin":
                    self.assertNotIn("boot_id", fields)
                else:
                    self.assertEqual(fields["boot_id"], boot_identity())
                self.assertEqual(fields["device"], status.st_dev)
                self.assertEqual(fields["inode"], status.st_ino)
        self.assertFalse(path.exists())
        self.assertFalse(lease.exists())

    def test_legacy_lease_keeps_its_pid_based_owner_state(self) -> None:
        request = folders.UniqueBuildFolder("old-gate-", folders.ExplicitBuildParent(self.root))
        path = folders.create_build_folder(request)
        _release_folder(path)
        fields = cast(dict[str, object], json.loads(folders.lease_path(path).read_text()))
        self.assertTrue({"process_start", "boot_id", "device", "inode"}.isdisjoint(fields))
        with folders.folder_removal_lease(path, wait=False) as lease:
            assert isinstance(lease, folders.HeldFolderRemovalLease)
            self.assertIs(lease.owner_state(), folders.LeaseOwnerState.ACTIVE)
            with mock.patch.object(os, "kill", side_effect=ProcessLookupError) as kill:
                self.assertIs(lease.owner_state(), folders.LeaseOwnerState.ENDED)
                kill.assert_called_once_with(os.getpid(), 0)

    def test_tool_lock_files_do_not_keep_a_temporary_folder(self) -> None:
        with folders.temporary_build_folder(folders.UniqueBuildFolder("rust-project-")) as path:
            cargo = path / "Cargo.lock"
            _ = cargo.write_text("version = 4\n")
            cargo.chmod(0o400)
            lock = self.enterContext(cargo.open("rb"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            git = path / ".git"
            git.mkdir()
            _ = (git / "index.lock").write_text("tool lock")
            _ = (git / "orphan.lease.json").write_text("unpaired record")
        self.assertFalse(path.exists())
        self.assertFalse(path.with_name(path.name + ".lock").exists())
        self.assertFalse(path.with_name(path.name + ".lease.json").exists())

    def test_a_cargo_directory_does_not_turn_cargo_lock_into_a_lease(self) -> None:
        path = folders.create_build_folder(folders.UniqueBuildFolder("rust-project-"))
        _release_folder(path)
        (path / "Cargo").mkdir()
        cargo_lock = path / "Cargo.lock"
        _ = cargo_lock.write_text("version = 4\n")
        cargo_lock.chmod(0o400)

        with cargo_lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(folders.remove_build_folder(path, wait=False))

        self.assertFalse(path.exists())

    def test_outer_cleanup_removes_a_free_nested_record(self) -> None:
        with folders.temporary_build_folder(folders.UniqueBuildFolder("outer-free-")) as outer:
            inner = folders.create_build_folder(folders.UniqueBuildFolder(
                "inner-free-", folders.ExplicitBuildParent(outer)))
            _ = (inner / "output").write_text("temporary output")
            _release_folder(inner)
            self.assertEqual(folders.build_folder_state(inner), "free")
            self.assertTrue(inner.with_name(inner.name + ".lock").is_file())
            self.assertTrue(inner.with_name(inner.name + ".lease.json").is_file())
        for path in (outer, inner):
            self.assertFalse(path.exists())
            self.assertFalse(path.with_name(path.name + ".lock").exists())
            self.assertFalse(path.with_name(path.name + ".lease.json").exists())

    def test_cancelled_collision_keeps_another_requests_reused_descriptor(self) -> None:
        registry: dict[int, Path] = {}
        collision = self.root / "collision"
        collision.mkdir()
        closed: list[int] = []
        open_lock = build_folder_lock.open_lock

        def remember(path: Path, directory: int, *, create: bool) -> int:
            descriptor = open_lock(path, directory, create=create)
            closed.append(descriptor)
            return descriptor

        with mock.patch.object(folders, "_locks", registry):
            other = folders.create_build_folder(folders.StableOwnerFolder(
                "other", folders.ExplicitBuildParent(self.root)))
            original = folders.build_folder_lock_fd(other)

            def cancel_after_reuse(spec: folders.BuildFolderSpec) -> Path:
                del spec
                if not closed:
                    return collision
                reused = os.dup2(original, closed[0])
                self.assertEqual(reused, closed[0])
                registry[reused] = other
                _ = registry.pop(original)
                os.close(original)
                raise KeyboardInterrupt()

            try:
                with mock.patch.object(build_folder_lock, "open_lock", side_effect=remember), \
                        mock.patch.object(folders, "build_folder_path", side_effect=cancel_after_reuse):
                    with self.assertRaises(KeyboardInterrupt):
                        _ = folders.create_build_folder(folders.UniqueBuildFolder("collision-"))
                self.assertEqual(registry.get(closed[0]), other)
                self.assertEqual(folders.build_folder_lock_fd(other), closed[0])
                _ = os.fstat(closed[0])
                self.assertEqual(folders.build_folder_state(other), "held")
                self.assertTrue(collision.is_dir())
            finally:
                _release_folder(other)

    def test_interrupted_collision_close_keeps_another_requests_reused_descriptor(self) -> None:
        registry: dict[int, Path] = {}
        collision = self.root / "close-collision"
        collision.mkdir()
        collided: list[int] = []
        reused: list[int] = []
        open_lock = build_folder_lock.open_lock
        close = os.close

        def remember(path: Path, directory: int, *, create: bool) -> int:
            descriptor = open_lock(path, directory, create=create)
            collided.append(descriptor)
            return descriptor

        with mock.patch.object(folders, "_locks", registry):
            other = folders.create_build_folder(folders.StableOwnerFolder(
                "close-other", folders.ExplicitBuildParent(self.root)))
            original = folders.build_folder_lock_fd(other)

            def cancel_close(descriptor: int) -> None:
                close(descriptor)
                if collided and descriptor == collided[0] and not reused:
                    replacement = os.dup2(original, descriptor)
                    self.assertEqual(replacement, descriptor)
                    reused.append(replacement)
                    registry[replacement] = other
                    _ = registry.pop(original)
                    close(original)
                    raise KeyboardInterrupt()

            try:
                with mock.patch.object(build_folder_lock, "open_lock", side_effect=remember), \
                        mock.patch.object(folders, "build_folder_path", return_value=collision), \
                        mock.patch.object(os, "close", side_effect=cancel_close):
                    with self.assertRaises(KeyboardInterrupt):
                        _ = folders.create_build_folder(folders.UniqueBuildFolder("close-collision-"))
                self.assertEqual(reused, collided)
                self.assertEqual(registry.get(reused[0]), other)
                self.assertEqual(folders.build_folder_lock_fd(other), reused[0])
                _ = os.fstat(reused[0])
                self.assertEqual(folders.build_folder_state(other), "held")
                self.assertTrue(collision.is_dir())
            finally:
                _release_folder(other)

    def test_release_closes_the_descriptor_when_registry_removal_stops(self) -> None:
        class InterruptedRegistry(dict[int, Path]):
            @override
            def pop(self, key: int, default: object = None) -> Never:
                _ = super().pop(key, default)
                raise KeyboardInterrupt()

        registry = InterruptedRegistry()
        with mock.patch.object(folders, "_locks", registry):
            path = folders.create_build_folder(folders.UniqueBuildFolder("release-stop-"))
            descriptor = folders.build_folder_lock_fd(path)
            try:
                with self.assertRaises(KeyboardInterrupt):
                    _release_folder(path)
                self.assertNotIn(descriptor, registry)
                with self.assertRaises(OSError):
                    _ = os.fstat(descriptor)
                self.assertEqual(folders.build_folder_state(path), "free")
            finally:
                registry.clear()
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    def test_nested_context_removes_its_records_before_the_parent_ends(self) -> None:
        with folders.temporary_build_folder(folders.UniqueBuildFolder("outer-")) as outer:
            with folders.temporary_build_folder(folders.UniqueBuildFolder(
                    "inner-", folders.ExplicitBuildParent(outer))) as inner:
                self.assertTrue(inner.is_dir())
            self.assertTrue(outer.is_dir())
            self.assertFalse(inner.exists())
            self.assertFalse(inner.with_name(inner.name + ".lease.json").exists())
            self.assertFalse(inner.with_name(inner.name + ".lock").exists())
        self.assertFalse(outer.exists())

    def test_direct_allocation_releases_the_hold_when_parent_close_stops(self) -> None:
        close = os.close
        descriptors: list[int] = []
        set_inheritable = os.set_inheritable

        def remember(descriptor: int, inheritable: bool) -> None:
            descriptors.append(descriptor)
            set_inheritable(descriptor, inheritable)

        def stop_close(descriptor: int) -> None:
            directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
            close(descriptor)
            if directory and descriptors:
                raise KeyboardInterrupt()

        request = folders.StableOwnerFolder("parent-close", folders.ExplicitBuildParent(self.root))
        path = self.root / "parent-close"
        try:
            with mock.patch.object(os, "set_inheritable", side_effect=remember), \
                    mock.patch.object(os, "close", side_effect=stop_close):
                with self.assertRaises(KeyboardInterrupt):
                    _ = folders.create_build_folder(request)
            self.assertEqual(len(descriptors), 1)
            with self.assertRaises(StopIteration):
                _ = folders.build_folder_lock_fd(path)
            with self.assertRaises(OSError):
                _ = os.fstat(descriptors[0])
            self.assertEqual(folders.build_folder_state(path), "free")
            self.assertTrue(path.with_name(path.name + ".lease.json").is_file())
        finally:
            _release_folder(path)

    def test_temporary_context_rejects_a_missing_explicit_parent(self) -> None:
        parent = self.root / "missing"
        request = folders.UniqueBuildFolder("explicit-", folders.ExplicitBuildParent(parent))
        for temporary in (False, True):
            with self.subTest(temporary=temporary):
                with self.assertRaises(FileNotFoundError):
                    if temporary:
                        with folders.temporary_build_folder(request):
                            self.fail("the missing parent was accepted")
                    else:
                        _ = folders.create_build_folder(request)
                self.assertFalse(parent.exists())

    def test_query_retries_another_queries_probe(self) -> None:
        path = folders.create_build_folder(folders.StableOwnerFolder("probe", folders.ExplicitBuildParent(self.root)))
        _release_folder(path)
        flock = fcntl.flock
        attempts: list[int] = []

        def overlap(descriptor: int, mode: int) -> None:
            if mode == fcntl.LOCK_EX | fcntl.LOCK_NB:
                attempts.append(descriptor)
                if len(attempts) == 1:
                    raise BlockingIOError()
            flock(descriptor, mode)

        with mock.patch.object(fcntl, "flock", side_effect=overlap):
            self.assertEqual(folders.build_folder_state(path), "free")
        self.assertGreaterEqual(len(attempts), 2)

    def run_lock_probe(self, probe: str, event: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        try:
            return process_group.run_process_group([sys.executable, "-c", probe, *arguments],
                                                   timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail(f"The lock probe did not finish {event}.")

    @unittest.skipUnless(hasattr(os, "fork"), "fork is unavailable")
    def test_fork_inside_nested_contexts_keeps_each_inherited_lock(self) -> None:
        probe = """import os, pathlib, signal
from scripts.lib import build_folders as f
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
root = pathlib.Path(os.environ['TMPDIR'])
read, write = os.pipe()
outer_spec = f.BuildFolderSpec(kind='target', parent=root, suffix_length=0, purpose='outer')
inner_spec = f.BuildFolderSpec(kind='target', parent=root, suffix_length=0, purpose='inner')
with f.temporary_build_folder(outer_spec) as outer:
    with f.temporary_build_folder(inner_spec) as inner:
        with f.temporary_build_folder(outer_spec) as shared:
            assert shared == outer
        child = os.fork()
        if child == 0:
            os.close(write)
            signal.alarm(TEST_HANG_GUARD_SECS)
            assert os.read(read, 1) == b'x'
            assert outer.is_dir() and inner.is_dir()
            assert f.build_folder_state(outer) == f.build_folder_state(inner) == 'held'
    if child == 0:
        assert not inner.exists() and f.build_folder_state(inner) == 'free'
        assert outer.is_dir() and f.build_folder_state(outer) == 'held'
if child == 0:
    assert not outer.exists() and f.build_folder_state(outer) == 'free'
    os._exit(0)
assert outer.is_dir() and inner.is_dir()
assert f.build_folder_state(outer) == f.build_folder_state(inner) == 'held'
os.write(write, b'x')
_, status = os.waitpid(child, 0)
assert os.waitstatus_to_exitcode(status) == 0, ('nested lock child exit', status)
assert not outer.exists() and not inner.exists()
assert f.build_folder_state(outer) == f.build_folder_state(inner) == 'free'
print('nested')
"""
        result = self.run_lock_probe(probe, "after releasing both nested locks")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "nested\n")

    def test_allocation_interrupts_check_the_folder_lock_and_lease(self) -> None:
        probe = """import errno, fcntl, json, os, pathlib, signal, stat, sys
from unittest import mock
from scripts.lib import build_folders as f
root = pathlib.Path(os.environ['TMPDIR'])
stage = sys.argv[1]
spec = f.BuildFolderSpec(kind='temporary', parent=root, suffix_length=2, repository='repo',
                       owner='unit', purpose=stage, suffix='fixed')
path = f.build_folder_path(spec)
lock = path.with_name(path.name + '.lock')
lease_path = path.with_name(path.name + '.lease.json')
armed = [True]
descriptors = []
def interrupt():
    if armed[0]:
        armed[0] = False
        if stage not in ('removal', 'folder_removed', 'lease_removed', 'lock_removed'):
            assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        os.kill(os.getpid(), signal.SIGINT)
flock, mkdir, lease, fstat = fcntl.flock, os.mkdir, getattr(f, '_write_lease'), os.fstat
unlink, remove_folder = os.unlink, getattr(f, '_remove_folder')
def lock_step(fd, mode):
    result = flock(fd, mode)
    if mode == fcntl.LOCK_EX | fcntl.LOCK_NB:
        interrupt()
    return result
def mkdir_step(name, mode=0o777, *, dir_fd=None):
    if name == path.name and dir_fd is not None:
        assert lease_path.is_file(), 'the folder has no prior lease'
        result = mkdir(name, mode, dir_fd=dir_fd)
        interrupt()
        return result
    return mkdir(name, mode, dir_fd=dir_fd)
def lease_step(*args, **kwargs):
    lease(*args, **kwargs)
    interrupt()
def fstat_step(fd):
    inode = fstat(fd)
    if stat.S_ISREG(inode.st_mode) and lock.exists() and os.path.samestat(inode, lock.stat()):
        descriptors.append(fd)
        interrupt()
    return inode
class PublishStep(dict):
    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        interrupt()
def folder_removed(*args, **kwargs):
    remove_folder(*args, **kwargs)
    interrupt()
def unlink_step(name, *, dir_fd=None):
    unlink(name, dir_fd=dir_fd)
    if ((stage == 'removal' and name == 'partial')
            or (stage == 'lease_removed' and name == lease_path.name)
            or (stage == 'lock_removed' and name == lock.name)):
        interrupt()
patches = {'lock': mock.patch.object(fcntl, 'flock', side_effect=lock_step),
           'mkdir': mock.patch.object(os, 'mkdir', side_effect=mkdir_step),
           'lease': mock.patch.object(f, '_write_lease', side_effect=lease_step),
           'fstat': mock.patch.object(os, 'fstat', side_effect=fstat_step),
           'publish': mock.patch.object(f, '_locks', PublishStep()),
           'folder_removed': mock.patch.object(f, '_remove_folder', side_effect=folder_removed),
           'lease_removed': mock.patch.object(os, 'unlink', side_effect=unlink_step),
           'lock_removed': mock.patch.object(os, 'unlink', side_effect=unlink_step),
           'removal': mock.patch.object(os, 'unlink', side_effect=unlink_step)}
with patches[stage]:
    try:
        if stage in ('removal', 'folder_removed', 'lease_removed', 'lock_removed'):
            with f.temporary_build_folder(spec) as made:
                (made / 'partial').write_text('remove this')
        else:
            f.create_build_folder(spec)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError('SIGINT did not reach the caller')
    assert not armed[0]
    assert not getattr(f, '_locks'), 'the interrupted caller retained a descriptor'
assert path.exists() == (stage in ('mkdir', 'removal')), (stage, path)
assert lock.exists() == (stage in ('lock', 'fstat', 'mkdir', 'removal', 'folder_removed', 'lease_removed')), (stage, lock)
assert lease_path.exists() == (stage in ('mkdir', 'removal', 'folder_removed')), (stage, lease_path)
if path.exists():
    assert json.loads(lease_path.read_text())['purpose'] == stage
assert f.build_folder_state(path) == 'free'
for descriptor in descriptors:
    try:
        os.fstat(descriptor)
    except OSError as error:
        assert error.errno == errno.EBADF
    else:
        raise AssertionError('the interrupted open leaked a descriptor')
assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
assert f.remove_build_folder(path)
assert not path.exists() and not lock.exists() and not lease_path.exists()
print('free')
"""
        for stage in ("lock", "fstat", "lease", "mkdir", "publish", "removal", "folder_removed", "lease_removed", "lock_removed"):
            with self.subTest(stage=stage):
                result = self.run_lock_probe(probe, f"after interrupting allocation at {stage}", stage)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "free\n")

    def test_interrupt_before_stable_mkdir_keeps_existing_output(self) -> None:
        path = folders.create_build_folder(folders.StableOwnerFolder("existing", folders.ExplicitBuildParent(self.root)))
        _release_folder(path)
        _ = (path / "keep").write_text("existing output")
        with mock.patch("scripts.lib.build_folders._write_lease", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = folders.create_build_folder(folders.StableOwnerFolder(path.name, folders.ExplicitBuildParent(self.root)))
        self.assertEqual((path / "keep").read_text(), "existing output")
        self.assertTrue(path.with_name(path.name + ".lock").is_file())
        self.assertTrue(path.with_name(path.name + ".lease.json").is_file())
        self.assertEqual(folders.build_folder_state(path), "free")

    @unittest.skipUnless(hasattr(os, "fork"), "fork is unavailable")
    def test_fork_during_allocation_inherits_the_kernel_lock(self) -> None:
        probe = """import fcntl, os, pathlib, signal
from unittest import mock
from scripts.lib import build_folders as f
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
root = pathlib.Path(os.environ['TMPDIR'])
path = root / 'fork-lock'
read, write = os.pipe()
flock = fcntl.flock
child = []
def fork_after_lock(fd, mode):
    result = flock(fd, mode)
    if not child and mode == fcntl.LOCK_SH | fcntl.LOCK_NB:
        pid = os.fork()
        if pid == 0:
            os.close(write)
            signal.alarm(TEST_HANG_GUARD_SECS)
            assert os.read(read, 1) == b'x'
            assert path.is_dir() and f.build_folder_state(path) == 'held'
            os.close(fd)
            assert path.is_dir() and f.build_folder_state(path) == 'free'
            os._exit(0)
        child.append(pid)
    return result
with mock.patch.object(fcntl, 'flock', side_effect=fork_after_lock):
    assert f.create_build_folder(f.StableOwnerFolder(path.name, f.ExplicitBuildParent(root))) == path
getattr(f, '_release_build_folder')(path)
assert path.is_dir() and f.build_folder_state(path) == 'held'
os.write(write, b'x')
_, status = os.waitpid(child[0], 0)
assert os.waitstatus_to_exitcode(status) == 0, ('inherited lock child exit', status)
assert path.is_dir() and f.build_folder_state(path) == 'free'
print('inherited')
"""
        result = self.run_lock_probe(probe, "after releasing the inherited lock")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "inherited\n")

    @unittest.skipUnless(hasattr(os, "fork"), "fork is unavailable")
    def test_fork_while_the_main_thread_allocates_keeps_the_callers_signal_handlers(self) -> None:
        probe = """import fcntl, os, pathlib, signal, threading
from unittest import mock
from scripts.lib import build_folders as f
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
root = pathlib.Path(os.environ['TMPDIR'])
path = root / 'main-allocation'
reached, resume = threading.Event(), threading.Event()
read, write = os.pipe()
descriptors, status = [], []
flock, mkdir = fcntl.flock, os.mkdir
def record_lock(fd, mode):
    result = flock(fd, mode)
    if mode == fcntl.LOCK_SH | fcntl.LOCK_NB:
        descriptors.append(fd)
    return result
def pause_mkdir(name, mode=0o777, *, dir_fd=None):
    result = mkdir(name, mode, dir_fd=dir_fd)
    if name == path.name and dir_fd is not None:
        reached.set()
        assert resume.wait(TEST_HANG_GUARD_SECS), 'the fork worker did not release allocation'
    return result
def fork_from_worker():
    assert reached.wait(TEST_HANG_GUARD_SECS), 'the allocator did not create the folder'
    child = os.fork()
    if child == 0:
        os.close(write)
        signal.alarm(TEST_HANG_GUARD_SECS)
        assert signal.getsignal(signal.SIGINT) == signal.default_int_handler
        try:
            os.kill(os.getpid(), signal.SIGINT)
        except KeyboardInterrupt:
            pass
        else:
            os._exit(2)
        assert path.is_dir() and f.build_folder_state(path) == 'held'
        os.close(descriptors[0])
        assert os.read(read, 1) == b'x'
        assert path.is_dir() and f.build_folder_state(path) == 'free'
        os._exit(0)
    resume.set()
    _, code = os.waitpid(child, 0)
    status.append(os.waitstatus_to_exitcode(code))
worker = threading.Thread(target=fork_from_worker)
with mock.patch.object(fcntl, 'flock', side_effect=record_lock), mock.patch.object(os, 'mkdir', side_effect=pause_mkdir):
    worker.start()
    assert f.create_build_folder(f.StableOwnerFolder(path.name, f.ExplicitBuildParent(root))) == path
getattr(f, '_release_build_folder')(path)
os.write(write, b'x')
worker.join(TEST_HANG_GUARD_SECS)
assert not worker.is_alive(), 'the fork worker did not return the child exit status'
assert status == [0], status
assert path.is_dir() and f.build_folder_state(path) == 'free'
print('signals')
"""
        result = self.run_lock_probe(probe, "after checking the fork child's signal handler")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "signals\n")

    def test_maker_and_cleanup_retry_a_query_that_still_holds_its_lock(self) -> None:
        for operation in ("maker", "cleanup"):
            with self.subTest(operation=operation):
                path = self.root / operation
                path.with_name(path.name + ".lock").touch()
                if operation == "cleanup":
                    path.mkdir()
                    _ = path.with_name(path.name + ".lease.json").write_text("record")
                reached, release = threading.Event(), threading.Event()
                flock = fcntl.flock

                def pause_probe(descriptor: int, mode: int) -> None:
                    try:
                        flock(descriptor, mode)
                    except BlockingIOError:
                        release.set()
                        raise
                    if threading.current_thread().name.startswith("probe") and mode == fcntl.LOCK_EX | fcntl.LOCK_NB:
                        reached.set()
                        if not release.wait(TEST_HANG_GUARD_SECS):
                            raise AssertionError(f"The {operation} did not release the lock query.")

                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="probe") as workers:
                    with mock.patch("fcntl.flock", side_effect=pause_probe):
                        query = workers.submit(folders.build_folder_state, path)
                        try:
                            self.assertTrue(reached.wait(TEST_HANG_GUARD_SECS), "The lock query did not start.")
                            if operation == "maker":
                                made = folders.create_build_folder(folders.StableOwnerFolder(path.name, folders.ExplicitBuildParent(self.root)))
                                self.assertEqual(made, path)
                                _release_folder(made)
                            else:
                                self.assertTrue(folders.remove_build_folder(path))
                                self.assertFalse(path.exists())
                                self.assertFalse(path.with_name(path.name + ".lock").exists())
                                self.assertFalse(path.with_name(path.name + ".lease.json").exists())
                        finally:
                            release.set()
                        guard = LauncherHangGuard("The build folder state query")
                        self.assertEqual(guard.result(query), "free")

    def test_hard_linked_lock_and_lease_keep_the_unrelated_file_intact(self) -> None:
        for suffix in (".lock", ".lease.json"):
            with self.subTest(suffix=suffix):
                parent = self.root / suffix.removeprefix(".")
                parent.mkdir()
                outside = parent / "unrelated"
                _ = outside.write_text("keep this file")
                os.link(outside, parent / ("owner" + suffix))
                with self.assertRaises(ValueError):
                    try:
                        _ = folders.create_build_folder(folders.StableOwnerFolder("owner", folders.ExplicitBuildParent(parent)))
                    finally:
                        self.assertEqual(outside.read_text(), "keep this file")

    def test_lease_failure_removes_only_a_new_allocation_and_releases_its_lock(self) -> None:
        for existing in (False, True):
            with self.subTest(existing=existing):
                path = self.root / ("existing" if existing else "new")
                if existing:
                    path.mkdir()
                    _ = (path / "keep").write_text("existing output")
                with mock.patch("scripts.lib.build_folders._write_lease", side_effect=OSError("lease failure")):
                    with self.assertRaisesRegex(OSError, "lease failure"):
                        _ = folders.create_build_folder(folders.StableOwnerFolder(path.name, folders.ExplicitBuildParent(self.root)))
                self.assertEqual(path.exists(), existing)
                self.assertEqual(folders.build_folder_state(path), "free")
                if existing:
                    self.assertEqual((path / "keep").read_text(), "existing output")

    def test_failed_allocation_holds_source_and_stage_through_sidecar_retirement(self) -> None:
        stage = folders.removal_stage_path(self.root / "failed")
        retire = folders.HeldFolderRemovalLease.retire_removal_metadata
        open_lock = build_folder_lock.open_lock
        sources: list[Path] = []
        first_locks: list[Path] = []

        def require_holds(source: Path) -> None:
            for path in (source, stage):
                name = folders.PublicationName(self.root, path)
                with self.assertRaises(folders.PublicationNameHeld), folders.hold_publication_names(
                        (name,), borrow=False):
                    self.fail(f"{path}: no removal hold.")

        def check_before_lock(path: Path, directory: int, *, create: bool) -> int:
            if path.parent == self.root and path.name.startswith("failed-"):
                require_holds(path)
                first_locks.append(path)
            return open_lock(path, directory, create=create)

        def retire_with_holds(lease: folders.HeldFolderRemovalLease, parent: folders.AuthorizedRemovalParent,
                              expected: dict[str, folders.SidecarIdentity]) -> None:
            if lease.folder != stage:
                sources.append(lease.folder)
                require_holds(lease.folder)
            retire(lease, parent, expected)

        def fail(_path: Path, _info: os.stat_result) -> None:
            raise OSError("allocation failed")

        request = folders.UniqueBuildFolder("failed-", folders.ExplicitBuildParent(self.root))
        with (folders.use_build_root(self.root),
              mock.patch.object(folders, "removal_stage_path", return_value=stage),
              mock.patch.object(build_folder_lock, "open_lock", side_effect=check_before_lock),
              mock.patch.object(folders.HeldFolderRemovalLease, "retire_removal_metadata", retire_with_holds)):
            with mock.patch("scripts.lib.build_folders._write_lease", side_effect=OSError("allocation failed")):
                with self.assertRaisesRegex(OSError, "allocation failed"):
                    _ = folders.create_build_folder(request)
            with self.assertRaisesRegex(OSError, "allocation failed"):
                _ = folders.create_build_folder(request, on_create=fail)
        self.assertEqual(len(sources), 2)
        self.assertEqual(first_locks, sources)
        for source in sources:
            self.assertEqual(folders.temporary_allocation_entries(source), ())

    def test_context_uses_one_parent_descriptor_when_the_parent_path_changes(self) -> None:
        parent = self.root / "parent"
        parent.mkdir()
        moved = self.root / "moved"
        descriptors: list[int] = []
        open_lock = build_folder_lock.open_lock

        def remember_parent(path: Path, directory: int, *, create: bool) -> int:
            if path.parent == parent:
                descriptors.append(directory)
            return open_lock(path, directory, create=create)

        with (mock.patch.object(folders, "authorized_removal_parent",
                                wraps=folders.authorized_removal_parent) as opens,
              mock.patch.object(build_folder_lock, "open_lock", side_effect=remember_parent)):
            with folders.temporary_build_folder(folders.UniqueBuildFolder("proof-", folders.ExplicitBuildParent(parent))) as path:
                _ = parent.rename(moved)
                parent.mkdir()
                _ = (parent / "keep").write_text("replacement")
                self.assertTrue((moved / path.name).is_dir())
                self.assertFalse(path.exists())
        opened = [call for call in opens.call_args_list if call.kwargs.get("root") == parent]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].args, (path,))
        self.assertFalse(opened[0].kwargs["create"])
        allocated, removed, stage = descriptors
        self.assertEqual({removed, stage}, {allocated})
        self.assertEqual(list(moved.iterdir()), [])
        self.assertEqual([entry.name for entry in parent.iterdir()], ["keep"])

    def test_unique_context_retries_held_and_free_collisions_without_deleting_output(self) -> None:
        for held in (False, True):
            with self.subTest(held=held):
                parent = self.root / str(held)
                parent.mkdir()
                existing = parent / "proof-aa"
                existing.mkdir()
                _ = (existing / "keep").write_text("existing output")
                lease = existing.with_name(existing.name + ".lease.json")
                _ = lease.write_text("existing lease")
                lock = existing.with_name(existing.name + ".lock")
                with lock.open("w") as descriptor:
                    if held:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    inode = lock.stat().st_ino
                    spec = folders.BuildFolderSpec(kind="gate", parent=parent, suffix_length=2, purpose="proof")
                    with mock.patch("secrets.choice", side_effect=list("aabb")):
                        with folders.temporary_build_folder(spec) as made:
                            self.assertEqual(made, parent / "proof-bb")
                    self.assertEqual(lock.stat().st_ino, inode)
                    self.assertEqual(lease.read_text(), "existing lease")
                    self.assertEqual((existing / "keep").read_text(), "existing output")
                self.assertFalse((parent / "proof-bb").exists())

    def test_explicit_work_with_zero_suffix_length_works_in_the_context(self) -> None:
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=0,
                                       showrunner="builds", unit="queue", work="fixed", purpose="proof")
        direct = folders.create_build_folder(spec)
        _release_folder(direct)
        self.assertTrue(folders.remove_build_folder(direct))
        with folders.temporary_build_folder(spec) as path:
            self.assertEqual(path, direct)
            self.assertEqual(folders.build_folder_state(path), "held")
        self.assertFalse(path.exists())
        self.assertFalse(path.with_name(path.name + ".lock").exists())
        self.assertFalse(path.with_name(path.name + ".lease.json").exists())
        with self.subTest(request="persistent unique"):
            config = self.root / "persistent-config"
            config.mkdir()
            _ = (config / "build_folders.conf").write_text(f"roots.build={self.root / 'build'}\n" + """\
# whole: 1..
names.suffix_length=12
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
patterns.legacy-unique={purpose}{suffix}
# range: 0.001..60
locks.probe_wait_seconds=0.25
# range: 0.001..1
locks.probe_retry_seconds=0.005
""")
            request = folders.UniqueBuildFolder("persistent-", folders.ExplicitBuildParent(self.root))
            with mock.patch.dict(os.environ, {"CONF_DIR": str(config)}):
                with folders.leased_build_folder(request) as persistent:
                    self.assertTrue(persistent.name.startswith("persistent-"))
                    self.assertEqual(len(persistent.name.removeprefix("persistent-")), 12)
                    self.assertEqual(folders.build_folder_state(persistent), "held")
                    _ = (persistent / "proof").write_text("saved")
                self.assertEqual(folders.build_folder_state(persistent), "free")
                self.assertEqual((persistent / "proof").read_text(), "saved")

    def test_collector_refuses_a_changed_parent(self) -> None:
        old_parent = self.root / "old-parent"
        old_parent.mkdir()
        (old_parent / "tree.lock").touch()
        path = self.root / "new-parent" / "tree"
        (path / "child").mkdir(parents=True)
        directory = os.open(old_parent, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)

        with ((path / "child.lock").open("wb") as child_lock,
              mock.patch("scripts.lib.build_folder_lock.folder_parent", return_value=nullcontext(directory))):
            fcntl.flock(child_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with folders.collector_lease(path, children=True) as free:
                self.assertFalse(free)

    def test_collector_keeps_the_reservation_when_the_folder_is_absent(self) -> None:
        path = self.root / "tree"
        path.with_suffix(".lock").touch()

        with folders.folder_removal_lease(path, children=True) as lease:
            self.assertIsInstance(lease, folders.HeldFolderRemovalLease)

    def test_removal_calls_prepare_without_creating_an_absent_parent(self) -> None:
        path = self.root / "absent-parent" / "tree"
        for result in (True, False, None):
            with self.subTest(result=result):
                cleanup = mock.Mock(return_value=result)

                self.assertEqual(folders.remove_build_folder(path, prepare=cleanup), result is not False)

                cleanup.assert_called_once_with()
                self.assertFalse(path.parent.exists())
        cleanup = mock.Mock(side_effect=FileNotFoundError("cleanup failed"))
        with self.assertRaisesRegex(FileNotFoundError, "cleanup failed"):
            _ = folders.remove_build_folder(path, prepare=cleanup)
        cleanup.assert_called_once_with()
        self.assertFalse(path.parent.exists())

    def test_removal_keeps_the_replacement_after_a_parent_link_swap(self) -> None:
        real = self.root / "volume"
        parent = real / "parent"
        folder = parent / real.name
        folder.mkdir(parents=True)
        replacement = real
        canary = replacement / "canary"
        _ = canary.write_text("keep")
        moved = parent.with_name("moved")

        def replace_parent() -> bool:
            _ = parent.rename(moved)
            parent.symlink_to(self.root, target_is_directory=True)
            return True

        with folders.use_build_root(real):
            self.assertTrue(folders.remove_build_folder(folder, prepare=replace_parent))
        self.assertEqual(canary.read_text(), "keep")
        self.assertFalse((moved / folder.name).exists())
        self.assertFalse((moved / (folder.name + ".lock")).exists())

    def test_scratch_recheck_accepts_only_the_configured_link_and_its_real_root(self) -> None:
        real = self.root / "volume"
        real.mkdir()
        alias = self.root / "scratch"
        alias.symlink_to(real, target_is_directory=True)
        _ = write_config_fixture(conf.path("build_folders"), f"roots.scratch={alias}\n")
        outside = self.root / "outside"
        sibling = self.root / "scratch-other"
        for folder in (real, outside, sibling):
            folder.mkdir(exist_ok=True)
            _ = (folder / "payload").write_text(folder.name)
        other = self.root / "unconfigured"
        other.symlink_to(real, target_is_directory=True)
        (real / "escape").symlink_to(outside, target_is_directory=True)
        with folders.authorized_removal_parent(alias / "payload") as parent:
            for root in (alias, real):
                parent.recheck(root / "payload")
            for folder in (outside, sibling, alias / ".." / outside.name, alias / "escape", other):
                path = folder / "payload"
                with self.subTest(path=path):
                    with self.assertRaises(OSError), folders.authorized_removal_parent(path, root=alias):
                        self.fail("opened a path outside the scratch root")
                    with self.assertRaises(OSError):
                        parent.recheck(path)
            alias.unlink()
            alias.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(folders.RemovalTreeChanged):
                parent.recheck(alias / "payload")
        for folder in (real, outside, sibling):
            self.assertEqual((folder / "payload").read_text(), folder.name)

    def test_removal_accepts_a_configured_root_alias(self) -> None:
        real = self.root / "volume"
        real.mkdir()
        alias = self.root / "build"
        alias.symlink_to(real, target_is_directory=True)
        entry = alias / "repo" / "unit" / "copy"
        entry.mkdir(parents=True)
        lock, lease = entry.with_suffix(".lock"), folders.lease_path(entry)
        lock.touch()
        _ = lease.write_text("{}")
        checked = real / entry.relative_to(alias)
        replacement = self.root / "replacement"
        replacement.mkdir()
        guest = self.root / "guest"
        guest.mkdir()
        guest_status = guest.stat()

        resolve = Path.resolve
        resolved_after_lease: list[Path] = []
        alias_moved = False

        def track_resolve(path: Path, strict: bool = False) -> Path:
            if alias_moved and path.is_relative_to(alias):
                resolved_after_lease.append(path)
            return resolve(path, strict=strict)

        def move_alias() -> bool:
            nonlocal alias_moved
            alias.unlink()
            alias.symlink_to(replacement, target_is_directory=True)
            alias_moved = True
            return True

        with (folders.use_build_root(alias),
              folders.verified_guest_removal_root(guest, (guest_status.st_dev, guest_status.st_ino)),
              mock.patch.object(Path, "resolve", track_resolve)):
            self.assertTrue(folders.remove_build_folder(entry, prepare=move_alias))
        self.assertEqual(resolved_after_lease, [])
        self.assertFalse(checked.exists())
        self.assertFalse(checked.with_name(lock.name).exists())
        self.assertFalse(checked.with_name(lease.name).exists())

    def test_guest_walk_checks_the_real_path_of_a_configured_build_root_alias(self) -> None:
        guest = self.root / "guest"
        real = guest / "volume" / "build"
        entry = real / "repo/unit/1"
        entry.mkdir(parents=True)
        alias = guest / "build"
        alias.symlink_to(real, target_is_directory=True)
        copy = alias / entry.relative_to(real)
        outside = self.root / "outside"
        canary = outside / entry.relative_to(real)
        canary.mkdir(parents=True)
        guest_info = guest.stat()
        volume = real.parent.stat()
        mount_id = removal_guard.mount_id

        def changed_mount(descriptor: int) -> str:
            return "nested mount" if os.path.samestat(volume, os.fstat(descriptor)) else mount_id(descriptor)

        with (folders.use_build_root(alias),
              folders.verified_guest_removal_root(guest, (guest_info.st_dev, guest_info.st_ino))):
            with (mock.patch.object(removal_guard, "mount_id", side_effect=changed_mount),
                  mock.patch.object(folder_publication, "mac_mount_points", return_value={Path("/"), real.parent})):
                with (self.assertRaisesRegex(folders.RemovalTreeChanged, "the removal crosses a mount"),
                      folders.authorized_removal_parent(copy)):
                    self.fail("The alias reached a nested mount.")
            with folders.authorized_removal_parent(copy) as parent:
                self.assertEqual(parent.root, real)
                self.assertTrue(folders.remove_build_folder(copy, parent=parent, wait=False))
            alias.unlink()
            alias.symlink_to(outside, target_is_directory=True)
            with (self.assertRaisesRegex(folders.RemovalTreeChanged, "the removal alias leaves the guest root"),
                  folders.authorized_removal_parent(copy)):
                self.fail("The alias left the guest root.")
        self.assertFalse(entry.exists())
        self.assertTrue(canary.is_dir())

    def test_guest_walk_refuses_an_unconfigured_root_alias(self) -> None:
        guest = self.root / "guest"
        real = guest / "volume"
        entry = real / "copy"
        entry.mkdir(parents=True)
        canary = entry / "canary"
        _ = canary.write_text("keep")
        alias = guest / "unconfigured"
        alias.symlink_to(real, target_is_directory=True)
        info = guest.stat()

        with (folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino)),
              self.assertRaises(OSError) as refusal,
              folders.authorized_removal_parent(alias / entry.name, root=alias)):
            self.fail("The caller authorized an unconfigured alias.")
        self.assertEqual(cast(str, refusal.exception.filename), alias.name)
        self.assertEqual(canary.read_text(), "keep")

    def test_guest_allocates_through_the_scratch_alias_from_repository_history(self) -> None:
        guest = self.root / "guest"
        real = guest / "volume"
        real.mkdir(parents=True)
        alias = guest / "scratch"
        alias.symlink_to(real, target_is_directory=True)
        info = guest.stat()

        config = conf.path("build_folders")
        live = "\n".join(line for line in config.read_text().splitlines()
                         if not line.partition("=")[0].startswith("roots.scratch")) + "\n"
        _ = subprocess.run(["git", "init", "-q", str(config.parent)], check=True, capture_output=True, timeout=10)
        _ = config.write_text(live + f"roots.scratch={alias}\n")
        _ = commit_repository(config.parent, "Set the scratch root", config.name)
        _ = config.write_text(live)

        with (mock.patch.dict(os.environ),
              folders.verified_guest_removal_root(guest, (info.st_dev, info.st_ino))):
            del os.environ[copy_record.ROOT_ENV]
            root = copy_record.root()
            self.assertEqual(root, alias)
            with folders.tool_folder("probe", root) as path:
                self.assertEqual(path, alias / "probe")
                self.assertTrue((real / "probe").is_dir())
            self.assertFalse((real / "probe").exists())

    def test_allocation_removes_from_a_renamed_parent(self) -> None:
        parent = self.root / "parent"
        parent.mkdir()
        moved = parent.with_name("moved")
        request = folders.UniqueBuildFolder("moved-", folders.ExplicitBuildParent(parent))
        resolve = Path.resolve
        reopened: list[Path] = []
        moved_parent = False

        def track_resolve(path: Path, strict: bool = False) -> Path:
            if moved_parent and path.is_relative_to(parent):
                reopened.append(path)
            return resolve(path, strict=strict)

        with mock.patch.object(Path, "resolve", track_resolve), folders.temporary_build_folder(request) as allocated:
            _ = parent.rename(moved)
            moved_parent = True
            allocated.mkdir(parents=True)
            canary = allocated / "canary"
            _ = canary.write_text("keep")

        self.assertEqual(reopened, [])
        self.assertEqual(canary.read_text(), "keep")
        self.assertFalse((moved / allocated.name).exists())
        self.assertFalse((moved / (allocated.name + ".lock")).exists())

    def test_retry_after_removal_does_not_leave_a_lock(self) -> None:
        path = self.root / "tree"
        path.mkdir()
        self.assertTrue(folders.remove_build_folder(path))
        with self.assertRaises(FileNotFoundError):
            _ = path.lstat()
        self.assertTrue(folders.remove_build_folder(path))
        with self.assertRaises(FileNotFoundError):
            _ = path.lstat()
        self.assertFalse(path.with_suffix(".lock").exists())

    def test_release_removed_folder_only_releases_a_free_pair_for_an_absent_path(self) -> None:
        outcome = folders.FolderPairRelease
        for name, expected in (("released", outcome.RELEASED), ("present", outcome.FOLDER_PRESENT),
                               ("held", outcome.LOCK_HELD), ("link", outcome.FOLDER_PRESENT)):
            with self.subTest(name=name):
                path = self.root / name
                lease = path.with_suffix(".lease.json")
                lock = path.with_suffix(".lock")
                target = self.root / "link-target"
                temporary = self.root / f"{name}.lease.json.0123456789abcdef.tmp"
                _ = lease.write_text("lease\n")
                _ = lock.write_text("lock\n")
                _ = temporary.write_text("temporary record\n")
                if name == "present":
                    path.mkdir()
                if name == "link":
                    _ = target.write_text("target\n")
                    path.symlink_to(target)

                with lock.open("r+") as descriptor:
                    if name == "held":
                        fcntl.flock(descriptor, fcntl.LOCK_EX)
                    with mock.patch("time.sleep", side_effect=AssertionError("waited on a held lock")):
                        with folders.authorized_removal_parent(path) as parent:
                            self.assertIs(folders.release_removed_folder(path, parent=parent), expected)

                if name == "released":
                    self.assertFalse(lease.exists())
                    self.assertFalse(lock.exists())
                else:
                    self.assertEqual(lease.read_text(), "lease\n")
                    self.assertEqual(lock.read_text(), "lock\n")
                self.assertEqual(temporary.read_text(), "temporary record\n")
                if name == "present":
                    self.assertTrue(path.is_dir())
                if name == "link":
                    self.assertTrue(path.is_symlink())
                    self.assertEqual(target.read_text(), "target\n")

        path = self.root / "missing" / "tree"
        with self.assertRaises(FileNotFoundError), folders.authorized_removal_parent(path):
            self.fail("opened an absent parent")
        self.assertFalse(path.parent.exists())
        path = self.root / "no-pair"
        before = set(self.root.iterdir())
        with folders.authorized_removal_parent(path) as parent:
            self.assertIs(folders.release_removed_folder(path, parent=parent), outcome.PAIR_ABSENT)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_release_removed_folder_keeps_pairs_under_a_linked_parent(self) -> None:
        parent = self.root / "parent"
        nested = parent / "nested"
        nested.mkdir(parents=True)
        linked = self.root / "linked"
        linked.symlink_to(parent, target_is_directory=True)
        inside_link = parent / "linked"
        inside_link.symlink_to(nested, target_is_directory=True)
        lease = parent / "tree.lease.json"
        lock = parent / "tree.lock"
        _ = lease.write_text("lease\n")
        _ = lock.write_text("lock\n")
        for path in (linked / "tree", inside_link / ".." / "tree"):
            with self.subTest(path=path):
                with self.assertRaises((OSError, ValueError)), folders.authorized_removal_parent(path):
                    self.fail("opened a symbolic link")
                self.assertEqual(lease.read_text(), "lease\n")
                self.assertEqual(lock.read_text(), "lock\n")

    def test_release_removed_folder_reports_partial_release_when_the_lock_stays(self) -> None:
        path = self.root / "tree"
        lease = path.with_suffix(".lease.json")
        lock = path.with_suffix(".lock")
        replacement = self.root / "replacement"
        real_unlink = os.unlink
        for action in ("replace-lock", "deny-unlink"):
            with self.subTest(action=action):
                _ = lease.write_text("lease\n")
                _ = lock.write_text("original\n")
                _ = replacement.write_text("replacement\n")

                def unlink(name: str, *, dir_fd: int | None = None) -> None:
                    if name == lock.name and action == "deny-unlink":
                        raise PermissionError("cannot unlink the lock")
                    real_unlink(name, dir_fd=dir_fd)
                    if name == lease.name and action == "replace-lock":
                        os.replace(replacement, lock)

                with (mock.patch.object(os, "unlink", side_effect=unlink),
                      folders.authorized_removal_parent(path) as parent):
                    self.assertIs(folders.release_removed_folder(path, parent=parent), folders.FolderPairRelease.PARTIAL)

                self.assertFalse(lease.exists())
                contents = "replacement\n" if action == "replace-lock" else "original\n"
                self.assertEqual(lock.read_text(), contents)

    def test_release_removed_folder_rechecks_the_parent_before_each_unlink(self) -> None:
        current = self.root / "parent"
        moved = self.root / "moved"
        current.mkdir()
        path = current / "tree"
        lease = path.with_suffix(".lease.json")
        lock = path.with_suffix(".lock")
        _ = lease.write_text("lease\n")
        _ = lock.write_text("original\n")
        real_unlink = os.unlink

        def unlink(name: str, *, dir_fd: int | None = None) -> None:
            real_unlink(name, dir_fd=dir_fd)
            if name == lease.name:
                _ = current.rename(moved)
                current.mkdir()
                _ = lease.write_text("replacement lease\n")
                _ = lock.write_text("replacement lock\n")

        with (mock.patch.object(os, "unlink", side_effect=unlink),
              folders.authorized_removal_parent(path) as parent):
            self.assertIs(folders.release_removed_folder(path, parent=parent), folders.FolderPairRelease.PARTIAL)
        self.assertEqual((moved / lock.name).read_text(), "original\n")
        self.assertEqual(lease.read_text(), "replacement lease\n")
        self.assertEqual(lock.read_text(), "replacement lock\n")

    def test_move_name_cleanup_keeps_a_replacement_lease(self) -> None:
        old = self.root / "old"
        old.mkdir()
        lease_path = folders.lease_path(old)
        _ = lease_path.write_text(json.dumps({"pid": os.getpid(), "released": True}))
        replacement = self.root / "replacement"
        contents = json.dumps({"pid": os.getpid()})
        _ = replacement.write_text(contents)

        with folders.hold_move_name(old, self.root) as lease:
            assert isinstance(lease, folders.HeldFolderRemovalLease)
            expected = lease.idle_sidecars()
            _ = old.rename(self.root / "new")
            _ = replacement.replace(lease_path)
            with self.assertRaisesRegex(ValueError, "the build folder lock is held. Rerun when idle"):
                lease.release_moved_sidecars(expected)

        self.assertEqual(lease_path.read_text(), contents)

    def test_explicit_names_and_attribution_do_not_use_session_names(self) -> None:
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=8,
                                       showrunner="builds", unit="queue", work="bf1", purpose="proof")
        with folders.temporary_build_folder(spec) as path:
            self.assertEqual(path, self.root / "builds-queue" / "bf1-proof")
            self.assertEqual(folders.build_folder_state(path), "held")
            lease = cast(dict[str, object], json.loads(path.with_name(path.name + ".lease.json").read_text()))
            self.assertEqual({key: lease[key] for key in ("showrunner", "unit", "work", "purpose")},
                             {"showrunner": "builds", "unit": "queue", "work": "bf1", "purpose": "proof"})
            self.assertEqual(lease["pid"], os.getpid())
            self.assertTrue(lease["start_time"])
            descriptor = folders.build_folder_lock_fd(path)
            self.assertTrue(os.get_inheritable(descriptor))
            inode = os.fstat(descriptor).st_ino
            path.rmdir()
            self.assertEqual(os.fstat(descriptor).st_ino, inode)
            self.assertEqual(folders.build_folder_state(path), "held")
        self.assertEqual(folders.build_folder_state(path), "free")

    def test_stable_folder_shares_between_processes_and_excludes_removal(self) -> None:
        path = folders.create_build_folder(folders.StableOwnerFolder("shared", folders.ExplicitBuildParent(self.root)))
        self.addCleanup(_release_folder, path)
        probe = """from pathlib import Path
import sys
from scripts.lib import build_folders as f
path = Path(sys.argv[1])
assert f.create_build_folder(f.StableOwnerFolder(path.name, f.ExplicitBuildParent(path.parent))) == path
assert f.build_folder_state(path) == 'held'
assert not f.remove_build_folder(path, prepare=lambda: (_ for _ in ()).throw(AssertionError('prepare ran')))
print('shared')
"""
        result = subprocess.run([sys.executable, "-c", probe, str(path)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "shared\n")
        self.assertTrue(path.is_dir())

    def test_inherited_descriptor_holds_after_the_parent_releases_it(self) -> None:
        request = folders.UniqueBuildFolder("inherit-", folders.ExplicitBuildParent(self.root))
        path = folders.create_build_folder(request)
        descriptor = folders.build_folder_lock_fd(path)
        child = subprocess.Popen([sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                                 pass_fds=(descriptor,), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert child.stdout is not None
            self.assertEqual(child.stdout.readline(), "ready\n")
            _release_folder(path)
            self.assertEqual(folders.build_folder_state(path), "held")
            _ = child.communicate(input="end", timeout=10)
            self.assertEqual(child.returncode, 0)
            self.assertEqual(folders.build_folder_state(path), "free")
        finally:
            _release_folder(path)
            if child.poll() is None:
                child.kill()
            _ = child.communicate(timeout=10)

    def test_process_death_frees_the_lock_without_reading_the_lease(self) -> None:
        probe = """import signal
from scripts.lib import build_folders as f
path = f.create_build_folder(f.UniqueBuildFolder('death-'))
print(path, flush=True)
signal.pause()
"""
        process: subprocess.Popen[str] = subprocess.Popen([sys.executable, "-c", probe], stdout=subprocess.PIPE, text=True)
        try:
            assert process.stdout is not None
            path = Path(cast(str, process.stdout.readline()).strip())
            self.assertEqual(folders.build_folder_state(path), "held")
            _ = path.with_name(path.name + ".lease.json").write_text("invalid attribution")
            process.kill()
            _ = process.communicate(timeout=10)
            self.assertEqual(folders.build_folder_state(path), "free")
            self.assertTrue(path.is_dir())
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=10)

    def test_cli_run_passes_the_lock_to_the_command_and_its_child(self) -> None:
        probe = """import fcntl, os, pathlib, subprocess, sys
fd = int(os.environ['BUILD_FOLDER_LOCK_FD'])
assert os.get_inheritable(fd)
path = pathlib.Path.cwd()
assert path.parts[-2:] == ('builds-queue', 'bf1-proof')
subprocess.run([sys.executable, '-c', 'import os,sys; os.fstat(int(sys.argv[1]))', str(fd)], pass_fds=(fd,), check=True)
with path.with_name(path.name + '.lock').open('a') as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(path)
    else:
        raise AssertionError('the command has no lock')
"""
        result = self.command("run", "--showrunner", "builds", "--unit", "queue", "--work", "bf1",
                              "--name", "proof", "--", sys.executable, "-c", probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(result.stdout.strip())
        self.assertFalse(path.exists())
        self.assertEqual(folders.build_folder_state(path), "free")

    def test_maker_generates_work_and_records_it_without_parsing_the_path(self) -> None:
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=3,
                                       showrunner="builds", unit="queue", purpose="proof")
        with mock.patch("secrets.choice", side_effect=list("abc")), folders.temporary_build_folder(spec) as path:
            self.assertEqual(path, self.root / "builds-queue" / "abc-proof")
            lease = cast(dict[str, object], json.loads(path.with_name(path.name + ".lease.json").read_text()))
            self.assertEqual(lease["work"], "abc")

    def test_temporary_context_keeps_the_folder_while_a_child_holds_the_lock(self) -> None:
        child: subprocess.Popen[str] | None = None
        try:
            with folders.temporary_build_folder(folders.UniqueBuildFolder("child-")) as path:
                child = subprocess.Popen([sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                                         pass_fds=(folders.build_folder_lock_fd(path),),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                assert child.stdout is not None
                self.assertEqual(child.stdout.readline(), "ready\n")
            self.assertTrue(path.is_dir())
            lock = path.with_name(path.name + ".lock")
            lease = path.with_name(path.name + ".lease.json")
            self.assertTrue(lock.is_file())
            self.assertTrue(lease.is_file())
            self.assertEqual(folders.build_folder_state(path), "held")
            self.assertFalse(folders.remove_build_folder(path))
            self.assertTrue(path.is_dir() and lock.is_file() and lease.is_file())
            _ = child.communicate(input="end", timeout=10)
            self.assertEqual(folders.build_folder_state(path), "free")
            self.assertTrue(folders.remove_build_folder(path))
            self.assertFalse(path.exists() or lock.exists() or lease.exists())
        finally:
            if child is not None:
                if child.poll() is None:
                    child.kill()
                _ = child.communicate(timeout=10)

    def test_lock_and_lease_symlinks_cannot_modify_another_file(self) -> None:
        outside = self.root / "unrelated"
        _ = outside.write_text("keep")
        for suffix in (".lock", ".lease.json"):
            with self.subTest(suffix=suffix):
                parent = self.root / suffix.removeprefix(".")
                parent.mkdir()
                (parent / ("owner" + suffix)).symlink_to(outside)
                with self.assertRaises(OSError):
                    _ = folders.create_build_folder(folders.StableOwnerFolder("owner", folders.ExplicitBuildParent(parent)))
                self.assertEqual(outside.read_text(), "keep")

    def test_import_does_not_load_cli_or_owner_modules(self) -> None:
        probe = """import runpy, sys
runpy.run_path(sys.argv[1])
heavy = {'argparse', 'scripts.lib.unit_runs', 'scripts.lib.copy_record',
         'scripts.lib.scratch', 'herdr'}
loaded = sorted(heavy.intersection(sys.modules))
assert not loaded, loaded
"""
        result = subprocess.run([sys.executable, "-I", "-c", probe, str(Path(folders.__file__))],
                                cwd=self.root, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_inherited_parent_changes_between_allocations(self) -> None:
        first = folders.create_build_folder(folders.UniqueBuildFolder("merge-gate-"))
        other = self.root / "inherited parent with spaces"
        other.mkdir()
        with mock.patch.dict(os.environ, {"TMPDIR": str(other)}):
            second = folders.create_build_folder(folders.UniqueBuildFolder("merge-gate-"))
        self.assertEqual(first.parent, self.root)
        self.assertEqual(second.parent, other)
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())
        self.assertTrue(first.name.startswith("merge-gate-"))
        self.assertTrue(second.name.startswith("merge-gate-"))

    def test_explicit_parent_overrides_tmpdir_and_keeps_prefix_and_permissions(self) -> None:
        parent = self.root / "record parent with spaces"
        parent.mkdir()
        path = folders.create_build_folder(folders.UniqueBuildFolder(
            "bump-gate-", folders.ExplicitBuildParent(parent)))
        self.assertEqual(path.parent, parent)
        self.assertEqual(path.stat().st_dev, parent.stat().st_dev)
        self.assertTrue(path.name.startswith("bump-gate-"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertFalse((path / copy_record.RECORD).exists())

    def test_concurrent_unique_allocations_never_share_an_output_folder(self) -> None:
        def allocate(index: int) -> Path:
            path = folders.create_build_folder(folders.UniqueBuildFolder("promotion-index-"))
            _ = (path / "owner").write_text(str(index))
            return path

        with ThreadPoolExecutor(max_workers=8) as workers:
            jobs = [workers.submit(allocate, index) for index in range(32)]
            paths = [job.result(timeout=10) for job in jobs]
        self.assertEqual(len(set(paths)), 32)
        for index, path in enumerate(paths):
            self.assertEqual((path / "owner").read_text(), str(index))
            self.assertEqual(path.parent, self.root)

    def test_stable_owner_reuses_contents_and_existing_permissions(self) -> None:
        request = folders.StableOwnerFolder("session-123", folders.ExplicitBuildParent(self.root), mode=0o700)
        first = folders.create_build_folder(request)
        _ = (first / "live.sock.record").write_text("keep")
        first.chmod(0o750)
        with ThreadPoolExecutor(max_workers=4) as workers:
            jobs = [workers.submit(folders.create_build_folder, request) for _ in range(8)]
            paths = [job.result(timeout=10) for job in jobs]
        self.assertEqual(paths, [first] * 8)
        self.assertEqual((first / "live.sock.record").read_text(), "keep")
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o750)






    def test_stable_owner_file_collision_keeps_the_existing_file(self) -> None:
        occupied = self.root / "owner"
        _ = occupied.write_text("live owner record")
        with self.assertRaises(FileExistsError):
            _ = folders.create_build_folder(folders.StableOwnerFolder(
                occupied.name, folders.ExplicitBuildParent(self.root)))
        self.assertEqual(occupied.read_text(), "live owner record")

    def test_explicit_parent_refuses_missing_or_unwritable_storage_without_fallback(self) -> None:
        missing = self.root / "missing memory filesystem"
        with self.assertRaises(OSError):
            _ = folders.create_build_folder(folders.UniqueBuildFolder(
                "merge-gate-", folders.ExplicitBuildParent(missing)))
        self.assertFalse(missing.exists())
        self.root.chmod(0o500)
        try:
            with self.assertRaises(PermissionError):
                _ = folders.create_build_folder(folders.UniqueBuildFolder(
                    "merge-gate-", folders.ExplicitBuildParent(self.root)))
        finally:
            self.root.chmod(0o700)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_context_removes_build_output_after_completion_and_interruption(self) -> None:
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                path = self.root
                try:
                    with folders.temporary_build_folder(folders.UniqueBuildFolder("queue-place-")) as name:
                        path = Path(name)
                        _ = (path / "module.log").write_text("output")
                        self.assertTrue(path.is_dir())
                        if interrupted:
                            raise KeyboardInterrupt("injected build interruption")
                except KeyboardInterrupt:
                    if not interrupted:
                        raise
                self.assertNotEqual(path, self.root)
                self.assertFalse(path.exists())


    def test_cancellation_during_allocation_or_removal_keeps_any_folder_recorded(self) -> None:
        def interrupted(number: int, frame: object) -> None:
            del frame
            raise KeyboardInterrupt(signal.Signals(number).name)

        for stage in ("allocation", "removal"):
            with self.subTest(stage=stage):
                paths: list[Path] = []
                allocate = folders.create_build_folder
                remove = cast(Callable[..., None], getattr(folders, "_delete_renamed_folder"))
                cancel = threading.Event()
                sent = threading.Event()
                release = threading.Event()

                def send_from_thread() -> None:
                    if cancel.wait(10) and not release.is_set():
                        signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
                        sent.set()
                        _ = release.wait(10)

                worker = threading.Thread(target=send_from_thread)
                worker.start()

                def allocate_then_cancel(request: folders.BuildFolderRequest | folders.BuildFolderSpec) -> Path:
                    path = allocate(request)
                    paths.append(path)
                    if stage == "allocation":
                        os.kill(os.getpid(), signal.SIGTERM)
                    return path

                def cancel_then_remove(*args: object, **kwargs: object) -> None:
                    if stage == "removal":
                        cancel.set()
                        self.assertTrue(sent.wait(10), "the worker did not send SIGTERM")
                    remove(*args, **kwargs)

                previous = signal.signal(signal.SIGTERM, interrupted)
                try:
                    with (mock.patch.object(folders, "create_build_folder", side_effect=allocate_then_cancel),
                          mock.patch.object(folders, "_delete_renamed_folder", side_effect=cancel_then_remove),
                          self.assertRaisesRegex(KeyboardInterrupt, "SIGTERM")):
                        with folders.temporary_build_folder(folders.UniqueBuildFolder("gate-proof-")):
                            pass
                    self.assertEqual(len(paths), 1)
                    path = paths[0]
                    lock = path.with_name(path.name + ".lock")
                    lease = path.with_name(path.name + ".lease.json")
                    if path.exists():
                        self.assertTrue(lock.is_file())
                        record = cast(dict[str, object], json.loads(lease.read_text()))
                        self.assertEqual(record["pid"], os.getpid())
                        self.assertEqual(record["purpose"], "gate-proof-")
                    for staged in path.parent.glob(".removing-*"):
                        if staged.suffix:
                            continue
                        inode = staged.lstat()
                        self.assertTrue(stat.S_ISDIR(inode.st_mode), staged)
                        record = cast(dict[str, object], json.loads(folders.lease_path(staged).read_text()))
                        self.assertEqual(record, {"device": inode.st_dev, "inode": inode.st_ino})
                        lock = staged.with_name(staged.name + ".lock")
                        with build_folder_lock.folder_parent(staged, staged.parent, create=False) as parent:
                            self.assertTrue(build_folder_lock.is_marked_lock(lock.name, parent, lock.lstat()), staged)
                    self.assertEqual(folders.build_folder_state(path), "free")
                finally:
                    release.set()
                    cancel.set()
                    worker.join(timeout=10)
                    _ = signal.signal(signal.SIGTERM, previous)


    def test_authority_readers_follow_current_scratch_copy_and_unit_roots(self) -> None:
        for index in range(2):
            scratch_root = self.root / f"scratch-{index}"
            copies_root = self.root / f"copies-{index}"
            current_run = self.root / f"unit-{index}"
            former_run = self.root / f"delegate-{index}"
            with (mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(scratch_root),
                                               copy_record.COPIES_ENV: str(copies_root)}),
                  mock.patch.object(unit_runs, "new_run_root", return_value=current_run)):
                parents = (folders.ExplicitBuildParent(copy_record.root()),
                           folders.ExplicitBuildParent(copy_record.copies_root()), folders.UnitRunParent())
                for parent, expected in zip(parents, (scratch_root, copies_root, current_run), strict=True):
                    path = folders.create_build_folder(folders.StableOwnerFolder("owner", parent))
                    self.assertEqual(path, expected / "owner")
                    self.assertTrue(path.is_dir())
                self.assertFalse(former_run.exists())

    def test_context_removes_nonempty_read_only_subfolders(self) -> None:
        path = self.root
        try:
            with folders.temporary_build_folder(folders.UniqueBuildFolder("bump-gate-")) as name:
                path = Path(name)
                nested = path / "read-only-copy"
                nested.mkdir()
                _ = (nested / "output").write_text("compiled output")
                nested.chmod(0o500)
                self.assertTrue((nested / "output").is_file())
        finally:
            if path.exists() and path != self.root:
                for nested in path.iterdir():
                    if nested.is_dir():
                        nested.chmod(0o700)
        self.assertNotEqual(path, self.root)
        self.assertFalse(path.exists())

    def test_context_removes_nonempty_mode_zero_folders(self) -> None:
        for restrict_root in (False, True):
            with self.subTest(restrict_root=restrict_root):
                path = self.root
                nested = self.root
                try:
                    with folders.temporary_build_folder(folders.UniqueBuildFolder("bump-gate-")) as path:
                        nested = path / "private-output"
                        nested.mkdir()
                        _ = (nested / "output").write_text("compiled output")
                        nested.chmod(0)
                        if restrict_root:
                            path.chmod(0)
                finally:
                    if path != self.root and path.exists():
                        path.chmod(0o700)
                        if nested.exists():
                            nested.chmod(0o700)
                self.assertNotEqual(path, self.root)
                self.assertFalse(path.exists())

    def test_context_removes_dangling_symlinks_from_read_only_folders(self) -> None:
        path = self.root
        locked = self.root
        try:
            with folders.temporary_build_folder(folders.UniqueBuildFolder("bump-gate-")) as path:
                locked = path / "locked"
                locked.mkdir()
                (locked / "link").symlink_to("missing")
                locked.chmod(0o500)
        finally:
            if path != self.root and path.exists():
                locked.chmod(0o700)
        self.assertNotEqual(path, self.root)
        self.assertFalse(path.exists())

    def test_context_keeps_published_output_when_the_stage_moves(self) -> None:
        destination = self.root / "published shell inputs"
        with folders.temporary_build_folder(folders.UniqueBuildFolder(".shell-stage-")) as name:
            stage = Path(name)
            _ = (stage / "exports.sh").write_text("export FIXTURE=1\n")
            os.replace(stage, destination)
        self.assertFalse(stage.exists())
        self.assertEqual((destination / "exports.sh").read_text(), "export FIXTURE=1\n")

    def test_context_keeps_a_replacement_folder_after_the_stage_moves(self) -> None:
        published = self.root / "published"
        replacement = self.root / "unrelated"
        replacement.mkdir()
        _ = (replacement / "keep").write_text("unrelated output")
        with folders.temporary_build_folder(folders.UniqueBuildFolder("stage-")) as stage:
            _ = (stage / "output").write_text("published output")
            _ = stage.rename(published)
            _ = replacement.rename(stage)
        self.assertEqual((stage / "keep").read_text(), "unrelated output")
        self.assertEqual((published / "output").read_text(), "published output")

    def test_allocation_refuses_a_repository_parent_symlink(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        kinds: tuple[folders.BuildFolderKind, ...] = ("temporary", "standing")
        for kind in kinds:
            with self.subTest(kind=kind):
                parent = self.root / kind
                parent.mkdir()
                (parent / "repo").symlink_to(outside, target_is_directory=True)
                spec = folders.BuildFolderSpec(kind=kind, parent=parent, suffix_length=3,
                                               repository="repo", owner="unit", purpose="proof", suffix="abc")
                with self.assertRaises(OSError):
                    _ = folders.create_build_folder(spec)
                self.assertEqual(list(outside.iterdir()), [])

    def test_context_cleans_its_parent_when_the_parent_path_is_replaced(self) -> None:
        parent = self.root / "parent"
        parent.mkdir()
        moved = self.root / "moved"
        outside = self.root / "outside"
        outside.mkdir()
        request = folders.UniqueBuildFolder("stage-", folders.ExplicitBuildParent(parent))
        with folders.temporary_build_folder(request) as stage:
            _ = parent.rename(moved)
            parent.symlink_to(outside, target_is_directory=True)
            replacement = outside / stage.name
            replacement.mkdir()
            _ = (replacement / "keep").write_text("unrelated output")
        self.assertEqual((replacement / "keep").read_text(), "unrelated output")
        self.assertFalse((moved / stage.name).exists())

    def test_registered_task_uses_scratch_naming_record_and_task_cleanup(self) -> None:
        settings = conf.read("scratch")
        with mock.patch.object(scratch, "target", wraps=scratch.target) as naming:
            path = scratch.new("gate:folder-test", "checkout", scratch_settings=settings)
        naming.assert_called_once_with("gate:folder-test", "checkout", scratch_settings=settings)
        self.assertEqual(path.parent, copy_record.root())
        self.assertTrue(path.name.startswith("gate-folder-test-checkout-"))
        record = scratch.task_of(path)
        self.assertIsInstance(record, copy_record.Registered)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.task, "gate:folder-test")
        self.assertIsInstance(scratch.lifetime(path), scratch.Live)
        self.assertEqual([folder.path for folder in scratch.end("gate:folder-test")], [path])
        self.assertTrue(path.is_dir())

    def test_cli_preserves_spaces_existing_permissions_and_the_one_path_output(self) -> None:
        parent = self.root / "shell parent"
        parent.mkdir()
        unique = self.command("unique", "--prefix", "verify-tree.", "--parent", str(parent))
        self.assertEqual(unique.returncode, 0, unique.stderr)
        path = Path(unique.stdout.strip())
        self.assertEqual(path.parent, parent)
        self.assertTrue(path.is_dir())
        self.assertTrue(path.name.startswith("verify-tree."))
        self.assertEqual(unique.stdout, f"{path}\n")
        owner = parent / "run tmp"
        owner.mkdir(mode=0o700)
        stable = self.command("stable", "--name", "run tmp", "--parent", str(parent))
        self.assertEqual(stable.returncode, 0, stable.stderr)
        self.assertEqual(stable.stdout, f"{owner}\n")
        self.assertEqual(stat.S_IMODE(owner.stat().st_mode), 0o700)

    def test_cli_whole_path_and_run_temp_preserve_existing_output(self) -> None:
        whole = self.root / "inherited parent" / "run tmp"
        made = self.command("stable", "--path", str(whole))
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(made.stdout, f"{whole}\n")
        _ = (whole / "output").write_text("keep whole-path output")
        repeated = self.command("stable", "--path", str(whole))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual((whole / "output").read_text(), "keep whole-path output")
        run = self.root / "unit run"
        named = self.command("run-temp-path", str(run))
        self.assertEqual(named.returncode, 0, named.stderr)
        allocated = self.command("stable", "--run-temp", str(run))
        self.assertEqual(allocated.returncode, 0, allocated.stderr)
        self.assertEqual(allocated.stdout, named.stdout)
        self.assertEqual(Path(allocated.stdout.strip()), unit_runs.run_temp_path(run))
        self.assertTrue(Path(allocated.stdout.strip()).is_dir())

    def test_cli_missing_parent_prints_no_path_and_creates_no_fallback(self) -> None:
        result = self.command("unique", "--prefix", "module-", "--parent", str(self.root / "missing"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn(str(self.root / "missing"), result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_task_uses_the_existing_registry_and_task_end(self) -> None:
        result = subprocess.run([sys.executable, str(Path(scratch.__file__)), "new",
                                 "--task", "gate:shell-folder", "--name", "checkout"],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(result.stdout.strip())
        self.assertEqual(path.parent, copy_record.root())
        record = scratch.task_of(path)
        self.assertIsInstance(record, copy_record.Registered)
        assert isinstance(record, copy_record.Registered)
        self.assertEqual(record.task, "gate:shell-folder")
        self.assertEqual([folder.path for folder in scratch.end("gate:shell-folder")], [path])
        self.assertTrue(path.is_dir())

    def test_names_cannot_escape_the_explicit_parent(self) -> None:
        for name in ("..", "../escape", "/absolute", "bad\x00name"):
            for request in (folders.UniqueBuildFolder(name, folders.ExplicitBuildParent(self.root)),
                            folders.StableOwnerFolder(name, folders.ExplicitBuildParent(self.root))):
                with self.subTest(name=name, request=type(request).__name__), self.assertRaises(ValueError):
                    _ = folders.create_build_folder(request)
        self.assertEqual(list(self.root.iterdir()), [])


    def test_approved_patterns_share_one_naming_function(self) -> None:
        cases: list[tuple[folders.BuildFolderKind, str]] = [
            ("temporary", "hana-key/unit-proof-abcdef"), ("gate", "proof-abcdef"),
            ("standing", "hana-key/unit-gate"), ("editable", "hana-key-unit/proof"),
            ("target", "proof"),
        ]
        for kind, expected in cases:
            with self.subTest(kind=kind):
                spec = folders.BuildFolderSpec(kind=kind, parent=self.root, suffix_length=6,
                                                repository="hana-key", owner="unit", purpose="proof",
                                                suffix="abcdef" if kind in ("temporary", "gate") else "")
                self.assertEqual(folders.build_folder_path(spec), self.root / expected)
        with mock.patch.object(folders, "build_folder_path", wraps=folders.build_folder_path) as naming:
            with folders.temporary_build_folder(folders.UniqueBuildFolder("proof-")):
                pass
        naming.assert_called_once()

    def test_collision_retries_the_same_name_rule(self) -> None:
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=2,
                                       repository="repo", owner="unit", purpose="proof")
        with mock.patch("secrets.choice", side_effect=list("aabb")):
            first = folders.create_build_folder(spec)
        with mock.patch("secrets.choice", side_effect=list("aabb")):
            second = folders.create_build_folder(spec)
        self.assertEqual(first.name, "unit-proof-aa")
        self.assertEqual(second.name, "unit-proof-bb")

    def test_scratch_target_uses_the_shared_name_rule(self) -> None:
        with (mock.patch.object(scratch, "validate_phase_task"),
              mock.patch.object(scratch, "build_folder_path", wraps=folders.build_folder_path) as naming):
            path = scratch.target("gate:proof", "tree")
        naming.assert_called_once()
        self.assertEqual(path.parent, copy_record.root())
        self.assertRegex(path.name, r"^gate-proof-tree-[a-z0-9]{6}$")

    def test_configuration_helper_supplies_missing_files_and_preserves_overrides(self) -> None:
        copied = self.root / "copied-config"
        _ = config_environment(copied, values=FixtureConfigValues.EXACT)
        config = copied / "build_folders.conf"
        config.unlink()
        environment = config_environment(config.parent, values=FixtureConfigValues.EXACT)
        self.assertEqual(environment, {"CONF_DIR": str(config.parent), "MODELS_CONFIG_FILE": ""})
        sources = Path(__file__).resolve().parents[2] / "config"
        admission = config.parent / ADMISSION_CONFIG_FIXTURE.name
        self.assertEqual(conf.read(admission).values(), conf.read(ADMISSION_CONFIG_FIXTURE).values())
        private_profiles = sources.parent / "scripts/lib/fixtures/role_migration/migrated"
        for source in sources.glob("*.conf"):
            if source.name != ADMISSION_CONFIG_FIXTURE.name:
                template = (private_profiles / f"{source.name}.fixture"
                            if source.name in ("models.conf", "cli.conf") else source)
                expected = template.read_bytes()
                if source.name == config.name:
                    private = os.fsencode(copied.resolve() / "build")
                    expected = expected.replace(b"roots.build=~/build", b"roots.build=" + private)
                    expected = expected.replace(b"roots.build.natedev=/build", b"roots.build.natedev=" + private)
                self.assertEqual((config.parent / source.name).read_bytes(), expected)
        _ = write_config_fixture(config, "prefixes.admit-test=admit-test-\nroots.system=/tmp\n")
        original = config.read_text()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        self.assertEqual(folders.FOLDER_PREFIXES["admit-test"], "admit-test-")
        with folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.SystemTemporaryParent())) as path:
            self.assertEqual(path.parent, Path("/tmp"))
            self.assertTrue(path.is_dir())
        self.assertFalse(path.exists())
        _ = config.write_text(original.replace("prefixes.admit-test=admit-test-", "prefixes.admit-test=private-"))
        _ = config_environment(config.parent, values=FixtureConfigValues.EXACT)
        self.assertEqual(folders.FOLDER_PREFIXES["admit-test"], "private-")

    def test_repository_key_keeps_the_fixed_path_name(self) -> None:
        self.assertEqual(folders.repository_key(Path("/fixture/hana")), "hana-e4417bba")
        self.assertEqual(folders.repository_key_for("hana", "/fixture/hana"), "hana-e4417bba")
        self.assertEqual(folders.repository_key_for("hana space%", "/fixture/hana"), "hana space%-e4417bba")

    def test_equal_repository_basenames_have_distinct_keys(self) -> None:
        first = self.root / "first" / "hana"
        second = self.root / "second" / "hana"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(first, target_is_directory=True)
        self.assertNotEqual(folders.repository_key(first), folders.repository_key(second))
        self.assertEqual(folders.repository_key(first), folders.repository_key(alias))

    def test_private_config_without_folder_rules_uses_repository_without_git(self) -> None:
        _ = fixture_live_build_root(self, self.root)
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        original = config.read_text()
        fallback = self.root / "fallback/build_folders.conf"
        _ = write_config_fixture(fallback, "prefixes.verify-hold=verify-hold.{owner}.\n", template="build_folders")
        write_private_build_roots(fallback, self.root.parent, host_name())
        config.unlink()
        run = Path(self.root.anchor) / "outside-test-run"
        with folders.mark_test_run_folder(run):
            for shift_log in ("", str(self.root / "shift-reads")):
                previous_log = conf_reads.set_shift_read_log(shift_log)
                try:
                    for form in (folders.PerUnitBuildFolders(), folders.FixedRepositoryBuildFolders(host_name())):
                        with self.subTest(fixture_processing=bool(shift_log), form=form):
                            root = folders.build_root(form=form).resolve()
                            self.assertTrue(root.is_relative_to(run), f"{root} is outside {run}")
                finally:
                    _ = conf_reads.set_shift_read_log(previous_log)
        original_path = cast(Callable[[str], Path], getattr(conf, "_repository_path"))

        def repository_path(stem: str) -> Path:
            return fallback if stem == "build_folders" else original_path(stem)

        with (mock.patch.object(conf, "_repository_path", side_effect=repository_path),
              mock.patch("subprocess.run", side_effect=AssertionError("Git must not run"))):
            self.assertEqual(folders.FOLDER_PREFIXES["verify-hold"], "verify-hold.{owner}.")
            path = folders.create_build_folder(folders.UniqueBuildFolder("private-"))
        self.assertTrue(path.is_dir())
        self.assertFalse(config.exists())
        _ = config.write_text(original.replace("prefixes.verify-hold=verify-hold.{owner}.",
                                               "prefixes.verify-hold=private.{owner}."))
        self.assertEqual(folders.FOLDER_PREFIXES["verify-hold"], "private.{owner}.")

    def test_fixture_build_root_that_keeps_the_live_value_uses_the_run_folder(self) -> None:
        live = fixture_live_build_root(self, self.root)
        run = live / folders.TEST_RUNS_NAME / "r1"
        outside = Path(os.sep) / "outside-test-run"
        for form in (folders.PerUnitBuildFolders(), folders.FixedRepositoryBuildFolders("mac")):
            with self.subTest(form=form, mark="process"), folders.mark_test_run_folder(run):
                self.assertEqual(folders.build_root(form=form), run / "build")
            with (self.subTest(form=form, mark="environment"),
                  mock.patch.object(testing_marker, "_test_run_folder", None),
                  mock.patch.dict(os.environ, {folders.TEST_RUN_FOLDER_ENV: str(run)})):
                self.assertEqual(folders.build_root(form=form), run / "build")
            with self.subTest(form=form, mark="outside"), folders.mark_test_run_folder(outside):
                self.assertEqual(folders.build_root(form=form), outside / "build")

        checkout = self.root / "checkout"
        (checkout / ".git").mkdir(parents=True)
        target = checkout / "target"
        direct_run = target / folders.TEST_RUNS_NAME / "r1"
        gate_root = self.root / "gate"
        gate_run = gate_root / "run"
        fixed = folders.FixedRepositoryBuildFolders("mac")
        for marked_run in (direct_run, gate_run):
            with (self.subTest(run=marked_run),
                  mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(target), "GATE_STATE_DIR": str(gate_root)}),
                  folders.mark_test_run_folder(marked_run)):
                self.assertEqual(folders.build_root(form=fixed), marked_run / "build")

    def test_fixture_with_the_live_root_may_use_a_folder_outside_it(self) -> None:
        # A test socket folder sits under roots.system, outside the build root (List 431 base red on natedev).
        template = self.root / "template"
        write_private_build_roots(template / "build_folders.conf", self.root / "live", host_name())
        live = folders.build_root(settings=conf.read(template / "build_folders.conf"))
        run = live / folders.TEST_RUNS_NAME / "r1"
        outside, inside = self.root / "sockets", live / "inside"
        outside.mkdir()
        inside.mkdir(parents=True)
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(template)}),
              mock.patch.object(folder_publication, "_template_build_root", return_value=str(live)),
              folders.mark_test_run_folder(run)):
            with folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(outside))) as path:
                self.assertTrue(path.is_dir())
            self.assertFalse(path.exists())
            with (self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"),
                  folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(inside)))):
                pass
        outside_run = self.root / "outside-run"
        outside_run.mkdir()
        repository = self.root / "repository"
        repository_config = repository / "config/build_folders.conf"
        repository_config.parent.mkdir(parents=True)
        _ = repository_config.write_text(f"roots.build={live}\n")
        repository_pin = {"VERIFY_SCRIPT_PIN": str(Path(conf.__file__).resolve().parents[2]),
                          "VERIFY_SCRIPT_REPO": str(repository)}
        with (mock.patch.dict(os.environ, {**repository_pin, "CONF_DIR": str(template)}),
              folders.mark_test_run_folder(outside_run)):
            with self.subTest(run="outside", action="read"):
                self.assertEqual(folders.build_root(), outside_run / "build")
            with self.subTest(run="outside", action="private allocation"):
                parent = folders.ExplicitBuildParent(folders.build_root())
                parent.path.mkdir()
                with folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", parent)) as path:
                    self.assertEqual(path.parent, outside_run / "build")
            with (self.subTest(run="outside", action="live allocation"),
                  self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"),
                  folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(inside)))):
                pass
        sibling = folders.ExplicitBuildParent(live / "example/sibling")
        sibling.path.mkdir(parents=True)
        with mock.patch.dict(os.environ, repository_pin):
            for marked_run in (run, outside_run):
                with (self.subTest(run=marked_run, action="live allocation with private config"),
                      folders.mark_test_run_folder(marked_run),
                      self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"),
                      folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", sibling))):
                    pass
        system_root = conf.read(template / "build_folders.conf").value("roots.system", Path)
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="guest-home-", dir=system_root))).resolve()
        guest_config = self.root / "guest-config"
        guest_root = "roots.build=~/build\nroots.build.natedev=~/build\n"
        _ = write_config_fixture(guest_config / "build_folders.conf", guest_root)
        _ = repository_config.write_text("roots.build=~/build\n")
        # The guest home sits outside the run, so its allocation holds use a state in the run.
        with (self.subTest(run="outside", action="guest allocation"),
              mock.patch.dict(os.environ, {**repository_pin, "CONF_DIR": str(guest_config), "HOME": str(home)}),
              mock.patch.object(folder_publication, "publication_state", return_value=outside_run / "publication-state"),
              folders.mark_test_run_folder(outside_run)):
            root = folders.build_root(form=folders.FixedRepositoryBuildFolders("mac"))
            self.assertEqual(root, home / "build")
            with folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(root))) as path:
                self.assertEqual(path.parent, home / "build")

        _ = repository_config.write_text("# The guest image supplies the build root.\n")
        with (mock.patch.dict(os.environ, {**repository_pin, "CONF_DIR": str(template)}),
              folders.mark_test_run_folder(outside_run)):
            with mock.patch.dict(os.environ, {folders.TEST_LIVE_BUILD_ROOT_ENV: str(live)}):
                with self.subTest(action="allocate in the private build root"):
                    parent = folders.ExplicitBuildParent(folders.build_root())
                    parent.path.mkdir(exist_ok=True)
                    with folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", parent)) as path:
                        self.assertEqual(path.parent, outside_run / "build")
                with (self.subTest(action="refuse allocation in the host build root"),
                      self.assertRaisesRegex(folders.LiveBuildRootInTest, "uses the live build root"),
                      folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", sibling))):
                    pass
            with (self.subTest(action="refuse allocation without a known host build root"),
                  self.assertRaisesRegex(folders.LiveBuildRootInTest, "Cannot determine the host build root")):
                _ = folders.create_build_folder(folders.UniqueBuildFolder("probe-"))

    def test_fixture_with_the_live_root_may_use_a_folder_in_the_test_run_folder(self) -> None:
        # A direct run on natedev keeps its run folder and TMPDIR under /build (List 431 direct-run fault, 12-01).
        template = self.root / "template"
        write_private_build_roots(template / "build_folders.conf", self.root / "live", host_name())
        live = folders.build_root(settings=conf.read(template / "build_folders.conf"))
        run = live / folders.TEST_RUNS_NAME / "r1"
        temporary = run / "tmp" / "builds"
        temporary.mkdir(parents=True)

        def check() -> None:
            with self.subTest(path="claims"):
                with folders.build_folder_creation(run / "review-changes") as claims:
                    self.assertFalse(claims, "The review-changes folder must not claim the live root.")
            with self.subTest(path="tool folder"):
                with folders.tool_folder("review-changes", run) as review:
                    proof = review / "proof"
                    _ = proof.write_text("review output")
                    folders.sweep_temporary_build_folders(run, wait=False)
                    self.assertEqual(proof.read_text(), "review output")
                self.assertNotIn(review, list(run.iterdir()))
                self.assertEqual(list(live.iterdir()), [run.parent])
            with folders.temporary_build_folder(
                    folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(temporary))) as path:
                self.assertTrue(path.is_dir())
                self.assertTrue(path.is_relative_to(run))
            self.assertFalse(path.exists())
            with (self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"),
                  folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(live)))):
                pass

        with (mock.patch.dict(os.environ, {"CONF_DIR": str(template)}),
              mock.patch.object(folder_publication, "_template_build_root", return_value=str(live))):
            with self.subTest(marked="process"), folders.mark_test_run_folder(run):
                check()
            with (self.subTest(marked="environment"), mock.patch.object(testing_marker, "_test_run_folder", None),
                  mock.patch.dict(os.environ, {folders.TEST_RUN_FOLDER_ENV: str(run)})):
                check()

    def test_fixture_with_the_live_root_may_use_a_folder_in_the_gate_module_folder(self) -> None:
        # A gate module and its nested runs can use the live build disk.
        scratch_settings = conf.read("scratch")
        template = self.root / "template"
        write_private_build_roots(template / "build_folders.conf", self.root / "live", host_name())
        live = folders.build_root(settings=conf.read(template / "build_folders.conf"))
        run = live / folders.TEST_RUNS_NAME / "r1"
        module = live / folders.TEST_RUNS_NAME / "g-fixture" / "m0001"
        run.mkdir(parents=True)
        module.mkdir(parents=True)
        inner = module / "fixture"
        inner.mkdir()
        nested = module / "nested" / folders.TEST_RUNS_NAME / "r2"
        nested.mkdir(parents=True)
        peer = module.with_name("m0002")
        peer.mkdir()
        link = module / "peer-link"
        link.symlink_to(peer, target_is_directory=True)

        def probe(parent: Path) -> AbstractContextManager[Path]:
            return folders.temporary_build_folder(folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(parent)))

        with (mock.patch.dict(os.environ, {"CONF_DIR": str(template), folders.TEST_RUN_FOLDER_ENV: str(run),
                                           folders.GATE_MODULE_TEMP_DIR: str(module)}),
              mock.patch.object(testing_marker, "_test_run_folder", None),
              mock.patch.object(folder_publication, "_template_build_root", return_value=str(live))):
            _ = os.environ.pop(folders.GATE_MODULE_FOLDER_ENV, None)
            with self.subTest(path="in the module folder"):
                with probe(module) as path:
                    self.assertTrue(path.is_dir())
                    self.assertTrue(path.is_relative_to(module))
                self.assertFalse(path.exists())
            with self.subTest(path="nested run"), folders.mark_test_run_folder(nested):
                with folders.temporary_build_folder(
                        folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(inner)),
                        keep_on_exit=lambda: True) as path:
                    proof = path / "proof"
                    _ = proof.write_text("fixture data")
                    with scratch.copy_lock(path, scratch_settings=scratch_settings):
                        self.assertEqual(proof.read_text(), "fixture data")
                folders.sweep_temporary_build_folders(inner, wait=False)
                self.assertEqual(list(inner.iterdir()), [])
            for outside in (peer, link):
                with (self.subTest(path=outside.name), folders.mark_test_run_folder(nested),
                      self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"),
                      folders.build_folder_use(outside)):
                    pass
            with (self.subTest(path="outside both folders"),
                  self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"), probe(live)):
                pass
            # A fixture root in the module folder is not the module's live root, so it gets no exception.
            with (self.subTest(path="module folder holds the fixture root"),
                  mock.patch.dict(os.environ, {folders.TEST_RUN_FOLDER_ENV: str(inner / folders.TEST_RUNS_NAME / "r2")}),
                  mock.patch.object(folder_publication, "_template_build_root", return_value=str(inner)),
                  mock.patch.object(folder_publication, "configured_build_root", return_value=inner),
                  self.assertRaisesRegex(folders.LiveBuildRootInTest, "private build root"), probe(inner)):
                pass

    def test_nested_direct_run_uses_only_owned_run_folders(self) -> None:
        live = self.root / "live"
        shared = live / folders.TEST_RUNS_NAME
        shared.mkdir(parents=True)
        parent = testing_folders.PreparedTestRunsParent(shared)
        probe = """
from pathlib import Path
import sys
from scripts.lib import build_folders as folders

action, target = sys.argv[1:]
path = Path(target)
if action == "use":
    with folders.build_folder_use(path):
        pass
elif action == "read after release":
    sys.stdin.read()
    with folders.build_folder_use(path):
        print((path / "proof").read_text())
else:
    request = folders.UniqueBuildFolder("probe-", folders.ExplicitBuildParent(path))
    with folders.temporary_build_folder(request, keep_on_exit=lambda: True) as work:
        proof = work / "proof"
        proof.write_text("fixture data")
        with folders.build_folder_use(work):
            print(proof.read_text())
    folders.sweep_temporary_build_folders(path, wait=False)
    print(", ".join(entry.name for entry in path.iterdir()))
"""
        environment = {**os.environ, folders.TEST_LIVE_BUILD_ROOT_ENV: str(live)}
        for name in (folders.TEST_RUN_FOLDER_ENV, folders.GATE_MODULE_FOLDER_ENV, folders.GATE_MODULE_TEMP_DIR):
            _ = environment.pop(name, None)

        def run(action: str, path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-S", "-c", probe, action, str(path)],
                                  env=env, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

        def refuse(action: str, path: Path, env: dict[str, str]) -> None:
            result = run(action, path, env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            target = str(path) if action == "use" else str(path / "probe-")
            self.assertIn(f"LiveBuildRootInTest: {target}", result.stderr)

        with (testing_folders.test_run_folder(parent) as peer,
              testing_folders.test_run_folder(parent) as outer):
            inner = outer / "inner"
            inner.mkdir()
            link = outer / "peer-link"
            link.symlink_to(peer, target_is_directory=True)
            marked = {**environment, folders.TEST_RUN_FOLDER_ENV: str(inner)}

            with self.subTest(owner="ancestor", marker="missing"):
                result = run("allocate", inner, environment)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["fixture data", ""])

            generic = folders.UniqueBuildFolder("r", folders.ExplicitBuildParent(shared))
            with self.subTest(lease="generic r allocation"), folders.temporary_build_folder(generic) as path:
                refuse("use", path, environment)

            with self.subTest(lease="old lease from the same owner"):
                outer_record = folders.lease_path(outer)
                original = outer_record.read_text()
                old_lease = cast(dict[str, object], json.loads(original))
                _ = old_lease.pop("released")
                _ = outer_record.write_text(json.dumps(old_lease))
                try:
                    refuse("use", outer, environment)
                finally:
                    _ = outer_record.write_text(original)

            lease_path = folders.lease_path(peer)
            lease = cast(dict[str, object], json.loads(lease_path.read_text()))
            with subprocess.Popen([sys.executable, "-S", "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE) as owner:
                start = process_start(owner.pid)
                self.assertIsInstance(start, Started)
                assert isinstance(start, Started)
                _ = lease_path.write_text(json.dumps({**lease, "pid": owner.pid, "process_start": start.start}))
                with self.subTest(owner="unrelated"):
                    refuse("use", peer, marked)
                with self.subTest(owner="unrelated", path="link"):
                    refuse("use", link, marked)
                with self.subTest(owner="unrelated", marker="missing", action="first allocation"):
                    refuse("allocate", peer, environment)
            with self.subTest(owner="ended"):
                refuse("use", peer, marked)
            with self.subTest(owner="none", path="shared parent"):
                refuse("use", shared, marked)

        with self.subTest(lease="released with a marked child"), ExitStack() as children:
            with testing_folders.test_run_folder(parent) as retired:
                _ = (retired / "proof").write_text("fixture data")
                marker = os.environ[folders.TEST_RUN_FOLDER_ENV]
                child = children.enter_context(subprocess.Popen(
                    [sys.executable, "-S", "-c", probe, "read after release", str(retired)],
                    env={**environment, folders.TEST_RUN_FOLDER_ENV: marker},
                    pass_fds=(folders.build_folder_lock_fd(retired),),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))

            with testing_folders.test_run_folder(parent) as later:
                refuse("use", retired, {**environment, folders.TEST_RUN_FOLDER_ENV: str(later)})

            folders.sweep_temporary_build_folders(shared, wait=False)
            output, errors = child.communicate("", timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, 0, output + errors)
            self.assertEqual(output.splitlines(), ["fixture data"])
            folders.sweep_temporary_build_folders(shared, wait=False)
            self.assertEqual(list(shared.iterdir()), [])

        with self.subTest(lease="release write fails"), ExitStack() as run_scope:
            retired = run_scope.enter_context(testing_folders.test_run_folder(parent))
            with (mock.patch.object(folders, "_publish_lease", side_effect=OSError(errno.ENOSPC, "no space for the lease")),
                  self.assertRaises(OSError) as failed_release):
                run_scope.close()
            self.assertEqual(failed_release.exception.errno, errno.ENOSPC)
            with testing_folders.test_run_folder(parent) as later:
                refuse("use", retired, {**environment, folders.TEST_RUN_FOLDER_ENV: str(later)})
            folders.sweep_temporary_build_folders(shared, wait=False)
            self.assertEqual(list(shared.iterdir()), [])

    def test_private_fixture_build_root_that_holds_the_test_run_folder_is_used(self) -> None:
        private = self.root / "private" / "build"
        run = private / folders.TEST_RUNS_NAME / "r1"
        run.mkdir(parents=True)
        write_private_build_roots(Path(os.environ["CONF_DIR"]) / "build_folders.conf", private.parent, host_name())
        with folders.mark_test_run_folder(run):
            self.assertEqual(folders.build_root(), private)
        with (mock.patch.object(testing_marker, "_test_run_folder", None),
              mock.patch.dict(os.environ, {folders.TEST_RUN_FOLDER_ENV: str(run)})):
            self.assertEqual(folders.build_root(), private)

    def test_build_root_without_a_fixture_configuration_is_not_checked(self) -> None:
        live = self.root / "live" / "build"
        run = live / folders.TEST_RUNS_NAME / "r1"
        run.mkdir(parents=True)
        write_private_build_roots(Path(os.environ["CONF_DIR"]) / "build_folders.conf", live.parent, host_name())
        settings = conf.read_or_repository("build_folders")
        with folders.mark_test_run_folder(run), mock.patch.dict(os.environ):
            del os.environ["CONF_DIR"]
            self.assertEqual(folders.build_root(settings=settings), live)

    def test_folder_rules_keep_the_live_config_reader_without_a_private_override(self) -> None:
        home = self.root / "home"
        _ = write_config_fixture(home / ".claude/config/build_folders.conf",
                                 "prefixes.verify-hold=private.{owner}.\n")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            _ = os.environ.pop("CONF_DIR", None)
            self.assertEqual(folders.FOLDER_PREFIXES["verify-hold"], "private.{owner}.")

    def test_naming_reads_changed_configuration_at_use(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = config.write_text(config.read_text().replace("patterns.temporary={repository}/{owner}-{purpose}-{suffix}",
                                                       "patterns.temporary={repository}/{purpose}-{owner}-{suffix}"))
        spec = folders.BuildFolderSpec(kind="temporary", parent=self.root, suffix_length=3,
                                       repository="repo", owner="unit", purpose="proof", suffix="xyz")
        self.assertEqual(folders.build_folder_path(spec), self.root / "repo" / "proof-unit-xyz")

    def test_run_removes_work_on_success_and_failure_and_records_owner(self) -> None:
        probe = """import json, os, pathlib, sys
path = pathlib.Path.cwd()
assert str(path) == os.environ['BUILD_FOLDER']
marker = json.loads((path / '.build-folder-owner.json').read_text())
assert marker['pid'] == os.getppid()
assert marker['start_time'] == pathlib.Path('/proc/%s/stat' % marker['pid']).read_text().rsplit(')',1)[1].split()[19]
assert marker['boot_id'] == pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
print(json.dumps({'path': str(path), 'owner': marker['owner']}))
sys.exit(int(sys.argv[1]))
"""
        for status in (0, 7):
            with self.subTest(status=status):
                result = self.command("run", "--owner", "unit", "--name", "proof", "--", sys.executable,
                                      "-c", probe, str(status))
                self.assertEqual(result.returncode, status, result.stderr)
                record = cast(dict[str, str], json.loads(result.stdout))
                self.assertEqual(record["owner"], "unit")
                self.assertFalse(Path(record["path"]).exists())

    def test_run_stops_and_reaps_an_escaped_descendant(self) -> None:
        probe = """import os, pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, '-c', 'import os, signal; os.setsid(); print(os.getpid(), flush=True); signal.pause()'], stdout=subprocess.PIPE, text=True)
assert child.stdout is not None
print(str(pathlib.Path.cwd()), child.stdout.readline().strip(), flush=True)
os._exit(0)
"""
        result = self.command("run", "--owner", "unit", "--name", "proof", "--", sys.executable, "-c", probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        path, child_pid = result.stdout.split()
        self.assertFalse(Path(path).exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_pid), 0)

    def test_run_group_stop_leaves_only_free_recorded_residue(self) -> None:
        probe = "import os, pathlib, signal; print(str(pathlib.Path.cwd()), os.getpid(), flush=True); signal.pause()"

        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGKILL):
            with self.subTest(signal=number):
                process = self.enterContext(launch(
                    with_default_sigint([sys.executable, str(Path(folders.__file__)), "run", "--owner", "unit",
                                         "--name", "proof", "--", sys.executable, "-c", probe]),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                try:
                    assert process.stdout is not None
                    descriptor = process.stdout.fileno()
                    deadline = time.monotonic() + 10
                    ready = bytearray()
                    while b"\n" not in ready:
                        remaining = deadline - time.monotonic()
                        self.assertTrue(
                            remaining > 0 and select.select([descriptor], [], [], remaining)[0],
                            "The child did not write a readiness line within 10 seconds",
                        )
                        chunk = os.read(descriptor, select.PIPE_BUF)
                        if not chunk:
                            break
                        ready.extend(chunk)
                    line, newline, _ = ready.partition(b"\n")
                    self.assertTrue(newline, "The child closed stdout before writing a complete readiness line")
                    path, child_pid = os.fsdecode(bytes(line)).split()
                    process_group.send_process_group(process.pid, number)
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, -number, stdout + stderr)
                    folder = Path(path)
                    self.assertEqual(folders.build_folder_state(folder), "free")
                    if folder.exists():
                        self.assertTrue(folder.with_name(folder.name + ".lease.json").is_file())
                    from scripts.lib import process_start

                    try:
                        descriptor = os.pidfd_open(int(child_pid))
                    except ProcessLookupError:
                        pass
                    else:
                        try:
                            self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0])
                        finally:
                            os.close(descriptor)
                    self.assertIsInstance(process_start.process_start(int(child_pid)), (process_start.Gone, process_start.Zombie))
                    folders.sweep_temporary_build_folders(folder.parent)
                    self.assertFalse(folder.exists())
                    self.assertFalse(folder.with_name(folder.name + ".lease.json").exists())
                    self.assertFalse(folder.with_name(folder.name + ".lock").exists())
                finally:
                    process.close()

    def test_a_sweep_without_wait_tries_a_held_lock_once(self) -> None:
        held = folders.create_build_folder(folders.UniqueBuildFolder("sweep-held-"))
        self.addCleanup(_release_folder, held)
        free = folders.create_build_folder(folders.UniqueBuildFolder("sweep-free-"))
        _release_folder(free)
        # A free folder that holds a held lease below it is kept.
        outer = folders.create_build_folder(folders.UniqueBuildFolder("sweep-outer-"))
        inner = folders.create_build_folder(folders.UniqueBuildFolder(
            "sweep-inner-", folders.ExplicitBuildParent(outer)))
        self.addCleanup(_release_folder, inner)
        _release_folder(outer)
        # A free folder with an unreadable folder below it is kept, and the sweep goes on to the next folder.
        unreadable = folders.create_build_folder(folders.UniqueBuildFolder("sweep-a-unreadable-"))
        _release_folder(unreadable)
        closed = unreadable / "closed"
        closed.mkdir(mode=0)
        self.addCleanup(closed.chmod, 0o700)
        with mock.patch("time.sleep", side_effect=AssertionError("waited on a held lock")):
            folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertTrue(held.is_dir())
        self.assertFalse(free.exists())
        self.assertTrue(inner.is_dir())
        self.assertTrue(closed.is_dir())

    def test_a_sweep_keeps_a_child_allocated_after_the_first_scan(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested):
                outer = folders.create_build_folder(folders.UniqueBuildFolder("sweep-outer-"))
                _release_folder(outer)
                parent = outer / "unmanaged" if nested else outer
                parent.mkdir(exist_ok=True)
                child = parent / ("sync" if nested else "late-child")
                request = folders.StableOwnerFolder(child.name, folders.ExplicitBuildParent(parent))
                scan = cast(Callable[..., object], folders.hold_child_leases_at)

                def allocate_after_scan(path: Path, *args: object, **kwargs: object) -> object:
                    result = scan(path, *args, **kwargs)
                    if path == outer:
                        made = folders.create_build_folder(request)
                        self.addCleanup(_release_folder, made)
                    return result

                with mock.patch.object(folders, "hold_child_leases_at", side_effect=allocate_after_scan):
                    folders.sweep_temporary_build_folders(self.root, wait=False)
                self.assertTrue(outer.is_dir())
                self.assertTrue(child.is_dir())
                self.assertEqual(folders.build_folder_state(child), "held")
                _release_folder(child)

    def test_staging_prevents_allocation_from_a_relative_temporary_parent(self) -> None:
        _ = write_config_fixture(conf.path("build_folders"), f"roots.scratch={self.root}\n")
        target = folders.create_build_folder(folders.UniqueBuildFolder("outer-"))
        _release_folder(target)
        scan = cast(Callable[..., object], folders.hold_child_leases_at)
        allocated: list[Path] = []
        attempts: list[Path] = []

        def allocate_after_scan(path: Path, *args: object, **kwargs: object) -> object:
            result = scan(path, *args, **kwargs)
            if path != target:
                attempts.append(path)
                try:
                    child = folders.create_build_folder(folders.StableOwnerFolder(
                        "late", folders.InheritedTemporaryParent()))
                except (OSError, ValueError):
                    pass
                else:
                    allocated.append(child)
                    self.addCleanup(_release_folder, child)
            return result

        with (chdir(target), mock.patch.dict(os.environ, {"TMPDIR": "."}),
              mock.patch.object(folders, "hold_child_leases_at", side_effect=allocate_after_scan)):
            folders.sweep_temporary_build_folders(self.root, wait=False)

        self.assertEqual(len(attempts), 1)
        self.assertEqual(allocated, [])
        self.assertFalse(target.exists())

    def test_allocation_retries_a_renamed_parent_once(self) -> None:
        for replacements in (1, 2):
            with self.subTest(replacements=replacements):
                parent = self.root / f"parent-{replacements}"
                parent.mkdir()
                child = parent / "child"
                former: list[Path] = []
                open_lock = build_folder_lock.open_lock

                def replace_parent(path: Path, directory: int, *, create: bool) -> int:
                    descriptor = open_lock(path, directory, create=create)
                    if path == child and create and len(former) < replacements:
                        former.append(parent.rename(self.root / f"old-{replacements}-{len(former)}"))
                        parent.mkdir()
                    return descriptor

                request = folders.StableOwnerFolder(child.name, folders.ExplicitBuildParent(parent))
                with mock.patch.object(build_folder_lock, "open_lock", side_effect=replace_parent):
                    if replacements == 2:
                        with self.assertRaises(FileNotFoundError):
                            _ = folders.create_build_folder(request)
                    else:
                        made = folders.create_build_folder(request)
                        self.addCleanup(_release_folder, made)
                        self.assertEqual(made, child)
                        self.assertTrue(child.is_dir())
                        self.assertEqual(folders.build_folder_state(child), "held")
                self.assertEqual(len(former), replacements)
                for moved in former:
                    self.assertFalse((moved / child.name).exists())
                    self.assertEqual(folders.build_folder_state(moved / child.name), "free")

    def test_a_sibling_can_allocate_while_a_sweep_checks_the_target(self) -> None:
        target = folders.create_build_folder(folders.StableOwnerFolder(
            "target", folders.ExplicitBuildParent(self.root)))
        _release_folder(target)
        request = folders.StableOwnerFolder("sibling", folders.ExplicitBuildParent(self.root))
        sibling = self.root / "sibling"
        scan = cast(Callable[..., object], folders.hold_child_leases_at)

        def allocate_sibling(path: Path, *args: object, **kwargs: object) -> object:
            result = scan(path, *args, **kwargs)
            if path == target:
                with scratch.directory_record_lock(self.root, wait=False) as record:
                    self.assertTrue(record)
                    self.addCleanup(_release_folder, folders.create_build_folder(request))
                    child = folders.create_build_folder(folders.StableOwnerFolder(
                        "late", folders.ExplicitBuildParent(target)))
                    self.addCleanup(_release_folder, child)
            return result

        with mock.patch.object(folders, "hold_child_leases_at", side_effect=allocate_sibling):
            folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertTrue(sibling.is_dir())
        self.assertEqual(folders.build_folder_state(sibling), "held")
        self.assertTrue((target / "late").is_dir())
        self.assertEqual(folders.build_folder_state(target / "late"), "held")

    def test_a_sweep_keeps_the_hidden_tree_when_the_original_path_is_taken(self) -> None:
        target = folders.create_build_folder(folders.UniqueBuildFolder("occupied-"))
        _release_folder(target)
        scan = cast(Callable[..., object], folders.hold_child_leases_at)

        def fill_original_path(path: Path, *args: object, **kwargs: object) -> object:
            if path != target:
                target.mkdir()
                _ = (target / "replacement").write_text("keep")
            return scan(path, *args, **kwargs)

        def reserve_late_child(path: Path, *args: object, **kwargs: object) -> object:
            result = fill_original_path(path, *args, **kwargs)
            if path == target:
                with build_folder_lock.folder_parent(target / "cargo", target, create=False) as parent:
                    lock = build_folder_lock.open_lock(target / "cargo", parent, create=True)
                self.addCleanup(os.close, lock)
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                build_folder_lock.mark_lock(lock)
            return result

        with (mock.patch.object(folders, "hold_child_leases_at", side_effect=reserve_late_child),
              mock.patch("sys.stderr", new_callable=io.StringIO) as report):
            folders.sweep_temporary_build_folders(self.root, wait=False)
        hidden_trees = [item for item in self.root.glob(".removing-*") if item.is_dir()]
        self.assertEqual(len(hidden_trees), 1)
        hidden = hidden_trees[0]
        self.assertIn(str(hidden), report.getvalue())
        self.assertTrue((hidden / "cargo.lock").is_file())
        self.assertEqual((target / "replacement").read_text(), "keep")

    def test_a_sweep_rechecks_a_hidden_tree_before_removing_it(self) -> None:
        hidden = self.root / ".removing-123-0123456789abcdef"
        child = hidden / "child"
        child.mkdir(parents=True)
        # A lease record without the staging lock does not identify a staged tree.
        folders.lease_path(hidden).touch()
        folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertTrue(child.is_dir())
        with build_folder_lock.folder_parent(hidden, self.root, create=False) as directory:
            lock = build_folder_lock.open_lock(hidden, directory, create=True)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                build_folder_lock.mark_lock(lock)
            finally:
                os.close(lock)
        with (hidden / "child.lock").open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            folders.sweep_temporary_build_folders(self.root, wait=False)
            self.assertTrue(child.is_dir())
        folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertFalse(hidden.exists())

    def staged_tree(self) -> Path:
        path = self.root / ".removing-123-0123456789abcdef"
        path.mkdir()
        with path.with_suffix(".lock").open("wb") as lock:
            build_folder_lock.mark_lock(lock.fileno())
        return path

    def test_legacy_stage_recovers_under_current_lease(self) -> None:
        hidden = self.staged_tree()
        child = hidden / "output"
        child.mkdir()
        with folders.use_build_root(self.root):
            names = folders.publication_names((child,))
            self.assertTrue(names)
            with folders.hold_publication_names(names):
                Context().run(self._sweep_fixture_as_build_root)
                self.assertTrue(child.is_dir())
                self.assertTrue(hidden.with_suffix(".lock").is_file())
            folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertFalse(hidden.exists())
        self.assertFalse(hidden.with_suffix(".lock").exists())
        self.assertFalse(folders.lease_path(hidden).exists())

    def test_stage_recovery_retires_a_temporary_lease_file(self) -> None:
        hidden = self.staged_tree()
        info = hidden.stat()
        lease = folders.lease_path(hidden)
        partial = lease.with_name(lease.name + ".0123456789abcdef.tmp")
        fields = json.dumps({"device": info.st_dev, "inode": info.st_ino})
        _ = lease.write_text(fields)
        _ = partial.write_text(fields)

        source = self.root / "candidate"
        self.assertTrue(folders.recover_staged_folder(source, hidden.name, info.st_dev, info.st_ino))
        self.assertFalse(hidden.exists())
        self.assertFalse(partial.exists())
        self.assertFalse(lease.exists())
        self.assertFalse(hidden.with_suffix(".lock").exists())

    def _sweep_fixture_as_build_root(self) -> None:
        with folders.use_build_root(self.root):
            folders.sweep_temporary_build_folders(self.root, wait=False)

    def test_recovery_keeps_changed_legacy_lock(self) -> None:
        hidden = self.staged_tree()
        source = self.root / "candidate"
        info = hidden.stat()
        lease = folders.lease_path(hidden)
        _ = lease.write_text(json.dumps({"device": info.st_dev, "inode": info.st_ino}))
        lock = hidden.with_suffix(".lock")
        replacement = self.root / "replacement.lock"
        _ = replacement.write_text("keep")

        def replace_lock(tree: folders.CheckedRemovalTree) -> None:
            tree.remove()
            _ = replacement.replace(lock)

        with (folders.use_build_root(self.root),
              folders.authorized_removal_parent(source) as parent):
            self.assertFalse(folders.recover_staged_folder(
                source, hidden.name, info.st_dev, info.st_ino, parent=parent, delete=replace_lock))
        self.assertEqual(lock.read_text(), "keep")
        self.assertTrue(lease.is_file())

    def test_recovery_refuses_a_detached_parent_descriptor(self) -> None:
        parent_path = self.root / "parent"
        stage = parent_path / self.staged_tree().name
        parent_path.mkdir()
        _ = (self.root / stage.name).rename(stage)
        _ = (self.root / (stage.name + ".lock")).rename(stage.with_suffix(".lock"))
        source = parent_path / "candidate"
        identity = stage.stat()
        _ = folders.lease_path(stage).write_text(json.dumps({"device": identity.st_dev, "inode": identity.st_ino}))
        moved = self.root / "moved"
        with (folders.use_build_root(self.root),
              folders.authorized_removal_parent(source) as parent):
            _ = parent_path.rename(moved)
            parent_path.mkdir()
            self.assertFalse(folders.recover_staged_folder(
                source, stage.name, identity.st_dev, identity.st_ino, parent=parent))
        self.assertTrue((moved / stage.name).is_dir())
        self.assertEqual(list(parent_path.iterdir()), [])

    def test_ordinary_removal_refuses_a_detached_parent_descriptor(self) -> None:
        parent_path = self.root / "parent"
        source = parent_path / "candidate"
        source.mkdir(parents=True)
        moved = self.root / "moved"
        with folders.use_build_root(self.root), folders.authorized_removal_parent(source) as parent:
            _ = parent_path.rename(moved)
            source.mkdir(parents=True)
            result = folders.remove_build_folder_result(source, wait=False, parent=parent)
        self.assertEqual(result, folders.FolderRemovalResult.PROTECTED)
        self.assertEqual(list(moved.iterdir()), [moved / source.name])
        self.assertEqual(list(parent_path.iterdir()), [source])

    def test_removal_reports_a_stage_sidecar_that_cannot_be_unlinked(self) -> None:
        source = self.root / "candidate"
        source.mkdir()
        stage = folders.removal_stage_path(source)
        lease = folders.lease_path(stage)
        unlink = os.unlink

        def keep_stage_lease(name: str, *, dir_fd: int | None = None) -> None:
            if name == lease.name and dir_fd is not None:
                raise PermissionError("cannot unlink the stage lease")
            unlink(name, dir_fd=dir_fd)

        with (mock.patch.object(folders, "removal_stage_path", return_value=stage),
              mock.patch.object(os, "unlink", side_effect=keep_stage_lease)):
            result = folders.remove_build_folder_result(source, wait=False)
        self.assertEqual(result, folders.FolderRemovalResult.CLEANUP_KEPT)
        self.assertFalse(source.exists())
        self.assertFalse(stage.exists())
        self.assertTrue(lease.is_file())
        self.assertTrue(stage.with_suffix(".lock").is_file())

    def test_source_cleanup_keeps_replaced_sidecars(self) -> None:
        for present, suffix in ((False, ".lease.json"), (True, ".lock")):
            with self.subTest(present=present, sidecar=suffix):
                source = self.root / f"candidate-{present}"
                if present:
                    source.mkdir()
                lock = source.with_suffix(".lock")
                lease = folders.lease_path(source)
                lock.touch()
                _ = lease.write_text("{}")
                replacement = self.root / "replacement"
                _ = replacement.write_text("keep")

                def replace_sidecar(path: Path) -> None:
                    _ = replacement.replace(path.with_name(path.name + suffix))

                result = folders.remove_build_folder_result(source, wait=False, before_release=replace_sidecar)
                self.assertEqual(result, folders.FolderRemovalResult.LOCK_CHANGED)
                self.assertEqual(source.with_name(source.name + suffix).read_text(), "keep")
                self.assertTrue(lock.exists())
                self.assertTrue(lease.exists())

    @unittest.skipUnless(sys.platform == "linux", "Linux identifies file mounts by mount ID.")
    def test_a_sweep_keeps_all_files_in_the_staged_sibling_with_a_file_mount(self) -> None:
        hidden = self.staged_tree()
        ordinary = self.root / ".removing-124-0123456789abcdef"
        ordinary.mkdir()
        with ordinary.with_suffix(".lock").open("wb") as lock:
            build_folder_lock.mark_lock(lock.fileno())
        canary, mounted = hidden / "canary", hidden / "mounted"
        _ = canary.write_text("keep")
        mounted.touch()
        identity = mounted.stat()
        mount_id = removal_guard.mount_id

        def file_mount(descriptor: int) -> str:
            return "mounted file" if os.path.samestat(identity, os.fstat(descriptor)) else mount_id(descriptor)

        with (mock.patch.object(folder_publication, "linux_mount_points", return_value={Path("/"), mounted}),
              mock.patch.object(removal_guard, "mount_id", side_effect=file_mount)):
            folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertFalse(ordinary.exists())
        self.assertEqual(canary.read_text(), "keep")
        self.assertTrue(os.path.samestat(mounted.stat(), identity))
        self.assertTrue(hidden.with_suffix(".lock").is_file())

    @unittest.skipUnless(sys.platform == "linux", "Linux identifies file mounts by mount ID.")
    def test_saved_intent_keeps_every_file_beside_a_staged_file_mount(self) -> None:
        hidden = self.staged_tree()
        source = self.root / "candidate"
        info = hidden.stat()
        _ = folders.lease_path(hidden).write_text(json.dumps({"device": info.st_dev, "inode": info.st_ino}))
        canary, mounted = hidden / "canary", hidden / "mounted"
        _ = canary.write_text("keep")
        mounted.touch()
        identity = mounted.stat()
        mount_id = removal_guard.mount_id

        def file_mount(descriptor: int) -> str:
            return "mounted file" if os.path.samestat(identity, os.fstat(descriptor)) else mount_id(descriptor)

        with (mock.patch.object(folder_publication, "linux_mount_points", return_value={Path("/"), mounted}),
              mock.patch.object(removal_guard, "mount_id", side_effect=file_mount),
              folders.authorized_removal_parent(source) as parent):
            self.assertFalse(folders.recover_staged_folder(source, hidden.name, info.st_dev, info.st_ino, parent=parent))
        self.assertEqual(canary.read_text(), "keep")
        self.assertTrue(os.path.samestat(identity, mounted.stat()))
        with folders.authorized_removal_parent(source) as parent:
            self.assertTrue(folders.recover_staged_folder(source, hidden.name, info.st_dev, info.st_ino, parent=parent))
        self.assertFalse(hidden.exists())

    def test_a_folder_probe_has_no_removal_operation(self) -> None:
        folder = self.root / "candidate"
        folder.mkdir()
        expected = folder.stat()
        with folders.folder_removal_lease(folder, wait=False) as probe:
            self.assertIsInstance(probe, folders.UnreservedRemovalFolder)
            self.assertFalse(hasattr(probe, "remove_tree"))
        with folders.folder_removal_lease(folder, wait=False, authorize_removal=True) as lease:
            assert isinstance(lease, folders.AuthorizedFolderRemovalLease)
            self.assertTrue(lease.remove_tree(folder, expected))
        self.assertFalse(folder.exists())

    def test_a_sweep_keeps_a_replacement_after_the_staging_lock_is_removed(self) -> None:
        hidden = self.staged_tree()
        lock = hidden.with_suffix(".lock")
        open_path = os.open
        replacements: list[Path] = []

        def replace_staged_tree(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                                flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == lock.name and flags & os.O_RDWR and not replacements:
                hidden.rmdir()
                lock.unlink()
                hidden.mkdir()
                replacement = hidden / "replacement"
                _ = replacement.write_text("keep the replacement")
                replacements.append(replacement)
            return open_path(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(os, "open", side_effect=replace_staged_tree):
            folders.sweep_temporary_build_folders(self.root, wait=False)

        [replacement] = replacements
        self.assertTrue(replacement.is_file())
        self.assertEqual(replacement.read_text(), "keep the replacement")
        self.assertFalse(lock.exists())

    def test_a_sweep_recovers_a_staged_tree_with_a_mode_zero_child(self) -> None:
        hidden = self.staged_tree()
        closed = hidden / "closed"
        closed.mkdir()
        _ = (closed / "output").write_text("staged output")
        closed.chmod(0)
        try:
            folders.sweep_temporary_build_folders(self.root, wait=False)
            self.assertFalse(hidden.exists())
            self.assertFalse(hidden.with_suffix(".lock").exists())
        finally:
            if closed.exists():
                closed.chmod(0o700)

    def test_a_sweep_keeps_a_replacement_at_the_checked_staging_path(self) -> None:
        hidden = self.staged_tree()
        moved = self.root / "moved"
        _ = (hidden / "original").write_text("original output")
        delete = cast(Callable[..., None], getattr(folders, "_delete_renamed_folder"))

        def replace_before_deletion(*args: object, **kwargs: object) -> None:
            _ = hidden.rename(moved)
            hidden.mkdir()
            _ = (hidden / "replacement").write_text("replacement output")
            delete(*args, **kwargs)

        with mock.patch.object(folders, "_delete_renamed_folder", side_effect=replace_before_deletion):
            folders.sweep_temporary_build_folders(self.root, wait=False)

        self.assertTrue(hidden.is_dir())
        self.assertEqual((hidden / "replacement").read_text(), "replacement output")
        self.assertEqual((moved / "original").read_text(), "original output")
        self.assertTrue(hidden.with_suffix(".lock").is_file())
        folders.sweep_temporary_build_folders(self.root, wait=False)
        self.assertEqual((hidden / "replacement").read_text(), "replacement output")
        self.assertTrue(folders.lease_path(hidden).is_file())

    def test_plain_removal_keeps_a_held_child(self) -> None:
        path = self.root / "tree"
        path.mkdir()
        request = folders.StableOwnerFolder("child", folders.ExplicitBuildParent(path))
        child = folders.create_build_folder(request)
        self.addCleanup(_release_folder, child)
        result = self.command("remove", str(path))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(child.is_dir())
        self.assertEqual(folders.build_folder_state(child), "held")

    def test_generic_removal_cannot_use_the_direct_test_sweep_grant(self) -> None:
        home = self.root.parent / "home"
        home.mkdir()
        _ = write_config_fixture(conf.path("build_folders"), "".join(
            f"roots.{key}={home / key}\n"
            for key in ("system", "scratch", "copies", "workspace", "session", "session.natedev")
        ))
        guest_root = ContextVar("guest_removal_root", default=folders.NoGuestRemovalRoot.UNSET)
        gate_run = self.root / folders.GATE_TEST_RUNS_NAME / "run"
        gate_run.mkdir(parents=True)
        direct_parent = self.root / folders.TEST_RUNS_NAME
        direct_parent.mkdir()
        sibling = self.root / "sibling"
        sibling.mkdir()
        request = folders.UniqueBuildFolder("r", folders.ExplicitBuildParent(direct_parent))

        with (folders.use_build_root(self.root.parent / "build"),
              mock.patch.object(folder_publication, "guest_removal_root", guest_root),
              mock.patch.dict(os.environ, {"HOME": str(home)})):
            _ = os.environ.pop("GUEST_REMOVAL_ROOT", None)
            _ = os.environ.pop("GUEST_REMOVAL_IDENTITY", None)
            with folders.temporary_build_folder(request, keep_on_exit=lambda: True) as stale:
                pass
            with mock.patch.dict(os.environ, {"TMPDIR": str(gate_run), folders.TEST_RUN_FOLDER_ENV: str(gate_run)}):
                for path in (direct_parent, stale, sibling):
                    with self.subTest(path=path):
                        self.assertFalse(folders.remove_build_folder(path, wait=False))
                        self.assertTrue(path.is_dir())
                folders.sweep_temporary_build_folders(direct_parent, wait=False)

        self.assertFalse(stale.exists())
        self.assertTrue(direct_parent.is_dir())
        self.assertTrue(sibling.is_dir())

    def test_output_reservation_retries_after_a_parent_rename(self) -> None:
        parent = self.root / "unit"
        parent.mkdir()
        path = parent / "output"
        old = self.root / "former-unit"
        open_lock = build_folder_lock.open_lock

        def rename_parent(path_to_lock: Path, directory: int, *, create: bool) -> int:
            descriptor = open_lock(path_to_lock, directory, create=create)
            if path_to_lock == path and create and not old.exists():
                _ = parent.rename(old)
            return descriptor

        with mock.patch.object(build_folder_lock, "open_lock", side_effect=rename_parent):
            with folders.folder_removal_lease(path, create=True, root=self.root, wait=False) as lease:
                self.assertIsInstance(lease, folders.HeldFolderRemovalLease)
                self.assertEqual(folders.build_folder_state(path), "held")
                self.assertEqual(folders.build_folder_state(old / path.name), "free")

    def test_output_reservation_retries_when_the_parent_moves_before_open(self) -> None:
        parent = self.root / "new-unit"
        output = parent / "output"
        former = self.root / "former-unit"
        mkdir = os.mkdir

        def move_parent(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], mode: int = 0o777, *,
                        dir_fd: int | None = None) -> None:
            mkdir(path, mode, dir_fd=dir_fd)
            if path == parent.name and not former.exists():
                _ = parent.rename(former)

        with mock.patch.object(os, "mkdir", side_effect=move_parent):
            with folders.folder_removal_lease(output, create=True, root=self.root, wait=False) as lease:
                self.assertIsInstance(lease, folders.HeldFolderRemovalLease)
                self.assertEqual(folders.build_folder_state(output), "held")
        self.assertTrue(former.is_dir())
        self.assertEqual(list(former.iterdir()), [])

    def test_scratch_can_lock_the_record_during_removal(self) -> None:
        path = self.root / "scratch" / "scratch-source"
        path.mkdir(parents=True)
        write_record = folders.write_checked_removal_text
        request = folders.StableOwnerFolder("late", folders.ExplicitBuildParent(path))

        def allocate_before_removal(parent: folders.AuthorizedRemovalParent, name: str, text: str) -> None:
            write_record(parent, name, text)
            if parent.path == path.parent and name == scratch.removal_mark(path).name:
                child = folders.create_build_folder(request)
                self.addCleanup(_release_folder, child)

        with scratch.removal_lock(path) as idle:
            self.assertTrue(idle)
            with scratch.directory_record_lock(path, wait=False) as record:
                self.assertTrue(record)
                with (mock.patch.object(folders, "write_checked_removal_text", side_effect=allocate_before_removal),
                      self.assertRaisesRegex(scratch.ScratchError, "busy: a lease")):
                    scratch.remove_with_cargo_output(path)
        self.assertTrue((path / "late").is_dir())
        self.assertEqual(folders.build_folder_state(path / "late"), "held")

    def test_the_style_collector_can_take_sync_lock(self) -> None:
        from scripts.lint import sweep

        path = self.root / "source"
        path.mkdir()
        target = folders.create_build_folder(folders.StableOwnerFolder(
            scratch.STYLE_TARGET_NAME, folders.ExplicitBuildParent(path)))
        _release_folder(target)
        (target / scratch.STYLE_LOCK_NAME).touch()
        scan = cast(Callable[..., object], folders.hold_child_leases_at)
        child = target / "late"

        def allocate_after_scan(folder: Path, *args: object, **kwargs: object) -> object:
            result = scan(folder, *args, **kwargs)
            if folder == target:
                request = folders.StableOwnerFolder(child.name, folders.ExplicitBuildParent(target))
                self.addCleanup(_release_folder, folders.create_build_folder(request))
            return result

        with folders.folder_removal_lease(path, children=True, wait=False) as lease:
            self.assertNotIsInstance(lease, folders.RefusedRemovalLease)
            locks = sweep.lock_trees([str(target)])
            if not isinstance(locks, sweep.TargetLocksAcquired):
                self.fail(f"the style lock was held: {locks}")
            self.addCleanup(sweep.release, locks.held)
        with mock.patch.object(folders, "hold_child_leases_at", side_effect=allocate_after_scan):
            folders.sweep_temporary_build_folders(path, wait=False)
        self.assertTrue(child.is_dir())
        _release_folder(child)
        folders.sweep_temporary_build_folders(path, wait=False)
        self.assertFalse(target.exists())

    def test_a_style_target_sync_lease_keeps_its_tree(self) -> None:
        for evidence in ("folder", "record"):
            with self.subTest(evidence=evidence):
                path = self.root / evidence
                target = path / scratch.STYLE_TARGET_NAME
                target.mkdir(parents=True)
                if evidence == "folder":
                    (target / "sync").mkdir()
                else:
                    folders.lease_path(target / "sync").touch()
                with (target / scratch.STYLE_LOCK_NAME).open("wb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertFalse(folders.remove_build_folder(path, wait=False))
                self.assertTrue(target.is_dir())
                self.assertTrue(folders.remove_build_folder(path, wait=False))

    def test_temporary_cleanup_keeps_a_held_child_under_an_unreadable_directory(self) -> None:
        with folders.temporary_build_folder(folders.UniqueBuildFolder("outer-")) as outer:
            nested = outer / "nested"
            nested.mkdir()
            child = folders.create_build_folder(folders.StableOwnerFolder(
                "child", folders.ExplicitBuildParent(nested)))
            self.addCleanup(_release_folder, child)
            nested.chmod(0)
        self.assertTrue(outer.is_dir())
        try:
            self.assertEqual(stat.S_IMODE(nested.stat().st_mode), 0)
        finally:
            if nested.is_dir():
                nested.chmod(0o700)
        self.assertTrue(child.is_dir())
        self.assertEqual(folders.build_folder_state(child), "held")

    def test_a_lock_removed_after_its_open_is_not_current(self) -> None:
        real_open = os.open
        for action in ("sweep", "create"):
            with self.subTest(action=action):
                removed: list[str] = []

                def open_then_remove(name: str | os.PathLike[str], flags: int, mode: int = 0o777, *,
                                     dir_fd: int | None = None) -> int:
                    descriptor = real_open(name, flags, mode, dir_fd=dir_fd)
                    if os.fspath(name).endswith(".lock") and not removed:
                        # Another process removes the free folder's lock between this open and its check.
                        removed.append(os.fspath(name))
                        os.unlink(name, dir_fd=dir_fd)
                    return descriptor

                if action == "sweep":
                    free = folders.create_build_folder(folders.UniqueBuildFolder("removed-lock-"))
                    _release_folder(free)
                    with mock.patch.object(os, "open", side_effect=open_then_remove):
                        folders.sweep_temporary_build_folders(self.root, wait=False)
                    self.assertEqual(removed, [free.name + ".lock"])
                    folders.sweep_temporary_build_folders(self.root, wait=False)
                    self.assertFalse(free.exists())
                else:
                    with mock.patch.object(os, "open", side_effect=open_then_remove):
                        made = folders.create_build_folder(folders.UniqueBuildFolder("removed-lock-"))
                    self.addCleanup(_release_folder, made)
                    self.assertEqual(len(removed), 1)
                    self.assertNotEqual(removed[0], made.name + ".lock")
                    self.assertTrue(made.is_dir())
                    self.assertEqual(folders.build_folder_state(made), "held")

    def test_a_lease_replaced_after_its_lookup_is_not_a_fault(self) -> None:
        request = folders.StableOwnerFolder("replaced-lease", folders.ExplicitBuildParent(self.root))
        first = folders.create_build_folder(request)
        real_stat = os.stat
        replaced: list[str] = []

        def stat_then_replace(name: str | os.PathLike[str], *, dir_fd: int | None = None,
                              follow_symlinks: bool = True) -> os.stat_result:
            if not os.fspath(name).endswith(".lease.json") or replaced:
                return real_stat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
            # Another holder replaces the lease between this lookup and the read of its link count.
            descriptor = os.open(name, os.O_RDONLY, dir_fd=dir_fd)
            try:
                newer = os.fspath(name) + ".newer"
                os.close(os.open(newer, os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=dir_fd))
                os.replace(newer, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                replaced.append(os.fspath(name))
                return os.fstat(descriptor)
            finally:
                os.close(descriptor)

        with mock.patch.object(os, "stat", side_effect=stat_then_replace):
            again = folders.create_build_folder(request)
        self.assertEqual(replaced, [first.name + ".lease.json"])
        self.assertEqual(again, first)

    def test_sweep_removes_free_folders_and_partial_records_but_keeps_held_allocations(self) -> None:
        for stage in ("folder", "lease", "temporary-lease", "lock"):
            for held in (False, True):
                with self.subTest(stage=stage, held=held):
                    path = folders.create_build_folder(folders.UniqueBuildFolder("sweep-"))
                    self.addCleanup(_release_folder, path)
                    lease = path.with_name(path.name + ".lease.json")
                    temporary = path.with_name(path.name + ".lease.json.0123456789abcdef.tmp")
                    _ = temporary.write_text("partial lease")
                    if stage != "folder":
                        shutil.rmtree(path)
                    if stage in ("temporary-lease", "lock"):
                        lease.unlink()
                    if stage == "lock":
                        temporary.unlink()
                    if not held:
                        _release_folder(path)
                    folders.sweep_temporary_build_folders(self.root)
                    if held:
                        self.assertTrue(path.with_name(path.name + ".lock").is_file())
                        self.assertEqual(path.exists(), stage == "folder")
                        self.assertEqual(lease.exists(), stage in ("folder", "lease"))
                        self.assertEqual(temporary.exists(), stage != "lock")
                        _release_folder(path)
                        folders.sweep_temporary_build_folders(self.root)
                    self.assertFalse(path.exists())
                    self.assertFalse(lease.exists())
                    self.assertFalse(temporary.exists())
                    self.assertFalse(path.with_name(path.name + ".lock").exists())


    def test_a_tool_folder_takes_the_tool_name_and_goes_with_its_records(self) -> None:
        with folders.tool_folder("fast-track") as path:
            self.assertEqual(path, self.root / "fast-track")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            _ = (path / "output").write_text("x")
        self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), [])

        open_lock, sleep, mark_lock = build_folder_lock.open_lock, time.sleep, build_folder_lock.mark_lock
        probes: list[int] = []

        def open_probed_stage(path: Path, directory: int, *, create: bool) -> int:
            descriptor = open_lock(path, directory, create=create)
            if create and path.name.startswith(".removing-"):
                probes.append(open_lock(path, directory, create=False))
                fcntl.flock(probes[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            return descriptor

        def end_probe(seconds: float) -> None:
            while probes:
                os.close(probes.pop())
            sleep(seconds)

        with (self.subTest(case="a probe holds the new stage lock"),
              mock.patch.object(build_folder_lock, "open_lock", open_probed_stage),
              mock.patch.object(time, "sleep", end_probe)):
            with folders.tool_folder("fast-track"):
                pass
            self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), [])

        def fill_disk(descriptor: int) -> None:
            if any(os.path.samestat(os.fstat(descriptor), lock.stat()) for lock in self.root.glob(".removing-*.lock")):
                raise OSError(errno.ENOSPC, "no space left")
            mark_lock(descriptor)

        with (self.subTest(case="the disk has no space for the stage mark"),
              mock.patch.object(build_folder_lock, "mark_lock", fill_disk)):
            with self.assertRaisesRegex(OSError, "no space left"), folders.tool_folder("fast-track") as path:
                pass
            self.assertTrue(path.is_dir())
            self.assertEqual(list(self.root.glob(".removing-*")), [])

    def detached_tool_folder(self, systemd_run: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> Path:
        original = subprocess.run

        def run(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if argv[0] == "systemd-run":
                return systemd_run(argv)
            return cast(subprocess.CompletedProcess[str], original(argv, **options))  # pyright: ignore[reportArgumentType, reportCallIssue]

        home = self.root.parent / "home"
        home.mkdir()
        (home / ".claude").symlink_to(Path(__file__).resolve().parents[2])
        with (mock.patch.dict(os.environ, {"HOME": str(home)}),
              mock.patch.object(folders, "active_test_run_folder", return_value=None),
              mock.patch.object(subprocess, "run", side_effect=run)):
            with folders.tool_folder("copies-source", detached_removal=True) as path:
                _ = (path / "output").write_text("x")
        return path

    def test_a_detached_removal_keeps_one_stage_for_the_removal_service(self) -> None:
        calls: list[list[str]] = []

        def started(argv: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        path = self.detached_tool_folder(started)
        self.assertFalse(path.exists())
        (stage,) = [entry for entry in self.root.iterdir() if entry.name.startswith(".removing-") and entry.is_dir()]
        self.assertEqual((stage / "output").read_text(), "x")
        info = stage.stat()
        (call,) = calls
        self.assertEqual(call[:5], ["systemd-run", "--user", "--collect", "--no-block", "--quiet"])
        command = call[call.index("--") + 1:]
        self.assertEqual(command[3:], ["remove-stage", str(path), stage.name, str(info.st_dev), str(info.st_ino)])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(folders.main([*command[3:-1], str(info.st_ino + 1)]), 1)
        self.assertIn(f"kept {stage}", errors.getvalue())
        self.assertTrue(stage.is_dir())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(folders.main(command[3:]), 0)
        self.assertEqual(output.getvalue(), f"removed {stage}\n")
        self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), [])

    def test_a_detached_removal_whose_service_does_not_start_removes_the_stage_here(self) -> None:
        def refused(_argv: list[str]) -> subprocess.CompletedProcess[str]:
            raise OSError("no user manager")

        with redirect_stderr(io.StringIO()) as errors:
            path = self.detached_tool_folder(refused)
        self.assertIn("did not start (no user manager); removing it here", errors.getvalue())
        self.assertFalse(path.exists())
        self.assertEqual(sorted(entry.name for entry in self.root.iterdir()), [])

    def test_a_second_run_at_once_gets_a_number_and_the_name_is_free_again_after(self) -> None:
        with folders.tool_folder("verify") as first, folders.tool_folder("verify") as second:
            with folders.tool_folder("verify") as third:
                self.assertEqual((first.name, second.name, third.name), ("verify", "verify-2", "verify-3"))
        with folders.tool_folder("verify") as again:
            self.assertEqual(again, self.root / "verify")

    def test_a_stopped_runs_leftover_is_removed_and_its_name_reused(self) -> None:
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
        spec = folders.BuildFolderSpec(kind="tool", parent=self.root, purpose="copies", suffix_length=0,
                                       owner_pid=int(ended.stdout))
        leftover = folders.create_build_folder(spec)
        _ = (leftover / "old").write_text("x")
        _release_folder(leftover)
        with folders.tool_folder("copies") as path:
            self.assertEqual(path, leftover)
            self.assertEqual(list(path.iterdir()), [])

    def test_a_free_folder_whose_owner_runs_is_passed_over(self) -> None:
        made = self.command("tool", "--tool", "verify", "--owner-pid", str(os.getpid()))
        self.assertEqual(made.returncode, 0, made.stderr)
        with folders.tool_folder("verify") as path:
            self.assertEqual(path, self.root / "verify-2")
        self.assertTrue((self.root / "verify").is_dir())

    def test_a_name_made_between_the_check_and_the_lock_is_passed_over(self) -> None:
        # Group 8 s50, Dec 12: another run made copies-source-3 after this run checked the name.
        root = folders.build_root().resolve()
        root.mkdir(parents=True, exist_ok=True)
        made = root / "copies"
        check_roots = folder_publication.check_publication_roots

        def another_run_makes_the_folder(state: Path, names: Collection[folder_publication.VerifiedPublicationName], *,
                                         bind: bool) -> None:
            if not made.exists():
                made.mkdir()
            check_roots(state, names, bind=bind)

        with (mock.patch.object(folder_publication, "check_publication_roots", another_run_makes_the_folder),
              folders.tool_folder("copies", root) as path):
            self.assertEqual(path, root / "copies-2")
        self.assertTrue(made.is_dir())

    def test_a_folder_without_a_lease_record_is_kept_and_passed_over(self) -> None:
        held = self.root / "report"
        held.mkdir()
        _ = (held / "kept").write_text("x")
        with folders.tool_folder("report") as path:
            self.assertEqual(path, self.root / "report-2")
        self.assertEqual((held / "kept").read_text(), "x")

    def test_an_error_in_the_tool_run_is_not_taken_as_a_name_clash(self) -> None:
        with self.assertRaises(FileExistsError), folders.tool_folder("gate"):
            raise FileExistsError("from the tool")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_missing_temporary_parent_is_made_at_the_claim(self) -> None:
        # A Codex session or a timer can have no session folder; its TMPDIR folder is made on demand.
        parent = self.root / "session" / "natemerge"
        with mock.patch.dict(os.environ, {"TMPDIR": str(parent)}), folders.tool_folder("checkpoint-doc") as path:
            self.assertEqual(path, parent / "checkpoint-doc")
        self.assertEqual(list(parent.iterdir()), [])

    def test_cli_tool_prints_the_folder_under_the_named_parent(self) -> None:
        parent = folders.build_root() / "session parent"
        parent.mkdir(parents=True)
        made = self.command("tool", "--tool", "verify", "--parent", str(parent), "--owner-pid", str(os.getpid()))
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(made.stdout, f"{parent / 'verify'}\n")
        self.assertTrue((parent / "verify").is_dir())
        _ = (parent / "verify" / "output").write_text("Verify output.\n")
        removed = self.command("remove", str(parent / "verify"))
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(removed.stderr, "")
        self.assertEqual(list(parent.iterdir()), [])


@final
class MacMirrorHoldTests(unittest.TestCase):
    """Every Mac mirror lease goes through build_folders.mac_mirror_hold."""

    def test_a_path_outside_every_mirror_takes_no_lease(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "work" / "repository"
            outside.mkdir(parents=True)
            root = Path(directory) / "mirror"
            with folders.mac_mirror_hold(outside, folders.MacMirrorHold.EXCLUSIVE, root=root) as held:
                self.assertIsInstance(held, folders.NotInMacMirror)
            self.assertEqual(sorted(path.name for path in outside.parent.iterdir()), ["repository"])

    def test_a_shared_user_blocks_the_exclusive_hold_of_the_same_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mirror = Path(directory) / "mirror" / "repository"
            mirror.mkdir(parents=True)
            with mock.patch.object(folders, "mac_mirror_folder", return_value=mirror):
                with folders.mac_mirror_hold(mirror / "target" / "debug", folders.MacMirrorHold.SHARED) as held:
                    self.assertIsInstance(held, int)
                    with self.assertRaises(BlockingIOError):
                        with folders.mac_mirror_hold(mirror, folders.MacMirrorHold.EXCLUSIVE):
                            pass
                with folders.mac_mirror_hold(mirror, folders.MacMirrorHold.EXCLUSIVE) as held:
                    self.assertIsInstance(held, int)

    def test_the_removal_probe_holds_existing_locks_without_creating_files(self) -> None:
        from scripts.mac_test import floor_claims

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        mirror = root / "repository"
        target = mirror / "nested" / "checkout"
        target.mkdir(parents=True)
        parent = self.enterContext(folders.authorized_removal_parent(target, root=root))
        mode = folders.MacMirrorHold.CHECK_REMOVAL
        lease = floor_claims.mirror_lock_path(mirror)

        with folders.mac_mirror_hold(target, mode, root=root, removal_parent=parent) as checked:
            self.assertIs(checked, folders.MacFloorRemovalProbe.CLEAR)
            self.assertEqual(list(root.iterdir()), [mirror])

        for kind in folders.MacFloorLeaseFile:
            lock = lease.with_name(lease.name + kind.value)
            with self.subTest(kind=kind), lock.open("w+") as holder:
                fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
                with (self.assertRaises(BlockingIOError),
                      folders.mac_mirror_hold(target, mode, root=root, removal_parent=parent)):
                    self.fail("the removal probe accepted a held lock")
                fcntl.flock(holder, fcntl.LOCK_UN)
                with folders.mac_mirror_hold(target, mode, root=root, removal_parent=parent):
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
            lock.unlink()
        self.assertEqual(list(root.iterdir()), [mirror])

    def test_upgrade_without_the_shared_hold_of_the_caller_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mirror = Path(directory) / "mirror" / "repository"
            mirror.mkdir(parents=True)
            with (mock.patch.object(folders, "mac_mirror_folder", return_value=mirror),
                  mock.patch.dict(os.environ, {"COPIES_MIRROR_LEASE_FDS": ""})):
                with self.assertRaisesRegex(OSError, "^no inherited Mac floor lease: ") as missing:
                    with folders.mac_mirror_hold(mirror, folders.MacMirrorHold.UPGRADE):
                        pass
                self.assertEqual(str(missing.exception), f"no inherited Mac floor lease: {mirror}")


if __name__ == "__main__":
    _ = unittest.main()

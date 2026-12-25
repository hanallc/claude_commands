"""Shared fixtures for worktrees."""
from __future__ import annotations
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from select import select
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import traceback
from typing import Callable, ClassVar, NamedTuple, TypedDict, cast, override
import unittest
from collections.abc import Generator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from scripts.lib import checkout_safety
from scripts.lib import build_folders_test_support
from scripts.copies.copies_test_support import copy_fixture_snapshot
from scripts.lib.helper_tree_test_support import COPY_HELPERS, copy_helpers
from scripts.lib.fork_test_support import forked_main
from scripts.lib.in_process_test_support import call_main
from scripts.lib.git_test_support import write_fixture_git_config
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.buildlog.store import host_name
from scripts.agents import remote
from scripts.build_hold import cargo_folder
from scripts.build_queue import mac_run
from scripts.lib import build_folder_lock, build_folders
from scripts.lint import tmp_sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.mac_test import mac_test
from scripts.production import staff
from scripts.worktree import worktree_links, worktree_records, worktrees
from scripts.herdr.missing_binary import MISSING_HERDR_BIN


CHECKOUT = Path(__file__).resolve().parents[2]


MAKE_WORKTREE = CHECKOUT / "scripts/worktree/make_worktree.sh"


WORKTREES = CHECKOUT / "scripts/worktree/worktrees.py"


CARGO_FOLDER = CHECKOUT / "scripts/build_hold/cargo_folder.py"


ALL_WORKTREES = worktrees.MigrationScope.ALL


MIGRATE_WORKTREES = """
import sys
root, proc = sys.argv[1:3]
del sys.argv[1:3]
sys.path.insert(0, root)
from scripts.lint import tmp_sweep
from scripts.worktree import worktrees
tmp_sweep.PROC_DIR = proc
raise SystemExit(worktrees.main())
"""


END_LANDED = """
import json
from pathlib import Path
import sys
from scripts.worktree.worktrees import Ended, end_landed

results = end_landed(Path(sys.argv[1]), sys.argv[2])
print("RESULT=" + json.dumps([
    {"kind": type(result).__name__, "path": str(result.path),
     "detail": result.branch if isinstance(result, Ended) else result.reason}
    for result in results
]))
"""


class MadeWorktree(TypedDict):
    version: int
    path: str
    branch: str
    repo: str
    base: str
    merge_branch: str
    owner: str
    made_at: str


class RepositoryState(NamedTuple):
    worktrees: str
    branches: str
    origin_branches: str
    records: dict[str, bytes]
    folders: tuple[str, ...]


class EndResult(TypedDict):
    kind: str
    path: str
    detail: str


def remove_fixture_tree(root: Path) -> None:
    """Remove a per-test fixture copy, including folders a test made read-only."""
    def writable(function: Callable[..., object], path: str, _error: BaseException) -> None:
        os.chmod(os.path.dirname(path), 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
        _ = function(path)
    if root.exists():
        shutil.rmtree(root, onexc=writable)


def forked_migration(arguments: list[str], folder: Path, environment: dict[str, str],
                     timeout: float) -> subprocess.CompletedProcess[str]:
    """Run MIGRATE_WORKTREES in a forked child instead of a new interpreter.

    The child gets the argv and process folder that MIGRATE_WORKTREES gives.
    """
    proc, tail = arguments[4], arguments[5:]

    def prepare() -> None:
        tmp_sweep.PROC_DIR = proc

    def main() -> int:
        with build_folders.independent_publications():
            return worktrees.main()

    return forked_main(main, ["-c", *tail], environment, folder, timeout=timeout, prepare=prepare)


NEW_INTERPRETER_PROC_DIR = tmp_sweep.PROC_DIR


def forked_worktrees(arguments: list[str], folder: Path, environment: dict[str, str],
                     timeout: float) -> subprocess.CompletedProcess[str]:
    """Run worktrees.main in a child with the script's startup settings."""
    no_bytecode = arguments[:1] == ["-B"]
    argv = arguments[1:] if no_bytecode else arguments

    def prepare() -> None:
        tmp_sweep.PROC_DIR = NEW_INTERPRETER_PROC_DIR
        if no_bytecode or "--dry-run" in argv:
            sys.dont_write_bytecode = True
        if "--dry-run" in argv:
            _ = os.environ.pop("CONF_READ_LOG", None)

    def main() -> int:
        with build_folders.independent_publications():
            return worktrees.main()

    return forked_main(main, argv, environment, folder, timeout=timeout, prepare=prepare)


class WorktreeLifecycleFixture(unittest.TestCase):
    helper_tree: ClassVar[Path]
    fixture_base: ClassVar[Path]
    template: ClassVar[Path | None] = None
    template_base: ClassVar[str] = ""
    root: Path = Path()
    home: Path = Path()
    origin: Path = Path()
    repository: Path = Path()
    merge_tree: Path = Path()
    trees: Path = Path()
    state: Path = Path()
    proc: Path = Path()
    environment: dict[str, str] = {}
    base: str = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        home = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="worktree-helpers-"))).resolve()
        _ = copy_helpers(home, *COPY_HELPERS, "scripts/worktree", "config")
        cls.helper_tree = home / ".claude"
        cls.fixture_base = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="worktree-lifecycle-"))).resolve()
        cls.template = None

    @override
    def setUp(self) -> None:
        # Each test gets a fresh copy of one fixture built once per class, at the same absolute path,
        # so the Git worktree links and the staff record paths stay valid in every copy.
        self.root = self.fixture_base / "root"
        # A test that calls setUp again for a new subtest starts over from a fresh copy.
        remove_fixture_tree(self.root)
        self.addCleanup(remove_fixture_tree, self.root)
        self.proc = self.root / "proc"
        self.home = self.root / "home"
        self.origin = self.root / "origin.git"
        self.repository = self.root / "clone"
        self.merge_tree = self.root / "integration"
        self.trees = self.root / "trees"
        self.state = self.root / "worktrees-state"
        template = type(self).template
        if template is not None:
            # Copy the helper files, Git metadata, and links in one command.
            _ = subprocess.run(["cp", "-a", "--", str(template), str(self.root)], check=True)
            self.base = type(self).template_base
        else:
            self.root.mkdir()
        self.environment = self.fixture_environment()
        _ = self.enterContext(patch.object(tmp_sweep, "PROC_DIR", str(self.proc)))
        _ = self.enterContext(patch.object(worktree_links, "_LEGACY_TEMP_PARENT", self.root / "tmp"))
        if template is not None:
            return
        self.build_fixture()
        built = self.fixture_base / "template"
        copy_fixture_snapshot(self.root, built)
        type(self).template = built
        type(self).template_base = self.base

    def fixture_environment(self) -> dict[str, str]:
        staff_file = self.root / "staff.json"
        return {
            **config_environment(self.root / "settings"),
            build_folders.TEST_RUN_FOLDER_ENV: str(self.root),
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"), "PATH": os.environ.get("PATH", os.defpath),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "WORKTREES_STATE_DIR": str(self.state),
            "STAFF_FILE": str(staff_file),
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex"),
            **interpreter_cache_environment(self.root / "cache"), "PYTHONPATH": str(CHECKOUT / "scripts/lib/python_startup"),
            # Every copy has the same paths, so one bytecode cache serves all tests of the class.
            "PYTHONPYCACHEPREFIX": str(self.fixture_base / "bytecode"),
            "HERDR_BIN": MISSING_HERDR_BIN,
            "HERDR_PROC": str(self.proc),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(write_fixture_git_config(self.root)),
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Worktree fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Worktree fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }

    def build_fixture(self) -> None:
        (self.proc / "self").mkdir(parents=True)
        _ = (self.proc / "self" / "status").write_text("CapPrm:\t0000000000000000\n")
        self.home.mkdir()
        _ = shutil.copytree(self.helper_tree, self.home / ".claude", symlinks=True)
        (self.home / ".claude/sessions").mkdir()
        self.trees.mkdir()
        _ = write_config_fixture(self.root / "settings/staff.conf", "operation_lock_seconds=5\nremote_seconds=5\n")
        staff_file = self.root / "staff.json"
        _ = self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.origin))
        _ = self.git(self.root, "clone", str(self.origin), str(self.repository))
        _ = (self.repository / "code.txt").write_text("base\n")
        document = self.repository / "docs/production.md"
        document.parent.mkdir()
        _ = document.write_text("# Fixture production\n- **Merge branch:** integration\n")
        _ = (self.repository / ".unit.toml").write_text('plan = "standby"\nresponsibilities = []\n')
        _ = self.git(self.repository, "add", ".")
        _ = self.git(self.repository, "commit", "-m", "Create the fixture")
        self.base = self.git(self.repository, "rev-parse", "HEAD")
        _ = self.git(self.repository, "push", "-u", "origin", "main")
        _ = self.git(self.repository, "remote", "set-head", "origin", "main")
        _ = self.git(self.repository, "worktree", "add", str(self.merge_tree), "-b", "integration")
        _ = self.git(self.merge_tree, "push", "-u", "origin", "integration")
        _ = self.git(self.repository, "checkout", "-b", "unit-home")
        machine = socket.gethostname().split(".", 1)[0]
        runner_id, unit_id = str(uuid4()), str(uuid4())
        rows: list[dict[str, object]] = [
            {"id": runner_id, "current_session": runner_id, "kind": "showrunner",
             "name": "fixture-production", "parent": None,
             "doc": {"machine": machine, "path": str(self.merge_tree / "docs/production.md"), "state": "live"}},
            {"id": unit_id, "current_session": unit_id, "kind": "unit",
             "name": "fixture-unit", "parent": runner_id,
             "worktree": {"machine": machine, "path": str(self.repository), "state": "present"}},
        ]
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": rows}))

    def command(self, folder: Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == [sys.executable, "-c", MIGRATE_WORKTREES]:
            return forked_migration(arguments, folder, self.environment, timeout=20)
        # cleanup_result keeps a real start: it runs worktrees.py through scripts/lib/py.
        if arguments[:2] == [sys.executable, str(WORKTREES)]:
            return forked_worktrees(arguments[1:], folder, self.environment, timeout=20)
        # test_cargo_repairs_the_target_and_refuses_an_unassigned_checkout keeps a real start through started.
        # --exec-checked replaces the process with cargo, so it keeps a real start too.
        if arguments[:2] == [sys.executable, str(CARGO_FOLDER)] and arguments[2:3] != ["--exec-checked"]:
            return call_main(lambda: cargo_folder.main(sys.argv[1:]), arguments[1:], env=self.environment, cwd=folder)
        return self.started(folder, arguments)

    def started(self, folder: Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(arguments, cwd=folder, env=self.environment,
                              capture_output=True, text=True, check=False, timeout=20)

    def git(self, folder: Path, *arguments: str) -> str:
        result = self.command(folder, ["git", *arguments])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def migration_command(self, *arguments: Path | str) -> list[str]:
        return [sys.executable, "-c", MIGRATE_WORKTREES, str(CHECKOUT), str(self.proc),
                "migrate", *map(str, arguments)]

    def register_process(self, pid: int) -> None:
        (self.proc / str(pid)).symlink_to(Path("/proc") / str(pid), target_is_directory=True)

    @contextmanager
    def process_in(self, cwd: Path) -> Generator[int]:
        source = "import sys; print('ready', flush=True); sys.stdin.read()"
        with subprocess.Popen([sys.executable, "-c", source], cwd=cwd, env=self.environment,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            assert child.stdout is not None
            self.assertTrue(select([child.stdout], [], [], 20)[0], "The fixture process did not start")
            self.assertEqual(cast(str, child.stdout.readline()), "ready\n")
            self.register_process(child.pid)
            try:
                yield child.pid
            finally:
                (self.proc / str(child.pid)).unlink()

    def finish_landed(self, *, reviewed: tuple[Path, ...] = ()) -> list[EndResult]:
        python = self.home / ".claude/scripts/lib/py"
        result = self.command(self.repository, [str(python), "-c", END_LANDED,
                                               str(self.repository), "integration"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for path in reviewed:
            self.assertIn(f"kept for a manual removal list: {path}", result.stderr)
        payload = next(line.removeprefix("RESULT=") for line in result.stdout.splitlines()
                       if line.startswith("RESULT="))
        return cast(list[EndResult], json.loads(payload))

    def cleanup_result(self, tree: Path) -> subprocess.CompletedProcess[str]:
        python = self.home / ".claude/scripts/lib/py"
        return self.command(self.repository, [str(python), str(WORKTREES), "cleanup", str(tree)])

    def make(self, tree: Path, branch: str) -> None:
        result = self.legacy_fixture(tree, branch)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def legacy_fixture(self, tree: Path, branch: str) -> subprocess.CompletedProcess[str]:
        """Make a checkout with no output assignment in this process, with the fixture environment and folder."""
        output, errors = StringIO(), StringIO()
        code = 0
        with (patch.dict(os.environ, self.environment, clear=True), chdir(self.repository),
              redirect_stdout(output), redirect_stderr(errors)):
            try:
                source = Path.cwd()
                snapshot = worktrees.staff_record()
                owner = snapshot.by_worktree(remote.local_machine(), source)
                assert owner is not None
                merge_branch = worktrees.caller_branch(source, owner, snapshot)
                _ = worktrees.create_checkout(tree, source, build_folders.NewWorktreeBranch(branch, "HEAD"),
                                              worktree_records.UnassignedOutput(),
                                              owner=owner.name, merge_branch=merge_branch)
            except Exception:
                traceback.print_exc()
                code = 1
        return subprocess.CompletedProcess(["create_checkout", str(tree), branch], code,
                                           output.getvalue(), errors.getvalue())

    def make_layout(self, unit: str, name: str) -> Path:
        source = self.home / "rust/origin"
        source.parent.mkdir(exist_ok=True)
        if not source.exists():
            _ = self.git(self.root, "clone", str(self.repository), str(source))
            _ = self.git(source, "remote", "set-url", "origin", str(self.origin))
        _ = self.make_output_fixture()
        source_staff = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(source_staff.read_text())
        rows = tuple(replace(row, name=unit) if row.name == "fixture-unit" else row for row in snapshot.rows)
        make_staff = self.root / "make-staff.json"
        _ = make_staff.write_text(replace(snapshot, rows=rows).encode())
        with patch.dict(self.environment, {"STAFF_FILE": str(make_staff)}):
            made = self.command(self.repository, ["bash", str(MAKE_WORKTREE), "origin", unit, name])
        self.assertEqual(made.returncode, 0, made.stderr)
        return Path(made.stdout.strip())

    def make_output_fixture(self, build: Path | None = None) -> Path:
        build = self.root / "build" if build is None else build
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(config, build_folders_test_support.worktree_build_root_settings(build))
        return build

    def next_flat_command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        with patch.object(worktree_links, "_darwin_agents", return_value={}):
            return self.command(self.root, [sys.executable, str(WORKTREES), "next-flat", *arguments])

    def next_flat_json(self) -> dict[str, object]:
        result = self.next_flat_command("--json")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return cast(dict[str, object], json.loads(result.stdout))

    def bind_showrunner_document(self, doc: Path) -> staff.StaffRow:
        staff_file = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(staff_file.read_text())
        showrunner = next(row for row in snapshot.rows if row.kind == "showrunner")
        updated = replace(showrunner, doc=staff.LiveDoc(host_name(), doc))
        _ = staff_file.write_text(replace(snapshot, rows=tuple(
            updated if row == showrunner else row for row in snapshot.rows)).encode())
        return updated

    def add_ended_output_pair(self, checkout: Path, output: Path) -> tuple[Path, Path]:
        """Give the output the same ended owner as the checkout."""
        lease = build_folders.lease_path(output)
        lock = output.with_suffix(".lock")
        _ = lease.write_bytes(build_folders.lease_path(checkout).read_bytes())
        with lock.open("x+b") as descriptor:
            build_folder_lock.mark_lock(descriptor.fileno())
        return lease, lock

    def add_linked_tree(self, repository: Path, path: Path, branch: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = self.git(repository, "worktree", "add", "-b", branch, str(path))
        return path

    def migration_main(self) -> Path:
        main = self.home / "rust/origin"
        main.parent.mkdir(parents=True, exist_ok=True)
        _ = self.git(self.root, "clone", str(self.origin), str(main))
        return main

    def migration_unit(self, name: str, worktree: staff.PresentWorktree | staff.RemovedWorktree
                       | staff.WorktreeUnfilled = staff.WORKTREE_UNFILLED) -> None:
        path = Path(self.environment["STAFF_FILE"])
        snapshot = staff.StaffSnapshot.decode(path.read_text())
        parent = next(row.id for row in snapshot.rows if row.kind == "showrunner")
        identity = staff.StaffId(str(uuid4()))
        unit = staff.StaffRow(identity, "unit", name, staff.ReportsTo(parent), current_session=identity,
                              worktree=worktree, unit_type=staff.UnitDetails("direct"))
        _ = path.write_text(replace(snapshot, rows=(*snapshot.rows, unit)).encode())

    def other_main(self) -> Path:
        """Make the main checkout of a second repository, `other`."""
        other_origin = self.root / "other.git"
        _ = self.git(self.root, "init", "--bare", "--initial-branch=main", str(other_origin))
        other = self.home / "rust/other"
        _ = self.git(self.root, "clone", str(other_origin), str(other))
        _ = self.git(other, "commit", "--allow-empty", "-m", "Other fixture")
        return other

    def real_target(self, checkout: Path) -> Path:
        """Give the checkout a real target folder with an artifact, and give its Cargo lock."""
        profile = checkout / "target/debug"
        profile.mkdir(parents=True)
        _ = (profile / "artifact").write_text("warm")
        lock = profile / ".cargo-lock"
        lock.touch()
        return lock

    def moved_worktree_with_real_target(self) -> tuple[Path, Path, Path]:
        """Move a worktree, then put a real target where its link was; give the checkout, its output, and its Cargo lock."""
        main = self.migration_main()
        old = self.add_linked_tree(main, self.trees / "source", "source")
        list_file = self.root / "list"
        _ = list_file.write_text(f"{old} fixture-unit source\n")
        moved = self.command(self.root, self.migration_command("--list", list_file))
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        new = self.trees / "origin/fixture-unit/source"
        (new / "target").unlink()
        return new, self.root / "build/origin/fixture-unit/source", self.real_target(new)

    @staticmethod
    def rename_then(target: Path, action: Callable[[], object]) -> Callable[..., None]:
        """Give an os.rename that runs the action after it renames the target."""
        rename = os.rename

        def renamed(source: str | os.PathLike[str], destination: str | os.PathLike[str], *,
                    src_dir_fd: int | None = None, dst_dir_fd: int | None = None) -> None:
            rename(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            if Path(source) == target:
                _ = action()

        return renamed

    def real_main_target(self) -> tuple[Path, Path]:
        """Make the main checkout with a real target folder and give the checkout and its Cargo lock."""
        main = self.migration_main()
        return main, self.real_target(main)

    def mac_migration(self, repo: str, *, dry_run: bool,
                      claim_error: Exception | None = None) -> tuple[int, str, list[str], list[str]]:
        """Run the natedev form with a fake claim layer and a fake ssh call; give the status, output, events, and commands."""
        events: list[str] = []
        commands: list[str] = []
        claims: list[tuple[object, ...]] = []

        @contextmanager
        def fake_claim(*arguments: object) -> Generator[None]:
            claims.append(arguments)
            if claim_error is not None:
                raise claim_error
            events.append("claim")
            try:
                yield
            finally:
                events.append("release")

        def fake_ssh(command: str) -> int:
            events.append("ssh")
            commands.append(command)
            return 0

        with (patch.dict(os.environ, self.environment, clear=True),
              patch.object(mac_run, "repository_claim", fake_claim),
              patch.object(worktrees, "_run_on_mac", fake_ssh),
              redirect_stdout(output := StringIO()), redirect_stderr(output)):
            status = worktrees.migrate_on_mac(repo, dry_run=dry_run)
        if claims:
            main = self.home / "rust/origin"
            self.assertEqual(claims, [(main, "mac", f"migrate --repo {repo}", mac_test.MacClaimKind.MIRROR)])
        return status, output.getvalue(), events, commands

    def hold_in_use(self, path: Path) -> None:
        """Keep a process in the checkout so the idle-worktree refusal of make does not apply."""
        holder = subprocess.Popen(["sleep", "600"], cwd=path)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)

    def commit_and_remove(self, tree: Path, repository: Path) -> str:
        _ = (tree / "work.txt").write_text("branch work")
        _ = self.git(tree, "add", "work.txt")
        _ = self.git(tree, "commit", "-q", "-m", "Branch work")
        moved = self.git(tree, "rev-parse", "HEAD")
        _ = self.git(repository, "worktree", "remove", "--force", str(tree))
        self.assertFalse(os.path.lexists(tree))
        return moved

    def commit(self, tree: Path, path: str, contents: str) -> str:
        destination = tree / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        _ = destination.write_text(contents)
        _ = self.git(tree, "add", path)
        _ = self.git(tree, "commit", "-m", f"Change {path}")
        return self.git(tree, "rev-parse", "HEAD")

    def publish(self, tree: Path, branch: str) -> None:
        _ = self.git(tree, "push", "-u", "origin", branch)
        _ = self.git(tree, "config", "--local", f"branch.{branch}.merge", f"refs/heads/{branch}")

    def land(self, branch: str) -> None:
        _ = self.git(self.merge_tree, "merge", "--no-ff", branch, "-m", "Merge the checkpoint")
        self.publish(self.merge_tree, "integration")

    def record_path(self, tree: Path) -> Path:
        digest = hashlib.sha256(str(tree.absolute()).encode()).hexdigest()
        return self.state / "made" / f"{digest}.json"

    def record(self, tree: Path) -> MadeWorktree:
        return cast(MadeWorktree, json.loads(self.record_path(tree).read_text()))

    def repository_state(self) -> RepositoryState:
        return RepositoryState(
            self.git(self.repository, "worktree", "list", "--porcelain"),
            self.git(self.repository, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"),
            self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"),
            {path.name: path.read_bytes() for path in (self.state / "made").glob("*.json")},
            tuple(sorted(path.name for path in self.trees.iterdir())),
        )

    def assert_ended(self, tree: Path, branch: str) -> None:
        state = self.repository_state()
        self.assertNotIn(f"worktree {tree}\n", state.worktrees + "\n")
        self.assertNotIn(f"refs/heads/{branch}", [line.split()[0] for line in state.branches.splitlines()])
        self.assertNotIn(f"refs/heads/{branch}", [line.split()[0] for line in state.origin_branches.splitlines()])
        self.assertNotIn(self.record_path(tree).name, state.records)
        self.assertNotIn(tree.name, state.folders)
        self.assertFalse(tree.with_name(tree.name + ".lease.json").exists())
        self.assertFalse(tree.with_name(tree.name + ".lock").exists())
        config = self.command(self.repository, ["git", "config", "--local", "--get", f"branch.{branch}.merge"])
        self.assertEqual(config.returncode, 1, config.stdout + config.stderr)
        self.assertEqual(config.stdout, "")

    def finish_worktree(self, tree: Path, *, directories: tuple[Path, ...] = (),
                        discard: bool = False) -> subprocess.CompletedProcess[str]:
        """Run worktrees.py finish with a fixed process scan."""
        scan = checkout_safety.ProcessDirectoriesRead(tuple(
            checkout_safety.ProcessDirectory(42, path) for path in directories))
        with patch.object(checkout_safety, "process_directories", lambda: scan):
            return self.command(self.repository, [sys.executable, str(WORKTREES), "finish", str(tree),
                                                  *(("--discard",) if discard else ())])

    def on_main(self, tree: Path, branch: str) -> str:
        tip = self.commit(tree, "code.txt", f"{branch}\n")
        self.publish(tree, branch)
        self.land(branch)
        _ = self.git(self.merge_tree, "push", "origin", "integration:main")
        return tip

    def picked_on_main(self, tree: Path, branch: str) -> str:
        """Put the change of the branch on main in another commit."""
        tip = self.commit(tree, "code.txt", f"{branch}\n")
        self.publish(tree, branch)
        _ = self.git(self.merge_tree, "cherry-pick", "-x", tip)
        _ = self.git(self.merge_tree, "push", "origin", "integration:main")
        return tip

    def landed_on_main_for_another_merge_branch(self) -> tuple[Path, str, Path, worktree_records.WorktreeRecord, str]:
        tree, branch = self.trees / "other-production", "other-production"
        self.make(tree, branch)
        path = self.record_path(tree)
        saved = replace(worktree_records.read_record(path), merge_branch="other-integration")
        with patch.dict(os.environ, self.environment, clear=True):
            worktrees.write_record(saved)
        tip = self.commit(tree, "code.txt", "checkpoint\n")
        self.publish(tree, branch)
        self.land(branch)
        _ = self.git(self.merge_tree, "push", "origin", "integration:main")
        return tree, branch, path, saved, tip

    def landed_cargo_worktree(self) -> tuple[Path, Path]:
        tree, branch = self.trees / "legacy-output", "legacy-output"
        self.make(tree, branch)
        _ = self.commit(tree, "Cargo.toml", "[workspace]\n")
        self.publish(tree, branch)
        self.land(branch)
        cargo_root = self.root / "external"
        cargo_root.mkdir()
        build = cargo_root / tree.name
        mirror = self.root / "mirror"
        parent = mirror.joinpath(*tree.parent.parts[1:])
        parent.parent.mkdir(parents=True)
        parent.symlink_to(cargo_root, target_is_directory=True)
        mapping = {"workspace_root": str(tree), "target_directory": str(tree / "target"),
                   "build_directory": str(build)}
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        cargo = bin_dir / "cargo"
        overridden = {**mapping, "build_directory": str(cargo_root / "override")}
        _ = cargo.write_text("#!/bin/sh\ncase \"$*\" in\n"
                             + "  *build.build-dir=*) printf '%s\\n' " + shlex.quote(json.dumps(overridden)) + " ;;\n"
                             + "  *) printf '%s\\n' " + shlex.quote(json.dumps(mapping)) + " ;;\nesac\n")
        cargo.chmod(0o755)
        state = self.root / "sweep-state"
        state.mkdir()
        _ = (state / "cargo-output-roots.json").write_text(json.dumps([mapping]))
        self.environment.update({"PATH": str(bin_dir) + os.pathsep + self.environment["PATH"],
                                 "LINT_SWEEP_STATE_DIR": str(state)})
        config = Path(self.environment["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(config, f"roots.build={self.root / 'build'}\nroots.build.natedev={self.root / 'build'}\n"
            + f"roots.workspace={self.root / 'worktrees'}\n")
        return tree, build

    def check_worktree_change_before_cleanup(self, tree: Path, branch: str, tip: str, *, reopen: bool) -> None:
        lock = worktrees.move_lock
        other = tree.with_name("reopened")
        with patch.dict(os.environ, self.environment, clear=True):
            prior = worktrees.read_record(self.record_path(tree))
            replacement = replace(prior, owner="replacement")

            @contextmanager
            def lock_for_cleanup() -> Generator[None]:
                if reopen:
                    with patch.object(worktrees, "move_lock", lock):
                        _ = worktrees.create_checkout(
                            other, self.repository, build_folders.ExistingWorktreeBranch(branch),
                            worktree_records.UnassignedOutput(), owner=prior.owner, merge_branch=prior.merge_branch)
                else:
                    with lock():
                        worktrees.write_record(replacement)
                with lock():
                    yield

            with patch.object(worktrees, "move_lock", lock_for_cleanup):
                result, = worktrees.end_landed(self.repository, "integration")
            if reopen:
                self.assertEqual(result, worktrees.Kept(tree, f"worktree {other} uses this branch"))
                self.assertEqual(self.git(self.repository, "rev-parse", f"refs/heads/{branch}"), tip)
                self.assertEqual(self.git(other, "symbolic-ref", "HEAD"), f"refs/heads/{branch}")
                self.assertEqual(worktrees.read_record(self.record_path(tree)), prior)
                self.assertEqual(worktrees.read_record(self.record_path(other)).branch, branch)
            else:
                self.assertEqual(result, worktrees.Kept(tree, "the worktree record changed during cleanup"))
                self.assertEqual(worktrees.read_record(self.record_path(tree)), replacement)

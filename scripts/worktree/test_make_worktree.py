"""Test worktree creation when a unit holds a finished worktree."""

from dataclasses import replace
import errno
import fcntl
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts.agents.remote import local_machine
from scripts.lib import checkout_safety
from scripts.lib import build_folders_test_support
from scripts.lint.memory_test_support import write_config_fixture
from scripts.worktree import finished_worktrees, worktree_records, worktrees


MAKE_WORKTREE = Path(__file__).with_name("make_worktree.sh").resolve()
WORKTREES = Path(__file__).with_name("worktrees.py").resolve()


class MakeWorktreeTests(unittest.TestCase):
    def test_only_finished_worktrees_for_the_unit_prevent_creation(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="finished-worktrees-"))).resolve()
        home = root / "fixture home"
        source = home / ".claude"
        origin = root / "claude.git"
        workspace = root / "work trees"
        config = root / "config"
        config.mkdir()
        settings = config / "build_folders.conf"
        _ = write_config_fixture(settings, f"roots.workspace={workspace}\n"
                                 + build_folders_test_support.worktree_build_root_settings(root / "build"))
        _ = settings.write_text("\n".join(line for line in settings.read_text().splitlines()
                                          if not line.startswith("repo_word.claude_commands=")) + "\n")
        _ = (config / "copies.conf").write_text("# range: 0.001..\ngit_timeout_seconds=5\n")
        staff_path = root / "staff.json"
        environment = {
            "HOME": str(home), "PATH": os.environ.get("PATH", os.defpath), "CONF_DIR": str(config),
            "WORKTREES_STATE_DIR": str(root / "records"), "STAFF_FILE": str(staff_path),
            "CLAUDE_PYTHON": sys.executable, "LC_ALL": "C", "PYTHONUTF8": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }

        def git(path: Path, *args: str) -> str:
            result = subprocess.run(["git", "-C", str(path), *args], env=environment, text=True,
                                    capture_output=True, check=False, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        source.parent.mkdir(parents=True)
        _ = git(root, "init", "--bare", "--initial-branch=main", str(origin))
        _ = git(root, "clone", str(origin), str(source))
        _ = (source / "tracked.txt").write_text("base\n")
        _ = git(source, "add", "tracked.txt")
        _ = git(source, "commit", "-m", "Create the fixture")
        _ = git(source, "commit", "--allow-empty", "-m", "Advance main")
        _ = git(source, "push", "origin", "main")
        _ = git(source, "config", "status.showUntrackedFiles", "no")
        base = git(source, "rev-parse", "HEAD^")

        def add_tree(path: Path) -> None:
            _ = git(source, "worktree", "add", "--detach", str(path), base)

        home_checkout = workspace / "claude/home/held"
        caller = root / "caller"
        caller.mkdir()
        runner_id, unit_id, finished_id, caller_id = (str(uuid4()) for _ in range(4))
        _ = staff_path.write_text(json.dumps({"schema": 2, "rows": [
            {"id": runner_id, "current_session": runner_id, "kind": "showrunner", "name": "fixture",
             "parent": None, "doc": {"machine": local_machine(), "path": str(source / "tracked.txt"),
                                     "state": "live"}},
            {"id": unit_id, "current_session": unit_id, "kind": "unit", "name": "home", "parent": runner_id,
             "worktree": {"machine": local_machine(), "path": str(home_checkout), "state": "present"}},
            {"id": finished_id, "current_session": finished_id, "kind": "unit", "name": "finished", "parent": runner_id,
             "worktree": {"machine": local_machine(), "path": str(source), "state": "present"}},
            {"id": caller_id, "current_session": caller_id, "kind": "unit", "name": "caller", "parent": runner_id,
             "worktree": {"machine": local_machine(), "path": str(caller), "state": "present"}},
        ]}))

        with patch.dict(os.environ, environment, clear=True):
            snapshot = worktrees.staff_record()
            for unit in ("finished", "unlanded", "changed", "untracked", "occupied", "sealed", "unreadable",
                         "linux-thread", "linux-foreign-process", "linux-permission-denied", "mac-omitted-pid",
                         "other-unit", "other-record", "other-unreadable-record", "home", "retry", "merge-gate",
                         "lock-held"):
                with self.subTest(unit=unit):
                    unit_folder = workspace / "claude" / unit
                    held = unit_folder / "held"
                    if unit in ("other-unit", "other-unreadable-record"):
                        held = workspace / "claude/another" / unit
                    add_tree(held)
                    recorded = root / "legacy checkout"
                    directories = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, root),))
                    destination = unit_folder / "new"
                    expected: tuple[Path, ...] = ()
                    match unit:
                        case "finished":
                            add_tree(recorded)
                            record = worktrees.new_record(recorded, "legacy", source, base, "", "main")
                            layout = worktree_records.RecordedWorktreeOutput(unit, "legacy", root / "output")
                            worktrees.write_record(replace(record, layout=layout))
                            expected = (held, recorded)
                        case "unlanded":
                            _ = git(held, "commit", "--allow-empty", "-m", "Keep a local commit")
                        case "changed":
                            _ = (held / "tracked.txt").write_text("change\n")
                        case "untracked":
                            _ = (held / "untracked.txt").write_text("keep\n")
                        case "occupied":
                            directories = checkout_safety.ProcessDirectoriesRead((checkout_safety.ProcessDirectory(42, held / "subdirectory"),))
                        case "sealed":
                            directories = checkout_safety.ProcessDirectoriesRead(
                                (checkout_safety.ProcessDirectory(42, root),), sealed_folders=(held / "home",))
                        case "unreadable":
                            directories = checkout_safety.ProcessDirectoriesUnreadable()
                        case "linux-thread" | "linux-foreign-process" | "linux-permission-denied":
                            proc = root / f"{unit}-proc"
                            normal = proc / "10"
                            normal_thread = normal / "task/10"
                            normal_thread.mkdir(parents=True)
                            (normal / "cwd").symlink_to(root)
                            (normal_thread / "cwd").symlink_to(root)
                            if unit == "linux-thread":
                                process = proc / "20"
                                leader = process / "task/20"
                                leader.mkdir(parents=True)
                                for entry in (process, leader):
                                    _ = (entry / "stat").write_text("20 (leader) Z " + "0 " * 18 + "20")
                                thread = process / "task/21"
                                thread.mkdir()
                                (thread / "cwd").symlink_to(held)
                                directories = checkout_safety.linux_process_directories(proc)
                            elif unit == "linux-foreign-process":
                                foreign = proc / "30"
                                foreign_thread = foreign / "task/30"
                                foreign_thread.mkdir(parents=True)
                                _ = (foreign_thread / "stat").write_text("30 (foreign) S " + "0 " * 18 + "30")
                                stat = Path.stat

                                def process_owner(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
                                    reading = stat(path, follow_symlinks=follow_symlinks)
                                    if path == foreign:
                                        return os.stat_result((*reading[:4], os.getuid() + 1, *reading[5:]))
                                    return reading

                                with patch.object(Path, "stat", new=process_owner):
                                    directories = checkout_safety.linux_process_directories(proc)
                                expected = (held,)
                            else:
                                process = proc / "40"
                                thread = process / "task/40"
                                thread.mkdir(parents=True)
                                for entry in (process, thread):
                                    _ = (entry / "stat").write_text("40 (daemon) S " + "0 " * 18 + "40")
                                readlink = Path.readlink

                                def read_cwd(path: Path) -> Path:
                                    if path == thread / "cwd":
                                        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
                                    return readlink(path)

                                with patch.object(Path, "readlink", new=read_cwd):
                                    directories = checkout_safety.linux_process_directories(proc)
                                expected = (held,)
                        case "mac-omitted-pid":
                            process_tools = self.mac_process_environment(
                                root / "omitted-pid-tools", root, environment, omit_pid=True)
                            with patch.dict(os.environ, process_tools):
                                directories = checkout_safety.mac_process_directories()
                            expected = (held,)
                        case "other-unreadable-record":
                            worktree_records.record_file(held).mkdir(parents=True)
                        case "other-record":
                            record = worktrees.new_record(held, "legacy", source, base, "", "main")
                            layout = worktree_records.RecordedWorktreeOutput("another", "legacy", root / "output")
                            worktrees.write_record(replace(record, layout=layout))
                        case "retry":
                            destination = held
                        case "merge-gate":
                            git_dir = Path(git(held, "rev-parse", "--absolute-git-dir"))
                            _ = (git_dir / worktrees.CHECKPOINT_GATE_OWNER).write_text(f"{source}\nmerge\n")
                        case "lock-held":
                            lock = self.enterContext(held.with_name(held.name + ".lock").open("w"))
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                        case "home" | "other-unit":
                            pass
                    self.assertCountEqual(finished_worktrees.finished_worktrees(
                        source, destination, unit, snapshot, read_directories=lambda: directories), expected)
                    if unit == "finished":
                        registration = git(source, "worktree", "list", "--porcelain")
                        refs = git(source, "for-each-ref")
                        self.check_refusal(source, unit, environment, expected)
                        self.assertEqual(git(source, "worktree", "list", "--porcelain"), registration)
                        self.assertEqual(git(source, "for-each-ref"), refs)
                        # The caller session's row decides the unit.
                        as_caller = {**environment, "CODEX_THREAD_ID": caller_id}
                        for entry in ("cli", "shell"):
                            with self.subTest(entry=entry):
                                if entry == "cli":
                                    result = subprocess.run(
                                        [sys.executable, str(WORKTREES), "make", "claude", unit, "new"],
                                        cwd=caller, env=as_caller, text=True, capture_output=True,
                                        check=False, timeout=15)
                                else:
                                    result = self.shell_make(caller, unit, as_caller)
                                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                                self.assertEqual(result.stdout, "")
                                self.assertEqual(result.stderr.splitlines(), [
                                    "make: unit 'finished' differs from the caller's current name 'caller'",
                                ])
                                self.assertFalse(destination.exists())
                                self.assertEqual(git(source, "worktree", "list", "--porcelain"), registration)
                                self.assertEqual(git(source, "for-each-ref"), refs)

    def mac_process_environment(self, tools: Path, cwd: Path, environment: dict[str, str], *,
                                omit_pid: bool = False) -> dict[str, str]:
        tools.mkdir()
        ps = 'printf "%s S\\n" "$PPID" "$$"'
        if omit_pid:
            ps += ' 999999999'
        commands = {"ps": ps, "lsof": f'printf "p%s\\nfcwd\\nn%s\\n" "$PPID" {shlex.quote(str(cwd))}'}
        for name, command in commands.items():
            entry = tools / name
            _ = entry.write_text("#!/bin/sh\n" + command + "\n")
            entry.chmod(0o755)
        return {**environment, "PATH": str(tools) + os.pathsep + environment["PATH"]}

    def shell_make(self, caller: Path, unit: str, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        command = ["bash", str(MAKE_WORKTREE), "claude", unit, "new"]
        if platform.system() == "Linux":
            # Use a process table that the fixture user can read.
            bubblewrap = shutil.which("bwrap")
            if bubblewrap is None:
                self.skipTest("The Linux shell check requires bwrap.")
            command = [bubblewrap, "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc",
                       "--dev-bind", "/dev/null", "/dev/null", "--", *command]
        elif platform.system() == "Darwin":
            environment = self.mac_process_environment(caller.parent / "process-tools", caller, environment)
        return subprocess.run(command, cwd=caller, env=environment, text=True,
                              capture_output=True, check=False, timeout=15)

    def check_refusal(self, source: Path, unit: str, environment: dict[str, str],
                      paths: tuple[Path, ...]) -> None:
        result = self.shell_make(source, unit, environment)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        heading, *commands = result.stderr.splitlines()
        self.assertEqual(heading, f"{unit} has an idle worktree. Finish it before you make a new one:")
        self.assertCountEqual(commands, [
            f"~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish {shlex.quote(str(path))}"
            for path in paths])


class ExitingThreadScanTests(unittest.TestCase):
    """A thread with no cwd is skipped only when a second read of its stat proves it is in exit."""

    def scan(self, stat: str | None, *, error: int = errno.ENOENT, process_stat: str | None = None) -> object:
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            normal = proc / "10/task/10"
            normal.mkdir(parents=True)
            (normal / "cwd").symlink_to(proc)
            exiting = proc / "50/task/51"
            exiting.mkdir(parents=True)
            if stat is not None:
                _ = (exiting / "stat").write_text(stat)
            if process_stat is not None:
                _ = (proc / "50/stat").write_text(process_stat)
            readlink = Path.readlink

            def read_cwd(path: Path) -> Path:
                if path == exiting / "cwd":
                    raise OSError(error, os.strerror(error), str(path))
                return readlink(path)

            with patch.object(Path, "readlink", new=read_cwd):
                return checkout_safety.linux_process_directories(proc)

    @staticmethod
    def stat(state: str, flags: int) -> str:
        return " ".join(["51 (exiting)", state, "1", "1", "1", "0", "-1", str(flags), *["0"] * 12, "51"])

    def test_a_proved_exit_skips_the_thread(self) -> None:
        for name, stat in (("gone", None), ("zombie", self.stat("Z", 0)), ("dead", self.stat("X", 0)),
                           ("exiting flag", self.stat("R", checkout_safety.PF_EXITING | 0x400040))):
            with self.subTest(name):
                reading = self.scan(stat)
                self.assertIsInstance(reading, checkout_safety.ProcessDirectoriesRead)
                assert isinstance(reading, checkout_safety.ProcessDirectoriesRead)
                self.assertEqual(len(reading.paths), 1)

    def test_a_process_in_exit_skips_its_last_exiting_thread(self) -> None:
        # The 17:15 HKT sweep of Dec 14 kept a worktree: the process stat still showed state R with the exit flag.
        exiting = self.stat("R", checkout_safety.PF_EXITING | 0x400040)
        reading = self.scan(exiting, process_stat=exiting)
        self.assertIsInstance(reading, checkout_safety.ProcessDirectoriesRead)

    def test_a_live_process_stat_keeps_the_scan_unreadable(self) -> None:
        live = self.stat("S", 0x400040)
        exiting = self.stat("R", checkout_safety.PF_EXITING | 0x400040)
        self.assertIsInstance(self.scan(exiting, process_stat=live), checkout_safety.ProcessDirectoriesUnreadable)

    def test_no_proof_keeps_the_scan_unreadable(self) -> None:
        for name, stat, error in (("live state", self.stat("R", 0x400040), errno.ENOENT),
                                  ("unreadable stat", "51 (exiting) R", errno.ENOENT),
                                  ("other error", self.stat("R", checkout_safety.PF_EXITING), errno.EIO)):
            with self.subTest(name):
                self.assertIsInstance(self.scan(stat, error=error), checkout_safety.ProcessDirectoriesUnreadable)


class SealedFolderTests(unittest.TestCase):
    def test_only_relocated_mounts_keep_their_host_folders(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            for name in ("self", "10"):
                (proc / name / "ns").mkdir(parents=True)
                (proc / name / "ns/mnt").symlink_to(f"mnt:[{name}]")
            thread = proc / "10/task/10"
            thread.mkdir(parents=True)
            (thread / "cwd").symlink_to("/box/repo")
            _ = (proc / "self/mountinfo").write_text(
                "1 0 8:1 / / rw - ext4 disk rw\n" +
                "2 1 8:1 /home/user/session /session rw - ext4 disk rw\n")
            source = Path("/home/user/session/run")
            alias = Path("/session/run")
            for root, point, expected in (
                (source.parent, alias.parent, set[Path]()),
                (source, source, set[Path]()),
                (Path("/"), Path("/mirror"), set[Path]()),
                (source, Path("/box"), {source, alias}),
            ):
                with self.subTest(root=root, point=point):
                    _ = (proc / "10/mountinfo").write_text(f"3 1 8:1 {root} {point} rw - ext4 disk rw\n")
                    scan = checkout_safety.linux_process_directories(proc)
                    assert isinstance(scan, checkout_safety.ProcessDirectoriesRead)
                    kept = {path for path in (source.parent, alias.parent, source / "repo")
                            if checkout_safety.occupied(path, scan)}
                    self.assertEqual(kept, {path.parent for path in expected})

            worker = proc / "10/task/11"
            (worker / "ns").mkdir(parents=True)
            (worker / "ns/mnt").symlink_to("mnt:[11]")
            (worker / "cwd").symlink_to("/")
            table = worker / "mountinfo"
            _ = table.write_text(f"4 1 8:1 {source} /box rw - ext4 disk rw\n")
            _ = (proc / "10/mountinfo").write_text("1 0 8:1 / / rw - ext4 disk rw\n")
            scan = checkout_safety.linux_process_directories(proc)
            assert isinstance(scan, checkout_safety.ProcessDirectoriesRead)
            with self.subTest("thread mount"):
                self.assertEqual(set(scan.sealed_folders), {source, alias})

            read_bytes = Path.read_bytes

            def change_namespace(path: Path) -> bytes:
                if path == table:
                    (worker / "ns/mnt").unlink()
                    (worker / "ns/mnt").symlink_to("mnt:[12]")
                return read_bytes(path)

            mounts = checkout_safety.SealedFolderScan(proc)
            with patch.object(Path, "read_bytes", change_namespace):
                self.assertEqual(set(mounts.for_process(worker)), {source, alias})
            (worker / "ns/mnt").unlink()
            (worker / "ns/mnt").symlink_to("mnt:[11]")
            _ = table.write_text("1 0 8:1 / / rw - ext4 disk rw\n")
            self.assertEqual(mounts.for_process(worker), ())

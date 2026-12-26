"""Check the Git state and process use of a checkout before removal."""

from collections.abc import Callable
from dataclasses import dataclass
import errno
from enum import Enum
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess

from scripts.buildlog.repository import checkout_git_environment, repository_git_timeout
from scripts.lib import equal_changes, folder_publication, git_files, process_start, removal_guard
from scripts.lib.display_text import display_field


MAC_SCAN_SECONDS = 1


@dataclass(frozen=True)
class ProcessDirectory:
    pid: int
    path: Path

    def inside(self, checkout: Path) -> bool:
        return self.path.is_relative_to(checkout) or (
            self.path.name.endswith(" (deleted)") and Path(str(self.path).removesuffix(" (deleted)")).is_relative_to(checkout))


@dataclass(frozen=True)
class ProcessDirectoriesRead:
    paths: tuple[ProcessDirectory, ...]
    sealed_folders: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ProcessDirectoriesUnreadable:
    """The scan cannot prove that a worktree has no process inside it."""


ProcessDirectoryScan = Callable[[], ProcessDirectoriesRead | ProcessDirectoriesUnreadable]


# The kernel sets PF_EXITING in the task flags at the start of exit, before it frees the cwd.
PF_EXITING = 0x4


def thread_in_exit(stat: Path) -> bool:
    """Read the thread stat again: a missing entry, state Z or X, or the PF_EXITING flag proves exit."""
    try:
        _, separator, rest = stat.read_bytes().rpartition(b")")
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    fields = rest.split()
    if not separator or len(fields) <= 6 or not fields[6].isdigit():
        return False
    return fields[0] in (b"Z", b"X", b"x") or bool(int(fields[6]) & PF_EXITING)


def _sealed_folders(host: tuple[folder_publication.LinuxMount, ...],
                    mounts: tuple[folder_publication.LinuxMount, ...]) -> set[Path]:
    """Find host folders that a sealed program mounts at a different path."""
    folders: set[Path] = set()
    for mount in mounts:
        if mount.filesystem == b"nsfs" or mount.root == Path("/"):
            continue
        names = {local.point / mount.root.relative_to(local.root) for local in host
                 if local.device == mount.device and mount.root.is_relative_to(local.root)}
        if mount.point not in names:
            folders.update(names)
    return folders


class SealedFolderScan:
    """Share one mount table read across all processes in each Linux mount namespace."""

    def __init__(self, proc: Path) -> None:
        self.proc: Path = proc
        self.host: tuple[folder_publication.LinuxMount, ...] = ()
        self.folders: dict[str, tuple[Path, ...]] = {}

    def for_process(self, process: Path) -> tuple[Path, ...]:
        try:
            link = process / "ns/mnt"
            namespace = os.readlink(link)
            if namespace in self.folders:
                return self.folders[namespace]
            if not self.host:
                caller = os.readlink(self.proc / "self/ns/mnt")
                self.folders[caller] = ()
                if namespace == caller:
                    return ()
                self.host = folder_publication.parse_linux_mounts((self.proc / "self/mountinfo").read_bytes())
                if not self.host:
                    raise ValueError("empty Linux mount table")
            mounts = folder_publication.parse_linux_mounts((process / "mountinfo").read_bytes())
            if not mounts:
                return ()
            unchanged = os.readlink(link) == namespace
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # Another process can still supply this namespace's table.
            return ()
        except OSError as error:
            # A task can lose its namespace during exit.
            if error.errno == errno.EINVAL:
                return ()
            raise
        folders = tuple(sorted(_sealed_folders(self.host, mounts)))
        if unchanged:
            self.folders[namespace] = folders
        return folders


def linux_process_directories(proc: Path) -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    paths: list[ProcessDirectory] = []
    sealed: set[Path] = set()
    mounts = SealedFolderScan(proc)
    uid = os.getuid()
    try:
        for process in proc.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != uid:
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
            sealed.update(mounts.for_process(process))
            tasks = process / "task"
            try:
                threads = [thread for thread in tasks.iterdir() if thread.name.isdecimal()]
            except (FileNotFoundError, ProcessLookupError):
                threads = []
            if not threads:
                # The task directory can be unavailable after the leader exits.
                if isinstance(process_start.proc_table_start(int(process.name), proc), process_start.Gone):
                    continue
                return ProcessDirectoriesUnreadable()

            before = len(paths)
            permission_denied = False
            for thread in threads:
                if thread.name != process.name:
                    sealed.update(mounts.for_process(thread))
                try:
                    cwd = (thread / "cwd").readlink()
                except PermissionError:
                    permission_denied = True
                    continue
                except OSError as error:
                    # A thread in exit has no cwd; skip it only when a second read proves the exit.
                    if error.errno == errno.ENOENT and thread_in_exit(thread / "stat"):
                        continue
                    state = process_start.proc_table_start(int(thread.name), tasks)
                    if isinstance(state, (process_start.Gone, process_start.Zombie)):
                        continue
                    return ProcessDirectoriesUnreadable()
                if not cwd.is_absolute():
                    return ProcessDirectoriesUnreadable()
                paths.append(ProcessDirectory(int(process.name), cwd))
            # Each thread is in exit. The process is in exit too, unless its own stat shows a live process.
            if len(paths) == before and not permission_denied and not thread_in_exit(process / "stat"):
                state = process_start.proc_table_start(int(process.name), proc)
                if not isinstance(state, (process_start.Gone, process_start.Zombie)):
                    return ProcessDirectoriesUnreadable()
    except (OSError, ValueError):
        return ProcessDirectoriesUnreadable()
    return ProcessDirectoriesRead(tuple(paths), tuple(sealed)) if paths else ProcessDirectoriesUnreadable()


def mac_process_directories() -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    try:
        result = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn", "-u", str(os.getuid())], capture_output=True,
                                text=True, errors="surrogateescape", timeout=MAC_SCAN_SECONDS, check=False)
        if result.returncode not in (0, 1) or result.stderr or not result.stdout.startswith("p"):
            return ProcessDirectoriesUnreadable()
        paths: list[ProcessDirectory] = []
        for process in result.stdout[1:].rstrip("\n").split("\np"):
            pid, *fields = process.split("\n")
            if not pid.isdecimal() or not fields or len(fields) % 2:
                return ProcessDirectoriesUnreadable()
            for descriptor, name in zip(fields[::2], fields[1::2], strict=True):
                if descriptor != "fcwd" or not name.startswith("n/") or "\\" in name:
                    return ProcessDirectoriesUnreadable()
                paths.append(ProcessDirectory(int(pid), Path(name[1:])))
        return ProcessDirectoriesRead(tuple(paths))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ProcessDirectoriesUnreadable()


def process_directories() -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    system = platform.system()
    if system == "Linux":
        return linux_process_directories(Path("/proc"))
    if system == "Darwin":
        return mac_process_directories()
    return ProcessDirectoriesUnreadable()


class WorktreeKeepReason(Enum):
    UNIT_HOME = "the worktree is a unit home"
    CHECKPOINT_GROUP = "a checkpoint group ref points at the worktree HEAD, or Git could not check the refs"
    PRODUCTION_CHECKOUT = "a production registers the worktree or its branch, or the production check failed"
    MERGE_GATE = "the worktree is the gate checkout of a merge checkpoint"
    LOCK_HELD = "a process holds the checkout lock"
    OPEN_WORK = "an open phase or worker task uses the worktree"
    WORK_UNREADABLE = "the phase or worker task records cannot be read"
    UNSTARTED = "the worktree has no recorded commit of its own"
    AWAITING_MAIN = "the worktree has commits outside origin/main"
    PRIVATE_STORE = "the copy does not share the main Git store"
    RETIREMENT_CHANGED = "the retirement check failed"
    RESCUE_FAILED = "Git could not preserve the commits"
    HEAD_CHANGED = "the checkout HEAD changed after the save"
    COMMIT_UNTOLD = "no message names its commit"
    OWN_COMMITS = "the copy has commits that are not on main and that no branch or other ref holds"
    REFLOG_UNAVAILABLE = "Git could not check the reflog of the copy"
    ANCESTRY_UNAVAILABLE = "Git could not check whether the worktree is on origin/main"
    DIRTY = "the worktree has tracked or untracked changes"
    IGNORED_FILES = "the worktree has ignored files that no build or tool makes again"
    STATUS_UNAVAILABLE = "Git could not check the worktree status"
    PROCESS_SCAN_UNAVAILABLE = "the process scan is unavailable"
    IN_USE = "a process works in the checkout"


# Ignored entries that a build or a tool makes again: caches, the direnv cache and the output link.
_REGENERATED_IGNORED_FOLDERS = frozenset({"__pycache__", ".pytest_cache", ".direnv"})


def kept_ignored_files(entries: list[str], *, generated: tuple[str, ...] = ()) -> list[str]:
    return [name for entry in entries if entry.startswith("!! ")
            if (name := entry.removeprefix("!! ")) not in generated and not _regenerated_ignored_entry(name)]


def _regenerated_ignored_entry(name: str) -> bool:
    if name == "target":
        return True
    return name.endswith("/") and PurePosixPath(name).name in _REGENERATED_IGNORED_FOLDERS


def occupied(path: Path, directories: ProcessDirectoriesRead) -> bool:
    """Tell if a process works in the checkout; a removed working folder reads "<path> (deleted)"."""
    return (any(entry.inside(path) for entry in directories.paths)
            or any(folder.is_relative_to(path) for folder in directories.sealed_folders))


def checkout_keep_reason(path: Path, *,
                         read_directories: ProcessDirectoryScan = process_directories,
                         generated: tuple[str, ...] = (),
                         accept_equal_changes: bool = False) -> WorktreeKeepReason | None:
    """Keep a checkout when Git or the process scan cannot prove it safe to remove.

    The end of a finished worktree also accepts a HEAD whose changes are on origin/main in other commits.
    """
    result = inspect_checkout(path, read_directories=read_directories, generated=generated, retired=False,
                              accept_equal_changes=accept_equal_changes)
    return result if isinstance(result, WorktreeKeepReason) else None


@dataclass(frozen=True)
class CheckedRetiredHead:
    commit: str
    repository: Path
    outside_main: bool


@dataclass(frozen=True)
class OwnCommit:
    """A commit that the copy could lose because no shared ref holds it."""
    commit: str
    date: str
    subject: str


@dataclass(frozen=True)
class OwnCommits:
    """The commits that keep the copy, and each hash that the owner gave but that names no such commit."""
    commits: tuple[OwnCommit, ...]
    unknown: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReflogCheck:
    """Check the reflog and HEAD. The owner can discard the commits in not_needed."""
    not_needed: frozenset[str] = frozenset()


_COMMIT_ID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Git removes these refs with the copy, or the transfer deletes them when it ends.
_TEMPORARY_REFS = ("refs/bisect/*", "refs/worktree/*", "refs/rewritten/*", "refs/mac-linux/*")


def _head_reflog_commits(registration: int) -> list[str]:
    """Read each distinct new commit from all HEAD reflog entries, including the first entry and checkouts."""
    log = os.open("logs/HEAD", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=registration)
    with open(log, "rb") as opened:
        if not stat.S_ISREG(os.fstat(log).st_mode):
            raise ValueError("the reflog is not a regular file")
        data = opened.read()
    if not data.endswith(b"\n"):
        raise ValueError("the reflog is empty, or its last entry is not complete")
    commits: dict[str, None] = {}
    for number, line in enumerate(data.split(b"\n")[:-1]):
        head, _, _ = line.partition(b"\t")
        old, _, rest = head.partition(b" ")
        new, separator, _ = rest.partition(b" ")
        if not separator or not _COMMIT_ID.fullmatch(old) or not _COMMIT_ID.fullmatch(new):
            raise ValueError(f"reflog entry {number + 1} is damaged")
        if new.strip(b"0"):
            commits[new.decode("ascii")] = None
    return list(commits)


def _copy_commits(checkout: git_files.HeldGitCheckout, child: git_files.GitChildPaths, env: dict[str, str],
                  command: list[str], timeout: float, outside_heads: set[str], check: ReflogCheck) -> OwnCommits:
    """Return unshared commits without a discard or proof on main, and unknown discard hashes.

    Check each reflog commit, HEAD outside main, and all their ancestors.
    """
    logged = set(_head_reflog_commits(checkout.registration))
    if logged:
        # A copy cannot save a commit whose object is gone. Git answers "missing" for an object that it
        # cannot read too, but then it also writes an error.
        found = subprocess.run([*command, "cat-file", "--batch-check=%(objectname)"],
                               input="".join(f"{commit}\n" for commit in sorted(logged)).encode("ascii"),
                               cwd=child.work_tree, env=env, pass_fds=checkout.descriptors,
                               capture_output=True, timeout=timeout, check=True)
        if found.stderr:
            raise ValueError("Git cannot read a commit of the reflog")
        logged -= {line.removesuffix(" missing") for line in found.stdout.decode("ascii").splitlines()
                   if line.endswith(" missing")}
    own: list[OwnCommit] = []
    unknown = set(check.not_needed) - outside_heads
    if logged or outside_heads:
        # Exclude only shared refs when removal would discard HEAD outside main.
        refs = "--glob=refs/*" if outside_heads else "--all"
        listed = subprocess.run(
            [*command, "rev-list", "--single-worktree", "--topo-order", "--no-commit-header", "--encoding=UTF-8",
             "--format=%H%x09%P%x09%cI%x09%s", *sorted(logged | outside_heads), "--not",
             *(f"--exclude={name}" for name in _TEMPORARY_REFS), refs],
            cwd=child.work_tree, env=env, pass_fds=checkout.descriptors, capture_output=True,
            timeout=timeout, check=True)
        # Git lists each unshared ancestor too, and children before parents. The copy can hold the last name of each.
        proven: set[str] = set()
        unproven: set[str] = set()
        for line in listed.stdout.decode(errors="replace").split("\n"):
            if not line:
                continue
            commit, parents, date, subject = line.split("\t", 3)
            if not _COMMIT_ID.fullmatch(commit.encode()):
                raise ValueError("Git gave a commit list that cannot be read")
            unknown.discard(commit)
            if commit not in proven:
                if commit in check.not_needed:
                    continue
                # A proof costs time, and a commit without one already keeps the copy. So its ancestors get no proof.
                if commit in unproven or not equal_changes.on_main(
                        git_files.directory_path(checkout.worktree), commit, "refs/remotes/origin/main"):
                    own.append(OwnCommit(commit, date, display_field(subject)))
                    unproven.update(parents.split())
                    continue
            proven.update(parents.split())
    return OwnCommits(tuple(own), tuple(sorted(unknown)))


def hidden_work_reason(files: bytes, registration: int) -> str:
    """Return the reason to keep work that Git status can omit."""
    flagged = [removal_guard.single_line(os.fsdecode(entry[2:])) for entry in files.split(b"\0")
               if entry[:1].islower() or entry[:1] == b"S"]
    if flagged:
        return f"git status can hide edits of {' '.join(flagged)} (assume-unchanged or skip-worktree)"
    # The registration can hold the only record of an automatic stash.
    for name in ("MERGE_AUTOSTASH", "rebase-merge", "rebase-apply"):
        try:
            _ = os.stat(name, dir_fd=registration, follow_symlinks=False)
        except FileNotFoundError:
            continue
        return f"a stopped merge or rebase can hold saved edits ({name})"
    return ""


def inspect_checkout(path: Path, *, read_directories: ProcessDirectoryScan, generated: tuple[str, ...],
                     retired: bool, accept_equal_changes: bool = False, reflog: ReflogCheck | None = None,
                     ) -> WorktreeKeepReason | CheckedRetiredHead | OwnCommits | None:
    """Check the commits, the files and the process use. Only a copy gets the reflog check."""
    head = "HEAD"
    repository = path
    failure = WorktreeKeepReason.ANCESTRY_UNAVAILABLE
    unresolved = OwnCommits(())
    try:
        with git_files.hold_checkout(path) as checkout:
            child = checkout.child_paths()
            env = checkout_git_environment()
            env.update(child.environment(), GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
            command = ["git", "--no-optional-locks"]
            timeout = repository_git_timeout()
            with child.checked():

                def read_head() -> str:
                    result = subprocess.run([*command, "rev-parse", "--verify", "HEAD^{commit}"],
                                            cwd=child.work_tree, env=env, pass_fds=checkout.descriptors,
                                            capture_output=True, timeout=timeout, check=True)
                    return result.stdout.decode("ascii").strip()

                if retired or reflog is not None:
                    head = read_head()
                if retired:
                    common = git_files.directory_path(checkout.common)
                    repository = common.parent
                    if checkout.registration == checkout.common or common.name != ".git" or common.is_relative_to(path):
                        return WorktreeKeepReason.PRIVATE_STORE
                ancestor = subprocess.run([*command, "merge-base", "--is-ancestor", head, "refs/remotes/origin/main"],
                                          cwd=child.work_tree, env=env, pass_fds=checkout.descriptors,
                                          capture_output=True, timeout=timeout, check=False)
                outside = ancestor.returncode == 1 and not ancestor.stderr
                outside_heads: set[str] = set()
                if outside and not retired and reflog is not None:
                    outside_heads.add(head)
                elif outside and not retired:
                    if not accept_equal_changes:
                        return WorktreeKeepReason.AWAITING_MAIN
                    head = read_head()
                    if not equal_changes.on_main(path, head, "refs/remotes/origin/main"):
                        return WorktreeKeepReason.AWAITING_MAIN
                if not outside and (ancestor.returncode or ancestor.stderr):
                    return failure
                if reflog is not None:
                    failure = WorktreeKeepReason.REFLOG_UNAVAILABLE
                    unresolved = _copy_commits(checkout, child, env, command, timeout, outside_heads, reflog)
                failure = WorktreeKeepReason.STATUS_UNAVAILABLE
                status = subprocess.run([*command, "status", "--porcelain=v1", "-z", "--ignored=matching",
                                         "--untracked-files=all", "--ignore-submodules=none"],
                                        cwd=child.work_tree, env=env, pass_fds=checkout.descriptors,
                                        capture_output=True, timeout=timeout, check=False)
                files = subprocess.run([*command, "ls-files", "-v", "-z"],
                                       cwd=child.work_tree, env=env, pass_fds=checkout.descriptors,
                                       capture_output=True, timeout=timeout, check=False)
                if status.returncode or status.stderr or files.returncode or files.stderr:
                    return failure
                if hidden_work_reason(files.stdout, checkout.registration):
                    return WorktreeKeepReason.DIRTY
                if head != "HEAD" and read_head() != head:
                    # The proof was for the old HEAD, so the new one counts as work outside main.
                    return WorktreeKeepReason.HEAD_CHANGED if retired else WorktreeKeepReason.AWAITING_MAIN
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return failure
    entries = os.fsdecode(status.stdout).split("\0")
    if any(entry and not entry.startswith("!! ") for entry in entries):
        return WorktreeKeepReason.DIRTY
    if kept_ignored_files(entries, generated=generated):
        return WorktreeKeepReason.IGNORED_FILES
    if unresolved.commits or unresolved.unknown:
        return unresolved
    use = checkout_use_reason(path, read_directories=read_directories)
    if use is not None or not retired:
        return use
    return CheckedRetiredHead(head, repository, outside)


def checkout_use_reason(path: Path, *,
                        read_directories: ProcessDirectoryScan = process_directories) -> WorktreeKeepReason | None:
    """Keep a checkout when a process works in it or the process scan cannot prove that none does."""
    directories = read_directories()
    if isinstance(directories, ProcessDirectoriesUnreadable):
        return WorktreeKeepReason.PROCESS_SCAN_UNAVAILABLE
    return WorktreeKeepReason.IN_USE if occupied(path, directories) else None

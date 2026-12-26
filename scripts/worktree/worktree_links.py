"""Move Claude project folders and find sessions that use former worktree paths."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from scripts.lib import build_folders, session_folder
from scripts.lib.transcripts import config_dirs, transcript_paths


_LEGACY_TEMP_PARENT = Path("/tmp")


def project_folder(checkout: Path) -> str:
    """Return Claude's project name for a working folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(checkout))


class NoProjectLink(Enum):
    ABSENT = "the destination is absent"


class _ProjectKind(Enum):
    TRANSCRIPT = "transcript folder"
    TEMP = "session temp folder"


def _project_link(source: Path, destination: Path, kind: _ProjectKind) -> str | NoProjectLink:
    try:
        entry = destination.lstat()
    except FileNotFoundError:
        return NoProjectLink.ABSENT
    if stat.S_ISLNK(entry.st_mode) and destination.resolve() == source:
        return os.readlink(destination)
    raise ValueError(f"{destination}: existing {kind.value} differs from {source}")


@dataclass(frozen=True)
class ProjectFolderRename:
    source: Path
    destination: Path
    kind: _ProjectKind
    device: int
    inode: int
    link: str | NoProjectLink

    def is_folder(self, path: Path) -> bool:
        entry = path.lstat()
        return stat.S_ISDIR(entry.st_mode) and (entry.st_dev, entry.st_ino) == (self.device, self.inode)

    def require_folder(self, path: Path) -> None:
        if not self.is_folder(path):
            raise ValueError(f"{path}: the {self.kind.value} changed")

    def require_ready(self) -> None:
        self.require_folder(self.source)
        if _project_link(self.source, self.destination, self.kind) != self.link:
            raise ValueError(f"{self.destination}: the {self.kind.value} destination changed")

    def apply(self) -> None:
        self.require_ready()
        if isinstance(self.link, str):
            self.destination.unlink()
        try:
            self._rename(self.source, self.destination)
        except BaseException:
            if not os.path.lexists(self.destination):
                self.restore_link()
            elif self.is_folder(self.destination):
                # On the Mac, a changed mount table gives an error after the rename.
                self.restore()
            raise

    def _rename(self, source: Path, destination: Path) -> None:
        """Rename the checked folder through its open parent. Refuse an occupied destination."""
        try:
            build_folders.rename_checked(source, destination, (self.device, self.inode))
        except OSError as error:
            if error.errno is None:  # A failed check already names the folder.
                raise
            raise OSError(error.errno, error.strerror or str(error), source, None, destination) from error

    def restore(self) -> None:
        self.require_folder(self.destination)
        if os.path.lexists(self.source):
            raise FileExistsError(f"{self.source}: the {self.kind.value} source is occupied during rollback")
        self._rename(self.destination, self.source)
        self.restore_link()

    def restore_link(self) -> None:
        if isinstance(self.link, str):
            self.destination.symlink_to(self.link, target_is_directory=True)


@dataclass(frozen=True)
class CreatedFolder:
    path: Path

    def apply(self) -> None:
        self.path.mkdir()

    def restore(self) -> None:
        self.path.rmdir()


@dataclass(frozen=True)
class MovedEntry:
    source: Path
    destination: Path

    def apply(self) -> None:
        if os.path.lexists(self.destination):
            raise FileExistsError(f"{self.destination}: a conversation entry is already there")
        os.rename(self.source, self.destination)

    def restore(self) -> None:
        if os.path.lexists(self.source):
            raise FileExistsError(f"{self.source}: the conversation source is occupied during rollback")
        os.rename(self.destination, self.source)


@dataclass(frozen=True)
class EmptiedFolder:
    path: Path

    def apply(self) -> None:
        self.path.rmdir()

    def restore(self) -> None:
        self.path.mkdir()


ConversationStep = CreatedFolder | MovedEntry | EmptiedFolder


def _real_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _entry_steps(source: Path, destination: Path) -> list[ConversationStep]:
    if not os.path.lexists(destination):
        return [MovedEntry(source, destination)]
    if _real_folder(source) and _real_folder(destination):
        steps = [step for child in sorted(source.iterdir()) for step in _entry_steps(child, destination / child.name)]
        return [*steps, EmptiedFolder(source)]
    raise FileExistsError(f"{destination}: a different conversation entry is already there")


@dataclass
class ConversationMove:
    """Put a session's conversation entries in the project folder of its launch folder."""

    steps: tuple[ConversationStep, ...]
    applied: list[ConversationStep] = field(default_factory=list, init=False)

    def apply(self) -> None:
        try:
            for step in self.steps:
                step.apply()
                self.applied.append(step)
        except BaseException:
            self.restore()
            raise

    def restore(self) -> None:
        while self.applied:
            self.applied.pop().restore()


def conversation_move(session: str, launch: Path) -> ConversationMove:
    """Plan the move of a stopped session's conversation file and side folder to its launch folder's project.

    Claude resumes a conversation from any project folder, but it writes new side entries in the
    launch folder's project; the move keeps both in one place.
    """
    if not session:
        return ConversationMove(())
    target = project_folder(launch)
    steps: list[ConversationStep] = []
    for projects in sorted({(folder / "projects").resolve() for folder in config_dirs()}):
        destination = projects / target
        resolved_destination = destination.resolve()
        planned = False
        for project in sorted({path.parent for path in transcript_paths(projects, f"*/{session}.jsonl")}):
            if project.resolve() == resolved_destination:
                continue
            if not planned and not os.path.lexists(destination):
                steps.append(CreatedFolder(destination))
            planned = True
            for name in (f"{session}.jsonl", f"{session}.jsonl.zst", session):
                if os.path.lexists(entry := project / name):
                    steps.extend(_entry_steps(entry, destination / name))
    return ConversationMove(tuple(steps))


@dataclass(frozen=True)
class ConversationPlaced:
    moved: bool


@dataclass(frozen=True)
class ConversationKept:
    reason: str


def place_conversation(session: str, launch: Path) -> ConversationPlaced | ConversationKept:
    """Move a stopped Claude conversation into its launch folder's project before its resume.

    Every Claude resume path calls this. A failure keeps the file in place, because Claude
    resumes a conversation from any project folder.
    """
    try:
        move = conversation_move(session, launch)
        move.apply()
    except (OSError, ValueError) as error:
        return ConversationKept(next(iter(str(error).splitlines()), type(error).__name__))
    return ConversationPlaced(bool(move.steps))


NO_LIVE_DIRECTOR: frozenset[int] = frozenset()


@dataclass
class TranscriptMoves:
    folders: tuple[ProjectFolderRename, ...]
    session: str = ""
    launch: Path = Path()
    applied: list[ProjectFolderRename | ConversationMove] = field(default_factory=list, init=False)

    def require_idle(self) -> None:
        if self.folders:
            self.keep_director_folders(live_session_starts(), NO_LIVE_DIRECTOR)

    def keep_director_folders(self, starts: SessionStarts, director_pids: frozenset[int]) -> None:
        """Keep the folders that the director uses. Refuse any other live session."""
        if not self.folders:
            return
        kept: set[Path] = set()
        for folder in self.folders:
            for session in starts.sessions:
                for path in session.paths:
                    project = folder.source.with_name(project_folder(path))
                    if project in (folder.source, folder.destination) or project.resolve() == folder.source:
                        if session.pid not in director_pids:
                            raise ValueError(f"{folder.source}: live session {session.identity} can use the {folder.kind.value}")
                        kept.add(folder.source)
        if starts.unreadable:
            raise ValueError(f"{self.folders[0].source}: cannot verify live session paths: {starts.unreadable[0]}")
        self.folders = tuple(folder for folder in self.folders if folder.source not in kept)
        temp_sources = tuple(folder.source for folder in self.folders if folder.kind is _ProjectKind.TEMP)
        if temp_sources:
            _require_idle_temp_folders(temp_sources)

    def publication_names(self) -> tuple[build_folders.PublicationName, ...]:
        return build_folders.path_change_names(
            path for folder in self.folders if folder.kind is _ProjectKind.TEMP
            for path in (folder.source, folder.destination))

    def apply(self) -> None:
        with build_folders.hold_publication_names(self.publication_names(), extend=True):
            self._apply()

    def _apply(self) -> None:
        self.require_idle()
        for folder in self.folders:
            folder.require_ready()
        try:
            for folder in self.folders:
                folder.apply()
                self.applied.append(folder)
            conversation = conversation_move(self.session, self.launch)
            conversation.apply()
            self.applied.append(conversation)
        except BaseException:
            self.restore()
            raise

    def restore(self) -> None:
        with build_folders.hold_publication_names(self.publication_names(), extend=True):
            self._restore()

    def _restore(self) -> None:
        errors: list[str] = []
        while self.applied:
            folder = self.applied.pop()
            try:
                folder.restore()
            except (OSError, ValueError) as error:
                errors.append(str(error))
        if errors:
            raise ValueError("Claude project rollback incomplete: " + ", ".join(errors))

    @contextmanager
    def renaming(self) -> Generator[None]:
        with build_folders.hold_publication_names(self.publication_names(), extend=True):
            self._apply()
            try:
                yield
            except BaseException:
                self._restore()
                raise


def _require_idle_temp_folders(sources: tuple[Path, ...]) -> None:
    from scripts.herdr import pane_reader
    from scripts.lint import tmp_sweep

    prefixes = tuple(map(str, sources))
    if sys.platform == "darwin":
        uses = tmp_sweep.lsof_paths(prefixes)
    else:
        uses = tmp_sweep.process_paths(str(pane_reader.proc_root()), prefixes)
    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        raise ValueError(f"{sources[0]}: cannot check for live processes that use the session temp folders")
    for name, pid, how in uses.paths:
        path = Path(name.removesuffix(tmp_sweep.DELETED_SUFFIX))
        if how in (tmp_sweep.WORKS_IN, tmp_sweep.SEALED_MOUNT, tmp_sweep.HOLDS_FILE, tmp_sweep.WRITES_FILE) and any(
                path.is_relative_to(source) for source in sources):
            raise ValueError(f"{name}: pid {pid} {how}")


@dataclass(frozen=True)
class BackgroundJob:
    """A Claude background task that still writes its output file."""

    task: str
    command: str


@dataclass(frozen=True)
class BackgroundJobsUnknown:
    reason: str


def session_background_jobs(session: str) -> tuple[BackgroundJob, ...] | BackgroundJobsUnknown:
    """Name the session's running background tasks, which end when the session stops."""
    from scripts.herdr import pane_reader
    from scripts.lint import tmp_sweep

    temp_name = f"claude-{os.getuid()}"
    parents = (_LEGACY_TEMP_PARENT / temp_name, *session_folder.scratch_trees(temp_name))
    folders = tuple(str(tasks) for parent in parents for tasks in parent.glob(f"*/{session}/tasks") if tasks.is_dir())
    if not session or not folders:
        return ()
    uses = (tmp_sweep.lsof_paths(folders) if sys.platform == "darwin"
            else tmp_sweep.process_paths(str(pane_reader.proc_root()), folders))
    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        return BackgroundJobsUnknown(f"cannot read the processes that use {folders[0]}")
    holders: dict[str, int] = {}
    for name, pid, how in sorted(uses.paths, key=lambda use: use[1]):
        path = Path(name.removesuffix(tmp_sweep.DELETED_SUFFIX))
        if how in (tmp_sweep.HOLDS_FILE, tmp_sweep.WRITES_FILE) and path.suffix == ".output":
            _ = holders.setdefault(path.stem, pid)
    return tuple(BackgroundJob(task, _process_command(pid)) for task, pid in sorted(holders.items()))


def _process_command(pid: int) -> str:
    from scripts.herdr import pane_reader

    try:
        arguments = (pane_reader.proc_root() / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return f"pid {pid}"
    command = " ".join(argument.decode(errors="replace") for argument in arguments if argument)
    return " ".join(command.split())[:160] or f"pid {pid}"


class ExistingProjectFolder(Enum):
    REFUSE = "refuse the move"
    KEEP_BOTH = "keep both folders in place"


def transcript_moves(old: Path, new: Path, *, session: str = "",
                     existing: ExistingProjectFolder = ExistingProjectFolder.REFUSE) -> TranscriptMoves:
    """Check every Claude project destination before any rename; the session's own entry follows its new folder."""
    old_name, new_name = project_folder(old), project_folder(new)
    if old_name == new_name:
        return TranscriptMoves((), session, new)
    roots = {(folder / "projects").resolve(): _ProjectKind.TRANSCRIPT for folder in config_dirs()}
    temp_name = f"claude-{os.getuid()}"
    legacy_temp = _LEGACY_TEMP_PARENT / temp_name
    if legacy_temp.is_dir():
        roots[legacy_temp.resolve()] = _ProjectKind.TEMP
    roots.update(dict.fromkeys((temp.resolve() for temp in session_folder.scratch_trees(temp_name)), _ProjectKind.TEMP))
    folders: list[ProjectFolderRename] = []
    for projects, kind in sorted(roots.items()):
        source, destination = projects / old_name, projects / new_name
        try:
            entry = source.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(entry.st_mode):
            if existing is ExistingProjectFolder.KEEP_BOTH and _real_folder(destination):
                continue
            folders.append(ProjectFolderRename(source, destination, kind, entry.st_dev, entry.st_ino,
                                               _project_link(source, destination, kind)))
    return TranscriptMoves(tuple(folders), session, new)


@dataclass(frozen=True)
class SessionStart:
    identity: str
    pid: int
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class SessionStarts:
    sessions: tuple[SessionStart, ...]
    unreadable: tuple[str, ...]


def _linux_agents(root: Path) -> dict[int, dict[str, str] | OSError]:
    from scripts.herdr import herdr

    found: dict[int, dict[str, str] | OSError] = {}
    for process in root.iterdir():
        if not process.name.isdecimal():
            continue
        pid = int(process.name)
        try:
            if process.stat().st_uid != os.getuid():
                continue
            arguments = os.fsdecode((process / "cmdline").read_bytes()).split("\0")
            if not (herdr.is_claude_process(arguments) or herdr.is_codex_process(arguments)):
                continue
            fields = os.fsdecode((process / "environ").read_bytes()).split("\0")
            found[pid] = dict(field.split("=", 1) for field in fields if "=" in field)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as error:
            found[pid] = error
    return found


def _darwin_agents() -> dict[int, dict[str, str] | OSError]:
    from scripts.herdr import pane_reader

    listed = subprocess.run(["ps", "-axo", "uid=,pid=,comm="], check=True, capture_output=True, text=True)
    found: dict[int, dict[str, str] | OSError] = {}
    for line in listed.stdout.splitlines():
        uid, pid_text, executable = line.split(maxsplit=2)
        if int(uid) != os.getuid() or Path(executable).name not in {"claude", "codex", "codex-aarch64-apple-darwin"}:
            continue
        pid = int(pid_text)
        try:
            found[pid] = pane_reader.darwin_process_environment(pid)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            found[pid] = OSError(str(error))
    return found


def live_session_starts() -> SessionStarts:
    """Read lexical start paths. Unreadable evidence protects every old link."""
    from scripts.herdr import pane_reader
    from scripts.message import session_records

    directories = {session_records.sessions_dir().resolve()}
    directories.update((account / "sessions").resolve() for account in config_dirs()
                       if (account / "sessions").exists())
    records: dict[int, list[session_records.SessionRecord]] = {}
    unreadable: list[str] = []
    for directory in sorted(directories):
        registry = session_records.read_registry(directory=directory)
        unreadable.extend(str(path) for path in registry.unreadable)
        for observation in registry.entries:
            record = observation.record
            if session_records.running_session(record):
                records.setdefault(record["pid"], []).append(record)
    agents = _darwin_agents() if sys.platform == "darwin" else _linux_agents(pane_reader.proc_root())
    sessions: list[SessionStart] = []
    for pid in sorted(agents.keys() | records.keys()):
        environment = agents.get(pid, {})
        entries = records.get(pid, [])
        paths = {Path(cwd) for entry in entries if (cwd := entry.get("cwd", "")) and Path(cwd).is_absolute()}
        identity = next((entry["sessionId"] for entry in entries if entry["sessionId"]), f"pid {pid}")
        if isinstance(environment, OSError):
            unreadable.append(f"pid {pid}: {environment}")
        else:
            pwd = Path(environment.get("PWD", ""))
            if pwd.is_absolute():
                paths.add(pwd)
            identity = environment.get("CODEX_THREAD_ID") or environment.get("CLAUDE_CODE_SESSION_ID") or identity
        if not paths:
            unreadable.append(f"{identity}: start path is unavailable")
        sessions.append(SessionStart(identity, pid, tuple(sorted(paths))))
    return SessionStarts(tuple(sessions), tuple(unreadable))

"""Move Claude transcript folders and find sessions that use former worktree paths."""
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

from scripts.lib.transcripts import config_dirs


def project_folder(checkout: Path) -> str:
    """Return Claude's project name for a working folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(checkout))


class NoProjectLink(Enum):
    ABSENT = "the destination is absent"


def _project_link(source: Path, destination: Path) -> str | NoProjectLink:
    try:
        entry = destination.lstat()
    except FileNotFoundError:
        return NoProjectLink.ABSENT
    if stat.S_ISLNK(entry.st_mode) and destination.resolve() == source:
        return os.readlink(destination)
    raise ValueError(f"{destination}: existing transcript folder differs from {source}")


@dataclass(frozen=True)
class ProjectFolderRename:
    source: Path
    destination: Path
    device: int
    inode: int
    link: str | NoProjectLink

    def require_folder(self, path: Path) -> None:
        entry = path.lstat()
        if not stat.S_ISDIR(entry.st_mode) or (entry.st_dev, entry.st_ino) != (self.device, self.inode):
            raise ValueError(f"{path}: the transcript folder changed")

    def apply(self) -> None:
        self.require_folder(self.source)
        if _project_link(self.source, self.destination) != self.link:
            raise ValueError(f"{self.destination}: the transcript destination changed")
        if isinstance(self.link, str):
            self.destination.unlink()
        try:
            os.rename(self.source, self.destination)
        except OSError:
            self.restore_link()
            raise

    def restore(self) -> None:
        self.require_folder(self.destination)
        if os.path.lexists(self.source):
            raise FileExistsError(f"{self.source}: the transcript source is occupied during rollback")
        os.rename(self.destination, self.source)
        self.restore_link()

    def restore_link(self) -> None:
        if isinstance(self.link, str):
            self.destination.symlink_to(self.link, target_is_directory=True)


@dataclass
class TranscriptMoves:
    folders: tuple[ProjectFolderRename, ...]
    applied: list[ProjectFolderRename] = field(default_factory=list, init=False)

    def require_idle(self) -> None:
        if not self.folders:
            return
        starts = live_session_starts()
        for folder in self.folders:
            for session in starts.sessions:
                for path in session.paths:
                    project = folder.source.with_name(project_folder(path))
                    if project in (folder.source, folder.destination) or project.resolve() == folder.source:
                        raise ValueError(f"{folder.source}: live session {session.identity} can use the transcript folder")
        if starts.unreadable:
            raise ValueError(f"{self.folders[0].source}: cannot verify live session paths: {starts.unreadable[0]}")

    def apply(self) -> None:
        self.require_idle()
        for folder in self.folders:
            folder.apply()
            self.applied.append(folder)

    def restore(self) -> None:
        errors: list[str] = []
        while self.applied:
            folder = self.applied.pop()
            try:
                folder.restore()
            except (OSError, ValueError) as error:
                errors.append(str(error))
        if errors:
            raise ValueError("transcript rollback incomplete: " + ", ".join(errors))

    @contextmanager
    def renaming(self) -> Generator[None]:
        try:
            self.apply()
            yield
        except BaseException:
            self.restore()
            raise


def transcript_moves(old: Path, new: Path) -> TranscriptMoves:
    """Check every Claude project destination before any rename."""
    old_name, new_name = project_folder(old), project_folder(new)
    if old_name == new_name:
        return TranscriptMoves(())
    folders: list[ProjectFolderRename] = []
    for projects in sorted({(folder / "projects").resolve() for folder in config_dirs()}):
        source, destination = projects / old_name, projects / new_name
        try:
            entry = source.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(entry.st_mode):
            folders.append(ProjectFolderRename(source, destination, entry.st_dev, entry.st_ino,
                                               _project_link(source, destination)))
    return TranscriptMoves(tuple(folders))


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
    from scripts.herdr import herdr

    listed = subprocess.run(["ps", "-axo", "uid=,pid=,comm="], check=True, capture_output=True, text=True)
    found: dict[int, dict[str, str] | OSError] = {}
    for line in listed.stdout.splitlines():
        uid, pid_text, executable = line.split(maxsplit=2)
        if int(uid) != os.getuid() or Path(executable).name not in {"claude", "codex", "codex-aarch64-apple-darwin"}:
            continue
        pid = int(pid_text)
        try:
            found[pid] = herdr.darwin_process_environment(pid)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            found[pid] = OSError(str(error))
    return found


def live_session_starts() -> SessionStarts:
    """Read lexical start paths. Unreadable evidence protects every old link."""
    from scripts.herdr import herdr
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
    agents = _darwin_agents() if sys.platform == "darwin" else _linux_agents(herdr.proc_root())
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

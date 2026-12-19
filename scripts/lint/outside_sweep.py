"""Top entries outside the folder model, in report mode (List 2858, kind outside).

Each area is a top folder of one disk: the home folder, the root folder and the build root. An entry is in the
model when config/folder_model.conf names it, or when it is a model folder: a root of build_folders.conf, a main
checkout, a repository folder, a protected build folder or a tool folder with its lease and lock files.
Each path that disks.conf cleanup.dead names is a row too. The dead list holds nate's earlier decisions.

A row is listed for removal review when all of these hold:
1. No process of this user uses a path in it. A process that the scan cannot read does not count.
2. No process holds its lock file (<name>.lock beside it).
3. No entry in it changed within folders.unused_days.
4. Each repository passes tmp_sweep.repo_git_work. A bare repository keeps the row.
An entry that cannot be read keeps its row. Each other row prints why it stays.
The outside kind removes nothing: it has no remove step until nate approves it (removal_approval).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
import fnmatch
import glob
import os
from pathlib import Path
import stat

from scripts.lib import build_folders, cargo_output, conf, finished_output, folder_publication, removal_guard
from scripts.lint import session_sweep, tmp_sweep

OUTSIDE_REASON = "outside the folder model"
EMPTY_TREE_REASON = f"{OUTSIDE_REASON}; empty tree"
SIDECARS = (".lease.json", ".lock")
DEEP_PATTERN = "**"
NOT_READ = ("none",)
SEEN_RECORD = "outside-seen.txt"


@dataclass(frozen=True)
class Area:
    """One top folder and the names in it that are in the model."""

    name: str
    root: Path
    known: tuple[str, ...]
    protected: Callable[[str], bool] | None = None

    def knows(self, name: str) -> bool:
        base = next((name.removesuffix(end) for end in SIDECARS if name.endswith(end)), name)
        if self.protected and self.protected(base):
            return True
        return any(fnmatch.fnmatchcase(base, pattern) for pattern in self.known)


def model_names(home: Path, build: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The model folders of the home folder and of the build root, from the existing settings."""
    settings = folder_publication.folder_settings()
    roots = [Path(settings.text(key)).expanduser() for key in ("roots.workspace", "roots.session")]
    roots.extend(build_folders.verified_main_checkouts().values())
    home_names = tuple(path.relative_to(home).parts[0] for path in roots if path.is_relative_to(home) and path != home)
    guard = removal_guard.read(build_top=build)
    build_names = (*sorted(guard.names.repositories),
                   "copies-source", "copies-source-[0-9]*", "p-*")
    return home_names, build_names


def areas() -> tuple[Area, ...]:
    """The areas that this machine's table names. An area with no known names is not read."""
    settings = conf.read("folder_model")
    known = {name: settings.words(f"areas.{name}") for name in ("home", "root", "build")}
    if all(words == NOT_READ for words in known.values()):
        return ()
    home, build = Path.home(), build_folders.build_root()
    home_model, build_model = model_names(home, build)
    found = [("home", home, known["home"], home_model),
             ("root", Path("/"), known["root"], ()),
             ("build", build, known["build"], build_model)]
    protected = removal_guard.PROTECTED_TOP.for_scan()
    return tuple(Area(name, root, (*words, *model), protected if name == "build" else None)
                 for name, root, words, model in found if words != NOT_READ and root.is_dir())


def outside_entries(area: Area) -> list[Path]:
    try:
        names = sorted(os.listdir(area.root))
    except OSError:
        print(f"kept every entry of {area.root}: {tmp_sweep.UNREADABLE}")
        return []
    listed = set(names)
    # A lease or lock file goes with its folder row.
    return [area.root / name for name in names if not area.knows(name)
            and not any(name.endswith(end) and name.removesuffix(end) in listed for end in SIDECARS)]


def dead_paths() -> Iterator[Path]:
    """The paths of the dead list on this machine. A pattern with ** is not walked; its line says so."""
    for pattern in conf.read_or_repository("disks").value("cleanup.dead", lambda value: value.split(","), default=[]):
        if not (pattern := pattern.strip()):
            continue
        if DEEP_PATTERN in pattern:
            print(f"kept the dead list pattern {pattern}: a pattern with ** is not walked")
            continue
        yield from (Path(path) for path in sorted(glob.glob(os.path.expanduser(pattern))))


def folder_verdict(folder: Path, cutoff: float) -> str | int | None:
    """Count each file once. Return None for an empty tree."""
    seen: set[tuple[int, int]] = set()
    repositories: list[Path] = []
    total = 0
    try:
        with closing(session_sweep.session_directories(folder)) as directories:
            for directory in directories:
                here = directory.path
                if ".git" not in here.relative_to(folder).parts:
                    names = {name.casefold() for name in directory.entries}
                    if ".git" in names:
                        if ".git" not in directory.entries:
                            return f"{session_sweep.SessionKeepReason.GIT_WORK.value} ({here})"
                        repositories.append(here)
                    elif {"head", "objects", "refs"} <= names:
                        return f"{session_sweep.SessionKeepReason.GIT_WORK.value} (a bare repository at {here})"
                for info in directory.entries.values():
                    if info.st_mtime >= cutoff:
                        return session_sweep.RECENT
                    identity = info.st_dev, info.st_ino
                    if not stat.S_ISDIR(info.st_mode) and identity not in seen:
                        seen.add(identity)
                        total += info.st_blocks * 512
    except (OSError, RecursionError):
        return tmp_sweep.UNREADABLE
    for repo in repositories:
        if tmp_sweep.git_work(repo, depth=0) is not tmp_sweep.GitWork.SAVED:
            return f"{session_sweep.SessionKeepReason.GIT_WORK.value} ({repo})"
    return total if seen or repositories else None


def lock_held(path: Path) -> bool:
    lock = path.with_name(path.name + ".lock")
    if not lock.exists():
        return False
    descriptor = finished_output.try_lock(str(lock), create=False)
    if descriptor is None:
        return True
    os.close(descriptor)
    return False


def entry_verdict(path: Path, uses: tmp_sweep.ProcessUsesKnown, cutoff: float) -> str | int | None:
    """Return the disk size, None for an empty tree, or the reason the entry stays."""
    if use := finished_output.path_use(uses, path):
        return f"{session_sweep.SessionKeepReason.IN_USE.value} ({use})"
    if lock_held(path):
        return "a process holds its lock"
    try:
        info = path.lstat()
    except OSError:
        return tmp_sweep.UNREADABLE
    if info.st_mtime >= cutoff:
        return session_sweep.RECENT
    return folder_verdict(path, cutoff) if stat.S_ISDIR(info.st_mode) else info.st_blocks * 512


def seen_record() -> Path:
    return cargo_output.sweep_state_dir() / SEEN_RECORD


def read_seen() -> frozenset[Path]:
    try:
        return frozenset(Path(line) for line in seen_record().read_text(encoding="utf-8").splitlines() if line)
    except OSError:
        return frozenset()


def write_seen(paths: list[Path]) -> None:
    path = seen_record()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ = path.write_text("".join(f"{entry}\n" for entry in paths), encoding="utf-8")


def outside_rows(plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float) -> list[Path]:
    """Print each entry outside the model and list each one that passes the checks. NEW marks a first report."""
    rows: list[Path] = []
    # With no folder model table, or a table that reads no area, the machine has no outside sweep.
    if not conf.path("folder_model").exists():
        return rows
    try:
        read = areas()
    except removal_guard.Refused as error:
        print(f"kept every entry outside the folder model: {error}")
        return rows
    if not read:
        return rows
    found = [entry for area in read for entry in outside_entries(area)]
    paths = list(dict.fromkeys((*found, *dead_paths())))
    previous = read_seen()
    if isinstance(plan, removal_guard.RemovalList):
        write_seen(paths)
    if not paths:
        return rows
    uses = finished_output.user_process_uses(os.sep)
    if isinstance(uses, str):
        print(f"kept every entry outside the folder model: {uses}")
        return rows
    for path in paths:
        new = "" if path in previous else ", NEW"
        verdict = entry_verdict(path, uses, cutoff)
        if isinstance(verdict, str):
            print(f"kept {path}: {OUTSIDE_REASON}{new}; {verdict}")
            continue
        rows.append(path)
        reason = EMPTY_TREE_REASON if verdict is None else OUTSIDE_REASON
        print(f"kept for a manual removal list: {path} (sweep, {reason}{new})")
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, verdict or 0, reason)
    return rows

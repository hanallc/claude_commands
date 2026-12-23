"""Give a Mac run its own copy of each outside path that a forwarded variable names.

The run gets the content of the path. Later, each new or changed file goes back to its own name.
The result on this machine is then the same as after a test run here.
"""

from __future__ import annotations

import filecmp
import os
import shutil
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# Not below target: the Mac trim must not read it. The next source copy removes it.
FOLDER = ".mac-named-paths"
MIB = 1024 * 1024


@dataclass(frozen=True)
class NamedPath:
    """A path on this machine and its place below FOLDER."""

    local: Path
    place: str


@dataclass(frozen=True)
class NamedPaths:
    """The outside paths of one run, their sent content, and the new value of each variable."""

    stage: Path
    paths: tuple[NamedPath, ...]
    values: tuple[tuple[str, str], ...]

    def mac_place(self, value: str) -> str:
        """The place of a variable value below the Mac work folder, or an empty text."""
        return dict(self.values).get(value, "")


NO_NAMED_PATHS = NamedPaths(Path(), (), ())


def outside_path(value: str, checkout: Path) -> Path | None:
    """The path that a value names, if a test can read or create it outside the work folder."""
    if not value.startswith("/") or os.pathsep in value or "\n" in value:
        return None
    try:
        path = Path(value).resolve()
        if path.is_relative_to(checkout) or checkout.is_relative_to(path):
            return None
        if path.is_dir() or path.is_file():
            return path
        if path.exists():
            return None
        parent = next(parent for parent in path.parents if parent.exists())
    except (OSError, ValueError):
        return None
    return path if parent.is_dir() and os.access(parent, os.W_OK) else None


def regular_files(root: Path) -> Iterator[tuple[Path, Path]]:
    """Each regular file at or below a path, with its relative path."""
    if root.is_file():
        yield root, Path()
        return
    for folder, _, names in os.walk(root):
        for name in names:
            path = Path(folder, name)
            if path.is_file():
                yield path, path.relative_to(root)


def make_folders(source: Path, destination: Path) -> None:
    if source.is_dir():
        for folder, _, _ in os.walk(source):
            (destination / Path(folder).relative_to(source)).mkdir(parents=True, exist_ok=True)


def send_copy(local: Path, place: Path, limit: int) -> int:
    """Copy the content for the Mac run and return its size. Raise ValueError above the limit."""
    size = 0
    files: list[tuple[Path, Path]] = []
    for source, relative in regular_files(local):
        size += source.stat().st_size
        if size > limit:
            raise ValueError(f"it has more than the limit of {limit // MIB} MiB")
        files.append((source, relative))
    make_folders(local, place)
    for source, relative in files:
        _ = shutil.copyfile(source, place / relative)
        shutil.copymode(source, place / relative)
    return size


@contextmanager
def hold(environment: tuple[tuple[str, str], ...], checkout: Path, parent: Path,
         limit_mib: float) -> Generator[NamedPaths]:
    """Keep the sent content of the outside paths until the changed files are back."""
    checkout = checkout.resolve()
    found = {value: path for _, value in environment if (path := outside_path(value, checkout)) is not None}
    roots = sorted(path for path in set(found.values()) if not set(path.parents) & set(found.values()))
    if not roots:
        yield NO_NAMED_PATHS
        return
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="named-", dir=parent) as name:
        stage = Path(name)
        remaining = int(limit_mib * MIB)
        paths: list[NamedPath] = []
        for index, local in enumerate(roots):
            path = NamedPath(local, f"{index}/{local.name}")
            place = stage / FOLDER / path.place
            place.parent.mkdir(parents=True)
            try:
                remaining -= send_copy(local, place, remaining)
            except (OSError, ValueError) as error:
                print(f"mac_test: the Mac test starts without the content of {local}: {error}", flush=True)
                shutil.rmtree(place, ignore_errors=True)
                if local.is_dir():
                    place.mkdir()
            paths.append(path)
        values = tuple((value, str(Path(FOLDER, path.place, named.relative_to(path.local))))
                       for value, named in found.items() for path in paths if named.is_relative_to(path.local))
        yield NamedPaths(stage, tuple(paths), values)


def replace_file(source: Path, target: Path) -> None:
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(tempfile.mkdtemp(prefix=".mac-test-", dir=target.parent))
    try:
        _ = shutil.copyfile(source, partial / target.name)
        shutil.copymode(source, partial / target.name)
        _ = (partial / target.name).replace(target)
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def bring_back(named: NamedPaths, fetched: Path) -> None:
    """Put each file that the Mac test wrote into the folder that the caller named."""
    complete = True
    for path in named.paths:
        returned = fetched / path.place
        sent = named.stage / FOLDER / path.place
        count = 0
        try:
            make_folders(returned, path.local)
            for source, relative in regular_files(returned):
                if (sent / relative).is_file() and filecmp.cmp(source, sent / relative, shallow=False):
                    continue
                replace_file(source, path.local / relative)
                count += 1
        except OSError as error:
            complete = False
            print(f"mac_test: some files of the Mac test are not in {path.local}: {error}. They are in {returned}", flush=True)
            continue
        if count:
            print(f"mac_test: {count} new or changed files from the Mac are in {path.local}", flush=True)
    if complete:
        # The stage removes this copy when the run ends.
        _ = fetched.parent.rename(named.stage / "fetched")


def report_not_returned(named: NamedPaths, reason: str) -> None:
    for path in named.paths:
        print(f"mac_test: the files that the Mac test wrote to {path.local} did not come back: {reason}", flush=True)

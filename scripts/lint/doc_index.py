"""Repair the rustdoc search index after an incomplete documentation build."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import cast
from uuid import uuid4

from scripts.lib import build_folders
from scripts.lint import scope

MARK = ".rustdoc-incomplete"
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def target_directory(command: list[str]) -> Path:
    target = build_folders.explicit_target_directory(command) or os.environ.get("CARGO_TARGET_DIR")
    if target:
        return Path(target)
    # Keep Cargo's spelling. Resolving the path here would hide a linked target.
    options: list[str] = []
    words = iter(command)
    for word in words:
        if word == "--":
            break
        if word in ("--manifest-path", "--config"):
            options.extend((word, next(words, "")))
        elif word.startswith(("--manifest-path=", "--config=")):
            options.append(word)
    output = scope.run(["cargo", "metadata", "--format-version", "1", "--no-deps", *options])
    if output:
        metadata = cast(object, json.loads(output))
        if isinstance(metadata, dict):
            path = cast(dict[str, object], metadata).get("target_directory")
            if isinstance(path, str) and os.path.isabs(path):
                return Path(path)
    raise ValueError("Cargo did not report a target directory")


def repair(target: Path, doc: int) -> None:
    from scripts.lib import finished_output

    try:
        index = os.stat("search.index", dir_fd=doc, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(index.st_mode):
        raise ValueError("search.index is not a real directory")
    with ExitStack() as held:
        locks = finished_output.hold_idle_target(target, held)
        if isinstance(locks, str):
            raise BlockingIOError(locks)
        lock = os.open(".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=doc)
        _ = held.callback(os.close, lock)
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise ValueError("invalid rustdoc lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(doc), (target / "doc").lstat()) or target.is_symlink():
            raise ValueError("the documentation folder changed")
        shutil.rmtree("search.index", dir_fd=doc)
    print("removed the search index of a documentation build that did not complete", file=sys.stderr)


def notice(error: Exception) -> None:
    print("cargo doc: search index recovery:", " ".join(str(error).splitlines()), file=sys.stderr)


def begin(target: Path, doc: int, run: bytes) -> None:
    try:
        mark = os.stat(MARK, dir_fd=doc, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mark.st_mode) or mark.st_nlink != 1:
            raise ValueError("invalid documentation mark")
        try:
            repair(target, doc)
        except (OSError, ValueError) as error:
            notice(error)
    # Serialize mark changes only. Cargo must start without the rustdoc lock.
    fcntl.flock(doc, fcntl.LOCK_EX)
    try:
        fd = os.open(MARK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=doc)
        with os.fdopen(fd, "wb") as stream:
            if os.fstat(fd).st_nlink != 1:
                raise ValueError("linked documentation mark")
            _ = stream.truncate(0)
            _ = stream.write(run)
    finally:
        fcntl.flock(doc, fcntl.LOCK_UN)


def finish(doc: int, run: bytes) -> None:
    fcntl.flock(doc, fcntl.LOCK_EX)
    try:
        fd = os.open(MARK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=doc)
        with os.fdopen(fd, "rb") as stream:
            if stream.read(len(run) + 1) == run:
                os.unlink(MARK, dir_fd=doc)
    finally:
        fcntl.flock(doc, fcntl.LOCK_UN)


def run_doc(command: list[str]) -> int:
    run = uuid4().hex.encode()
    with ExitStack() as held:
        try:
            target = target_directory(command)
            target.mkdir(parents=True, exist_ok=True)
            root = os.open(target, DIRECTORY)
            _ = held.callback(os.close, root)
            try:
                os.mkdir("doc", dir_fd=root)
            except FileExistsError:
                pass
            doc = os.open("doc", DIRECTORY, dir_fd=root)
            _ = held.callback(os.close, doc)
            begin(target, doc, run)
        except (OSError, ValueError) as error:
            notice(error)
            os.execvp(command[0], command)
        status = subprocess.run(command, close_fds=False, check=False).returncode
        if status == 0:
            try:
                finish(doc, run)
            except OSError as error:
                notice(error)
        return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(run_doc(sys.argv[1:]))

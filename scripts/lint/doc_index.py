"""Repair the rustdoc search index after an incomplete documentation build."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import cast
from uuid import uuid4

from scripts.lib import build_folders
from scripts.lint import scope

MARK_PREFIX = ".rustdoc-run-"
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


def free_marks(doc: int) -> Iterator[str]:
    for name in os.listdir(doc):
        if not re.fullmatch(re.escape(MARK_PREFIX) + r"[0-9a-f]{32}", name):
            continue
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=doc)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A successful run can unlink its mark between open and flock.
                if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=doc, follow_symlinks=False)):
                    continue
            finally:
                os.close(fd)
        except (FileNotFoundError, BlockingIOError):
            continue
        yield name


def repair(target: Path, doc: int) -> None:
    if not any(free_marks(doc)):
        return
    from scripts.lib import finished_output

    with ExitStack() as held:
        locks = finished_output.hold_idle_target(target, held)
        if isinstance(locks, str):
            raise BlockingIOError(locks)
        lock = os.open(".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=doc)
        _ = held.callback(os.close, lock)
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise ValueError("invalid rustdoc lock")
        # Match rustdoc. On macOS the two lock types conflict even in one process.
        acquire = fcntl.flock if sys.platform == "linux" else fcntl.lockf
        _ = acquire(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(doc), (target / "doc").lstat()) or target.is_symlink():
            raise ValueError("the documentation folder changed")
        marks = list(free_marks(doc))
        if not marks:
            return
        try:
            index = os.stat("search.index", dir_fd=doc, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISDIR(index.st_mode):
                raise ValueError("search.index is not a real directory")
            shutil.rmtree("search.index", dir_fd=doc)
            print("removed the search index of a documentation build that did not complete", file=sys.stderr)
        for name in marks:
            os.unlink(name, dir_fd=doc)


def notice(error: Exception) -> None:
    print("cargo doc: search index recovery:", " ".join(str(error).splitlines()), file=sys.stderr)


def run_doc(command: list[str]) -> int:
    if any(word == "--target" or word.startswith("--target=") for word in command):
        os.execvp(command[0], command)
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
            try:
                repair(target, doc)
            except (OSError, ValueError) as error:
                notice(error)

            run = uuid4().hex
            temporary = ".rustdoc-start-" + run
            mark = MARK_PREFIX + run
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=doc)
            _ = held.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _ = os.write(fd, run.encode())
            os.rename(temporary, mark, src_dir_fd=doc, dst_dir_fd=doc)
        except (OSError, ValueError) as error:
            notice(error)
            os.execvp(command[0], command)
        status = subprocess.run(command, close_fds=False, check=False).returncode
        if status == 0:
            try:
                if os.path.samestat(os.fstat(fd), os.stat(mark, dir_fd=doc, follow_symlinks=False)):
                    os.unlink(mark, dir_fd=doc)
            except OSError as error:
                notice(error)
        return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(run_doc(sys.argv[1:]))

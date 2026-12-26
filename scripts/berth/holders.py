#!/usr/bin/env python3
"""Name the holders of paths, and the order with them that a check or a claim recorded without a request.

As a command, print each file of a worktree that other work holds, with all its holders:

    holders.py --repo <worktree root> [FILE ...]

With no FILE, it uses the scopes of the active reservations of the worktree and the files that Git shows as changed.
It only reads.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import shlex
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import Enum
from itertools import zip_longest
from pathlib import Path, PurePosixPath

from scripts.agents import remote
from scripts.lib import berth_board, conf, copy_record
from scripts.production import staff

# The short form keeps this many characters of a refusal before it names files, and more when there is room.
REFUSAL_START = 100
HOLDERS_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/berth/holders.py"


class RecordedOrder(Enum):
    """The order that this work has with the holders. The value is the sentence of the notice."""

    FIRST_READY = "The default answer of this repository recorded that the first ready checkpoint merges first."
    AFTER_HOLDERS = "The claim recorded that this work merges after these holders."


@dataclass(frozen=True)
class KnownHolders:
    """The name of each reservation that holds the same paths."""

    names: tuple[str, ...]
    ids: tuple[str, ...] = ()
    # False means the board did not confirm these holders for the paths.
    confirmed: bool = True

    def text(self) -> str:
        return "held by " + " and ".join(self.names)


@dataclass(frozen=True)
class UncountedHolders:
    """A text about holders that gives no count for each path."""

    message: str

    def text(self) -> str:
        return self.message.rstrip(".")


@dataclass(frozen=True)
class DefaultOrder:
    """Paths of one checkout that the same holders also have, and the order that nobody asked for."""

    root: Path
    paths: tuple[str, ...]
    holders: KnownHolders | UncountedHolders
    recorded: RecordedOrder


@dataclass(frozen=True)
class FileSentence:
    """A sentence of the short form. It names the files that fit and counts the others."""

    before: str
    files: tuple[str, ...]
    after: str = "."

    def text(self, named: Sequence[str]) -> str:
        names = ", ".join(named)
        if others := len(self.files) - len(named):
            kind = "file" if others == 1 else "files"
            names = f"{names} and {others} more {kind}" if named else f"{others} {kind}"
        return f"{self.before} {names}{self.after}"


@dataclass(frozen=True)
class Refusal:
    """A text of the short form that keeps its start."""

    text: str

    def start(self, size: int) -> str:
        return self.text if len(self.text) <= size else self.text[:size - 3] + "..."


type ShortPart = str | FileSentence | Refusal


def holder_name(entry: berth_board.Reservation) -> str:
    """Name the unit that holds the reservation, with its branch and its reservation id."""
    root = entry.holder_worktree_root
    unit = ""
    try:
        row = staff.local_snapshot().by_worktree(remote.local_machine(), root)
        unit = row.name if row is not None else ""
    except (OSError, ValueError):
        pass
    if not unit:
        # A worktree of the model is at <worktree root>/<repo>/<unit>/<short name>.
        try:
            parts = root.relative_to(copy_record.worktree_root()).parts
        except (OSError, ValueError):
            parts = ()
        unit = parts[1] if len(parts) == 3 else ""
    facts = f"branch {entry.holder_branch.removeprefix('refs/heads/')}, reservation {entry.reservation_id}"
    return f"unit {unit} ({facts})" if unit else f"{root} ({facts})"


def held_paths(paths: Iterable[str],
               entries: Sequence[berth_board.Reservation]) -> list[tuple[tuple[str, ...], KnownHolders]]:
    """Group the paths that block other work by their holders. Omit a path that no entry blocks."""
    groups: dict[tuple[berth_board.Reservation, ...], list[str]] = {}
    for path in paths:
        if blocking := tuple(entry for entry in entries if entry.blocks_foreign(path)):
            groups.setdefault(blocking, []).append(path)
    held = {entry.reservation_id: entry for blocking in groups for entry in blocking}
    # A name reads the staff record, so each reservation gets its name one time.
    names = {reservation: holder_name(entry) for reservation, entry in held.items()}
    return [(tuple(found), KnownHolders(tuple(names[entry.reservation_id] for entry in blocking),
                                       tuple(entry.reservation_id for entry in blocking)))
            for blocking, found in groups.items()]


def _held_file(path: str, count: int) -> str:
    return f"{path} ({count} {'holder' if count == 1 else 'holders'})"


def held_files(held: Iterable[tuple[Sequence[str], KnownHolders | UncountedHolders]]) -> tuple[str, ...]:
    """Name each path one time, with the number of its holders when the board gave them."""
    names: dict[str, set[str]] = {}
    for paths, holders in held:
        for path in paths:
            names.setdefault(path, set()).update(holders.names if isinstance(holders, KnownHolders) and holders.confirmed else ())
    return tuple(_held_file(path, len(found)) if found else path for path, found in names.items())


def show_holders(roots: Iterable[Path]) -> str:
    """Name the command that shows all holders of the files of these checkouts."""
    return f"Show all holders: `{HOLDERS_COMMAND}{''.join(f' --repo {shlex.quote(str(root))}' for root in roots)}`."


def notice_limit() -> int:
    """Read the maximum number of characters in a notice."""
    return conf.read_or_repository("production", missing_keys_from_repository=True).whole("berth_notice_max_chars")


def notice_in_limit(complete: str, short: Sequence[ShortPart]) -> str:
    """Return the complete notice, or its short form when the complete one is longer than `berth_notice_max_chars`.

    The short form names the files of its sentences in turn while they fit. It never cuts a `str` part.
    """
    limit = notice_limit()
    if len(complete) <= limit:
        return complete
    named: list[list[str]] = [[] for _ in short]

    def text(refusal_size: int = REFUSAL_START) -> str:
        return " ".join(part.text(names) if isinstance(part, FileSentence)
                        else part.start(refusal_size) if isinstance(part, Refusal) else part
                        for part, names in zip(short, named) if part)

    lists = [(names, part.files) for part, names in zip(short, named) if isinstance(part, FileSentence)]
    for turn in zip_longest(*(files for _, files in lists), fillvalue=""):
        for (names, _), file in zip(lists, turn):
            if not file:
                continue
            names.append(file)
            if len(text()) > limit:
                _ = names.pop()
    return text(REFUSAL_START + max(0, limit - len(text())))


def default_orders(root: Path, scopes: list[str], *, answered: tuple[str, ...], after: tuple[str, ...]) -> list[DefaultOrder]:
    """Name the paths of each holder. A holder with no such path on the board gets all the checked paths."""
    if not answered and not after:
        return []
    board = berth_board.read_board(root)
    entries = {entry.reservation_id: entry for entry in board.reservations()} if isinstance(board, berth_board.Board) else {}
    orders: list[DefaultOrder] = []
    for recorded, holders in ((RecordedOrder.FIRST_READY, answered), (RecordedOrder.AFTER_HOLDERS, after)):
        blocking = [entries[holder] for holder in holders
                    if holder in entries and any(map(entries[holder].blocks_foreign, scopes))]
        orders += [DefaultOrder(root, paths, names, recorded) for paths, names in held_paths(scopes, blocking)]
        found = {entry.reservation_id for entry in blocking}
        if missing := tuple(holder for holder in holders if holder not in found):
            others = tuple(holder_name(entries[holder]) if holder in entries else f"reservation {holder}" for holder in missing)
            orders.append(DefaultOrder(root, tuple(scopes), KnownHolders(others, missing, confirmed=False), recorded))
    return orders


def default_order_notice(orders: Sequence[DefaultOrder],
                         next_step: str = "Continue your work. Tell your unit director.", *, prefix: str = "") -> str:
    """Name the paths, the holders and each recorded order; "" without an order."""
    if not orders:
        return ""
    roots = tuple(dict.fromkeys(order.root for order in orders))
    complete = [prefix]
    short: list[ShortPart] = [prefix]
    for recorded in RecordedOrder:
        if found := [order for order in orders if order.recorded is recorded]:
            complete += ["Other work also holds these files.",
                         *(f"{', '.join(order.paths)}: {order.holders.text()}." for order in found), recorded.value]
            files = [file for root in roots
                     for file in held_files((order.paths, order.holders) for order in found if order.root == root)]
            short += [FileSentence("Other work also holds these files:", tuple(files)), recorded.value]
    return notice_in_limit(" ".join(filter(None, [*complete, next_step])), [*short, next_step, show_holders(roots)])


def _held_inside(tree: str, entries: Iterable[berth_board.Reservation]) -> Iterator[str]:
    """Name the files and the trees of these entries inside the tree. A tree of an entry has a "/" at its end.

    An entry that holds a folder above the tree holds the complete tree. `tree` can also be one file.
    """
    own = PurePosixPath(tree)
    for entry in entries:
        for scope in entry.foreign_scopes():
            path = PurePosixPath(scope.removeprefix("tree:").removeprefix("file:"))
            if path.is_relative_to(own):
                yield f"{path}/" if scope.startswith("tree:") else str(path)
            elif scope.startswith("tree:") and own.is_relative_to(path):
                yield tree


def _changed_paths(root: Path) -> list[str]:
    """Read the paths that differ from HEAD, untracked files included. Raise OSError when Git does not answer."""
    import subprocess

    status = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain=v1", "-z",
                             "--untracked-files=all", "--no-renames"], capture_output=True, check=False,
                            encoding="utf-8", errors="surrogateescape")
    if status.returncode:
        raise OSError(status.stderr.strip() or f"git status failed in {root}")
    return [entry[3:] for entry in status.stdout.split("\0") if entry]


def _scope_in(root: Path, file: str) -> str:
    """Name the FILE from the root, with "/" at the end for a folder. Raise ValueError for a FILE outside the root."""
    path = Path(os.path.normpath(root / file))
    # Keep the name of a symlink in the checkout, but follow it for a "/" at the end or for a symlink to the checkout.
    for place in (path.resolve() if file.endswith("/") else path.parent.resolve() / path.name, path.resolve()):
        if place.is_relative_to(root):
            folder = file.endswith("/") or place.is_dir() and not place.is_symlink()
            return place.relative_to(root).as_posix() + ("/" if folder else "")
    raise ValueError(f"{file}: not in the worktree {root}")


def _holder_lines(root: Path, files: Sequence[str]) -> list[str]:
    """Name each held file of this checkout and its holders, one on a line. Raise OSError when the board is not readable."""
    asked = [_scope_in(root, file) for file in files]
    board = berth_board.read_board(root)
    if isinstance(board, berth_board.BoardUnavailable):
        raise OSError(f"{root}: the board is not readable: {board.reason}")
    own: list[berth_board.Reservation] = []
    foreign: list[berth_board.Reservation] = []
    for entry in board.reservations():
        (own if entry.holder_worktree_root.resolve() == root else foreign).append(entry)
    scopes = asked or [*(scope.removeprefix("tree:").rstrip("/") + "/" if scope.startswith("tree:")
                               else scope.removeprefix("file:")
                               for entry in own if entry.lifecycle == "active" for scope in entry.scopes),
                             *_changed_paths(root)]
    paths = {path for scope in scopes for path in (_held_inside(scope, foreign) if asked or scope.endswith("/") else (scope,))}
    lines: list[tuple[str, ...]] = []
    for found, holders in held_paths(paths, foreign):
        lines += [(_held_file(path, len(holders.names)), *(f"  {name}" for name in holders.names)) for path in found]
    return [line for group in sorted(lines) for line in group]


def main() -> int:
    import argparse
    import signal
    import sys

    from scripts.lib import git_files

    class Arguments(argparse.Namespace):
        repo: list[Path] = []
        files: list[str] = []

    parser = argparse.ArgumentParser(description="Show all holders of the files of a worktree.")
    _ = parser.add_argument("--repo", action="append", required=True, type=Path, help="the worktree root; can repeat")
    _ = parser.add_argument("files", nargs="*", metavar="FILE",
                            help="a file or a folder of the worktree; a relative path starts at the worktree root, "
                                 + "and an absolute path needs one --repo")
    arguments = parser.parse_args(namespace=Arguments())
    try:
        lines = [line for repo in arguments.repo
                 for line in _holder_lines(git_files.locate(repo).toplevel, arguments.files)]
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    # A reader such as head can close the output early. This ends the command without an error text.
    _ = signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    # A file name can have bytes that are not UTF-8.
    print("\n".join(lines or ["No other work holds these files."]).encode(errors="backslashreplace").decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

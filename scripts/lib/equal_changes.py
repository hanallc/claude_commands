"""Prove that main has the exact changes of a branch tip in other commits.

The proof reads no config outside the repository and no file of the checkout. It writes nothing into the repository.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import time

from scripts.buildlog.repository import checkout_git_environment, repository_git_timeout


# Each option fixes a part of the output that config, attributes or a default can change.
FILE_OPTIONS = ("--raw", "--no-abbrev", "--no-renames", "--no-color", "--ignore-submodules=none")
PATCH_OPTIONS = ("--patch", "--binary", "--full-index", "--unified=10", "--inter-hunk-context=0",
                 "--diff-algorithm=myers", "--no-indent-heuristic", "--no-renames", "--no-color", "--no-ext-diff",
                 "--no-textconv", "--ignore-submodules=none", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/")

# Git reads the attributes from this tree and not from the checkout. Each SHA-1 repository has the empty tree.
EMPTY_TREE_ATTRIBUTES = "--attr-source=4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class NoProof(ValueError):
    """The proof has a doubt, so the commits count as work outside main."""


@dataclass(frozen=True)
class Hunk:
    """The lines that a hunk replaces, and the blob that has them."""

    blob: str
    lines: bytes


@dataclass(frozen=True)
class Change:
    """The change of one commit. Equal digests mean equal paths, modes, lines and binary blobs."""

    digest: bytes
    hunks: tuple[Hunk, ...]


@dataclass
class PatchReader:
    """Read the patch of one commit without the line numbers and without the blob ids of text files."""

    kept: list[bytes] = field(default_factory=list)
    hunks: list[Hunk] = field(default_factory=list)
    blob: str = ""
    replaced: list[bytes] = field(default_factory=list)
    in_hunk: bool = False
    after_old_line: bool = False

    def read(self, line: bytes) -> None:
        if self.in_hunk and line[:1] in (b" ", b"-", b"+", b"\\"):
            self._hunk_line(line)
        elif line.startswith(b"@@ "):
            self._start_hunk()
            return
        else:
            self._end_hunk()
            if line.startswith(b"diff --git "):
                self.blob = ""
        self.kept.append(line)

    def change(self) -> Change:
        self._end_hunk()
        return Change(hashlib.sha256(b"\n".join(self.kept)).digest(), tuple(self.hunks))

    def _start_hunk(self) -> None:
        self._end_hunk()
        if not self.blob:
            # The index line is before the --- and +++ lines. A binary file has no hunk, so its blob ids stay.
            ids, _, mode = self.kept[-3].removeprefix(b"index ").partition(b" ")
            old, separator, _ = ids.partition(b"..")
            if not separator:
                raise NoProof("a text change has no blob ids")
            self.blob = old.decode("ascii")
            self.kept[-3] = b"index " + mode
        self.kept.append(b"@@")
        self.in_hunk = True

    def _hunk_line(self, line: bytes) -> None:
        if line.startswith(b"\\"):
            # Git writes this mark after a last line that has no line end.
            if self.after_old_line:
                self.replaced[-1] = self.replaced[-1].removesuffix(b"\n")
            return
        self.after_old_line = not line.startswith(b"+")
        if self.after_old_line:
            self.replaced.append(line[1:] + b"\n")

    def _end_hunk(self) -> None:
        # A new file replaces no line.
        if self.in_hunk and self.blob.strip("0"):
            self.hunks.append(Hunk(self.blob, b"".join(self.replaced)))
        self.replaced = []
        self.in_hunk = False


def read_change(patch: Iterable[bytes]) -> Change:
    reader = PatchReader()
    for line in patch:
        reader.read(line)
    return reader.change()


@dataclass(frozen=True)
class ProofGit:
    repository: Path
    environment: dict[str, str]
    deadline: float

    def run(self, *arguments: str, commits: Iterable[str] = (), environment: dict[str, str] | None = None,
            statuses: Sequence[int] = (0,)) -> bytes:
        """Run one Git command that only reads. A message on stderr is a doubt."""
        result = subprocess.run(
            ["git", "-C", str(self.repository), "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs",
             EMPTY_TREE_ATTRIBUTES, "-c", f"core.attributesFile={os.devnull}", "-c", "core.quotePath=false", *arguments],
            input="".join(f"{commit}\n" for commit in commits).encode(), env={**self.environment, **(environment or {})},
            capture_output=True, timeout=max(0.0, self.deadline - time.monotonic()), check=False)
        if result.returncode not in statuses or result.stderr:
            raise NoProof(f"git {arguments[0]}: exit {result.returncode}")
        return result.stdout

    def _difference(self, commits: Iterable[str], *options: str) -> dict[str, list[bytes]]:
        """Read the output lines for each commit. Git gives no output for an empty commit."""
        names = {commit.encode() for commit in commits}
        found: dict[str, list[bytes]] = {}
        lines: list[bytes] = []
        for line in self.run("diff-tree", "--stdin", "-r", *options, commits=commits).split(b"\n"):
            if line in names:
                lines = found[line.decode("ascii")] = []
            elif line:
                lines.append(line)
        return found

    def files(self, commits: Iterable[str]) -> dict[str, frozenset[bytes]]:
        """Read the modes, the status and the path of each changed file, without the blob ids."""
        return {commit: frozenset(b" ".join((*line.split(b" ")[:2], line.split(b" ", 4)[4])) for line in lines)
                for commit, lines in self._difference(commits, *FILE_OPTIONS).items()}

    def changes(self, commits: Iterable[str]) -> dict[str, Change]:
        return {commit: read_change(lines) for commit, lines in self._difference(commits, *PATCH_OPTIONS).items()}

    def blobs(self, names: Iterable[str]) -> dict[str, bytes]:
        wanted = sorted(set(names))
        output = self.run("cat-file", "--batch", commits=wanted) if wanted else b""
        contents: dict[str, bytes] = {}
        start = 0
        for name in wanted:
            end = output.index(b"\n", start)
            found, kind, size = output[start:end].decode("ascii").split(" ")
            if (found, kind) != (name, "blob"):
                raise NoProof(f"{name} is not a readable blob")
            start = end + 1 + int(size)
            contents[name] = output[end + 1:start]
            start += 1
        return contents


def on_main(repository: Path, tip: str, main: str) -> bool:
    """Tell if main has the exact change of each commit of the tip that is outside main.

    Each normal commit needs its own commit on main with the same change. A merge commit needs a clean merge
    that Git makes again with the same tree. A doubt, an error or the time limit gives no proof.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="equal-changes-") as folder:
            # With the index of the checkout, Git reads the files of the checkout and not their blobs. This one is absent.
            environment = {**checkout_git_environment(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                           "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C",
                           "GIT_INDEX_FILE": os.path.join(folder, "index")}
            git = ProofGit(repository, environment, time.monotonic() + repository_git_timeout())
            return _has_changes(git, tip, main, folder)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _has_changes(git: ProofGit, tip: str, main: str, folder: str) -> bool:
    shallow, grafts, attributes, objects, tip, main = git.run(
        "rev-parse", "--path-format=absolute", "--is-shallow-repository", "--git-path", "info/grafts",
        "--git-path", "info/attributes", "--git-path", "objects", f"{tip}^{{commit}}", f"{main}^{{commit}}",
    ).decode().splitlines()
    if shallow != "false" or os.path.lexists(grafts):
        return False
    # Git has no option that ignores info/attributes.
    if os.path.exists(attributes) and os.path.getsize(attributes):
        return False
    # A diff or merge setting of the repository, such as a driver or a textconv program, can change the comparison.
    if git.run("config", "--name-only", "--get-regexp", r"^(diff|merge)\.", statuses=(0, 1)):
        return False
    commits: list[str] = []
    merges: list[str] = []
    for line in git.run("rev-list", "--parents", f"{main}..{tip}").decode("ascii").splitlines():
        commit, *parents = line.split(" ")
        if len(parents) not in (1, 2):
            return False
        (commits if len(parents) == 1 else merges).append(commit)
    return _have_equal_commits(git, commits, tip, main) and _are_clean_merges(git, merges, objects, folder)


def _have_equal_commits(git: ProofGit, commits: Sequence[str], tip: str, main: str) -> bool:
    if not commits:
        return True
    # An equal commit changes the same files. So one file of each commit finds the candidates, and only
    # a candidate with the same files needs its patch.
    files = git.files(commits)
    if len(files) != len(commits):
        return False
    paths = {os.fsdecode(min(changed).partition(b"\t")[2]) for changed in files.values()}
    if any(path.startswith('"') for path in paths):
        # Git puts a path with special characters in quotation marks.
        return False
    candidates = git.run("rev-list", "--full-history", "--min-parents=1", "--max-parents=1", f"{tip}..{main}", "--",
                         *sorted(paths)).decode("ascii").split()
    wanted = set(files.values())
    matches = [commit for commit, changed in git.files(candidates).items() if changed in wanted]
    own = git.changes(commits)
    needed = Counter(change.digest for change in own.values())
    equal = [change for change in git.changes(matches).values() if change.digest in needed]
    if not needed <= Counter(change.digest for change in equal):
        return False
    contents = git.blobs(hunk.blob for change in (*own.values(), *equal) for hunk in change.hunks)

    def one_place(change: Change) -> bool:
        """Tell if the lines of each hunk are at only one place. At two places, the same lines can be another change."""
        return all(_occurs_once(contents[hunk.blob], hunk.lines) for hunk in change.hunks)

    # The branch can make a change, revert it and make it again. Then main needs that change two times.
    return all(map(one_place, own.values())) and needed <= Counter(change.digest for change in equal if one_place(change))


def _occurs_once(content: bytes, lines: bytes) -> bool:
    content, lines = b"\n" + content, b"\n" + lines
    first = content.find(lines)
    return first >= 0 and content.find(lines, first + 1) < 0


def _are_clean_merges(git: ProofGit, merges: Sequence[str], objects: str, folder: str) -> bool:
    """Tell if Git makes each merge again with no conflict and with the same tree.

    Git then prints only the commit id. It prints each conflict, also when the person kept the tree that Git left.
    With directory renames, Git gives no line for such a conflict, so they are off and that merge has another tree.
    The new objects go to the temporary folder.
    """
    if not merges:
        return True
    output = git.run("-c", "merge.directoryRenames=false", "show", "--stdin", "--remerge-diff", "--raw",
                     *PATCH_OPTIONS, "--no-show-signature", "--no-notes", "--format=%H", commits=merges,
                     environment={"GIT_OBJECT_DIRECTORY": folder, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects})
    return sorted(output.decode("ascii").splitlines()) == sorted(merges)

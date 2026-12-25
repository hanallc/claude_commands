"""Submit a sweep for the managed repositories named by a Git push."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from scripts.buildlog.repository import build_repository_name, checkout_git_environment
from scripts.lib import build_folders, git_files, removal_guard, testing_marker
from scripts.worktree import worktree_records


@dataclass(frozen=True)
class AllSweepFolders:
    """The sweep covers all managed repositories."""


@dataclass(frozen=True)
class RepositorySweep:
    checkout: Path
    word: str = field(init=False)

    def __post_init__(self) -> None:
        word = build_folders.repo_word(self.checkout)
        configured = worktree_records.main_checkout_path(word)
        dot_git = self.checkout / ".git"
        if (configured.is_symlink() or configured.resolve() != self.checkout or not dot_git.is_dir()
                or git_files.at(self.checkout).common_dir != dot_git.resolve()):
            raise ValueError(f"{self.checkout}: expected the configured main checkout")
        object.__setattr__(self, "word", word)


@dataclass(frozen=True)
class MergedWorktreeSweep(RepositorySweep):
    """The sweep ends only the finished worktrees of the branches that one push put on main. It judges no build folder."""

    branches: frozenset[str]


ALL_SWEEP_FOLDERS = AllSweepFolders()
SweepScope = AllSweepFolders | RepositorySweep


@dataclass(frozen=True)
class SweepOrigin:
    """The path in an origin URL and the destination it names."""

    url_path: str
    destination: Path | str

    @classmethod
    def from_url(cls, checkout: Path, url: str) -> SweepOrigin:
        if "://" in url:
            parsed = urlsplit(url)
            if parsed.scheme == "file" and not parsed.netloc:
                return cls(parsed.path, (checkout / unquote(parsed.path)).resolve())
            return cls(parsed.path, url)
        if remote := re.match(r"(?:[^/:]*\[[^\]]+\]|[^/:]+):", url):
            return cls(url[remote.end():], url)
        return cls(url, (checkout / Path(url).expanduser()).resolve())


def origin_urls(checkout: Path, *, push: bool) -> list[str]:
    """Read the effective origin URLs that Git uses for this checkout."""
    arguments = ("--push", "--all") if push else ()
    reply = subprocess.run(["git", "remote", "get-url", *arguments, "origin"],
                           cwd=checkout, capture_output=True, text=True, check=True,
                           env=None if push else checkout_git_environment(),
                           timeout=build_folders.repository_git_timeout())
    return reply.stdout.splitlines()


class LiveSubmitInTest(RuntimeError):
    """A test run reached the real detached start of the sweep or of tips.py landed."""


def _in_test_folders(path: Path) -> bool:
    marker = testing_marker.active_test_run_folder()
    return (build_folders.TEST_RUNS_NAME in path.parts or build_folders.GATE_TEST_RUNS_NAME in path.parts
            or marker is not None and path.is_relative_to(marker))


def refuse_live_submit_in_test(repository: Path) -> None:
    """Refuse a test run whose systemd-run is the real one; a stub in the test folders may record the call."""
    if testing_marker.active_test_run_folder() is None and not _in_test_folders(repository):
        return
    program = shutil.which("systemd-run") if sys.platform == "linux" else None
    if program is not None and _in_test_folders(Path(program).resolve()):
        return
    raise LiveSubmitInTest(f"{repository}: a test run starts no real detached sweep; put a systemd-run stub on PATH")


@dataclass(frozen=True)
class MergedCommits:
    """The commits that one push added to main: all commits of after that before does not contain."""

    before: str
    after: str


@dataclass(frozen=True)
class UnknownMerge:
    """The commits that the push added to main are not known, so no branch is known."""

    reason: str


def merged_worktree_branches(repository: Path, merged: MergedCommits) -> tuple[str, ...]:
    """Name each branch of a linked worktree whose tip the push put on main."""
    landed = subprocess.run(
        ["git", "-C", str(repository), "for-each-ref", "--format=%(refname:lstrip=2)", f"--merged={merged.after}",
         f"--no-merged={merged.before}", "refs/heads"], capture_output=True, text=True, check=True,
        env=checkout_git_environment(), timeout=build_folders.repository_git_timeout()).stdout.splitlines()
    linked = {branch for path, branch in worktree_records.worktree_branches(repository).items()
              if path != repository.resolve()}
    return tuple(sorted(linked.intersection(landed)))


def _submit_repository_sweep(repository: Path, *branches: str) -> None:
    refuse_live_submit_in_test(repository)
    scripts = Path(__file__).resolve().parents[1]
    _submit_detached([sys.executable, "-u", str(scripts / "lint/sweep.py"), "--unused-folders", "--repo", str(repository),
                      *(f"--branch={branch}" for branch in branches)])


def _submit_tips_landed(repository: Path) -> None:
    refuse_live_submit_in_test(repository)
    scripts = Path(__file__).resolve().parents[1]
    # The second end event of a round branch: its commit is now on main. tips.py reads the repository from its cwd.
    _submit_detached([sys.executable, "-u", str(scripts / "worktree/tips.py"), "landed"], cwd=repository)


def _submit_detached(command: list[str], *, cwd: Path | None = None) -> None:
    """Start the command apart from the caller."""
    if sys.platform == "linux":
        place = [f"--working-directory={cwd}"] if cwd is not None else []
        _ = subprocess.run(["systemd-run", "--user", "--collect", "--no-block", "--quiet", *place, "--", *command],
                           check=True, timeout=build_folders.repository_git_timeout())
    else:
        folder = Path.home() / removal_guard.LIST_DIRECTORY
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / "unused-folders.log").open("a", encoding="utf-8") as log:
            _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True, cwd=cwd)


def submit_low_disk_sweep(build_root: Path) -> None:
    """Start the unused-folder sweep of all managed repositories, because the build disk is low."""
    refuse_live_submit_in_test(build_root)
    scripts = Path(__file__).resolve().parents[1]
    _submit_detached([sys.executable, "-u", str(scripts / "lint/sweep.py"), "--unused-folders"])


def submit_unused_folder_sweep(source: Path) -> None:
    """Submit a sweep of all folders of each managed repository that an origin push URL names."""
    def submit(repository: Path) -> None:
        _submit_repository_sweep(repository)
        _submit_tips_landed(repository)

    _submit_for_managed_repositories(source, submit)


def submit_merged_worktree_sweep(source: Path, merged: MergedCommits | UnknownMerge) -> None:
    """Submit a sweep of only the merged branches in each managed repository that an origin push URL names."""
    _submit_for_managed_repositories(source, partial(_submit_merged_branches, merged=merged))


def _submit_merged_branches(repository: Path, *, merged: MergedCommits | UnknownMerge) -> None:
    """Start no sweep without a known merged branch that has a worktree. The timer sweep covers all folders."""
    reason = "no merged branch has a worktree"
    branches: tuple[str, ...] = ()
    if isinstance(merged, UnknownMerge):
        reason = f"the merged branches are not known: {merged.reason}"
    else:
        try:
            branches = merged_worktree_branches(repository, merged)
        except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused) as error:
            reason = f"the merged branches are not known: {removal_guard.single_line(error)}"
    if branches:
        _submit_repository_sweep(repository, *branches)
    else:
        print(f"lint sweep: {repository}: {reason}; the timer sweep covers all folders", file=sys.stderr, flush=True)
    _submit_tips_landed(repository)


def _submit_for_managed_repositories(source: Path, submit: Callable[[Path], None]) -> None:
    try:
        checkout = git_files.locate(source).toplevel
        urls = origin_urls(checkout, push=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"lint sweep: submission failed: {removal_guard.single_line(error)}", file=sys.stderr, flush=True)
        return
    submitted: set[Path] = set()
    for url in urls:
        try:
            origin = SweepOrigin.from_url(checkout, url)
            name = origin.url_path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
            word = build_repository_name(name)
            configured = worktree_records.main_checkout_path(word)
            if not (configured / ".git").is_dir() or configured.is_symlink():
                continue
            repository = RepositorySweep(configured.resolve()).checkout
            if repository in submitted or not any(
                    origin.destination == SweepOrigin.from_url(repository, candidate).destination
                    for candidate in origin_urls(repository, push=False)):
                continue
            submit(repository)
            submitted.add(repository)
        except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused, LiveSubmitInTest) as error:
            print(f"lint sweep: submission failed: {removal_guard.single_line(error)}", file=sys.stderr, flush=True)

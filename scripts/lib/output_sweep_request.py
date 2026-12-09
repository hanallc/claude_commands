"""Submit a sweep for the managed repositories named by a Git push."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

from scripts.buildlog.repository import build_repository_name, checkout_git_environment
from scripts.lib import build_folders, git_files, removal_guard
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


def _submit_repository_sweep(repository: Path) -> None:
    scripts = Path(__file__).resolve().parents[1]
    _submit_detached([sys.executable, "-u", str(scripts / "lint/sweep.py"), "--unused-folders", "--repo", str(repository)])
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


def submit_unused_folder_sweep(source: Path) -> None:
    """Submit a sweep for each managed repository that an origin push URL names."""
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
            _submit_repository_sweep(repository)
            submitted.add(repository)
        except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused) as error:
            print(f"lint sweep: submission failed: {removal_guard.single_line(error)}", file=sys.stderr, flush=True)

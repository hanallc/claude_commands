"""Read branch tips and check their Git ancestry."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property, partial
import os
from pathlib import Path
import re
import subprocess

from scripts.lib import git_merge_tree


def git_failure(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr or result.stdout).strip() or f"exit {result.returncode}"


@dataclass(frozen=True)
class PresentTip:
    commit: str


@dataclass(frozen=True)
class AbsentTip:
    pass


@dataclass(frozen=True)
class UnreadableTip:
    reason: str


type TipState = PresentTip | AbsentTip | UnreadableTip


@dataclass(frozen=True)
class BranchTips:
    local: TipState = AbsentTip()
    origin: TipState = AbsentTip()

    def commits(self) -> tuple[tuple[str, str], ...]:
        return tuple((source, tip.commit) for source, tip in self.sources() if isinstance(tip, PresentTip))

    def failures(self) -> tuple[tuple[str, str], ...]:
        return tuple((source, tip.reason) for source, tip in self.sources() if isinstance(tip, UnreadableTip))

    def sources(self) -> tuple[tuple[str, TipState], ...]:
        return (("local", self.local), ("origin", self.origin))


def local_tip(run: git_merge_tree.GitRunner, ref: str) -> str:
    result = run("rev-parse", f"{ref}^{{commit}}", "--symbolic-full-name", ref)
    # Git can resolve a full name to another ref. The second line identifies the ref Git used.
    commit_line = re.fullmatch(rf"([0-9a-f]{{40}}|[0-9a-f]{{64}})\n{re.escape(ref)}\n?", result.stdout)
    if result.returncode == 0 and commit_line:
        return commit_line[1]

    # Check the exact ref separately to distinguish a missing branch from an unreadable commit.
    local = run("show-ref", "--exists", ref)
    if local.returncode == 2:
        return ""
    if local.returncode:
        raise OSError(git_failure(local))
    commit = run("rev-parse", "--verify", f"{ref}^{{commit}}")
    if commit.returncode:
        raise OSError(git_failure(commit))
    tip = commit.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tip):
        raise OSError(f"invalid local commit for {ref}")
    return tip


class AdvertisedHeads:
    """The heads that each origin URL advertises, read once for a scan of many branches.

    A later push can make a read tip old. An origin deletion still checks its tip with a lease.
    A timeout is the limit in seconds of each Git command that reads or checks the tips.
    timed_out tells if a read of origin reached that limit.
    """

    def __init__(self, timeout: float | None = None) -> None:
        self.timeout: float | None = timeout
        self.timed_out: bool = False
        self._heads: dict[str, dict[str, str]] = {}

    def tip(self, run: git_merge_tree.GitRunner, ref: str, origin: str) -> str:
        if origin not in self._heads:
            result = run("ls-remote", "--heads", "--", origin)
            if result.returncode:
                raise OSError(git_failure(result))
            heads: dict[str, str] = {}
            for line in result.stdout.split("\n"):
                if not line:
                    continue
                commit, _, name = line.partition("\t")
                if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) or name in heads:
                    raise ValueError(f"origin advertised an invalid commit for {name}")
                heads[name] = commit
            self._heads[origin] = heads
        return self.known_tip(ref, origin)

    def known_tip(self, ref: str, origin: str) -> str:
        """Use only a completed advertisement, even if a later object check failed."""
        return self._heads.get(origin, {}).get(ref, "")


def advertised_tip(run: git_merge_tree.GitRunner, ref: str, origin: str, heads: AdvertisedHeads | None) -> str:
    return heads.tip(run, ref, origin) if heads else origin_tip(run, ref, origin)


def origin_tip(run: git_merge_tree.GitRunner, ref: str, origin: str = "origin") -> str:
    result = run("ls-remote", "--exit-code", "--heads", "--", origin, ref)
    if result.returncode == 2:
        return ""
    if result.returncode:
        raise OSError(git_failure(result))
    advertised = [line.partition("\t")[0] for line in result.stdout.splitlines()
                  if line.partition("\t")[2] == ref]
    if not advertised:
        # Git can report success for a ref that ends with the requested name.
        raise OSError(f"couldn't find remote ref {ref}")
    if len(advertised) != 1 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", advertised[0]):
        raise ValueError(f"origin advertised an invalid commit for {ref}")
    return advertised[0]


def require_commit(run: git_merge_tree.GitRunner, tip: str, origin: str = "origin") -> None:
    commit = run("cat-file", "-t", tip)
    if commit.returncode:
        fetched = run("fetch", "--no-tags", "--no-prune", "--no-write-fetch-head",
                      "--no-recurse-submodules", "--no-auto-maintenance", "--refmap=", "-q", "--", origin, tip)
        # Git can store the object before a corrupt local ref makes fetch fail.
        commit = run("cat-file", "-t", tip)
        if commit.returncode and fetched.returncode:
            raise OSError(git_failure(fetched))
    if commit.returncode or commit.stdout.strip() != "commit":
        raise OSError(f"{tip} is not a readable commit")


def read_origin_tip(run: git_merge_tree.GitRunner, ref: str, origin: str, heads: AdvertisedHeads | None) -> TipState:
    try:
        tip = advertised_tip(run, ref, origin, heads)
        if not tip:
            return AbsentTip()
        require_commit(run, tip, origin)
        return PresentTip(tip)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return UnreadableTip(str(error))


def read_tips(run: git_merge_tree.GitRunner, branch: str, origin: str = "origin",
              heads: AdvertisedHeads | None = None) -> BranchTips:
    """Read exact local and origin tips without updating Git refs."""
    ref = f"refs/heads/{branch}"
    if run("check-ref-format", ref).returncode:
        raise ValueError(f"invalid branch name {branch!r}")
    try:
        local = local_tip(run, ref)
        local_state: TipState = PresentTip(local) if local else AbsentTip()
    except (OSError, subprocess.SubprocessError) as error:
        local_state = UnreadableTip(str(error))
    return BranchTips(local_state, read_origin_tip(run, ref, origin, heads))


def is_ancestor(run: git_merge_tree.GitRunner, tip: str, target: str) -> bool:
    result = run("merge-base", "--is-ancestor", tip, target)
    if result.returncode not in (0, 1):
        raise OSError(git_failure(result))
    return result.returncode == 0


@dataclass(frozen=True)
class CleanupTips:
    fetch_url: str
    branches: BranchTips
    push_url: str
    push_tip: TipState

    def commits(self) -> tuple[tuple[str, str], ...]:
        commits = self.branches.commits()
        if self.push_url != self.fetch_url and isinstance(self.push_tip, PresentTip):
            return (*commits, ("push URL", self.push_tip.commit))
        return commits


def read_cleanup_tips(run: git_merge_tree.GitRunner, branch: str, heads: AdvertisedHeads | None = None) -> CleanupTips:
    """Read the exact tips at the local, fetch, and push refs."""
    result = run("remote", "get-url", "origin")
    if result.returncode:
        raise OSError(git_failure(result))
    origin = result.stdout.removesuffix("\n")
    if not origin:
        raise OSError("origin has no fetch URL")
    result = run("remote", "get-url", "--push", "--all", "origin")
    if result.returncode:
        raise OSError(git_failure(result))
    urls = result.stdout.splitlines()
    if len(urls) != 1 or not urls[0]:
        raise OSError("origin deletion requires one push destination")
    push_url = urls[0]
    for url in dict.fromkeys((origin, push_url)):
        resolved = run("ls-remote", "--get-url", "--", url)
        if resolved.returncode or resolved.stdout.removesuffix("\n") != url:
            raise OSError("Git rewrites a resolved origin URL")
    branches = read_tips(run, branch, origin, heads)
    if failures := branches.failures():
        raise OSError(", ".join(f"cannot read {source} tip: {reason}" for source, reason in failures))
    push_tip = branches.origin
    if push_url != origin:
        try:
            if tip := advertised_tip(run, f"refs/heads/{branch}", push_url, heads):
                require_commit(run, tip, push_url)
                push_tip = PresentTip(tip)
            else:
                push_tip = AbsentTip()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise OSError(f"cannot read push URL tip: {error}") from error
    return CleanupTips(origin, branches, push_url, push_tip)


class NotReached(ValueError):
    """The branch tips that the target commit does not contain, each one with the name of its place."""

    def __init__(self, label: str, tips: Sequence[tuple[str, str]], target: str) -> None:
        sides = ", ".join(side for side, _ in tips)
        super().__init__(f"work has not reached {label} ({sides}): {', '.join(dict.fromkeys(tip for _, tip in tips))}")
        self.label: str = label
        self.tips: Sequence[tuple[str, str]] = tips
        self.target: str = target


def main_proof_git(run: git_merge_tree.GitRunner) -> git_merge_tree.GitRunner:
    return partial(run, "--no-replace-objects", "-c", "fetch.bundleURI=", "-c", "fetch.pruneTags=false")


@dataclass(frozen=True)
class RetirementTargets:
    """Read origin main once if the merge branch does not contain all the work."""

    run: git_merge_tree.GitRunner
    origin: str = "origin"
    heads: AdvertisedHeads | None = None

    @cached_property
    def main_state(self) -> TipState:
        if not self.origin:
            return AbsentTip()
        return read_origin_tip(self.run, "refs/heads/main", self.origin, self.heads)

    @property
    def main(self) -> str:
        tip = self.main_state
        if isinstance(tip, UnreadableTip):
            raise OSError(tip.reason)
        return tip.commit if isinstance(tip, PresentTip) else ""

    def with_main(self, targets: Iterable[str]) -> Iterable[str]:
        yield from targets
        if self.main:
            yield self.main


def is_merged(run: git_merge_tree.GitRunner, tip: str, targets: Iterable[str], *, allow_unchanged: bool = False) -> bool:
    """Check each target in order. A later target can prove work that an earlier target could not read."""
    errors: list[OSError | subprocess.SubprocessError] = []
    for target in targets:
        try:
            if is_ancestor(run, tip, target) or (
                    allow_unchanged and git_merge_tree.leaves_target_unchanged(run, tip, target)):
                return True
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(error)
    if errors:
        raise errors[0]
    return False


def require_ancestors(run: git_merge_tree.GitRunner, tips: CleanupTips, target: str, label: str,
                      *, on_main: bool = False) -> None:
    targets = RetirementTargets(run, "" if on_main else tips.fetch_url)
    unmerged = [(source, tip) for source, tip in tips.commits() if not is_merged(run, tip, targets.with_main((target,)))]
    if unmerged:
        raise NotReached(label, unmerged, target)


def require_on_main(run: git_merge_tree.GitRunner, tips: CleanupTips, *, publication: str = "",
                    heads: AdvertisedHeads | None = None) -> None:
    if not tips.commits():
        return
    main = RetirementTargets(run, tips.fetch_url, heads).main
    if not main:
        raise OSError("origin has no main branch")
    if publication and not is_ancestor(run, publication, main):
        raise ValueError("this merge has not reached main")
    require_ancestors(run, tips, main, "main", on_main=True)


def rebase_worktree(run: git_merge_tree.GitRunner, branch: str) -> Path | None:
    """Find a checkout that is rebasing the branch."""
    listed = run("worktree", "list", "--porcelain", "-z")
    if listed.returncode:
        raise OSError(f"cannot list Git worktrees: {git_failure(listed)}")
    checkouts: list[Path | None] = []
    for section in listed.stdout.split("\0\0"):
        entry, *fields = section.split("\0")
        if entry.startswith("worktree "):
            checkouts.append(None if "bare" in fields else Path(entry.removeprefix("worktree ")))
    if not checkouts:
        return None
    primary, *linked = checkouts
    resolved = run("rev-parse", "--path-format=absolute", "--git-common-dir")
    if resolved.returncode:
        raise OSError(f"cannot read the common Git folder: {git_failure(resolved)}")
    common = Path(resolved.stdout.removesuffix("\n"))
    try:
        entries = tuple((common / "worktrees").iterdir())
    except FileNotFoundError:
        entries = ()
    expected = f"refs/heads/{branch}"
    for git_dir in (common, *entries):
        if git_dir == common and primary is None:
            continue
        for operation in ("rebase-merge", "rebase-apply"):
            try:
                head_name = (git_dir / operation / "head-name").read_text(encoding="utf-8").removesuffix("\n")
            except FileNotFoundError:
                continue
            if head_name != expected:
                continue
            if git_dir == common:
                return primary
            pointer = (git_dir / "gitdir").read_text(encoding="utf-8", errors="surrogateescape").removesuffix("\n")
            checkout = Path(os.path.abspath(git_dir / pointer)).parent
            if checkout in linked:
                return checkout
    return None

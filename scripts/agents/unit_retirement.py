"""Read the branch, origin and journal facts of a unit's retirement.

The retirement commands and the production lifecycle share this code, so neither imports the other."""

import json
import os
import subprocess
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import unquote, urlsplit

from scripts.agents import worker_lifecycle
from scripts.agents.remote import local_machine, other_machine
from scripts.buildlog import repository as build_repository
from scripts.lib import build_folders, conf, merged_branch, origin_deletion
from scripts.lib.conf import UseConfiguredValue
from scripts.message.review_hold import retirement_journal_folder
from scripts.production import staff
from scripts.production.production_doc import Production


@dataclass(frozen=True)
class DiscardApproval:
    """The yes of a producer for one exact state of a unit's folder."""
    state: str
    producer: str
    # The machine where the producer ran the command.
    machine: str
    # The hidden ref that keeps the files. Empty before the save.
    copy: str = ""


@dataclass(frozen=True)
class RetiringUnit:
    production: Production
    name: str
    worktree: Path
    branch: str
    staff_member: staff.StaffRow
    origin_check: merged_branch.TipState | origin_deletion.ProtectedRef | None = None
    discard: DiscardApproval | None = None


def retirement_run(argv: list[str], cwd: Path | None = None, *, settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> subprocess.CompletedProcess[str]:
    """One command, without this session's id: shutdown then finds the account that holds the unit."""
    if isinstance(settings, UseConfiguredValue):
        settings = conf.read("production")
    environment = {key: value for key, value in os.environ.items() if key != "CLAUDE_CODE_SESSION_ID"}
    descriptors = staff.operation_fds()
    with build_folders.child_publication_descriptors((), descriptors) as inherited:
        return subprocess.run(argv, pass_fds=inherited, cwd=cwd, env=environment, capture_output=True,
                              text=True, check=False, timeout=retirement_command_seconds(settings))


def retirement_seconds_remaining() -> float:
    remaining = worker_lifecycle.effective_deadline() - time.monotonic()
    if remaining <= 0:
        raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
    return remaining


def retirement_command_seconds(settings: conf.ConfigRead) -> float:
    return min(settings.number("retire_command_timeout_seconds"), retirement_seconds_remaining())


def retirement_failure(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr or result.stdout).strip() or f"exit {result.returncode}"


def retirement_git(unit: RetiringUnit, *arguments: str, settings: conf.ConfigRead) -> subprocess.CompletedProcess[str]:
    return retirement_run(["git", "-C", str(unit.production.checkout), *arguments], settings=settings)


class RetirementOrigin(NamedTuple):
    identity: str
    push_url: str


class RetirementOriginMismatch(ValueError):
    """The fetch origin and push destination differ."""


def retirement_local_tip(unit: RetiringUnit, branch_ref: str, *,
                         settings: conf.ConfigRead) -> merged_branch.PresentTip | merged_branch.AbsentTip:
    tip = merged_branch.local_tip(partial(retirement_git, unit, settings=settings), branch_ref)
    return merged_branch.PresentTip(tip) if tip else merged_branch.AbsentTip()


def retirement_origin_location(checkout: Path, url: str) -> str:
    if ":" not in url or url.startswith(("/", "./", "../")):
        return str((checkout / url).resolve())
    return url


def retirement_origin_identity(checkout: Path, url: str) -> str:
    if url.startswith("file:///"):
        return str(Path(unquote(urlsplit(url).path)).resolve())
    location = retirement_origin_location(checkout, url)
    if location.startswith("/"):
        return location
    if url.startswith("https://"):
        network = urlsplit(url)
        if (not network.hostname or network.query or network.fragment
                or network.port not in (None, 443)):
            return url
        return build_repository.remote_identity(url, str(checkout))
    if "://" not in url and url.startswith("git@") and not any(character in url for character in "?#\r\n\t"):
        host, _, path = url.partition(":")
        # Git uses absolute SSH paths for absolute SCP paths.
        if path.startswith("/"):
            return f"ssh://{host}{path}" if not path.startswith("/~") and "%" not in path else url
        return build_repository.remote_identity(url, str(checkout))
    return url


def retirement_origin_url(checkout: Path, *, settings: conf.ConfigRead) -> str:
    result = retirement_run(["git", "-C", str(checkout), "remote", "get-url", "origin"], settings=settings)
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"{checkout}: cannot read the fetch origin: {retirement_failure(result)}")
    return result.stdout.removesuffix("\n")


def retirement_origin(unit: RetiringUnit, *, settings: conf.ConfigRead) -> RetirementOrigin:
    checkout = unit.production.checkout
    fetch_url = retirement_origin_url(checkout, settings=settings)
    pushes = retirement_git(unit, "remote", "get-url", "--push", "--all", "origin", settings=settings)
    urls = pushes.stdout.splitlines() if pushes.returncode == 0 else []
    identity = retirement_origin_identity(checkout, fetch_url)
    if len(urls) != 1 or retirement_origin_identity(checkout, urls[0]) != identity:
        observed = ", ".join(urls) or "unavailable push origin"
        raise RetirementOriginMismatch(f"Origin mismatch between {fetch_url!r} and {observed!r}")
    push_url = urls[0]
    resolved = retirement_git(unit, "ls-remote", "--get-url", "--", push_url, settings=settings)
    if resolved.returncode or resolved.stdout.removesuffix("\n") != push_url:
        observed = resolved.stdout.strip() if not resolved.returncode else "unavailable push origin"
        raise RetirementOriginMismatch(f"Origin mismatch between {push_url!r} and {observed!r}")
    return RetirementOrigin(identity, push_url)


def retirement_rebase(unit: RetiringUnit, *, settings: conf.ConfigRead) -> Path | None:
    return merged_branch.rebase_worktree(partial(retirement_git, unit, settings=settings), unit.branch)


def unit_machine_is_local(machine: str) -> bool:
    """Match a staff hostname or the SSH alias of this workstation."""
    alias = "mac" if other_machine() == "natedev" else "natedev"
    return machine.split(".", 1)[0].casefold() in {local_machine().split(".", 1)[0].casefold(), alias}


def retirement_journal(row: staff.StaffRow) -> Path:
    return retirement_journal_folder() / f"{row.id}.json"


@dataclass(frozen=True)
class NoRetirementJournal:
    """The journal file does not exist."""


def read_retirement_journal(journal: Path) -> dict[str, object] | NoRetirementJournal:
    try:
        saved = cast(object, json.loads(journal.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoRetirementJournal()
    if not isinstance(saved, dict):
        raise ValueError(f"{journal}: invalid retirement journal")
    return cast(dict[str, object], saved)


def saved_retirement(row: staff.StaffRow) -> dict[str, object]:
    """Read the facts needed to retry one removal."""
    saved = read_retirement_journal(retirement_journal(row))
    if isinstance(saved, NoRetirementJournal):
        return {}
    require_retirement_journal_location(row, saved)
    return saved


def require_retirement_journal_location(row: staff.StaffRow, saved: dict[str, object]) -> None:
    if not all(isinstance(saved.get(key), str) for key in ("branch", "checkout", "pane_id", "pane_session")):
        raise ValueError("invalid retirement journal")
    if (isinstance(row.worktree, staff.WorktreeUnfilled)
                  or saved.get("session") != row.current_session
                  or saved.get("worktree") != str(row.worktree.path)):
        raise ValueError("retirement retry facts belong to another conversation or worktree")

"""Read fields and promotion destinations from staff-owned production documents."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from importlib import import_module
from pathlib import Path, PurePosixPath
from stat import S_ISDIR
from typing import NamedTuple, cast, override
from zoneinfo import ZoneInfo

from scripts.agents import remote
from scripts.hooks.showrunner_guard_writes import matched_tools
from scripts.lib import conf, git_files
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.production import staff, showrunners
from scripts.production.production_names import (
    BACKUP_CHECKOUT, BACKUP_ROOT, GUARD_READY_FILE, LIVE_DOCUMENT_SUFFIX, MERGE_CHECKOUT_FIELD, NOTES_DIRECTORY,
)


WRAPPED = "> **Status: PRODUCTION — wrapped.**"
DEMOTED = ("> **Status: ended {date}.** The user demoted this production to the one unit {child} under {parent}. "
           "That unit's plan is `{plan}`. This doc is a record and no session reads it as live state.")
GUARD_REPOSITORY = Path(__file__).resolve().parents[2]


def production_backup_root() -> Path:
    """Return the folder that contains the production backup repositories."""
    return Path.home() / BACKUP_ROOT


def production_backup_checkout(owner: staff.StaffId) -> Path:
    """Return the local Git backup for this production."""
    return production_backup_root() / owner / BACKUP_CHECKOUT


class Refusal(Exception):
    """An invalid request that must leave the production unchanged."""


class ProductionPathsError(Refusal):
    """A production path cannot be resolved safely."""


@dataclass(frozen=True)
class CheckoutGit:
    """A checkout, its Git repository, and its current branch."""

    folder: Path
    repository: Path
    branch: str


@dataclass(frozen=True)
class LegacyProduction:
    """The document has no Merge checkout field."""


class DefaultShowrunnerLog(Enum):
    NEW_PRODUCTION = "use the default log path"


@dataclass(frozen=True)
class EnrolledPaths:
    main: Path
    live_doc: Path
    log: Path
    notes: Path
    integration: Path


@dataclass(frozen=True)
class _EnrolledGitCheckouts:
    main: git_files.Checkout
    integration: git_files.Checkout
    branch: str


@dataclass(frozen=True)
class ProtectedCheckout:
    path: Path
    repository: Path  # Canonical Git common directory.
    branch: str


@dataclass(frozen=True)
class LiveFileConflict:
    live_path: Path
    incoming_path: Path

    @override
    def __str__(self) -> str:
        return f"{self.live_path}: conflicts with incoming {self.incoming_path}"


@dataclass(frozen=True)
class ProductionDocument:
    doc: Path
    name: str
    merge_branch: str
    checkout: Path
    log: Path
    zone: ZoneInfo
    enrolled_main: Path | LegacyProduction = field(default_factory=LegacyProduction, kw_only=True)

    @property
    def repository_checkout(self) -> Path:
        """Return the repository's main checkout."""
        return _showrunner_git(self.doc).repository

    @property
    def log_binding(self) -> staff.ShowrunnerLog:
        folder = self.enrolled_main if isinstance(self.enrolled_main, Path) else self.checkout
        return staff.ShowrunnerLog(self.log.relative_to(folder))

    def for_owner(self, owner: staff.StaffRow) -> Production:
        return Production(self.doc, self.name, self.merge_branch, self.checkout, self.log, self.zone, owner,
                          enrolled_main=self.enrolled_main)


@dataclass(frozen=True)
class Production(ProductionDocument):
    owner: staff.StaffRow


def cell_value(value: str) -> str:
    """Read the value before its commentary."""
    quoted = re.search(r"`([^`]+)`", value)
    return quoted.group(1) if quoted else value.split(" — ", 1)[0].strip()


class FieldPresent(NamedTuple):
    text: str


class FieldAbsent(NamedTuple):
    pass


class NoPromotion(NamedTuple):
    pass


class NoMac(NamedTuple):
    pass


class MacCheckout(NamedTuple):
    path: PurePosixPath
    """As written in the doc; a leading ~ is the Mac's home, so the Mac's shell expands it."""


class PromoteTo(NamedTuple):
    checkouts: tuple[Path, ...]
    mac: NoMac | MacCheckout


def optional_field(lines: list[str], field: str) -> FieldPresent | FieldAbsent:
    prefix = f"- **{field}:**"
    for line in lines:
        if line.startswith(prefix):
            return FieldPresent(line[len(prefix):].removeprefix(" "))
    return FieldAbsent()


def production_field(lines: list[str], field: str) -> str:
    """Read a Production Context field without its commentary."""
    present = optional_field(lines, field)
    value = cell_value(present.text) if isinstance(present, FieldPresent) else ""
    if not value:
        raise Refusal(f"production doc lacks {field}")
    return value


def without_retired_checkout_fields(lines: list[str]) -> list[str]:
    """Omit retired checkout fields when copying a production document."""
    prefixes = ("- **Repository:**", "- **Merge branch:**", "- **Showrunner checkout:**")
    return [line for line in lines if not line.startswith(prefixes)]


def with_merge_checkout(lines: list[str], checkout: Path, *, newline: str = "") -> list[str]:
    """Replace the retired checkout fields with the merge checkout."""
    from scripts.production.production_names import MERGE_CHECKOUT_FIELD

    lines = without_retired_checkout_fields(lines)
    context = next((i + 1 for i, line in enumerate(lines) if line.rstrip() == "## Production Context"), 0)
    index = next((i for i in range(context, len(lines)) if lines[i].startswith(("- **", "## "))), len(lines))
    if index and not lines[index - 1].endswith(("\n", "\r")) and newline:
        lines[index - 1] += newline
    lines.insert(index, f"- **{MERGE_CHECKOUT_FIELD}:** `{checkout}`{newline}")
    return lines


def read_production(reference: str | staff.StaffRow, record: staff.StaffSnapshot | None = None) -> Production:
    """Read the document from the showrunner row."""
    try:
        row = reference if isinstance(reference, staff.StaffRow) else showrunners.owner_for(reference, record)
        if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            raise Refusal(f"{row.name}: no production document")
        document = read_new_production(row.doc.path, row.name, log=row.showrunner_log)
        return document.for_owner(row)
    except (OSError, UnicodeError, KeyError, ValueError) as error:
        raise Refusal(f"cannot read production doc: {error}") from error


def current_production(production: Production) -> Production:
    """Read the production again when its owner's document moved after the first read."""
    row = staff.snapshot().by_id(production.owner.id)
    if row is None or row.doc == production.owner.doc:
        return production
    return read_production(row)


def _showrunner_folder(doc: Path) -> Path:
    # session_staff also reads production documents.
    locate = cast(Callable[[Path], Path], import_module("scripts.production.session_staff").showrunner_folder)
    return locate(doc)


def _showrunner_git(doc: Path) -> CheckoutGit:
    locate = cast(Callable[[Path], CheckoutGit], import_module("scripts.production.session_staff").showrunner_git)
    return locate(doc)


def _production_merge_git(doc: Path, lines: list[str]) -> CheckoutGit:
    locate = cast(Callable[[Path, list[str]], CheckoutGit],
                  import_module("scripts.production.session_staff").production_merge_git)
    return locate(doc, lines)


type LogBinding = staff.ShowrunnerLog | staff.ShowrunnerLogUnfilled
type ProductionLog = LogBinding | DefaultShowrunnerLog


def read_new_production(doc: Path, name: str, *, log: ProductionLog = DefaultShowrunnerLog.NEW_PRODUCTION) -> ProductionDocument:
    """Read a new production document with its specified staff name."""
    try:
        doc = doc.expanduser().resolve(strict=True)
        lines = doc.read_text(encoding="utf-8").splitlines()
        if staff.declares_merge_checkout(lines):
            return _read_enrolled(doc, name, lines, log)
        location = _production_merge_git(doc, lines)
        checkout, merge_branch = location.folder, location.branch
        return ProductionDocument(doc, name, merge_branch, checkout, _log_path(doc, name, checkout, log), user_zone())
    except (OSError, UnicodeError, KeyError, ValueError) as error:
        raise Refusal(f"cannot read production doc: {error}") from error


def _log_path(doc: Path, name: str, folder: Path, binding: ProductionLog) -> Path:
    locate = cast(Callable[[Path, LogBinding, Path, LogBinding], Path],
                  import_module("scripts.production.session_staff").showrunner_log)
    default: LogBinding = staff.SHOWRUNNER_LOG_UNFILLED
    if isinstance(binding, DefaultShowrunnerLog):
        default = staff.ShowrunnerLog(doc.with_name(f"{name}-log.md").relative_to(folder))
        binding = staff.SHOWRUNNER_LOG_UNFILLED
    return locate(doc, binding, folder, default)


def _read_enrolled(doc: Path, name: str, lines: list[str], log: ProductionLog) -> ProductionDocument:
    try:
        return _enrolled_document(doc, name, _enrolled_checkout_identity(doc, lines), log)
    except (Refusal, OSError, UnicodeError, RuntimeError, ValueError) as error:
        raise ProductionPathsError(f"{doc}: {error}") from error


def _enrolled_document(doc: Path, name: str, enrolled: _EnrolledGitCheckouts,
                       binding: ProductionLog) -> ProductionDocument:
    main = enrolled.main.toplevel
    log = _log_path(doc, name, main, binding)
    return ProductionDocument(doc, name, enrolled.branch, enrolled.integration.toplevel, log, user_zone(),
                              enrolled_main=main)


def _same_document_host(recorded: str, local: str) -> bool:
    if recorded == local:
        return True
    try:
        with conf.diagnostics(report=False):
            return staff.worktree_host(recorded) == staff.worktree_host(local)
    except (OSError, ValueError):
        return False


def _local_document_bindings() -> tuple[str, list[tuple[staff.StaffRow, staff.LiveDoc]]]:
    try:
        machine = remote.local_machine()
        with suppress(staff.StaffAbsent):
            return machine, [(row, row.doc) for row in staff.local_snapshot().find(kind="showrunner")
                             if isinstance(row.doc, staff.LiveDoc)]
        return machine, []
    except (OSError, ValueError) as error:
        raise ProductionPathsError(f"cannot read the local staff record: {error}") from error


def local_production_documents() -> tuple[staff.StaffRow, ...]:
    """Read local showrunner rows with live production documents."""
    machine, bindings = _local_document_bindings()
    return tuple(row for row, binding in bindings if binding.machine == machine)


def _notes_path(main: Path, owner: staff.StaffRow) -> Path:
    notes = main / NOTES_DIRECTORY / owner.id
    if notes.resolve() != notes or not notes.is_relative_to(main):
        raise ProductionPathsError(f"{notes}: notes must use a canonical path below the main checkout")
    return notes


def _enrolled_paths(document: ProductionDocument, main: Path, owner: staff.StaffRow) -> EnrolledPaths:
    return EnrolledPaths(main, document.doc, document.log, _notes_path(main, owner), document.checkout)


def legacy_document_path(doc: Path) -> Path:
    """Return the tracked document path for history queries."""
    if doc.name.endswith(LIVE_DOCUMENT_SUFFIX):
        return doc.with_name(doc.name.removesuffix(LIVE_DOCUMENT_SUFFIX) + ".md")
    return doc


def live_paths_lock_file(checkout: Path) -> Path:
    """Use one lock for live paths across worktrees and state directories."""
    return git_files.locate(checkout).common_dir / "production-live-paths.lock"


def document_history_file(checkout: git_files.Checkout, owner: staff.StaffId) -> Path:
    return checkout.common_dir / f"production-document-paths-{owner}.json"


def former_live_documents(history: Path) -> tuple[Path, ...]:
    """Read live document paths in rename order."""
    try:
        data = cast(object, json.loads(history.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return ()
    except (ValueError, UnicodeError) as error:
        raise OSError(f"{history}: cannot read document history: {error}") from error
    if not isinstance(data, list):
        raise OSError(f"{history}: expected a list of document paths")
    paths: list[Path] = []
    for value in cast(list[object], data):
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise OSError(f"{history}: expected absolute document paths")
        paths.append(Path(value))
    return tuple(paths)


def remember_document_rename(main: Path, owner: staff.StaffId, source: Path, destination: Path) -> None:
    """Record the live paths before moving a production document."""
    history = document_history_file(git_files.at(main), owner)
    paths = former_live_documents(history)
    updated = tuple(dict.fromkeys((*paths, source, destination)))
    if updated != paths:
        write_text_atomic(history, json.dumps([str(path) for path in updated]) + "\n")


def _bound_owner(doc: Path, *previous: Path) -> staff.StaffRow:
    machine, bindings = _local_document_bindings()

    def matching_owners(accept_host: Callable[[str], bool]) -> list[staff.StaffRow]:
        rows = [(row, binding.path.resolve()) for row, binding in bindings if accept_host(binding.machine)]
        return [row for row, path in rows if path == doc] or [row for row, path in rows if path in previous]

    owners = matching_owners(lambda name: name == machine)
    if not owners:
        owners = matching_owners(lambda name: name != machine and _same_document_host(name, machine))
    if len(owners) != 1:
        raise ProductionPathsError(f"{doc}: expected one showrunner with this document")
    return owners[0]


def _resolve_enrolled_paths(doc: Path, lines: list[str]) -> EnrolledPaths:
    enrolled = _enrolled_checkout_identity(doc, lines)
    main = enrolled.main.toplevel
    if doc.name.endswith(LIVE_DOCUMENT_SUFFIX):
        # The move writes the live document before it updates the staff binding.
        old = legacy_document_path(doc).relative_to(main)
        owner = _bound_owner(doc, main / old, enrolled.integration.toplevel / old)
    else:
        owner = _bound_owner(doc)
    return _enrolled_paths(_enrolled_document(doc, owner.name, enrolled, owner.showrunner_log), main, owner)


def resolve_production_paths(doc: Path) -> EnrolledPaths | LegacyProduction:
    """Resolve an enrolled document and its owner from the local staff record."""
    try:
        live_doc = doc.expanduser().resolve(strict=True)
        lines = live_doc.read_text(encoding="utf-8").splitlines()
        if not staff.declares_merge_checkout(lines):
            return LegacyProduction()
        return _resolve_enrolled_paths(live_doc, lines)
    except ProductionPathsError:
        raise
    except (OSError, UnicodeError, RuntimeError, ValueError, Refusal) as error:
        raise ProductionPathsError(f"{doc}: {error}") from error


def _existing_notes_directory(notes: Path) -> Path | None:
    try:
        status = notes.stat()
    except FileNotFoundError:
        return None
    if not S_ISDIR(status.st_mode):
        raise ProductionPathsError(f"{notes}: expected a notes directory")
    return notes


def staged_notes_directory(doc: Path) -> Path | None:
    """Return the production's notes directory in main when it exists."""
    try:
        live_doc = doc.expanduser().resolve(strict=True)
        lines = live_doc.read_text(encoding="utf-8").splitlines()
        if staff.declares_merge_checkout(lines):
            return _existing_notes_directory(_resolve_enrolled_paths(live_doc, lines).notes)
        main = _showrunner_git(live_doc).repository
        return _existing_notes_directory(_notes_path(main, _bound_owner(live_doc)))
    except ProductionPathsError:
        raise
    except (Refusal, OSError, UnicodeError, RuntimeError, ValueError) as error:
        raise ProductionPathsError(f"{doc}: {error}") from error


def _known_live_document(doc: Path, row: staff.StaffRow, checkout: git_files.Checkout) -> bool:
    return (doc.name.endswith(LIVE_DOCUMENT_SUFFIX)
            or doc in former_live_documents(document_history_file(checkout, row.id)))


def _repository_live_paths(checkout: git_files.Checkout) -> dict[Path, Path]:
    paths: dict[Path, Path] = {}
    for row in local_production_documents():
        assert isinstance(row.doc, staff.LiveDoc)
        doc = row.doc.path.resolve()
        try:
            existing = next(parent for parent in doc.parents if parent.is_dir())
            if git_files.locate(existing).common_dir != checkout.common_dir:
                continue
            lines = doc.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            if _known_live_document(doc, row, checkout):
                raise
            continue
        except git_files.NotACheckout:
            continue
        if staff.declares_merge_checkout(lines):
            production = _read_enrolled(doc, row.name, lines, row.showrunner_log)
            main = production.enrolled_main
            assert isinstance(main, Path)
            enrolled = _enrolled_paths(production, main, row)
            for live in (enrolled.live_doc, enrolled.log, enrolled.notes):
                paths[live] = live.relative_to(main)
    return paths


def live_file_conflicts(repository: Path, incoming: str) -> tuple[LiveFileConflict, ...]:
    """Compare protected paths with the incoming tree entries."""
    try:
        checkout = git_files.locate(repository)
        live_paths = _repository_live_paths(checkout)
        if not live_paths:
            return ()
        tip = subprocess.run(
            ["git", "-C", str(checkout.toplevel), "rev-parse", "--verify", "--end-of-options", f"{incoming}^{{tree}}"],
            capture_output=True, text=True, check=False)
        if tip.returncode:
            raise ProductionPathsError(f"{repository}: cannot resolve incoming tree: {tip.stderr.strip()}")
        tree = subprocess.run(
            ["git", "-C", str(checkout.toplevel), "ls-tree", "-r", "-z", "--name-only", tip.stdout.strip()],
            capture_output=True, text=True, errors="surrogateescape", check=False)
        if tree.returncode:
            raise ProductionPathsError(f"{repository}: cannot read incoming tree: {tree.stderr.strip()}")
        entries = tuple(Path(name) for name in tree.stdout.split("\0") if name)
        return tuple(LiveFileConflict(live, entry) for live, relative in sorted(live_paths.items())
                     for entry in entries if entry.is_relative_to(relative) or relative.is_relative_to(entry))
    except (OSError, UnicodeError, RuntimeError, ValueError) as error:
        raise ProductionPathsError(f"{repository}: cannot check live files: {error}") from error


def require_no_live_file_conflicts(checkout: Path, incoming: str) -> None:
    try:
        conflicts = live_file_conflicts(checkout, incoming)
    except ProductionPathsError as error:
        raise OSError(str(error)) from error
    if conflicts:
        raise OSError("\n".join(str(conflict) for conflict in conflicts))


def _registered_production_documents() -> tuple[staff.StaffRow, ...]:
    try:
        rows = staff.authority_snapshot().find(kind="showrunner")
        return tuple(row for row in rows if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)))
    except (OSError, ValueError, staff.StaffRefused) as error:
        raise ProductionPathsError(f"cannot read the staff record: {error}") from error


@dataclass(frozen=True)
class LocalProtectionHost:
    """The current machine owns the registered paths."""


def _protection_host(machine: str) -> LocalProtectionHost | remote.MachineAlias:
    local = remote.local_machine()
    if machine.casefold() == local.casefold():
        return LocalProtectionHost()
    try:
        target = remote.machine_alias(machine)
        current = remote.machine_alias(local)
    except (OSError, ValueError) as error:
        raise ProductionPathsError(f"cannot resolve staff machine {machine}: {error}") from error
    if isinstance(target, remote.MachineNameRefused):
        raise ProductionPathsError(target.reason)
    return LocalProtectionHost() if target == current else target


def protected_checkouts() -> frozenset[ProtectedCheckout]:
    """Read the registered main and integration checkouts on this host."""
    return frozenset(checkout for row in _registered_production_documents()
                     if isinstance(row.doc, staff.LiveDoc)
                     and isinstance(_protection_host(row.doc.machine), LocalProtectionHost)
                     for checkout in _local_protected_checkouts(row))


@dataclass(frozen=True)
class _RemovalTarget:
    path: Path
    repository: Path


def _enrolled_checkout_identity(doc: Path, lines: list[str]) -> _EnrolledGitCheckouts:
    merge = _production_merge_git(doc, lines)
    main = git_files.at(merge.repository)
    integration = git_files.at(merge.folder)
    if git_files.head(integration) != git_files.OnBranch(merge.branch):
        raise Refusal(f"{integration.toplevel}: expected the checkout on {merge.branch}")
    return _EnrolledGitCheckouts(main, integration, merge.branch)


def _overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _local_protected_checkouts(
    row: staff.StaffRow, *, removal: _RemovalTarget | None = None,
) -> tuple[ProtectedCheckout, ...]:
    assert isinstance(row.doc, staff.LiveDoc)
    try:
        doc = row.doc.path.resolve()
        try:
            lines = doc.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            if doc.name.endswith(LIVE_DOCUMENT_SUFFIX):
                raise
            try:
                parent = next(folder for folder in doc.parents if folder.is_dir())
                checkout = git_files.locate(parent)
            except git_files.NotACheckout:
                pass
            else:
                if _known_live_document(doc, row, checkout):
                    raise
            lines = []
        if staff.declares_merge_checkout(lines):
            enrolled = _enrolled_checkout_identity(doc, lines)
            main, integration = enrolled.main, enrolled.integration
            if removal is not None and all(
                identity.common_dir != removal.repository and not _overlaps(identity.toplevel, removal.path)
                for identity in (main, integration)
            ) and not _overlaps(doc, removal.path):
                return ()
            document = _enrolled_document(doc, row.name, enrolled, row.showrunner_log)
            return (ProtectedCheckout(main.toplevel, main.common_dir, "main"),
                    ProtectedCheckout(document.checkout, main.common_dir, document.merge_branch))
        return _legacy_checkouts(row)
    except ProductionPathsError:
        raise
    except (OSError, UnicodeError, RuntimeError, ValueError, Refusal) as error:
        raise ProductionPathsError(f"{row.doc.path}: {error}") from error


def _remote_protection_command(host: remote.MachineAlias, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host.alias, shlex.join(args)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False)


@dataclass(frozen=True)
class ProtectedOriginBranches:
    names: frozenset[str]


@dataclass(frozen=True)
class UnresolvedOriginProtection:
    reason: str


def _registered_branch_protection(row: staff.StaffRow) -> ProtectedOriginBranches | UnresolvedOriginProtection:
    doc = row.doc
    assert isinstance(doc, (staff.LiveDoc, staff.WrappedDoc))
    try:
        host = _protection_host(doc.machine)
        if isinstance(host, remote.MachineAlias):
            read = _remote_protection_command(host, "cat", str(doc.path))
            if read.returncode:
                raise ProductionPathsError("cannot read the production document")
            lines = read.stdout.splitlines()
        else:
            lines = doc.path.read_text(encoding="utf-8").splitlines()
        if staff.declares_merge_checkout(lines):
            if isinstance(host, LocalProtectionHost):
                return ProtectedOriginBranches(frozenset({_production_merge_git(doc.path, lines).branch}))
            integration = production_field(lines, MERGE_CHECKOUT_FIELD)
            if not PurePosixPath(integration).is_absolute():
                raise ProductionPathsError(f"{MERGE_CHECKOUT_FIELD} must be an absolute path")
            head = _remote_protection_command(host, "git", "-C", integration, "symbolic-ref", "--quiet", "HEAD")
            if head.returncode or not head.stdout.startswith("refs/heads/"):
                raise ProductionPathsError(head.stderr.strip() or f"no attached HEAD in {integration}")
            return ProtectedOriginBranches(frozenset({head.stdout.strip().removeprefix("refs/heads/")}))
        branches: set[str] = set()
        try:
            checkouts = _legacy_checkout_paths(row, host)
        except Refusal as error:
            raise ProductionPathsError(f"no checkout with an attached HEAD: {error}") from error
        for path in sorted(checkouts):
            if isinstance(host, remote.MachineAlias):
                head = _remote_protection_command(host, "git", "-C", str(path), "symbolic-ref", "--quiet", "HEAD")
                if head.returncode not in (0, 1):
                    raise ProductionPathsError(f"cannot read the branch in {path}")
                if head.returncode == 0 and head.stdout.startswith("refs/heads/"):
                    branches.add(head.stdout.strip().removeprefix("refs/heads/"))
            else:
                try:
                    local_head = git_files.head(git_files.at(path.expanduser()))
                except git_files.NotACheckout:
                    continue
                if isinstance(local_head, git_files.OnBranch):
                    branches.add(local_head.name)
        if branches:
            return ProtectedOriginBranches(frozenset(branches))
        raise ProductionPathsError("no checkout with an attached HEAD")
    except (OSError, RuntimeError, ValueError, Refusal, subprocess.SubprocessError) as error:
        return UnresolvedOriginProtection(f"staff {row.id}, document {doc.path}, host {doc.machine}: {error}")


def origin_ref_protection(ref: str) -> str:
    """Give the reason to retain a ref, or an empty string if no registration protects it."""
    if ref == "refs/heads/main":
        return "main is long-lived"
    for row in _registered_production_documents():
        protection = _registered_branch_protection(row)
        if isinstance(protection, UnresolvedOriginProtection):
            return protection.reason
        if ref.removeprefix("refs/heads/") in protection.names:
            return f"{row.name} uses this production merge branch"
    return ""


def require_removable_checkout(path: Path, repository: Path, branch: str) -> None:
    """Check the local worktree path and the branch in its Git common directory."""
    try:
        candidate = path.resolve()
        common = git_files.locate(repository).common_dir
        target = _RemovalTarget(candidate, common)
        protected = tuple(checkout for row in _registered_production_documents()
                          if isinstance(row.doc, staff.LiveDoc)
                          and isinstance(_protection_host(row.doc.machine), LocalProtectionHost)
                          for checkout in _local_protected_checkouts(row, removal=target))
        for checkout in protected:
            if checkout.path.is_relative_to(candidate):
                raise ProductionPathsError(f"{candidate}: contains protected production checkout {checkout.path}")
            if candidate.is_relative_to(checkout.path):
                raise ProductionPathsError(f"{candidate}: inside protected production checkout {checkout.path}")
        if branch and any(item.repository == common and item.branch == branch for item in protected):
            raise ProductionPathsError(f"{repository}: protected production branch {branch}")
    except ProductionPathsError:
        raise
    except (OSError, RuntimeError, ValueError, Refusal) as error:
        raise ProductionPathsError(f"{path}: cannot check production protection: {error}") from error


def _legacy_checkout_paths(
    row: staff.StaffRow, host: LocalProtectionHost | remote.MachineAlias,
) -> set[Path]:
    assert isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))
    paths: set[Path] = set()
    if isinstance(host, remote.MachineAlias):
        # Git can read HEAD from the document's parent on the remote machine.
        paths.add(row.doc.path.parent)
    else:
        try:
            paths.add(_showrunner_folder(row.doc.path))
        except Refusal:
            if row.doc.path.is_file():
                raise
    if (isinstance(row.worktree, staff.PresentWorktree)
            and _protection_host(row.worktree.machine) == host):
        paths.add(row.worktree.path)
    return paths


def _legacy_checkouts(row: staff.StaffRow) -> tuple[ProtectedCheckout, ...]:
    paths = {path.expanduser().resolve() for path in _legacy_checkout_paths(row, LocalProtectionHost())}
    result: list[ProtectedCheckout] = []
    for path in paths:
        try:
            checkout = git_files.at(path)
        except git_files.NotACheckout:
            continue
        head = git_files.head(checkout)
        branch = head.name if isinstance(head, git_files.OnBranch) else ""
        result.append(ProtectedCheckout(path, checkout.common_dir, branch))
    return tuple(result)


@dataclass(frozen=True)
class ClaudeGuardHook:
    settings: Path
    event: str
    matcher: str
    command: str


@dataclass(frozen=True)
class CodexGuardHook:
    codex_home: Path
    event: str
    tool: str
    matcher: str
    command: str


@dataclass(frozen=True)
class GuardReady:
    revision: str
    recorded_at: datetime
    claude: tuple[ClaudeGuardHook, ...]
    codex: tuple[CodexGuardHook, ...]


def _json_fields(path: Path) -> dict[str, object]:
    return _fields(cast(object, json.loads(path.read_text(encoding="utf-8"))))


def _fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def _rows(value: object) -> tuple[object, ...]:
    if not isinstance(value, list):
        raise ValueError("expected a JSON list")
    return tuple(cast(list[object], value))


def _text(fields: dict[str, object], key: str) -> str:
    value = fields[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must contain text")
    return value


def _hook_present(path: Path, event: str, matcher: str, command: str) -> bool:
    events = _fields(_json_fields(path)["hooks"])
    for value in _rows(events[event]):
        group = _fields(value)
        # The recorder reads a group with no matcher as "*"; Claude runs it for every tool.
        if group.get("matcher", "*") != matcher:
            continue
        for row in _rows(group["hooks"]):
            hook = _fields(row)
            if hook.get("type") == "command" and hook.get("command") == command:
                return True
    return False


def _claude_guard(value: object) -> ClaudeGuardHook:
    fields = _fields(value)
    entry = ClaudeGuardHook(Path(_text(fields, "settings")), _text(fields, "event"),
                            _text(fields, "matcher"), _text(fields, "command"))
    if not entry.settings.is_absolute() or entry.event not in ("PreToolUse", "PostToolUse"):
        raise ValueError("invalid Claude guard entry")
    return entry


def _codex_guard(value: object) -> CodexGuardHook:
    fields = _fields(value)
    matcher = fields["matcher"]
    if not isinstance(matcher, str):
        raise ValueError("invalid Codex guard matcher")
    entry = CodexGuardHook(Path(_text(fields, "codex_home")), _text(fields, "event"),
                           _text(fields, "tool"), matcher, _text(fields, "command"))
    if (not entry.codex_home.is_absolute() or entry.event not in ("PreToolUse", "PostToolUse")
            or entry.tool not in matched_tools(matcher, frozenset(("Bash", "apply_patch")))):
        raise ValueError("invalid Codex guard entry")
    return entry


def read_guard_ready() -> GuardReady | None:
    """Accept the guard proof only when main and both clients still match it."""
    try:
        fields = _json_fields(showrunners.SHOWRUNNER_STATE_DIR / GUARD_READY_FILE)
        if type(fields["version"]) is not int or fields["version"] != 1:
            return None
        revision = _text(fields, "revision")
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            return None
        recorded_at = datetime.fromisoformat(_text(fields, "recorded_at"))
        if recorded_at.utcoffset() != timedelta(0):
            return None
        claude = tuple(_claude_guard(entry) for entry in _rows(fields["claude"]))
        codex = tuple(_codex_guard(entry) for entry in _rows(fields["codex"]))
        events = {"PreToolUse", "PostToolUse"}
        if not claude or not codex:
            return None
        if any({entry.event for entry in claude if entry.settings == path} != events
               for path in {entry.settings for entry in claude}):
            return None
        if any({(entry.event, entry.tool) for entry in codex if entry.codex_home == home}
               != {(event, tool) for event in events for tool in ("Bash", "apply_patch")}
               for home in {entry.codex_home for entry in codex}):
            return None
        ancestor = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(GUARD_REPOSITORY),
             "merge-base", "--is-ancestor", revision, "refs/heads/main"],
            capture_output=True, check=False,
        )
        if ancestor.returncode:
            return None
        if all(_hook_present(entry.settings, entry.event, entry.matcher, entry.command) for entry in claude) and all(
            _hook_present(entry.codex_home / "hooks.json", entry.event, entry.matcher, entry.command) for entry in codex
        ):
            return GuardReady(revision, recorded_at, claude, codex)
    except (OSError, UnicodeError, KeyError, ValueError, RuntimeError):
        return None
    return None


def promotion_from_doc(lines: list[str]) -> NoPromotion | PromoteTo:
    """Read the production's promotion destinations in their declared order."""
    field = optional_field(lines, "Promote")
    if isinstance(field, FieldAbsent):
        return NoPromotion()
    promote_raw = field.text.split(" — ", 1)[0].replace("`", "")
    if promote_raw.strip().casefold() == "none":
        return NoPromotion()
    local: list[Path] = []
    mac: NoMac | MacCheckout = NoMac()
    for item in promote_raw.split(","):
        item = item.strip()
        if item.startswith("mac "):
            mac = MacCheckout(PurePosixPath(item[4:].strip()))
        elif item:
            local.append(Path(item).expanduser())
    return PromoteTo(tuple(local), mac) if local or isinstance(mac, MacCheckout) else NoPromotion()



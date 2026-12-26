"""Read and atomically write numbered Markdown records under a staff owner."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections import OrderedDict
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from io import StringIO
from itertools import chain
from pathlib import Path
from threading import Lock, local
from typing import Literal, NamedTuple, TextIO, cast

from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, existing_writer_lock, prepared_replacement, sync_folder, write_bytes_atomic, write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib import after_locks, conf, git_files
from scripts.lib.file_stamps import FileStamp as FileStamp, MISSING_STAMP as MISSING_STAMP
from scripts.lib.file_stamps import file_stamp as file_stamp, read_stamp, stat_stamp as stat_stamp
from scripts.lib.showrunner_state import record_scope, state_root as state_root
from scripts.agents.remote import local_machine
from scripts.production import issues, staff
from scripts.production.development_roles import base_kind
from scripts.production.issues import ALL_FIELDS, Issue, source_paths
from scripts.production.production_doc import (
    Refusal, document_history_file, former_live_documents, legacy_document_path,
    production_backup_checkout, production_field,
)

from scripts.production.production_names import BACKUP_DOCUMENT_DIRECTORY, LIVE_DOCUMENT_SUFFIX, MERGE_CHECKOUT_FIELD


class SubmissionError(ValueError):
    """The request cannot be saved or applied to this item."""


class SubmissionConflict(SubmissionError):
    """The request ID already names different item data."""

    status: Literal[409] = 409


class ListWriteLockBusy(BlockingIOError):
    """The List write lock could not be acquired."""


class QuestionOwnerLockBusy(BlockingIOError):
    """A List writer cannot wait for the question owner."""


class RecordText(NamedTuple):
    fields: dict[str, str]
    body: str


class _ListLocks(local):
    def __init__(self) -> None:
        self.held: set[Path] = set()


_list_locks = _ListLocks()


def holds_list_lock() -> bool:
    """A thread with a destination or List lock must never wait for a question owner."""
    return bool(_list_locks.held)


@contextmanager
def list_destination_lock() -> Generator[None]:
    """Hold the List lock across destination discovery and publication."""
    root = state_root()
    lock = root / ".list-allocation.lock"
    held = _list_locks.held
    if lock in held:
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    with after_locks.lock_scope(), exclusive(lock):
        held.add(lock)
        try:
            yield
        finally:
            held.remove(lock)


def saved_path_exists(path: Path) -> bool:
    """Distinguish an absent path from an unreadable saved entry."""
    try:
        _ = path.lstat()
    except FileNotFoundError:
        # A missing parent link target also makes lstat report ENOENT.
        for parent in path.parents:
            if parent.is_symlink():
                _ = parent.stat()
        return False
    _ = path.stat()
    return True


class RecordKind(StrEnum):
    QUESTION = "question"
    PROPOSAL = "proposal"
    INVESTIGATION = "investigation"

    @property
    def prefix(self) -> str:
        return self.value[0].upper()


def configured_list_producer(settings: conf.ConfigRead, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Read the producer row that page.list.owner names, active or not; give None when no producer row has the ID.

    list_keeper_row raises with the cause.
    """
    try:
        keeper = staff.list_keeper_id(settings)
    except staff.ListKeeperUnset:
        return None
    row = members.by_id(keeper)
    return row if row is not None and row.kind in ("producer", "test_producer") else None


def list_keeper(settings: conf.ConfigRead, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Find the active producer that owns the List."""
    row = configured_list_producer(settings, members)
    if (row is None or row.id not in members.rows_by_id or row.id in members.pending_retire
            or isinstance(row.exited, staff.Exited) or isinstance(row.doc, staff.WrappedDoc)
            or isinstance(row.worktree, staff.RemovedWorktree)):
        return None
    return row


def list_keeper_row(settings: conf.ConfigRead, members: staff.StaffSnapshot,
                    error_type: type[ValueError] = ValueError) -> staff.StaffRow:
    """Give the row of list_keeper; raise error_type with the key, the staff ID, the cause and a check command."""
    row = list_keeper(settings, members)
    if row is None:
        raise error_type(_list_keeper_unavailable(settings, members))
    return row


def _list_keeper_unavailable(settings: conf.ConfigRead, members: staff.StaffSnapshot) -> str:
    """Say why list_keeper gives no row: name the key, the staff ID and the cause."""
    try:
        keeper = staff.list_keeper_id(settings)
    except staff.ListKeeperUnset as error:
        return f"The List producer is unavailable: {error}"
    row = members.by_id(keeper)
    if row is None or row.id not in members.rows_by_id:
        cause = "no staff row has this ID"
    elif row.kind not in ("producer", "test_producer"):
        cause = f"the row is a {row.kind}, not a producer"
    elif row.id in members.pending_retire:
        cause = "the row waits for retirement"
    elif isinstance(row.exited, staff.Exited):
        cause = "the row has an exit record"
    elif isinstance(row.doc, staff.WrappedDoc):
        cause = "the row has a wrapped document"
    elif isinstance(row.worktree, staff.RemovedWorktree):
        cause = "the row has a removed worktree"
    else:
        cause = "the row is active"
    return (f"The List producer is unavailable: {staff.LIST_KEEPER_KEY} is {keeper}, and {cause}. "
            + f"Check the row with: {staff.row_check(keeper)}")


def record_owner(kind: RecordKind, issue: Issue, legacy_owner: str) -> staff.StaffId:
    """Use the recorded owner when the record has one."""
    field = "owner" if kind is RecordKind.INVESTIGATION else "production_id"
    return staff.StaffId(issue.value(field) or legacy_owner)


def in_record_scope(path: Path) -> bool:
    """Resolve links before accepting a store from a document, registry or vault."""
    scope = record_scope()
    return scope is None or path.resolve().is_relative_to(scope)


def _folder_registry(owner: str, kind: str) -> Path:
    return state_root() / "review-folders" / (owner or ".unowned") / (kind + ".json")


def _registered_folders(path: Path, *, review_scan: bool = False) -> tuple[Path, ...]:
    try:
        with review_scan_input(path, enabled=review_scan, missing_ok=True):
            folders = cast(object, json.loads(path.read_text(encoding="utf-8")))
            if review_scan and (not isinstance(folders, list) or not all(
                    isinstance(folder, str) and folder for folder in cast(list[object], folders))):
                raise ValueError("Expected a list of store paths.")
            return tuple(Path(folder) for folder in cast(list[str], folders))
    except FileNotFoundError:
        pass
    return ()


def review_folders(owner: staff.StaffId, kind: str) -> tuple[Path, ...]:
    """Read this owner's recorded native folders."""
    registry = view_store_path(_folder_registry(owner, kind))
    return tuple(view_store_path(path) for path in _registered_folders(registry) if in_record_scope(path))


PROPOSALS_FIELD = "Proposals"


def issues_folder(doc: Path, *, lines: list[str] | None = None) -> Path | None:
    """Return the configured folder, or None when the document has no proposals field."""
    try:
        lines = doc.read_text(encoding="utf-8").splitlines() if lines is None else lines
        field = production_field(lines, PROPOSALS_FIELD)
    except Refusal:
        return None
    except UnicodeError as error:
        raise OSError(f"{doc}: {error}") from error
    folder = Path(field).expanduser()
    if folder.is_absolute():
        return folder if in_record_scope(folder) else None
    try:
        root = git_files.locate(doc.parent).toplevel
    except git_files.NotACheckout:
        root = doc.parent.parent.parent
    except git_files.GitFilesError as error:
        raise OSError(f"{doc}: cannot find the repository: {error}") from error
    return root / folder if in_record_scope(root / folder) else None


def newest_revision[T](build: Callable[[Path, FileStamp], T]) -> Callable[[Path, FileStamp], T]:
    """Keep one result for each path: the result for its last revision read.

    A result keyed by every revision kept each old revision of a changed file, so the console grew (List 2921).
    """
    kept: dict[Path, tuple[FileStamp, T]] = {}
    lock = Lock()

    def read(path: Path, revision: FileStamp) -> T:
        with lock:
            saved = kept.get(path)
        if saved is not None and saved[0] == revision:
            return saved[1]
        result = build(path, revision)
        with lock:
            kept[path] = revision, result
        return result
    return read


class ReviewSourceRevisionChanged(OSError):
    """A prepared source changed before Review could publish it."""


def read_again_after_change[T](read: Callable[[], T]) -> T:
    """Read one more time when a source changes during the read."""
    try:
        return read()
    except ReviewSourceRevisionChanged:
        return read()


class ReviewSourceIndex(StrEnum):
    ABSENT = 'missing, stale or damaged index'


def _review_source_index(path: Path, kind: str) -> Path:
    name = sha256(os.fsencode(path.absolute())).hexdigest()
    return state_root() / 'counts' / kind / (name + '.json')


def load_review_source_index(path: Path, kind: str, revision: FileStamp) -> list[object] | ReviewSourceIndex:
    try:
        data = cast(object, json.loads(_review_source_index(path, kind).read_bytes()))
    except (OSError, ValueError, RecursionError):
        return ReviewSourceIndex.ABSENT
    if not isinstance(data, list):
        return ReviewSourceIndex.ABSENT
    fields = cast(list[object], data)
    if len(fields) != 2 or list(revision) != fields[0] or not isinstance(fields[1], list):
        return ReviewSourceIndex.ABSENT
    return cast(list[object], fields[1])


def save_review_source_index(path: Path, kind: str, revision: FileStamp, rows: Iterable[object]) -> None:
    try:
        if file_stamp(path) == revision:
            write_bytes_atomic(_review_source_index(path, kind), json.dumps((revision, list(rows))).encode(), mode=0o600)
    except OSError:
        # A read-only checkout can still use the index for this read.
        pass


FolderEntries = frozenset[tuple[str, int]]


def folder_entries(path: Path) -> FolderEntries | None:
    """Name each entry of a folder with its inode, or None when it is not a readable folder.

    A file replaced by a rename gets a new inode, so the entries show it.
    """
    try:
        with os.scandir(path) as entries:
            return frozenset((entry.name, entry.inode()) for entry in entries)
    except OSError:
        return None


@dataclass(frozen=True)
class DerivedInput:
    """A read result that a check can confirm after some of its stamped inputs moved."""
    paths: frozenset[Path]
    same: Callable[[frozenset[Path]], bool]


@dataclass(frozen=True)
class SourceChecks:
    """Show that the moved stamps left a read the same, so the reader need not read everything again."""
    entries: Mapping[Path, FolderEntries] = field(default_factory=dict[Path, FolderEntries])
    derived: tuple[DerivedInput, ...] = ()

    def merged(self, other: SourceChecks) -> SourceChecks:
        return SourceChecks({**self.entries, **other.entries}, (*self.derived, *other.derived))

    def same_read(self, moved: Collection[Path]) -> bool:
        """Each moved folder keeps its entries, or each derived result that uses the path stays the same.

        Take the new stamps before this check, so the check sees each change that the stamps show.
        """
        remaining = frozenset(path for path in moved
                              if (entries := self.entries.get(path)) is None or folder_entries(path) != entries)
        if not remaining:
            return True
        uses = [derived for derived in self.derived if not derived.paths.isdisjoint(remaining)]
        if not remaining <= frozenset().union(*(derived.paths for derived in uses)):
            return False
        try:
            return all(derived.same(remaining & derived.paths) for derived in uses)
        except Exception:  # Any failure leaves the full read to decide.
            return False


class DerivedSources(list[Path]):
    """Sources that keep the folder entries and derived results that a reader can check again."""
    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[Path, FolderEntries] = {}
        self.derived: list[DerivedInput] = []

    def note_folder(self, path: Path, stamp: FileStamp) -> None:
        """Keep the entries of a stamped folder. Call it after the stamp and before the read."""
        if stat.S_ISDIR(stamp[0]) and (entries := folder_entries(path)) is not None:
            self.entries[path] = entries

    def derive(self, paths: Iterable[Path], same: Callable[[frozenset[Path]], bool]) -> None:
        self.derived.append(DerivedInput(frozenset(paths), same))

    def checks(self) -> SourceChecks:
        return SourceChecks(dict(self.entries), tuple(self.derived))


class HistoryScope(StrEnum):
    ALL = "--all"
    CHECKOUT = "HEAD"


type _HistoryRefs = HistoryScope | tuple[str, ...]


def _production_refs(doc: Path, sources: list[Path] | None) -> _HistoryRefs:
    """Read the published and merge branches for live plans in the Claude repository."""
    root = Path.home() / ".claude"
    if doc.parent != root / "docs/plans" or not doc.name.endswith(LIVE_DOCUMENT_SUFFIX):
        return HistoryScope.ALL
    try:
        if sources is not None:
            sources.append(doc)
        merge = Path(production_field(doc.read_text(encoding="utf-8").splitlines(), MERGE_CHECKOUT_FIELD))
        if not merge.is_absolute():
            return HistoryScope.ALL
        if sources is not None:
            sources.append(merge / ".git")
        checkout = git_files.at(merge)
        if checkout.common_dir != git_files.at(root).common_dir:
            return HistoryScope.ALL
        if sources is not None:
            sources.append(checkout.git_dir / "HEAD")
        head = git_files.head(checkout)
        if isinstance(head, git_files.OnBranch):
            return ("refs/heads/main", f"refs/heads/{head.name}")
    except (Refusal, OSError, ValueError):
        pass
    return HistoryScope.ALL


@dataclass(frozen=True)
class _FolderHistory:
    query: Path
    environment: tuple[tuple[str, str], ...]
    stamps: dict[Path, FileStamp]
    folders: tuple[Path, ...]
    tips: frozenset[str] | None
    # Read from disk, thus without the stamps of the refs. Only still_true can accept it.
    from_disk: bool = False

    def current(self, sources: list[Path] | None) -> bool:
        """Tell if no source changed. Add the sources, so the caller can see a later change."""
        if self.from_disk or not _stamps_match(self.stamps):
            return False
        if sources is None:
            return True
        sources.extend(self.stamps)
        return _stamps_match(self.stamps)

    def still_true(self, stamps: dict[Path, FileStamp], tips: frozenset[str] | None,
                   repository: Path, relative: str) -> bool:
        """Tell if only refs moved and no added or dropped commit changes the document."""
        if tips is None or self.tips is None:
            return False
        if not all(_is_ref_input(path) or self.stamps.get(path) == stamps.get(path)
                   for path in self.stamps.keys() | stamps.keys()):
            return False
        return _same_document_commits(repository, relative, self.tips, tips)


_history_cache: OrderedDict[tuple[Path, _HistoryRefs], _FolderHistory] = OrderedDict()
_history_lock = Lock()
_INCLUDE_SECTION = re.compile(r"^\[\s*include(?:if)?(?=[.\s\]])", re.IGNORECASE)
_INCLUDE_PATH = re.compile(r"^path\s*=\s*(.*)$", re.IGNORECASE)
_HISTORY_OVERRIDES = ("GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_SHALLOW_FILE",
                      "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def _config_includes(path: Path) -> Iterator[Path]:
    """Track every include, including paths under conditions that currently fail."""
    text = path.read_text(encoding="utf-8-sig", errors="surrogateescape")
    include = False
    for line in text.replace("\\\n", "").split("\n"):
        line = line.strip()
        if line.startswith("["):
            include = _INCLUDE_SECTION.match(line) is not None
            line = line.rpartition("]")[2].lstrip()
        if not include or (match := _INCLUDE_PATH.fullmatch(line)) is None:
            continue
        value = match[1]
        if re.search(r"\\[ntb]", value) or "%(" in value:
            raise ValueError("The Git include path needs Git to expand it.")
        lexer = shlex.shlex(value, posix=True)
        lexer.whitespace = ""
        lexer.whitespace_split = True
        lexer.commenters = "#;"
        location = "".join(lexer).strip()
        if location:
            yield path.parent / Path(location).expanduser()


def _ref_inputs(path: Path, git_dir: Path, common: Path, track: Callable[[Path], FileStamp]) -> None:
    reftable = common / "reftable" / "tables.list"
    if track(reftable) != MISSING_STAMP:
        _ = track(path)
        for name in reftable.read_text(encoding="ascii").splitlines():
            if Path(name).name != name or not name.endswith(".ref"):
                raise ValueError("Invalid Git reference table name.")
            _ = track(reftable.with_name(name))
        return
    seen: set[Path] = set()
    while path not in seen:
        seen.add(path)
        if track(path) == MISSING_STAMP:
            _ = track(common / "packed-refs")
            return
        text = path.read_text(encoding="utf-8").strip()
        if not text.startswith("ref: "):
            return
        ref = text.removeprefix("ref: ")
        if not ref.startswith("refs/") or ".." in Path(ref).parts:
            raise ValueError("Invalid Git symbolic ref.")
        base = git_dir if ref.startswith(("refs/bisect/", "refs/worktree/", "refs/rewritten/")) else common
        path = base / ref
    raise ValueError("The Git symbolic ref has a cycle.")


def _track_tree(path: Path, track: Callable[[Path], FileStamp]) -> None:
    if not stat.S_ISDIR(track(path)[0]):
        return
    if path.is_symlink():
        raise ValueError("Git must read the linked ref directory.")
    for child in path.iterdir():
        if not child.name.endswith(".lock"):
            _track_tree(child, track)


def _git_program() -> str:
    """Return the real path of the Git program that PATH selects, or no text."""
    return os.path.realpath(program) if (program := shutil.which("git")) else ""


def _history_inputs(root: Path, doc: Path, sources: list[Path] | None,
                    history_scope: _HistoryRefs) -> dict[Path, FileStamp]:
    stamps: dict[Path, FileStamp] = {}

    def track(path: Path) -> FileStamp:
        if path not in stamps:
            if sources is not None:
                sources.append(path)
            stamps[path] = file_stamp(path)
        return stamps[path]

    def track_link(path: Path) -> None:
        _ = track(path)

    # A new nested checkout changes the repository that Git finds.
    for parent in doc.parents:
        _ = track(parent / ".gitattributes")
        if parent == root:
            break
        _ = track(parent / ".git")
    marker = root / ".git"
    if marker.exists():
        if not marker.is_dir() or marker.is_symlink():
            _ = track(marker)
        checkout = git_files.at(root, on_link=track_link)
        git_dir, common = checkout.git_dir, checkout.common_dir
        _ = track(git_dir / "commondir")
        if git_files.at(root) != checkout:
            raise ValueError("The Git directory changed during the read.")
    else:
        _ = track(marker)
        git_dir = common = root
    for name in ("shallow", "info/grafts", "info/attributes"):
        _ = track(common / name)

    if history_scope is HistoryScope.CHECKOUT:
        _ref_inputs(git_dir / "HEAD", git_dir, common, track)
    elif isinstance(history_scope, tuple):
        for ref in history_scope:
            _ref_inputs(common / ref, git_dir, common, track)
        _track_tree(common / "refs/replace", track)
    else:
        _ = track(common / "packed-refs")
        worktrees = common / "worktrees"
        directories = {common, git_dir}
        if stat.S_ISDIR(track(worktrees)[0]):
            directories.update(path for path in worktrees.iterdir() if path.is_dir())
        for directory in directories:
            for name in ("HEAD", "gitdir"):
                _ = track(directory / name)
            for name in ("refs", "reftable"):
                _track_tree(directory / name, track)

    global_config = os.environ.get("GIT_CONFIG_GLOBAL")
    system_config = os.environ.get("GIT_CONFIG_SYSTEM")
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    configs = [common / "config", git_dir / "config.worktree"]
    configs.extend([doc.parent / global_config] if global_config else
                   [doc.parent / xdg_config / "git/config", Path.home() / ".gitconfig"])
    if system_config:
        configs.append(doc.parent / system_config)
    else:
        configs.append(Path("/etc/gitconfig"))
        if program := _git_program():
            configs.append(Path(program).parent.parent / "etc/gitconfig")
    seen: set[Path] = set()
    while configs:
        config = Path(os.path.abspath(configs.pop()))
        if config in seen:
            continue
        seen.add(config)
        if stat.S_ISREG(track(config)[0]):
            configs.extend(_config_includes(config))
    return stamps


def _stamps_match(stamps: Mapping[Path, FileStamp]) -> bool:
    try:
        return all(file_stamp(path) == stamp for path, stamp in stamps.items())
    except OSError:
        return False


def _read_folder_history(doc: Path, *, review_scan: bool, history_scope: _HistoryRefs) -> tuple[Path, ...] | None:
    return _read_folder_log(doc.parent, doc.name, doc, review_scan=review_scan, history_scope=history_scope)


class GitHistoryUnreadable(OSError):
    """Git cannot read the history of a document. The fault belongs to the repository, not the document."""
    def __init__(self, doc: Path, repository: Path, detail: str) -> None:
        super().__init__(f"Cannot read folder history for {doc}: {detail}")
        self.repository: Path = repository
        self.detail: str = detail


_BAD_REF = re.compile(r"^fatal: bad object (refs/\S+)$", re.MULTILINE)


def _git_timeout() -> int:
    """Read the time limit for one Git history command. A fixture without the key uses the repository value."""
    return conf.read_or_repository("production", missing_keys_from_repository=True).whole("record_store.git_timeout_seconds")


def _read_folder_log(repository: Path, relative: str, doc: Path, *, review_scan: bool,
                     history_scope: _HistoryRefs) -> tuple[Path, ...] | None:
    git_options = ["--no-replace-objects"] if history_scope is HistoryScope.CHECKOUT else []
    excluded: list[str] = []
    with review_scan_input(repository, enabled=review_scan):
        while True:
            if isinstance(history_scope, tuple):
                revision = list(history_scope)
            elif history_scope is HistoryScope.CHECKOUT:
                revision = ["--ignore-missing", "HEAD"]
            else:
                revision = [*(f"--exclude={ref}" for ref in excluded), "--all"]
            try:
                result = subprocess.run(["git", "-C", str(repository), "--literal-pathspecs",
                                         *git_options, "log", *revision, "--follow", "--format=", "--no-ext-diff",
                                         "--no-textconv", "-p", "--", relative], capture_output=True, text=True, timeout=_git_timeout())
            except (OSError, subprocess.TimeoutExpired) as error:
                raise GitHistoryUnreadable(doc, repository, str(error)) from error
            if result.returncode == 0:
                break
            if "not a git repository" in result.stderr:
                return None
            # A ref to a missing object, as in a Git cleanup, has no history to read, so the read skips it.
            bad = _BAD_REF.search(result.stderr)
            if history_scope is not HistoryScope.ALL or bad is None or bad[1] in excluded:
                raise GitHistoryUnreadable(doc, repository, result.stderr.strip())
            excluded.append(bad[1])
    prefix = f"- **{PROPOSALS_FIELD}:**"
    folders: list[Path] = []
    with review_scan_input(doc, enabled=review_scan):
        for line in result.stdout.split("\n"):
            if line.startswith(("+" + prefix, "-" + prefix)):
                if (folder := issues_folder(doc, lines=[line[1:]])) is not None:
                    folders.append(folder)
    return tuple(folders)


def _ref_tips(repository: Path, history_scope: _HistoryRefs) -> frozenset[str] | None:
    """Return the starting commits for the same refs as the log."""
    refs = history_scope if isinstance(history_scope, tuple) else (history_scope.value,)
    result = subprocess.run(["git", "-C", str(repository), "rev-list", "--no-walk", *refs],
                            capture_output=True, text=True, timeout=_git_timeout())
    return frozenset(result.stdout.split()) if result.returncode == 0 else None


def _touching_commits(repository: Path, relative: str, include: Iterable[str], exclude: Iterable[str]) -> bool:
    """Tell if a commit reachable from `include` and not from `exclude` changes the document.

    A merge commit does not count, because the log shows no diff for it.
    """
    revisions = "".join(f"{tip}\n" for tip in include) + "".join(f"^{tip}\n" for tip in exclude)
    result = subprocess.run(["git", "-C", str(repository), "--literal-pathspecs", "rev-list", "--max-count=1",
                             "--full-history", "--no-merges", "--stdin", "--", relative], input=revisions, capture_output=True, text=True, timeout=_git_timeout())
    if result.returncode != 0:
        raise OSError(f"Cannot compare Git refs: {result.stderr.strip()}")
    return bool(result.stdout.strip())


def _same_document_commits(repository: Path, relative: str, before: frozenset[str], after: frozenset[str]) -> bool:
    """Tell if both sets of ref tips reach the same changes to the document. An unclear result is False."""
    try:
        return before == after or not (_touching_commits(repository, relative, after, before)
                                       or _touching_commits(repository, relative, before, after))
    except (OSError, subprocess.TimeoutExpired):
        return False


def _is_ref_input(path: Path) -> bool:
    """Tell if a change of this path shows in the ref tips. A replacement changes commits and not the tips."""
    if "/refs/replace/" in f"{path}/":
        return False
    if path.name == "gitdir" and path.parent.parent.name == "worktrees":
        return True
    return path.name in ("HEAD", "packed-refs", "worktrees") or not {"refs", "reftable"}.isdisjoint(path.parts)


def _history_tips(sources: list[Path] | None, repository: Path, history_scope: _HistoryRefs,
                  *, cache: bool = False) -> frozenset[str] | None:
    if history_scope is HistoryScope.CHECKOUT or not (cache or isinstance(sources, DerivedSources)):
        return None
    try:
        return _ref_tips(repository, history_scope)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _derive_history(sources: list[Path] | None, paths: Iterable[Path], folders: tuple[Path, ...] | None,
                    tips: frozenset[str] | None, repository: Path, relative: str,
                    read: Callable[[], tuple[Path, ...] | None], history_scope: _HistoryRefs) -> None:
    """Keep a check that a moved Git input left the folder history the same."""
    if not isinstance(sources, DerivedSources):
        return

    def same(moved: frozenset[Path]) -> bool:
        # A ref move adds or drops commits; commits that do not change the document leave its log the same.
        if tips is not None and all(_is_ref_input(path) for path in moved):
            now = _ref_tips(repository, history_scope)
            if now is not None and _same_document_commits(repository, relative, tips, now):
                return True
        return read() == folders

    sources.derive(paths, same)


def _history_again(doc: Path, review_scan: bool, history_scope: _HistoryRefs) -> tuple[Path, ...]:
    return tuple(historical_issue_folders(doc, review_scan=review_scan, history_scope=history_scope))


def _history_limit() -> int | None:
    try:
        return conf.read("production").whole("record_store.history_cache_entries")
    except conf.Unusable:
        return None


# A log does not read these variables. They can differ between sessions.
_GIT_TOOL_VARIABLES = ("GIT_EDITOR", "GIT_PAGER", "GIT_SEQUENCE_EDITOR")


def _git_environment() -> tuple[tuple[str, str], ...]:
    """Return the Git program and the variables that can change the result of a Git history command.

    PATH counts only through the program that it selects, so sessions with another PATH share a history.
    """
    variables = sorted((key, value) for key, value in os.environ.items()
                       if (key.startswith("GIT_") or key in ("HOME", "XDG_CONFIG_HOME")) and key not in _GIT_TOOL_VARIABLES)
    return ("git", _git_program()), *variables


# Change this version when the form of the file changes, or when the same log gives other folders.
_SAVED_HISTORY_VERSION = 1
_COMMIT_ID = re.compile(r"[0-9a-f]{40,64}")


def _history_file(key: tuple[Path, _HistoryRefs], query: Path, environment: tuple[tuple[str, str], ...]) -> Path:
    """Name the file of one question. The name holds only a digest, because the environment can hold a secret."""
    question = sha256(repr((key, query, environment)).encode()).hexdigest()
    return state_root() / "counts" / "folder-history" / f"{question}.json"


def _saved_texts(value: object) -> list[str]:
    """Read a list of text from decoded JSON. A value of a different form raises ValueError."""
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in cast(list[object], value)):
        raise ValueError("The saved history needs a list of text.")
    return cast(list[str], value)


def _load_history(key: tuple[Path, _HistoryRefs], query: Path,
                  environment: tuple[tuple[str, str], ...]) -> _FolderHistory | None:
    """Read the history that an earlier process saved. A missing, damaged or old file gives None."""
    try:
        saved = cast(dict[str, object], json.loads(_history_file(key, query, environment).read_text(encoding="utf-8")))
        stamps = {Path(path): read_stamp(stamp) for path, stamp in cast(dict[str, object], saved["stamps"]).items()}
        folders = tuple(map(Path, _saved_texts(saved["folders"])))
        tips = frozenset(_saved_texts(saved["tips"]))
        if (saved["version"] != _SAVED_HISTORY_VERSION or not all(folder.is_absolute() for folder in folders)
                or not tips or not all(map(_COMMIT_ID.fullmatch, tips))):
            return None
        return _FolderHistory(query, environment, stamps, folders, tips, from_disk=True)
    except (OSError, AttributeError, KeyError, RecursionError, TypeError, ValueError):
        return None


def _save_history(key: tuple[Path, _HistoryRefs], history: _FolderHistory, tips: frozenset[str], limit: int) -> None:
    """Save a history for the next process. Remove the oldest files above the limit."""
    path = _history_file(key, history.query, history.environment)
    saved = {"version": _SAVED_HISTORY_VERSION,
             "stamps": {str(source): stamp for source, stamp in history.stamps.items() if not _is_ref_input(source)},
             "folders": list(map(str, history.folders)), "tips": sorted(tips)}
    try:
        write_text_atomic(path, json.dumps(saved) + "\n", new_file_mode=0o600)
        files = sorted(path.parent.glob("*.json"), key=lambda file: file.stat().st_mtime_ns, reverse=True)
        for old in files[limit:]:
            old.unlink(missing_ok=True)
    except OSError:
        return  # The next process asks Git.


def _kept_history(key: tuple[Path, _HistoryRefs], query: Path, environment: tuple[tuple[str, str], ...],
                  limit: int | None) -> _FolderHistory | None:
    """Return the history of the same question from memory or disk. The caller checks that its sources did not change."""
    if limit is None:
        return None
    with _history_lock:
        kept = _history_cache.get(key)
        if kept is not None:
            _history_cache.move_to_end(key)
        while len(_history_cache) > limit:
            _ = _history_cache.popitem(last=False)
    if kept is not None and kept.query == query and kept.environment == environment:
        return kept
    return _load_history(key, query, environment) if limit else None


def _keep_history(key: tuple[Path, _HistoryRefs], history: _FolderHistory, limit: int | None,
                  *, log_read: bool) -> None:
    """Keep a history whose sources stayed the same during the read. Remove the oldest one above the limit.

    Save it only after a log read: the check of later commits also works with old ref tips.
    """
    if limit is None or not _stamps_match(history.stamps):
        return
    with _history_lock:
        _history_cache[key] = history
        _history_cache.move_to_end(key)
        if len(_history_cache) > limit:
            _ = _history_cache.popitem(last=False)
    if limit and log_read and history.tips:
        _save_history(key, history, history.tips, limit)


def historical_issue_folders(doc: Path, *, sources: list[Path] | None = None,
                             review_scan: bool = False, history_scope: _HistoryRefs = HistoryScope.ALL) -> Iterator[Path]:
    """Reuse successful Git history until a repository input changes."""
    if history_scope is HistoryScope.ALL and not os.environ.get("GIT_DIR"):
        history_scope = _production_refs(doc, sources)
    doc = legacy_document_path(doc)
    if os.environ.get("GIT_DIR"):
        if sources is not None:
            raise OSError(f"Cannot track a Git directory override for {doc}.")
        yield from _read_folder_history(doc, review_scan=review_scan, history_scope=history_scope) or ()
        return
    history_limit = _history_limit()
    with review_scan_input(doc, enabled=review_scan):
        resolved = doc.parent.resolve() / doc.name
    query = doc.absolute()
    key = (resolved, history_scope)
    environment = _git_environment()
    cached = _kept_history(key, query, environment, history_limit)
    if cached is not None and cached.current(sources):
        _derive_history(sources, cached.stamps, cached.folders, cached.tips,
                        doc.parent, doc.name, lambda: _history_again(doc, review_scan, history_scope), history_scope)
        yield from cached.folders
        return

    with review_scan_input(resolved.parent, enabled=review_scan):
        root = None
        for folder in resolved.parents:
            marker = folder / ".git"
            if sources is not None and history_scope is HistoryScope.CHECKOUT and not marker.is_dir():
                sources.append(marker)
            if marker.exists() or (folder / "HEAD").is_file() and (folder / "objects").is_dir():
                root = folder
                break
        if root is None or root.name == ".git" and (root / "objects").is_dir():
            return
    stamps: dict[Path, FileStamp] = {}
    command_includes = any(key.startswith("GIT_CONFIG_KEY_") and value.lower().startswith(("include.", "includeif."))
                           or key == "GIT_CONFIG_PARAMETERS" and re.search(r"\binclude(?:if)?\.", value, re.IGNORECASE)
                           for key, value in environment)
    if not command_includes and not any(os.environ.get(name) for name in _HISTORY_OVERRIDES):
        try:
            stamps = _history_inputs(root, resolved, sources, history_scope)
        except (OSError, RuntimeError, ValueError) as error:
            if sources is not None:
                raise OSError(f"Cannot track Git history for {doc}: {error}") from error
            # Git still reports the original result or error when metadata cannot be stamped.
            pass
    elif sources is not None:
        raise OSError(f"Cannot track Git history with overrides for {doc}.")
    # Read the ref tips before the log, so a ref that moves during the log reads as a change.
    tips = _history_tips(sources, doc.parent, history_scope, cache=bool(history_limit and stamps))
    # The log reads the full history, so a busy machine can stop it at the time limit. Most ref moves need no log.
    reused = cached if cached is not None and stamps and cached.still_true(stamps, tips, doc.parent, doc.name) else None
    folders = (reused.folders if reused is not None else
               _read_folder_history(doc, review_scan=review_scan, history_scope=history_scope))
    if folders is None:
        return
    if stamps:
        _derive_history(sources, stamps, folders, tips, doc.parent, doc.name,
                        lambda: _history_again(doc, review_scan, history_scope), history_scope)
        _keep_history(key, _FolderHistory(query, environment, stamps, folders, tips), history_limit,
                      log_read=reused is None)
    yield from folders


_skipped_production_backups: ContextVar[set[Path]] = ContextVar("_skipped_production_backups")


@contextmanager
def collect_skipped_production_backups() -> Generator[set[Path]]:
    """Collect backup paths that Git did not recognize during this scan."""
    paths: set[Path] = set()
    scope = _skipped_production_backups.set(paths)
    try:
        yield paths
    finally:
        _skipped_production_backups.reset(scope)


def _backup_issue_folders(owner: staff.StaffId, doc: Path, sources: list[Path] | None, *,
                          review_scan: bool = False, history_scope: HistoryScope) -> tuple[Path, ...]:
    backup = production_backup_checkout(owner)
    if sources is not None and (history_scope is HistoryScope.ALL or not (backup / ".git").is_dir()):
        sources.append(backup / ".git")
    relative = (Path(BACKUP_DOCUMENT_DIRECTORY) / doc.name).as_posix()
    with review_scan_input(backup, enabled=review_scan):
        if not backup.is_dir():
            return ()
        def read_again() -> tuple[Path, ...] | None:
            return _read_folder_log(backup, relative, doc, review_scan=review_scan, history_scope=history_scope)

        key, query, environment = (backup / relative, history_scope), doc.absolute(), _git_environment()
        limit = None if os.environ.get("GIT_DIR") else _history_limit()
        try:
            cached = _kept_history(key, query, environment, limit)
            if cached is not None and cached.current(sources):
                _derive_history(sources, (backup / ".git", *cached.stamps), cached.folders, cached.tips,
                                backup, relative, read_again, history_scope)
                return cached.folders
            stamps: dict[Path, FileStamp] = {}
            if sources is not None:
                stamps = _history_inputs(backup, backup / relative, sources, history_scope)
            tips = _history_tips(sources, backup, history_scope, cache=bool(limit and stamps))
            # Most backup commits do not change this document, so the log is not necessary for them.
            reused = cached if cached is not None and stamps and cached.still_true(stamps, tips, backup, relative) else None
            folders = reused.folders if reused is not None else read_again()
            _derive_history(sources, (backup / ".git", *stamps), folders, tips, backup, relative,
                            read_again, history_scope)
            if folders is None:
                skipped = _skipped_production_backups.get(None)
                if skipped is not None:
                    skipped.add(backup)
                return ()
            if stamps:
                _keep_history(key, _FolderHistory(query, environment, stamps, folders, tips), limit,
                              log_read=reused is None)
            return folders
        except (git_files.GitFilesError, ValueError) as error:
            raise OSError(f"{doc}: cannot find backup history: {error}") from error


def _document_rename_paths(document: Path, owner: staff.StaffId, sources: list[Path] | None, *,
                           review_scan: bool) -> tuple[Path, ...]:
    with review_scan_input(document, enabled=review_scan):
        try:
            checkout = git_files.locate(document.parent)
        except git_files.NotACheckout:
            return ()
        history = document_history_file(checkout, owner)
    if sources is not None:
        dot_git = checkout.toplevel / ".git"
        # Only the kind of a .git entry is read. A .git folder changes often, so its parent shows a swap.
        sources.extend((checkout.toplevel if dot_git.is_dir() else dot_git, history))
    with review_scan_input(history, enabled=review_scan):
        return former_live_documents(history)


def known_folders(kind: RecordKind, owner: staff.StaffId, current: Iterable[Path] = (),
                  *, document: Path | None = None, strict: bool = False,
                  include_history: bool = True, require_document: bool = True,
                  require_existing_document: bool = False, sources: list[Path] | None = None,
                  review_scan: bool = False, history_scope: HistoryScope = HistoryScope.ALL) -> tuple[Path, ...]:
    """Return current and former store roots. Use stored_paths to include their archives."""
    configured_roots = tuple(current)
    roots = list(configured_roots)
    registry = view_store_path(_folder_registry(owner, kind))
    if sources is not None:
        sources.append(registry)
    try:
        roots.extend(_registered_folders(registry, review_scan=review_scan))
    except (OSError, ValueError):
        if strict or review_scan:
            raise
    if kind is RecordKind.QUESTION and owner:
        roots.append(default_question_folder(owner))
    if kind is RecordKind.INVESTIGATION and owner:
        roots.append(state_root() / owner / "investigations")
    if document is not None and kind is not RecordKind.INVESTIGATION and in_record_scope(document):
        if sources is not None:
            sources.append(document)
        require_existing = strict and require_existing_document
        try:
            with review_scan_input(document.parent, enabled=review_scan):
                read_document = require_existing or document.parent.is_dir()
        except OSError:
            if review_scan or strict and require_document:
                raise
            read_document = False
        if read_document:
            if not configured_roots or kind is RecordKind.PROPOSAL or not require_document:
                try:
                    with review_scan_input(document, enabled=review_scan, missing_ok=not require_existing):
                        if (configured := issues_folder(document)) is not None:
                            roots.append(configured)
                except FileNotFoundError:
                    if require_existing:
                        raise
                except OSError:
                    if review_scan or strict and require_document:
                        raise
            if include_history:
                try:
                    history = _document_rename_paths(document, owner, sources, review_scan=review_scan) if owner else ()
                    if history and document in history:
                        roots.extend(historical_issue_folders(history[0], sources=sources, review_scan=review_scan,
                                                              history_scope=history_scope))
                        for path in history:
                            roots.extend(_backup_issue_folders(owner, path, sources, review_scan=review_scan,
                                                              history_scope=history_scope))
                    else:
                        roots.extend(historical_issue_folders(document, sources=sources, review_scan=review_scan,
                                                              history_scope=history_scope))
                        if owner and legacy_document_path(document) != document:
                            roots.extend(_backup_issue_folders(owner, document, sources, review_scan=review_scan,
                                                              history_scope=history_scope))
                except (OSError, UnicodeError, git_files.MissingReferencedGitDirectory):
                    if review_scan or strict and require_document:
                        raise
    resolved: dict[Path, None] = {}
    scope = record_scope()
    for path in roots:
        if sources is not None:
            sources.append(path)
        try:
            with review_scan_input(path, enabled=review_scan):
                target = path.resolve()
                if scope is None or target.is_relative_to(scope):
                    resolved[view_store_path(target)] = None
        except (OSError, RuntimeError):
            if strict or review_scan:
                raise
    return tuple(resolved)


def default_question_folder(owner: staff.StaffId) -> Path:
    return state_root() / owner / "questions"


def _strict_paths(folder: Path, *, recursive: bool) -> Iterator[Path]:
    try:
        paths = list(folder.iterdir())
    except FileNotFoundError:
        return
    for path in paths:
        if not recursive and path.suffix != ".md":
            continue
        mode = path.stat().st_mode
        if stat.S_ISDIR(mode) and recursive and not path.is_symlink():
            yield from _strict_paths(path, recursive=True)
        elif stat.S_ISREG(mode) and path.suffix == ".md":
            yield path


def archive_folders(folders: Iterable[Path]) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(archive for folder in folders
                               for archive in (folder / "archive", live_list_folder(folder.parent) / "archive")))


def stored_paths(folders: Iterable[Path], *, strict: bool = False,
                 sources: list[Path] | None = None) -> Iterator[Path]:
    """Find records in each named folder and its archives."""
    roots = tuple(dict.fromkeys(folders))
    archives = archive_folders(roots)
    if sources is not None:
        sources.extend((*roots, *archives))
    seen: set[Path] = set()
    for folder, recursive in chain(((root, False) for root in roots), ((archive, True) for archive in archives)):
        if not in_record_scope(folder):
            continue
        try:
            paths = _strict_paths(folder, recursive=recursive) if strict else folder.glob("**/*.md" if recursive else "*.md")
            for path in paths:
                if path in seen:
                    continue
                if not strict:
                    try:
                        if not path.is_file():
                            continue
                    except OSError:
                        continue
                seen.add(path)
                yield path
        except OSError:
            if strict:
                raise


def _configured_vault(stem: str, key: str) -> Iterator[Path]:
    path = conf.path(stem)
    with review_scan_input(path):
        settings = conf.read(stem)
        if not isinstance(settings.settings, dict):
            if not settings.settings.missing or not _review_input_absent(path):
                raise OSError("Cannot read the vault configuration.")
            if not settings.repository_allowed:
                return
        value = settings.text(key, recover_invalid=False)
        if not value:
            raise ValueError("Expected a vault path.")
        vault = Path(value).expanduser()
    target = _resolve_review_root(vault)
    scope = record_scope()
    if scope is None or target.is_relative_to(scope):
        yield target


@dataclass(frozen=True)
class ReviewScanFolder:
    path: Path
    recursive: bool


class ReviewScanRefusal(OSError):
    """A discovery input that the reply proof move cannot read."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{str(path)!r}: Cannot read the Review discovery input.")


def _review_input_absent(path: Path) -> bool:
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


@contextmanager
def review_scan_input(path: Path, *, enabled: bool = True, missing_ok: bool = False) -> Generator[None]:
    """Refuse a failed discovery read and omit the data from its error."""
    try:
        yield
    except ReviewScanRefusal:
        raise
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        if not enabled:
            raise
        if missing_ok and isinstance(error, (FileNotFoundError, staff.StaffAbsent)) and _review_input_absent(path):
            return
        refused = error.path if isinstance(error, git_files.UnreadableGitFiles) else path
        raise ReviewScanRefusal(refused) from None


def _resolve_review_root(path: Path) -> Path:
    with review_scan_input(path):
        return path.expanduser().resolve()


def _review_scan_entries(folder: Path) -> tuple[os.DirEntry[str], ...]:
    with os.scandir(folder) as stream:
        return tuple(stream)


def configured_review_vaults() -> tuple[Path, ...]:
    return (*_configured_vault("staff", "producer_folder_root"), *_configured_vault("issue_score", "vault_root"))


def local_review_staff() -> staff.StaffSnapshot:
    """Read the local staff record for Review discovery."""
    members = staff.StaffSnapshot(())
    if not in_record_scope(staff.record_path()):
        return members
    with review_scan_input(staff.record_path(), missing_ok=True):
        members = staff.local_snapshot()
    return members


def _local_document_store_folders() -> Iterator[Path]:
    """Find current and former stores for local production documents."""
    for row in local_review_staff().rows:
        if (document := local_document(row)) is not None:
            yield from known_folders(RecordKind.QUESTION, row.id, document=document, review_scan=True)


def local_review_paths(extra_roots: Iterable[Path] = ()) -> Iterator[Path]:
    """Scan vaults and native, registered, declared, or explicit stores."""
    vaults = configured_review_vaults()
    state = state_root()
    native = owner_state_paths(state, "questions", "investigations", "proposals", review_scan=True)
    archives = owner_state_paths(state, "archive", review_scan=True)
    registrations = owner_state_paths(state / "review-folders", *(kind.value + ".json" for kind in RecordKind),
                                      review_scan=True)
    registered = (folder for registration in registrations for folder in _registered_folders(registration, review_scan=True))
    stores = tuple(dict.fromkeys(_resolve_review_root(path) for path in
                                 chain(native, registered, _local_document_store_folders(), extra_roots)))
    pending = [
        *(ReviewScanFolder(path, False) for path in stores),
        *(ReviewScanFolder(path, True) for path in (*archive_folders(stores), *map(_resolve_review_root, archives))),
        *(ReviewScanFolder(path, True) for path in vaults),
    ]
    visited: set[ReviewScanFolder] = set()
    notes: set[Path] = set()
    while pending:
        folder = pending.pop()
        if folder in visited or not in_record_scope(folder.path):
            continue
        visited.add(folder)
        entries: tuple[os.DirEntry[str], ...] = ()
        with review_scan_input(folder.path, missing_ok=True):
            entries = _review_scan_entries(folder.path)
        for entry in entries:
            try:
                if folder.recursive and entry.name != ".git" and entry.is_dir(follow_symlinks=False):
                    pending.append(ReviewScanFolder(Path(entry.path), True))
                    continue
                if not entry.name.endswith(".md") or not entry.is_file(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                raise ReviewScanRefusal(Path(entry.path)) from None
            path = Path(entry.path)
            if path not in notes:
                notes.add(path)
                yield path


@dataclass(frozen=True)
class VanishedReviewNote:
    """A writer removed the note before the migration could read it."""


def read_note_for_proof_move(path: Path) -> str | VanishedReviewNote:
    try:
        return path.read_text(encoding="utf-8", newline="")
    except FileNotFoundError:
        return VanishedReviewNote()


@dataclass(frozen=True)
class _SavedHeader:
    stamp: FileStamp
    # True when the whole file was read and decoded, as a strict read requires.
    whole_file: bool
    closing: bool
    fields: dict[str, list[str]]


@dataclass
class _HeaderCache:
    entries: dict[str, _SavedHeader]
    changed: bool = False

    def saved(self, path: Path, whole_file: bool) -> tuple[FileStamp, _SavedHeader | None]:
        try:
            stamp = file_stamp(path)
        except OSError:
            # The read below reports the error as an uncached read does.
            return MISSING_STAMP, None
        entry = self.entries.get(str(path))
        if entry is None or entry.stamp != stamp or whole_file and not entry.whole_file:
            return stamp, None
        return stamp, entry

    def remember(self, path: Path, entry: _SavedHeader) -> None:
        if entry.stamp != MISSING_STAMP:
            self.entries[str(path)] = entry
            self.changed = True


_header_cache: ContextVar[_HeaderCache | None] = ContextVar("_header_cache", default=None)
_HEADER_CACHE_VERSION = 1


def _header_file() -> Path:
    return state_root() / "counts" / "record-headers.json"


def _decoded_saved_header(value: object) -> _SavedHeader | None:
    if not isinstance(value, list) or len(parts := cast(list[object], value)) != 4:
        return None
    stamp, whole_file, closing, fields = parts
    if not isinstance(whole_file, bool) or not isinstance(closing, bool) or not isinstance(fields, dict):
        return None
    try:
        revision = read_stamp(stamp)
    except ValueError:
        return None
    decoded: dict[str, list[str]] = {}
    for key, values in cast(dict[str, object], fields).items():
        if not isinstance(values, list):
            return None
        texts = [text for text in cast(list[object], values) if isinstance(text, str)]
        if len(texts) != len(cast(list[object], values)):
            return None
        decoded[key] = texts
    return _SavedHeader(revision, whole_file, closing, decoded)


def _load_headers() -> dict[str, _SavedHeader]:
    try:
        value = cast(object, json.loads(_header_file().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    saved = cast(dict[str, object], value) if isinstance(value, dict) else {}
    entries = saved.get("entries")
    if saved.get("version") != _HEADER_CACHE_VERSION or not isinstance(entries, dict):
        return {}
    return {path: header for path, entry in cast(dict[str, object], entries).items()
            if (header := _decoded_saved_header(entry)) is not None}


def _save_headers(entries: dict[str, _SavedHeader]) -> None:
    # Concurrent renders can each write; the last complete file wins, and a lost entry is read again later.
    text = json.dumps({"version": _HEADER_CACHE_VERSION,
                       "entries": {path: [list(entry.stamp), entry.whole_file, entry.closing, entry.fields]
                                   for path, entry in entries.items()}}, ensure_ascii=False)
    path = _header_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, text + "\n")
    except OSError:
        return


@contextmanager
def shared_record_headers() -> Generator[None]:
    """Reuse decoded record headers while each file keeps its stamp (List 391).

    The status line reads about 2,300 proposal and question headers in each render. The saved headers live
    in the counts folder; a header is read again when its file stamp changes.
    """
    cache = _HeaderCache(_load_headers())
    token = _header_cache.set(cache)
    try:
        yield
    finally:
        _header_cache.reset(token)
        if cache.changed:
            _save_headers(cache.entries)


class LiveList(StrEnum):
    CURRENT = "live"


class ListView(NamedTuple):
    backup: Path | LiveList = LiveList.CURRENT
    # A server can miss the entire stop between two reads.
    released: Path | LiveList = LiveList.CURRENT


_list_views: dict[object, Callable[[], ListView]] = {}


def show_lists_from(view: Callable[[], ListView]) -> Callable[[], None]:
    """Install the page reader until its server closes."""
    owner = object()
    _list_views[owner] = view

    def remove() -> None:
        _ = _list_views.pop(owner, None)

    return remove


def list_view() -> ListView:
    memo = _folder_memo.get()
    if memo is not None:
        return memo.view
    return current_list_view()


def page_view_installed() -> bool:
    return bool(_list_views)


def current_list_view() -> ListView:
    """Read the state even when a render already selected its folders."""
    return next(reversed(_list_views.values()), ListView)()


def stable_list_read[T](read: Callable[[], T]) -> T:
    """Discard a result or error if the stop changed the view during the read."""
    while True:
        view = current_list_view()
        token = _folder_memo.set(_FolderMemo(state_root(), view, {}, {}))
        try:
            result = read()
        except Exception:
            if view == current_list_view():
                raise
        else:
            if view == current_list_view():
                return result
        finally:
            _folder_memo.reset(token)


def list_root() -> Path:
    backup = list_view().backup
    if isinstance(backup, Path):
        return backup
    memo = _folder_memo.get()
    return state_root() if memo is None else memo.root


_item_writes = 0
_item_writes_lock = Lock()


def count_item_write() -> None:
    """Tell each open read of the List that this process changed the file of an item."""
    global _item_writes
    with _item_writes_lock:
        _item_writes += 1


def item_writes() -> int:
    """Count the List items that this process wrote. A different count makes an earlier read of the List old."""
    return _item_writes


def view_store_path(path: Path) -> Path:
    """Map native Review folders to the copy. External document folders stay in place."""
    backup = list_view().backup
    if isinstance(backup, Path) and path.is_relative_to(root := state_root()):
        parts = path.relative_to(root).parts
        if parts and (parts[0] in ("review-folders", "review-later.json", "review-reply-proofs") or
                      len(parts) > 1 and parts[1] in ("questions", "investigations", "proposals")):
            return backup.joinpath(*parts)
    return path


def live_list_folder(folder: Path) -> Path:
    """Keep indexes and locks beside the live records."""
    backup = list_view().backup
    if isinstance(backup, Path) and folder.is_relative_to(backup):
        return state_root() / folder.relative_to(backup)
    return folder


@dataclass(frozen=True)
class _FolderMemo:
    root: Path
    view: ListView
    folders: dict[tuple[str, str], Path]
    identities: dict[Path, Path]


_folder_memo: ContextVar[_FolderMemo | None] = ContextVar("_folder_memo", default=None)


@contextmanager
def shared_record_folders() -> Generator[None]:
    """Read the state root and each record folder once in the scope (List 713).

    The Studio page asks for List folders about 4,300 times in each render. A staff move shows on the next render.
    """
    token = _folder_memo.set(_FolderMemo(state_root(), list_view(), {}, {}))
    try:
        yield
    finally:
        _folder_memo.reset(token)


def folder_identity(folder: Path) -> Path:
    """Return the folder with its links resolved, once for each folder in a shared scope."""
    memo = _folder_memo.get()
    if memo is None:
        return folder.resolve()
    if (identity := memo.identities.get(folder)) is None:
        identity = memo.identities[folder] = folder.resolve()
    return identity


def _selected_fields(fields: dict[str, list[str]], keys: frozenset[str]) -> dict[str, list[str]]:
    """Copy the fields, so that a caller that changes its result does not change the saved header."""
    return {key: list(values) for key, values in fields.items() if not keys or key in keys}


def _cached_header(cache: _HeaderCache, path: Path, sources: list[Path] | None, keys: frozenset[str],
                   select: Callable[[Issue], bool] | None, strict: bool) -> dict[str, list[str]]:
    """Give the same result as an uncached read_header, from a saved header when the file is unchanged."""
    whole_file = strict or (sources is not None and "archive" in path.parts)
    if sources is not None:
        sources.append(path)
    stamp, entry = cache.saved(path, whole_file)
    if entry is None:
        if whole_file:
            try:
                header = issues.issue_text_header(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as error:
                raise OSError(f"Cannot read record {path}: {error}") from error
        else:
            try:
                with path.open(encoding="utf-8", newline="") as stream:
                    header = issues.read_issue_header(stream)
            except (OSError, UnicodeError):
                if sources is not None:
                    raise
                return {}
        entry = _SavedHeader(stamp, whole_file, bool(header.closing), header.decoded_fields())
        cache.remember(path, entry)
    if whole_file:
        fields = _selected_fields(entry.fields, ALL_FIELDS if select is not None else keys)
        return fields if select is None or select(Issue(path, fields)) else {}
    if not entry.closing:
        if sources is not None:
            raise ValueError(f"{path}: missing or unclosed frontmatter")
        return {}
    fields = _selected_fields(entry.fields, keys)
    if select is None:
        return fields
    return _selected_fields(entry.fields, ALL_FIELDS) if select(Issue(path, fields)) else {}


def read_header(path: Path, *, sources: list[Path] | None = None, keys: frozenset[str] = ALL_FIELDS,
                select: Callable[[Issue], bool] | None = None, strict: bool = False) -> dict[str, list[str]]:
    """Read a header. A source collector requires readable files."""
    if (cache := _header_cache.get()) is not None:
        return _cached_header(cache, path, sources, keys, select, strict)
    if strict or (sources is not None and "archive" in path.parts):
        if sources is not None:
            sources.append(path)
        fields = number_fields(path, ALL_FIELDS if select is not None else keys).fields
        return fields if select is None or select(Issue(path, fields)) else {}
    return issues.frontmatter(path, sources=sources, keys=keys, select=select)


def number_fields(path: Path, keys: frozenset[str]) -> Issue:
    """Read every byte and report a file that cannot supply its fields."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise OSError(f"Cannot read record {path}: {error}") from error
    return record_text_fields(path, text, keys)


class RecordEncoding(StrEnum):
    VALID_UTF8 = 'valid UTF-8'
    INVALID_UTF8 = 'invalid UTF-8'


QUESTION_ENCODING_INDEX = 'question-encoding-v1'


_question_encoding: OrderedDict[tuple[Path, FileStamp], RecordEncoding] = OrderedDict()
_question_encoding_lock = Lock()


def _verify_question_encoding(path: Path, revision: FileStamp, stream: TextIO, block_size: int) -> None:
    """Check selected Question text on the same open file as its header."""
    key = path, revision
    with _question_encoding_lock:
        result = _question_encoding.get(key)
    if result is None and revision[3] > block_size:
        saved = load_review_source_index(path, QUESTION_ENCODING_INDEX, revision)
        if saved == [RecordEncoding.VALID_UTF8.value]:
            result = RecordEncoding.VALID_UTF8
    if result is None:
        result = RecordEncoding.VALID_UTF8
        while chunk := stream.read(65536):
            try:
                _ = chunk.encode('utf-8')
            except UnicodeError:
                result = RecordEncoding.INVALID_UTF8
                break
        _verify_source_revision(path, revision, stream)
        with _question_encoding_lock:
            _question_encoding[key] = result
            if len(_question_encoding) > 32768:
                _ = _question_encoding.popitem(last=False)
    if result is RecordEncoding.INVALID_UTF8:
        raise OSError(f'Cannot read record {path}: invalid UTF-8')


def prepare_question_encoding(path: Path) -> None:
    """Publish encoding validation for Questions larger than one I/O block."""
    try:
        status = path.stat()
        if status.st_size <= status.st_blksize:
            return
        revision = stat_stamp(status)
        with path.open(encoding='utf-8', errors='surrogateescape', newline='') as stream:
            if stat_stamp(os.fstat(stream.fileno())) != revision:
                return
            _verify_question_encoding(path, revision, stream, status.st_blksize)
        save_review_source_index(path, QUESTION_ENCODING_INDEX, revision, (RecordEncoding.VALID_UTF8.value,))
    except OSError:
        # A later read can validate the revision if the proof is unavailable.
        pass


def _verify_source_revision(path: Path, revision: FileStamp, stream: TextIO) -> None:
    if stat_stamp(os.fstat(stream.fileno())) != revision or file_stamp(path) != revision:
        raise ReviewSourceRevisionChanged(f'The Question changed during indexing: {path}')


def read_question_index_header(path: Path, sources: list[Path] | None, *, keys: frozenset[str] = ALL_FIELDS,
                               select: Callable[[Issue], bool] | None = None) -> dict[str, list[str]]:
    """Select a Question by its header before validating the selected revision."""
    if sources is not None:
        sources.append(path)
    try:
        with path.open(encoding='utf-8', errors='surrogateescape', newline='') as stream:
            status = os.fstat(stream.fileno())
            revision = stat_stamp(status)
            header = issues.read_issue_header(stream)
            for line in header.lines:
                _ = line.encode('utf-8')
            fields = header.decoded_fields(keys)
            if select is not None and not select(Issue(path, fields)):
                return {}
            _verify_question_encoding(path, revision, stream, status.st_blksize)
            _verify_source_revision(path, revision, stream)
            return fields if select is None else header.decoded_fields()
    except UnicodeError as error:
        raise OSError(f'Cannot read record {path}: {error}') from error


def read_index_header(path: Path, sources: list[Path] | None, *, keys: frozenset[str] = ALL_FIELDS,
                      select: Callable[[Issue], bool] | None = None) -> dict[str, list[str]]:
    """Select records from frontmatter without reading their bodies."""
    if sources is not None:
        sources.append(path)
    try:
        with path.open(encoding='utf-8', newline='') as stream:
            header = issues.read_issue_header(stream)
    except (OSError, UnicodeError) as error:
        raise OSError(f"Cannot read record {path}: {error}") from error
    fields = header.decoded_fields(keys)
    if select is None:
        return fields
    return header.decoded_fields() if select(Issue(path, fields)) else {}


def record_text_fields(path: Path, text: str, keys: frozenset[str] = ALL_FIELDS) -> Issue:
    return Issue(path, issues.issue_text_header(text).decoded_fields(keys))


def _sequence_path(kind: RecordKind) -> Path:
    return state_root() / "record-ids" / (kind.value + ".water")


def _read_high_water(path: Path) -> int:
    try:
        value = int(path.read_text(encoding="ascii"))
        if value < 1:
            raise ValueError("Expected a positive number")
        return value
    except FileNotFoundError:
        return 0
    except (ValueError, OSError) as error:
        raise OSError(f"Cannot read the ID sequence {path}: {error}") from error


def owner_state_paths(root: Path, *names: str, strict: bool = False, review_scan: bool = False,
                      sources: list[Path] | None = None) -> Iterator[Path]:
    """List the named paths below each directory in the state root."""
    if sources is not None:
        sources.append(root)
    parents: tuple[Path, ...] = ()
    try:
        with review_scan_input(root, enabled=review_scan, missing_ok=True):
            parents = tuple(root.iterdir())
    except FileNotFoundError:
        return
    except OSError:
        if strict or review_scan:
            raise
        return
    for parent in parents:
        for name in names:
            path = parent / name
            if sources is not None:
                sources.append(path)
            try:
                with review_scan_input(path, enabled=review_scan, missing_ok=True):
                    try:
                        _ = path.stat()
                    except NotADirectoryError:
                        continue
                    yield path
            except FileNotFoundError:
                continue
            except OSError:
                if strict or review_scan:
                    raise


def store_owners(kind: RecordKind, members: staff.StaffSnapshot | None = None, *, strict: bool = False,
                 review_scan: bool = False, sources: list[Path] | None = None
                 ) -> dict[staff.StaffId, staff.StaffRow | None]:
    """Find staff and former staff with local stores."""
    root = list_root()
    owners: dict[staff.StaffId, staff.StaffRow | None] = {}
    if members is not None:
        owners.update((row.id, row) for row in members.rows
                      if kind is not RecordKind.PROPOSAL or row.kind in ("showrunner", "producer"))
    for path in owner_state_paths(root / "review-folders", kind.value + ".json",
                                  strict=strict, review_scan=review_scan, sources=sources):
        _ = owners.setdefault(staff.StaffId("" if path.parent.name == ".unowned" else path.parent.name), None)
    if kind in (RecordKind.QUESTION, RecordKind.INVESTIGATION):
        for path in owner_state_paths(root, kind.value + "s", "archive",
                                      strict=strict, review_scan=review_scan, sources=sources):
            _ = owners.setdefault(staff.StaffId(path.parent.name), None)
    return owners


def local_document(row: staff.StaffRow | None) -> Path | None:
    """Identify the production document on this machine, if present."""
    doc = row.doc if row is not None and base_kind(row.kind) == "showrunner" else None
    return doc.path if isinstance(doc, (staff.LiveDoc, staff.WrappedDoc)) and doc.machine == local_machine() else None


def staff_store_folders(kind: RecordKind, *, members: staff.StaffSnapshot | None = None,
                        covered_owner: staff.StaffId | None = None,
                        require_existing_document: bool = False) -> Iterator[Path]:
    """Find store roots for owners whose folders the caller still needs."""
    if members is None:
        if kind is RecordKind.INVESTIGATION:
            # Investigation folders are local. Their locations do not depend on production documents.
            try:
                members = staff.local_snapshot()
            except staff.StaffAbsent:
                members = staff.StaffSnapshot(())
        else:
            members = staff.initial_snapshot()
    owners = store_owners(kind, members, strict=True)
    for owner, row in owners.items():
        if owner != covered_owner:
            yield from known_folders(kind, owner, document=local_document(row), strict=True,
                                     require_existing_document=require_existing_document)


def _legacy_high_water(kind: RecordKind) -> int:
    return max((_read_high_water(path) for path in owner_state_paths(_sequence_path(kind).parent, kind.value, strict=True)), default=0)


def _file_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_bytes(path: Path, previous: bytes | None) -> None:
    if _file_bytes(path) == previous:
        return
    if previous is None:
        path.unlink()
        sync_folder(path.parent)
    else:
        write_bytes_atomic(path, previous)


@contextmanager
def keep_file_on_error(path: Path) -> Generator[None]:
    """Restore the previous contents when a write fails."""
    previous = _file_bytes(path)
    try:
        yield
    except Exception:
        _restore_bytes(path, previous)
        raise


class RecordAllocationRefused(OSError):
    """The allocator could not check all native record folders."""


class OccupiedRecordPath(OSError):
    """Another writer published at the destination first."""


class NumberedRecordUpdateNotSaved(OSError):
    """The previous numbered record is still visible after an unconfirmed write."""


@dataclass
class LockedRecordNumbers:
    """The machine-wide sequence for one kind under its publication lock."""

    kind: RecordKind
    read_id: Callable[[Path], str]
    high_water: int
    scanned_floor: int = -1

    def number(self, identity: str) -> int:
        match = re.fullmatch(self.kind.prefix + r"([1-9][0-9]*)", identity)
        return int(match[1]) if match else 0

    def floor(self, *folders: Path, covered_owner: staff.StaffId | None = None) -> int:
        """Read all stores. The supplied folders include the covered owner's roots."""
        if self.scanned_floor < 0:
            try:
                folders += tuple(staff_store_folders(self.kind, covered_owner=covered_owner,
                                                     require_existing_document=True))
            except staff.StaffUnreadable:
                raise
            except OSError as error:
                raise RecordAllocationRefused(f"Cannot check the record folders. {error}") from error
            self.scanned_floor = max(_legacy_high_water(self.kind),
                                     max((self.number(self.read_id(path))
                                          for path in stored_paths(folders, strict=True)), default=0))
        return max(self.high_water, self.scanned_floor)

    def next_id(self, *folders: Path, covered_owner: staff.StaffId | None = None) -> str:
        return f"{self.kind.prefix}{self.floor(*folders, covered_owner=covered_owner) + 1}"

    def next_id_after_collision(self, identity: str, path: Path) -> str:
        occupied = self.number(self.read_id(path)) if path.is_file() and not path.is_symlink() else 0
        if occupied < self.number(identity):
            return identity
        return f"{self.kind.prefix}{max(occupied, self.high_water) + 1}"

    @contextmanager
    def write(self, path: Path, identity: str, owner: staff.StaffId, *,
              folder: Path | None = None, new_record: bool = False, preview: bool = False,
              before_write: Callable[[], None] = lambda: None) -> Generator[None]:
        """Check the registry and reserve the ID unless this is a preview."""
        if not in_record_scope(path):
            raise OSError(f"{path}: outside the private record folder")
        try:
            root = (path.parent if folder is None else folder).resolve()
            ceiling = self.number(identity)
            registry = _folder_registry(owner, self.kind)
            folders = _registered_folders(registry)
            if preview:
                _ = _file_bytes(registry)
                if not new_record:
                    _ = _file_bytes(path)
                yield
                return
            with keep_file_on_error(registry):
                before_write()
                if ceiling > self.high_water:
                    sequence = _sequence_path(self.kind)
                    write_text_atomic(sequence, f"{ceiling}\n")
                    sync_folder(sequence.parent.parent)
                    self.high_water = ceiling
                if root not in folders:
                    write_text_atomic(registry, json.dumps(list(map(str, (*folders, root)))) + "\n")
                    sync_folder(registry.parent.parent)
                    sync_folder(registry.parent.parent.parent)
                if new_record:
                    yield
                    return
                with keep_file_on_error(path):
                    yield
        except AtomicDurabilityUnconfirmed as error:
            if new_record:
                raise
            # A reservation can fail before the record write. A record write
            # that fails restores the previous contents before reaching here.
            raise NumberedRecordUpdateNotSaved(
                error.errno, "numbered record update did not stay saved", str(path)) from error


@contextmanager
def record_number_lock(kind: RecordKind, *, wait: bool = True) -> Generator[None]:
    """Hold the publication lock for a record kind."""
    path = _sequence_path(kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(path.with_suffix(".lock"), wait=wait) as result:
        if result is LockResult.BUSY:
            raise BlockingIOError(f"{kind} publication is in progress")
        yield


@contextmanager
def record_numbers(kind: RecordKind, read_id: Callable[[Path], str], *,
                   existing_only: bool = False, wait: bool = True) -> Generator[LockedRecordNumbers]:
    """Hold one sequence lock across its checks and native publication."""
    path = _sequence_path(kind)
    lock = (existing_writer_lock(path.with_suffix(".lock")) if existing_only else
            record_number_lock(kind) if wait else record_number_lock(kind, wait=False))
    with lock:
        yield LockedRecordNumbers(kind, read_id, _read_high_water(path))


def free_record_path(path: Path, reserved_names: Collection[str] = ()) -> Path:
    """Choose an unused filename in the requested folder."""
    candidate = path
    number = 2
    while candidate.name in reserved_names or candidate.exists() or candidate.is_symlink():
        candidate = path.with_stem(f"{path.stem}-{number}")
        number += 1
    return candidate


class ReusedReviewRecord(Exception):
    """The file at the destination already contains this Review request."""


class ReviewPublication(NamedTuple):
    request_id: str
    digest: str


def _review_publication(path: Path) -> ReviewPublication | None:
    issue = number_fields(path, frozenset({"registration", "review_submission", "id"}))
    try:
        if registration := issue.value("registration"):
            fields = cast(object, json.loads(registration))
            submission = cast(dict[str, object], fields).get("review_submission") if isinstance(fields, dict) else None
        elif raw := issue.value("review_submission"):
            if issue.value("id").startswith("I"):
                # NumberedRecords stores the JSON object as a JSON string.
                raw = cast(str, json.loads(f'"{raw}"'))
            submission = cast(object, json.loads(raw))
        else:
            return None
    except (ValueError, TypeError):
        return None
    if isinstance(submission, dict):
        fields = cast(dict[str, object], submission)
        identity, digest = fields.get("request_id"), fields.get("request_digest")
        if isinstance(identity, str) and isinstance(digest, str):
            return ReviewPublication(identity, digest)
    return None


def create_record_text(path: Path, text: str) -> None:
    """Publish a new record without replacing a peer's file."""
    published = False
    try:
        with prepared_replacement(path, text, mode=0o600) as temporary:
            try:
                os.link(temporary, path)
            except FileExistsError as error:
                if (path.is_file() and not path.is_symlink()
                        and (request := _review_publication(temporary)) is not None
                        and (existing := _review_publication(path)) is not None
                        and request.request_id == existing.request_id):
                    if request.digest != existing.digest:
                        raise SubmissionConflict("This request ID already has different item data.") from error
                    raise ReusedReviewRecord(str(path)) from error
                raise OccupiedRecordPath(str(path)) from error
            try:
                sync_folder(path.parent)
            except OSError:
                if not path.is_symlink() and path.exists() and path.samefile(temporary):
                    path.unlink()
                    sync_folder(path.parent)
                raise
            published = True
    except OSError:
        # The record is durable. Keep its proof when temporary file cleanup fails.
        if not published:
            raise


def section(name: str) -> str:
    return f"\n\n## {name}\n\n"


def lines_with_endings(text: str) -> list[str]:
    """Split at CR or LF and keep each line ending."""
    return list(StringIO(text, newline=""))


def has_line_break(text: str) -> bool:
    """Check text that must fit on one display line."""
    return re.search(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]", text) is not None


def split_section(body: str, length: int, name: str) -> tuple[str, str]:
    """Split exact text without treating a heading inside it as a boundary."""
    marker = section(name)
    if length < 0 or body[length:length + len(marker)] != marker:
        raise ValueError(f"missing {name} section")
    return body[:length], body[length + len(marker):]


QUESTION_PUSH_HEADERS = frozenset(("record_type", "status", "registration"))


@dataclass(frozen=True)
class NumberedRecords:
    owner: staff.StaffId
    collection: str
    prefix: str
    noun: str
    error_type: type[ValueError]

    def valid_id(self, identity: str) -> bool:
        return re.fullmatch(re.escape(self.prefix) + r"[1-9][0-9]*", identity) is not None

    def folder(self) -> Path:
        memo = _folder_memo.get()
        if memo is not None and (saved := memo.folders.get((self.owner, self.collection))) is not None:
            return saved
        if not self.owner or Path(self.owner).name != self.owner or self.owner in (".", ".."):
            raise self.error_type("invalid owner staff id")
        root = state_root() if memo is None else memo.root
        folder = root / self.owner / self.collection
        if self.collection == "list" and isinstance(backup := list_view().backup, Path):
            physical = folder_identity(folder)
            base = folder_identity(root)
            folder = backup / (physical.relative_to(base) if physical.is_relative_to(base) else folder.relative_to(root))
        if memo is not None:
            memo.folders[(self.owner, self.collection)] = folder
        return folder

    def path(self, identity: str) -> Path:
        if not self.valid_id(identity):
            raise self.error_type(f"id must be {self.prefix} followed by a positive number")
        return self.folder() / f"{identity}.md"

    @contextmanager
    def locked(self, *, check: Callable[[], object] | None = None) -> Generator[None]:
        lock = self.lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with after_locks.lock_scope(), ExitStack() as locks:
            try:
                _ = locks.enter_context(exclusive(lock))
            except BlockingIOError as error:
                if self.collection != "list":
                    raise
                raise ListWriteLockBusy(error.errno, error.strerror or str(error), lock) from error
            if self.collection in ("list", "unallocated-list"):
                _list_locks.held.add(lock)
                _ = locks.callback(_list_locks.held.remove, lock)
            if check is not None:
                _ = check()
            yield

    def lock_path(self) -> Path:
        return live_list_folder(self.folder()) / ".lock"

    def counter_path(self) -> Path:
        return live_list_folder(self.folder()) / ".next-number"

    def require_list_keeper(self) -> None:
        keeper = list_keeper_row(conf.read_or_repository("console"), staff.snapshot(), self.error_type)
        if self.collection != "list" or self.prefix != "L" or keeper.id != self.owner:
            raise self.error_type(f"only {keeper.name}'s List folder can allocate List numbers")

    @contextmanager
    def list_allocation(self) -> Generator[None]:
        """Check the keeper before creating or locking its folder."""
        with staff.supplied_snapshot(staff.snapshot()):
            self.require_list_keeper()
            with list_destination_lock(), self.locked(check=self.require_list_keeper):
                yield

    def _list_folders(self) -> Iterator[Path]:
        seen: set[Path] = set()
        for owner in state_root().iterdir():
            if owner.is_dir() and not owner.is_symlink():
                folder = owner / self.collection
                if folder.is_symlink():
                    continue
                folder = folder.resolve()
                if folder not in seen:
                    seen.add(folder)
                    yield folder

    def _previous_numbers(self) -> Iterator[int]:
        """Read record names and the migration log, including closed records."""
        for folder in self._list_folders():
            try:
                names = [path.name for path in folder.iterdir()]
            except FileNotFoundError:
                continue
            if ".migration-complete.json" in names:
                log = folder / ".migration-complete.json"
                try:
                    data = cast(object, json.loads(log.read_text(encoding="utf-8")))
                    if not isinstance(data, dict):
                        raise ValueError("expected an object")
                    records = cast(dict[str, object], data).get("records")
                    if not isinstance(records, dict):
                        raise ValueError("expected a record index")
                    names.extend(cast(dict[str, object], records))
                except ValueError as error:
                    raise self.error_type(f"{log}: invalid migration log: {error}") from error
            for name in names:
                identity = name.removesuffix(".md")
                if identity != name and self.valid_id(identity):
                    yield int(identity[len(self.prefix):])

    def _saved_next_number(self, path: Path) -> int:
        if path.is_symlink():
            raise self.error_type(f"{path}: expected a regular counter file")
        try:
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        if re.fullmatch(r"[1-9][0-9]*", value) is None:
            raise self.error_type(f"{path}: invalid next number")
        return int(value)

    def next_number(self) -> int:
        """Read the next number under the store lock."""
        self.require_list_keeper()
        counter = self.counter_path()
        saved = self._saved_next_number(counter)
        current = counter.parent.resolve()
        former = (self._saved_next_number(folder / counter.name) for folder in self._list_folders()
                  if folder != current)
        number = max(saved or max(self._previous_numbers(), default=0) + 1, max(former, default=0))
        while os.path.lexists(self.path(f"{self.prefix}{number}")):
            number += 1
        return number

    def reserve_number(self, number: int) -> None:
        """Advance the counter before publishing a record under the same lock."""
        if number < self.next_number():
            raise self.error_type("the number is below the saved sequence")
        write_text_atomic(self.counter_path(), f"{number + 1}\n", new_file_mode=0o600)

    def _allocation_only_counter(self) -> Path:
        return live_list_folder(self.folder()) / ".list-allocation-only"

    def has_allocation_only_sequence(self) -> bool:
        sequence = self._saved_next_number(self.counter_path())
        return bool(sequence and self._saved_next_number(self._allocation_only_counter()) == sequence)

    def record_list_publication(self) -> None:
        marker = self._allocation_only_counter()
        if saved_path_exists(marker):
            marker.unlink()
            sync_folder(marker.parent)

    def finish_exchange_number(self, number: int) -> None:
        """Keep the batch eligibility of a counter used only for exchange reservations."""
        counter = self._saved_next_number(self.counter_path())
        marker = self._allocation_only_counter()
        saved = self._saved_next_number(marker)
        next_number = number + 1
        advancing = counter < next_number and saved in (next_number, counter)
        legacy = counter == next_number and saved == 0
        if (advancing or legacy) and not any(self.folder().glob("*.md")):
            write_text_atomic(marker, f"{next_number}\n", new_file_mode=0o600)
        self.finish_reserved_number(number)

    def finish_reserved_number(self, number: int) -> None:
        """Advance the saved keeper's counter for a durable reservation."""
        counter = self.counter_path()
        if self._saved_next_number(counter) <= number:
            write_text_atomic(counter, f"{number + 1}\n", new_file_mode=0o600)
        else:
            sync_folder(self.folder())

    def invalid(self, identity: str, error: object) -> ValueError:
        return self.error_type(f"{identity}: invalid {self.noun}: {error}")

    def read(self, identity: str, *, sources: list[Path] | None = None, path: Path | None = None) -> RecordText:
        return self.parse_text(identity, self.text(identity, sources=sources, path=path))

    def text(self, identity: str, *, sources: list[Path] | None = None, path: Path | None = None) -> str:
        """Read the saved text of one record."""
        path = self.path(identity) if path is None else path
        if sources is not None:
            sources.append(path)
        try:
            with path.open(encoding="utf-8", newline="") as stream:
                return stream.read()
        except FileNotFoundError:
            raise self.error_type(f"{identity}: no {self.noun} for owner {self.owner}") from None
        except UnicodeDecodeError as error:
            raise self.invalid(identity, error) from None

    def parse_text(self, identity: str, text: str) -> RecordText:
        try:
            note = issues.located_numbered_note(text)
            record = RecordText(note.decoded_fields(), note.body)
            if record.fields["id"] != identity:
                raise ValueError("record ID differs from the selected ID")
            return record
        except (ValueError, KeyError) as error:
            raise self.invalid(identity, error) from None

    def field(self, identity: str, name: str, *, path: Path | None = None) -> str:
        """Read one header field before loading the record body or log."""
        try:
            with (self.path(identity) if path is None else path).open(encoding="utf-8", newline="\n") as stream:
                if stream.readline().rstrip("\r\n") != "---":
                    raise ValueError("missing frontmatter")
                for line in stream:
                    if line.rstrip("\r\n") == "---":
                        break
                    if line.startswith(name+": "):
                        return issues.decode_numbered_field(line[len(name)+2:])
            raise ValueError("missing "+name)
        except FileNotFoundError:
            raise self.error_type(f"{identity}: no {self.noun} for owner {self.owner}") from None
        except (ValueError, UnicodeError) as error:
            raise self.invalid(identity, error) from None

    def write(self, identity: str, fields: Mapping[str, str], body: str, *, path: Path | None = None,
              new_record: bool = False) -> None:
        push = self.collection == "list" and "question_registration" in fields
        header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()
                           if not push or key not in QUESTION_PUSH_HEADERS)
        if push:
            header += "\n" + "\n".join(issues.question_push_fields(fields["question_registration"], fields["state"]))
        write_text = create_record_text if new_record else write_text_atomic
        target = self.path(identity) if path is None else path
        try:
            write_text(live_list_folder(target) if self.collection == "list" else target, f"---\n{header}\n---\n\n{body}")
        finally:
            if self.collection == "list":
                count_item_write()

    def records[T](self, load: Callable[[str], T], *, sources: list[Path] | None = None,
                   states: tuple[str, ...] = ()) -> list[T]:
        items: list[T] = []
        for path in source_paths(self.folder(), f"{self.prefix}*.md", sources=sources):
            if sources is not None:
                sources.append(path)
            try:
                if not states or self.field(path.stem, "state") in states:
                    items.append(load(path.stem))
            except (self.error_type, OSError, UnicodeError, RecursionError) as error:
                if isinstance(sources, RecordReadFailures):
                    sources.unavailable.add(path)
                elif not isinstance(error, self.error_type):
                    raise
                print(f"{self.noun}: {path}: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return items


class RecordReadFailures(list[Path]):
    """Track unavailable records during a page read."""

    def __init__(self) -> None:
        super().__init__()
        self.unavailable: set[Path] = set()

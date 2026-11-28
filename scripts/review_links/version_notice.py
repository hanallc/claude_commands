"""Record the List items in a new console version.

Tabs open before the first deployment need one reload.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import re
import subprocess
from typing import TYPE_CHECKING, cast

from scripts.lib import atomic_file, file_lock
from scripts.review_links import list_page, page_frame

if TYPE_CHECKING:
    from scripts.review_links import save_attempts

PATH = "/console/version-notice"
FILE = ".review-link-version.json"
LIST_ITEM = re.compile(r"\bList\s+([1-9][0-9]*)\b", re.IGNORECASE)


def clear_target(selection: str) -> page_frame.PageSaveTarget:
    return page_frame.PageSaveTarget("console", "clear-all" if selection == "all" else "clear-one", selection)


def register_saves(store: save_attempts.SaveAttempts, tokens: page_frame.PageSaveTokens, root: Path) -> None:
    def read_clear(item: str, request_key: str) -> page_frame.NativePageSaveState:
        revision, separator, _ = request_key.partition(":")
        if not separator or (item != "all" and not re.fullmatch(r"[1-9][0-9]*", item)):
            return "unknown"
        scope = ClearAll() if item == "all" else ClearOne(int(item))
        return "saved" if confirms_clear(root, revision, scope, request_key) else "unknown"

    for selection in ("all", "1"):
        target = clear_target(selection)
        page_frame.register_page_save(store, tokens, target.page, target.action, read_clear)


@dataclass(frozen=True)
class Change:
    number: int
    key: str
    title: str
    cleared: bool = False


@dataclass(frozen=True)
class Notice:
    revision: str = ""
    changes: tuple[Change, ...] = ()
    clear_receipts: tuple[ClearReceipt, ...] = ()

    def payload(self, token: str, *, save_tokens: page_frame.PageSaveTokens | None = None) -> dict[str, object]:
        changes = [change for change in self.changes if not change.cleared]
        result: dict[str, object] = {"revision": self.revision, "token": token, "changes": [asdict(change) for change in changes]}
        if save_tokens is not None:
            result["save_tokens"] = {item: save_tokens.issue(clear_target(item))
                                     for item in ("all", *(str(change.number) for change in changes))}
        return result


class VersionChanged(ValueError):
    """The request refers to an earlier console version."""


@dataclass(frozen=True)
class ClearOne:
    number: int


class ClearAll:
    """Clear every change in the version."""


@dataclass(frozen=True)
class ClearReceipt:
    selection: str
    request_key: str


def _clear_selection(scope: ClearOne | ClearAll) -> str:
    return "all" if isinstance(scope, ClearAll) else str(scope.number)


def git(checkout: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(checkout), *arguments], check=True, timeout=15,
                          capture_output=True, encoding="utf-8", errors="replace").stdout


def _can_resolve_commit(checkout: Path, revision: str) -> bool:
    try:
        _ = git(checkout, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}")
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return True


def list_numbers(messages: str) -> tuple[int, ...]:
    return tuple(dict.fromkeys(int(match[1]) for match in LIST_ITEM.finditer(messages)))


def read(root: Path) -> Notice:
    try:
        raw = (root / FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return Notice()
    try:
        data = cast(dict[str, object], json.loads(raw))
        rows = cast(list[dict[str, object]], data["changes"])
        receipts = cast(list[dict[str, str]], data.get("clear_receipts", []))
        return Notice(cast(str, data["revision"]), tuple(Change(
            cast(int, row["number"]), cast(str, row["key"]), cast(str, row["title"]),
            cast(bool, row["cleared"])) for row in rows),
            tuple(ClearReceipt(receipt["selection"], receipt["request_key"]) for receipt in receipts))
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid console version record.") from error


def _write(root: Path, notice: Notice) -> None:
    atomic_file.write_text_atomic(root / FILE, json.dumps(asdict(notice), ensure_ascii=False), new_file_mode=0o600)


def start(root: Path, checkout: Path) -> None:
    """Record HEAD and scan its new commits once at server start."""
    revision = git(checkout, "rev-parse", "--verify", "HEAD").strip()
    with file_lock.exclusive(root / (FILE + ".lock")):
        previous = read(root)
        if previous.revision == revision:
            return
        changes: dict[int, Change] = {}
        if previous.revision:
            try:
                messages = git(checkout, "log", "--format=%B%x00", f"{previous.revision}..{revision}")
            except subprocess.CalledProcessError:
                if _can_resolve_commit(checkout, previous.revision):
                    raise
                # Git cannot resolve the recorded commit. Use HEAD as the new baseline.
                messages = ""
            numbers = list_numbers(messages)
            if numbers:
                rows = {row.item.number: row for row in list_page.records(include_closed=True)}
                for number in numbers:
                    if (row := rows.get(number)) is not None:
                        changes[number] = Change(number, f"{row.keeper}/{row.item.id}", row.item.title)
        for change in previous.changes:
            if not change.cleared:
                _ = changes.setdefault(change.number, change)
        _write(root, Notice(revision, tuple(changes.values())))


def confirms_clear(root: Path, revision: str, scope: ClearOne | ClearAll, request_key: str) -> bool:
    """Check the exact clear request and its effect in the recorded revision."""
    notice = read(root)
    return (notice.revision == revision
            and ClearReceipt(_clear_selection(scope), request_key) in notice.clear_receipts
            and all(change.cleared for change in notice.changes
                    if isinstance(scope, ClearAll) or change.number == scope.number))


def clear(root: Path, revision: str, scope: ClearOne | ClearAll, *, request_key: str = "") -> Notice:
    """Clear one line or all lines in the version the user saw."""
    with file_lock.exclusive(root / (FILE + ".lock")):
        current = read(root)
        if revision != current.revision:
            raise VersionChanged("The version changed. Read the new changes before you clear them.")
        changes = tuple(
            replace(change, cleared=True) if isinstance(scope, ClearAll) or change.number == scope.number else change
            for change in current.changes
        )
        receipts = current.clear_receipts
        if request_key and (isinstance(scope, ClearAll) or any(change.number == scope.number for change in changes)):
            selection = _clear_selection(scope)
            receipts = tuple(receipt for receipt in receipts if receipt.selection != selection)
            receipts += (ClearReceipt(selection, request_key),)
        if changes == current.changes and receipts == current.clear_receipts:
            return current
        updated = replace(current, changes=changes, clear_receipts=receipts)
        _write(root, updated)
        return updated

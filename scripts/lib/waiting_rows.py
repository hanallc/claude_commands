#!/usr/bin/env python3
"""Keep waiting configuration rows live across a Git move."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from types import EllipsisType
from typing import Literal, NotRequired, TypedDict, cast

from scripts.lib import build_folders, checkout_move_lock, conf, conf_reads, git_index, registry_rows
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.transcripts import config_dirs

WAITING_PATHS = ":(glob)config/*.conf"
SETTINGS_PATHS = ("settings.json", ".claude/settings.local.json")
REGISTRY_PATH = "config/models.conf"
ROLE_CONFIGURATION_PATHS = (REGISTRY_PATH, "config/cli.conf")
ORDER_PATH = "config/settings-orders.json"
RegistryReplay = Callable[[str, str, str], str]
# Each row of this stem is "<key> = <value>  # <name> = <name>", so a reader sees the names.
NAMED_ROWS = "producer_map"
CLI_TIER_LIMIT = "# one of: fast, flex, default"
CLI_TIER_COMMENT = "# Codex service tier for this CLI task."


class SaveAction(StrEnum):
    SET = "set"
    INHERIT = "inherit"


def cli_tier_key(stem: str, key: str) -> bool:
    return stem == "cli" and re.fullmatch(r"[a-z][a-z0-9_]*\.codex\.service_tier", key) is not None


def model_color_host(key: str) -> str:
    """Return the reserved host suffix of a model color key, if present."""
    base = key.rpartition(".")[0]
    if conf.full_model_color_key("statusline", base):
        return conf.host_suffix(key, conf.known_host_names())
    return ""


def model_color_key(stem: str, key: str) -> bool:
    """Allow a new color only for a full model ID in its catalog."""
    if not conf.full_model_color_key(stem, key):
        return False
    model = key.removeprefix("model.")
    if model.startswith("gpt-"):
        source = registry_rows.registry_path()
        try:
            if not os.environ.get("MODELS_CONFIG_FILE") and not source.exists():
                source = conf.repository_root() / REGISTRY_PATH
            registry = registry_rows.parse_registry(conf_reads.read_text(source))
        except (OSError, UnicodeError):
            return False
        return model in registry.get("codex.agents", {}) and model not in registry.get("codex.families", {})
    return _claude_model_listed(model)


def _claude_model_listed(model: str) -> bool:
    for directory in config_dirs():
        for path in (directory / "cache/model-catalog").glob("*-cc.json"):
            try:
                value = cast(object, json.loads(path.read_bytes()))
            except (OSError, ValueError):
                continue
            for key in ("catalog", "config", "models"):
                value = cast(dict[str, object], value).get(key) if isinstance(value, dict) else None
            if isinstance(value, list) and any(isinstance(entry, dict)
                    and cast(dict[str, object], entry).get("id") == model for entry in cast(list[object], value)):
                return True
    return False


def model_color_value(value: str) -> bool:
    return re.fullmatch(r"#[0-9a-f]{6}", value) is not None


def _append_line(source: str, line: str) -> str:
    """Add the line at the end; a last line with no newline gets one first."""
    ending = "\n" if source and not source.endswith("\n") else ""
    return f"{source}{ending}{line}\n"


def append_setting(source: str, key: str, value: str) -> str:
    return _append_line(source, f"{key}={value}")


def cli_tier_text(source: str, key: str, value: str, action: SaveAction) -> str:
    setting = conf.settings(source).get(key)
    if action == SaveAction.SET:
        if setting is not None:
            return replace_value(source, setting.line, value)
        separator = "" if not source or source.endswith("\n\n") else "\n"
        return _append_line(source, f"{separator}{CLI_TIER_COMMENT}\n{CLI_TIER_LIMIT}\n{key}={value}")
    if setting is None:
        return source
    lines = source.splitlines(keepends=True)
    first = setting.line
    if first and lines[first - 1].strip() == CLI_TIER_LIMIT:
        first -= 1
    if first and lines[first - 1].strip() == CLI_TIER_COMMENT:
        first -= 1
    if first and not lines[first - 1].strip():
        first -= 1
    del lines[first:setting.line + 1]
    return "".join(lines)


def named_row(source: str, key: str, value: str) -> str:
    """Write a producer_map row as key = value; staff IDs only, so a rename changes no row (List 3019)."""
    row = f"{key} = {value}"
    setting = conf.settings(source).get(key)
    if setting is None:
        return _append_line(source, row)
    lines = source.splitlines(keepends=True)
    body = lines[setting.line].rstrip("\r\n")
    lines[setting.line] = row + lines[setting.line][len(body):]
    return "".join(lines)


@dataclass(frozen=True)
class WaitingChange:
    """A live Save that waits for publication or a Mac pull."""

    stem: str
    key: str
    value: str
    message: str
    publish_on_main: bool = True
    save_order: int = 0
    action: SaveAction = SaveAction.SET


class WaitingChangeRecord(TypedDict):
    stem: str
    key: str
    value: str
    message: str
    publish_on_main: NotRequired[bool]
    save_order: NotRequired[int]
    action: NotRequired[SaveAction]


def migrated_setting_name(stem: str, key: str) -> tuple[str, str]:
    """Return the current name of a saved setting."""
    return stem, conf.current_setting_key(stem, key.lower())


def journal_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "live-settings" / "waiting.json"


@dataclass(frozen=True)
class AcceptedOrder:
    order: int


@dataclass(frozen=True)
class AcceptedSave(AcceptedOrder):
    """An accepted Save whose value is still pending."""

    value: str
    legacy_base: str | None = None
    action: SaveAction = SaveAction.SET


type SaveOrders = dict[str, dict[str, int]]


class AcceptedSaveRecord(TypedDict):
    order: int
    value: NotRequired[str | None]
    legacy_base: NotRequired[str | None]
    action: NotRequired[SaveAction]


class SettingsJournalRecord(TypedDict):
    last_order: int
    accepted: NotRequired[dict[str, dict[str, AcceptedSaveRecord]]]
    register: NotRequired[dict[str, dict[str, AcceptedSaveRecord]]]
    changes: list[WaitingChangeRecord]


@dataclass
class LockedJournal:
    """The accepted orders, pending values, and publication queue under the journal lock."""

    path: Path
    last_order: int
    accepted: dict[str, dict[str, AcceptedOrder]]
    changes: list[WaitingChange]
    migrating: bool = False

    def save(self) -> None:
        record = {"last_order": self.last_order, "register": self.accepted,
                  "changes": self.changes}
        write_text_atomic(self.path, json.dumps(record, default=asdict, indent=2) + "\n", new_file_mode=0o600)
        self.migrating = False

    def order(self, stem: str, key: str) -> int:
        save = self.accepted.get(stem, {}).get(key)
        return save.order if save else 0

    def accept(self, stem: str, key: str, save: AcceptedSave) -> bool:
        if 0 < self.order(stem, key) >= save.order:
            return False
        self.accepted.setdefault(stem, {})[key] = save
        self.last_order = max(self.last_order, save.order)
        return True

    def restore(self, checkout: Path, head: str) -> None:
        """Recover the move and apply pending values to the live files."""
        recover_move(checkout, head)
        self.restore_rows(checkout, head)

    def restore_rows(self, checkout: Path, head: str) -> None:
        """Apply pending values after the move has recovered."""
        if (checkout / "config").resolve() != conf.directory().resolve():
            return
        orders = published_orders(checkout, head)
        legacy_keys = _legacy_keys(self)
        changed = self._migrate(checkout, head)
        files: dict[str, str] = {}
        for stem in self.accepted.keys() | orders.keys():
            path = f"config/{stem}.conf"
            keys = self.accepted.setdefault(stem, {})
            published = orders.get(stem, {})
            for key in dict.fromkeys((*keys, *published)):
                save = keys.get(key, AcceptedOrder(0))
                order = published.get(key, 0)
                if not isinstance(save, AcceptedSave) or published_save(checkout, head, stem, key, save, order):
                    current = AcceptedOrder(max(save.order, order))
                    changed = changed or current != keys.get(key)
                    keys[key] = current
                    self.last_order = max(self.last_order, current.order)
                else:
                    text = files[path] if path in files else live_text(conf.path(stem)) or ""
                    if cli_tier_key(stem, key):
                        files[path] = cli_tier_text(text, key, save.value, save.action)
                    else:
                        files[path] = _saved_setting_text(text, stem, key, save.value)
        _restore_legacy_rows(checkout, head, legacy_keys, files)
        if changed or self.migrating:
            self.save()
        write_files(checkout, files)

    def _migrate(self, checkout: Path, head: str) -> bool:
        """Move old Mac receipts into the register and assign orders to old publication rows."""
        old = self.changes
        self.changes = []
        accepted_order = False
        for row in old:
            if not row.publish_on_main:
                if row.save_order >= self.order(row.stem, row.key):
                    base = tree_value(checkout, head, row.stem, row.key) if not row.save_order else None
                    self.accepted.setdefault(row.stem, {})[row.key] = AcceptedSave(row.save_order, row.value, base)
                    self.last_order = max(self.last_order, row.save_order)
                continue
            if not row.save_order:
                row = replace(row, save_order=self.last_order + 1)
            if row.save_order > self.order(row.stem, row.key):
                accepted_order |= self.accept(
                    row.stem, row.key, AcceptedSave(row.save_order, row.value, action=row.action))
            self.changes.append(row)
        return accepted_order or old != self.changes


def _migrate_waiting_names(changes: list[WaitingChange]) -> list[WaitingChange]:
    renamed: set[tuple[str, str]] = set()
    migrated: list[WaitingChange] = []
    for row in changes:
        stem, key = migrated_setting_name(row.stem, row.key)
        if (stem, key) != (row.stem, row.key):
            renamed.add((stem, key))
            row = replace(row, stem=stem, key=key)
        migrated.append(row)
    winners: dict[tuple[str, str], tuple[int, int]] = {}
    for index, row in enumerate(migrated):
        name = row.stem, row.key
        if name in renamed:
            winners[name] = max(winners.get(name, (0, -1)), (row.save_order, index))
    return [row for index, row in enumerate(migrated)
            if winners.get((row.stem, row.key), (row.save_order, index)) == (row.save_order, index)]


def _migrate_register(register: dict[str, dict[str, AcceptedOrder]]) -> dict[str, dict[str, AcceptedOrder]]:
    migrated: dict[str, dict[str, AcceptedOrder]] = {}
    for stem, keys in register.items():
        for key, save in keys.items():
            current_stem, current_key = migrated_setting_name(stem, key)
            rows = migrated.setdefault(current_stem, {})
            previous = rows.get(current_key)
            if previous is None or save.order > previous.order:
                rows[current_key] = save
    return migrated


def _read_journal(path: Path) -> LockedJournal:
    try:
        data = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if isinstance(data, list):
            record = SettingsJournalRecord(last_order=0, changes=cast(list[WaitingChangeRecord], data))
        else:
            record = cast(SettingsJournalRecord, data)
        register = record.get("register")
        changes = [WaitingChange(**row) for row in record["changes"]]
        if register is None:
            waiting = {(*migrated_setting_name(row.stem, row.key), row.save_order) for row in changes}
            register = {stem: {key: AcceptedSaveRecord(order=row["order"], value=row.get("value")
                                                      if (*migrated_setting_name(stem, key), row["order"]) in waiting else None)
                               for key, row in keys.items()} for stem, keys in record.get("accepted", {}).items()}
        accepted: dict[str, dict[str, AcceptedOrder]] = {
            stem: {key: AcceptedSave(row["order"], value, row.get("legacy_base"), row.get("action", SaveAction.SET))
                   if (value := row.get("value")) is not None else AcceptedOrder(row["order"])
                   for key, row in keys.items()} for stem, keys in register.items()
        }
        migrated_register = _migrate_register(accepted)
        migrated_changes = _migrate_waiting_names(changes)
        journal = LockedJournal(path, record["last_order"], migrated_register, migrated_changes,
                                migrating="register" not in record)
    except FileNotFoundError:
        return LockedJournal(path, 0, {}, [])
    except (ValueError, TypeError, KeyError) as error:
        raise OSError(f"cannot read settings journal {path}: {error}") from error
    if migrated_register != accepted or migrated_changes != changes:
        journal.save()
    return journal


@contextmanager
def locked_journal(path: Path) -> Generator[LockedJournal]:
    """Share one lock between live Saves and checkout moves."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield _read_journal(path)


def replace_value(source: str, index: int, value: str, *, new_key: str | None = None) -> str:
    """Replace the value and optional key. Keep the spacing, comment, and line ending."""
    lines = source.splitlines(keepends=True)
    line = lines[index]
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    key, _, right = body.partition("=")
    if new_key is not None:
        key = key.replace(key.strip(), new_key, 1)
    # The equals sign precedes the value, so only whitespace can start its comment.
    parts = re.split(r"(?<=\s)#", right, maxsplit=1)
    old = parts[0]
    comment = "#" + parts[1] if len(parts) == 2 else ""
    leading = old[:len(old) - len(old.lstrip())]
    trailing = old[len(old.rstrip()):] if old.strip() else old if comment else ""
    if value.startswith("#"):
        # A hash value must touch the equals sign to avoid a comment.
        leading = ""
    lines[index] = f"{key}={leading}{value}{trailing}{comment}{ending}"
    return "".join(lines)


def _previous_setting(stem: str, settings: dict[str, conf.Setting], key: str) -> conf.Setting | None:
    return next((setting for name, setting in settings.items()
                 if name != key and conf.current_setting_key(stem, name) == key), None)


def _saved_setting_text(source: str, stem: str, key: str, value: str) -> str:
    settings = conf.settings(source)
    current = settings.get(key)
    previous = _previous_setting(stem, settings, key)
    if previous is None:
        return replace_value(source, current.line, value) if current else append_setting(source, key, value)
    # An earlier restore can leave the current AWS key without its limit.
    if current is not None and current.limit.startswith("# whole:"):
        text = _without_rows(replace_value(source, current.line, value), (previous.line,))
        return _keep_legacy_comment(text, key, source.splitlines()[previous.line])
    text = replace_value(source, previous.line, value, new_key=key)
    return _without_rows(text, (current.line,)) if current else text


def _replay_inline_comment(lines: list[str], setting: conf.Setting | None, local_line: str, value: str) -> None:
    if not re.search(r"[ \t]#", local_line.partition("=")[2]):
        return
    row = replace_value(local_line, 0, value)
    if setting is None:
        lines.extend(("\n" if lines and not lines[-1].endswith("\n") else "", row))
    else:
        target_line = lines[setting.line]
        ending = target_line[len(target_line.rstrip("\r\n")):]
        lines[setting.line] = row.rstrip("\r\n") + ending


def publish_setting_text(head: str, local: str, change: WaitingChange) -> str:
    """Apply one Save to HEAD with the inline comment that replay keeps."""
    if cli_tier_key(change.stem, change.key):
        return cli_tier_text(head, change.key, change.value, change.action)
    text = _saved_setting_text(head, change.stem, change.key, change.value)
    local_setting = conf.settings(local).get(change.key)
    if local_setting is None or local_setting.value != change.value:
        return text
    lines = text.splitlines(keepends=True)
    local_line = local.splitlines(keepends=True)[local_setting.line]
    _replay_inline_comment(lines, conf.settings(text).get(change.key), local_line, change.value)
    return "".join(lines)


def git(checkout: Path, *arguments: str, input_text: str | None = None,
        environment: dict[str, str] | None = None) -> str:
    done = subprocess.run(["git", "-C", str(checkout), *arguments], input=input_text, text=True,
                          capture_output=True, env=environment,
                          pass_fds=build_folders.held_build_folder_descriptors(), check=False)
    if done.returncode:
        detail = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise OSError(f"git {' '.join(arguments)}: {detail}")
    return done.stdout


def show(checkout: Path, commit: str, path: str) -> str:
    return git(checkout, "show", f"{commit}:{path}")


def waiting_files(checkout: Path) -> list[str]:
    """Tracked configuration files with a staged or unstaged change."""
    live = git(checkout, "diff", "--name-only", "-z", "HEAD", "--", WAITING_PATHS)
    staged = git(checkout, "diff", "--cached", "--name-only", "-z", "HEAD", "--", WAITING_PATHS)
    return list(dict.fromkeys(path for path in (live + staged).split("\0") if path))


@dataclass(frozen=True)
class WaitingRows:
    """The checked index entries and file text for a move to the target."""

    merge_source: str
    merge_target: str
    index_before: str
    index_after_give: str
    index_after_git: str
    entries: str
    matching_files: dict[str, FileVersion | None]
    plan: MovePlan


def live_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def write_files(checkout: Path, files: Mapping[str, str | None]) -> None:
    for name, text in files.items():
        path = checkout / name
        if text is None:
            path.unlink(missing_ok=True)
        elif live_text(path) != text:
            write_text_atomic(path, text)


def tree_text(checkout: Path, commit: str, path: str) -> str | None:
    return show(checkout, commit, path) if git(checkout, "ls-tree", commit, "--", path) else None


def tree_value(checkout: Path, commit: str, stem: str, key: str) -> str | None:
    setting = conf.settings(tree_text(checkout, commit, f"config/{stem}.conf") or "").get(key)
    return setting.value if setting else None


def published_save(checkout: Path, commit: str, stem: str, key: str, save: AcceptedSave, order: int) -> bool:
    if save.order or order > 0:
        return order >= save.order
    value = tree_value(checkout, commit, stem, key)
    return value == save.value or value != save.legacy_base


def published_orders(checkout: Path, commit: str) -> SaveOrders:
    text = tree_text(checkout, commit, ORDER_PATH)
    try:
        recorded = cast(SaveOrders, json.loads(text)) if text else {}
    except ValueError as error:
        raise OSError(f"{commit}:{ORDER_PATH}: {error}") from error
    orders: SaveOrders = {}
    for stem, keys in recorded.items():
        for key, order in keys.items():
            current_stem, current_key = migrated_setting_name(stem, key)
            rows = orders.setdefault(current_stem, {})
            rows[current_key] = max(order, rows.get(current_key, 0))
    return orders


def _legacy_row_lines(stem: str, text: str, pending_keys: set[str]) -> dict[str, int]:
    return {key: setting.line for key, setting in conf.settings(text).items()
            if (current := migrated_setting_name(stem, key)[1]) != key and current in pending_keys}


def _without_rows(text: str, lines: Iterable[int]) -> str:
    removed = set(lines)
    return "".join(line for index, line in enumerate(text.splitlines(keepends=True)) if index not in removed)


def _keep_legacy_comment(text: str, key: str, legacy_line: str) -> str:
    comment = re.search(r"[ \t]+#[^\r\n]*", legacy_line.partition("=")[2])
    if comment is None:
        return text
    suffix = comment[0]
    setting = conf.settings(text).get(key)
    if setting is None:
        note = suffix.lstrip()
        if note in text.splitlines():
            return text
        separator = "\n" if text and not text.endswith(("\r", "\n")) else ""
        return text + separator + note + "\n"
    lines = text.splitlines(keepends=True)
    line = lines[setting.line]
    body = line.rstrip("\r\n")
    if not re.search(re.escape(suffix) + r"(?=[ \t]+#|$)", body):
        lines[setting.line] = body + suffix + line[len(body):]
    return "".join(lines)


def _legacy_keys(pending: LockedJournal) -> dict[str, set[str]]:
    keys = {stem: {key for key, save in saves.items() if isinstance(save, AcceptedSave)}
            for stem, saves in pending.accepted.items()}
    for row in pending.changes:
        keys.setdefault(row.stem, set()).add(row.key)
    return keys


def _restore_legacy_rows(checkout: Path, head: str, keys: dict[str, set[str]], files: dict[str, str]) -> None:
    """Remove legacy rows and keep their comments on the current rows."""
    for stem, pending_keys in keys.items():
        if not pending_keys:
            continue
        relative = f"config/{stem}.conf"
        text = files[relative] if relative in files else live_text(checkout / relative) or ""
        if rows := _legacy_row_lines(stem, text, pending_keys):
            tracked = conf.settings(tree_text(checkout, head, relative) or "")
            removed = {key: index for key, index in rows.items() if key not in tracked}
            if removed:
                repaired = _without_rows(text, removed.values())
                lines = text.splitlines(keepends=True)
                for key, index in removed.items():
                    repaired = _keep_legacy_comment(repaired, migrated_setting_name(stem, key)[1], lines[index])
                write_files(checkout, {relative: repaired})
                _ = files.pop(relative, None)


def pending_files(checkout: Path, journal: LockedJournal) -> dict[str, dict[str, AcceptedOrder]]:
    if (checkout / "config").resolve() != conf.directory().resolve():
        return {}
    return {f"config/{stem}.conf": keys for stem, keys in journal.accepted.items()
            if any(isinstance(save, AcceptedSave) for save in keys.values())}


type _SettingsValue = dict[str, _SettingsValue] | list[_SettingsValue] | str | int | float | None | EllipsisType


def replay_settings_json(checkout: Path, head: str, target: str, relative: str = "settings.json") -> tuple[str, str, list[str]] | None:
    """Merge shared settings in target order and keep the values that the clean filter omits."""
    path = checkout / relative
    if path.parent.is_symlink():
        return None
    if not all(index_entry(checkout, tree, relative).startswith("100644 ") for tree in (head, target)):
        return None
    if not path.is_file() or path.is_symlink() or path.stat().st_mode & stat.S_IXUSR:
        return None
    text = path.read_bytes().decode("utf-8")
    incoming = show(checkout, target, relative)
    # Run the configured clean filter without storing the live blob in the repository.
    objects = git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
    with tempfile.TemporaryDirectory(prefix="settings-clean-") as folder:
        env = {**os.environ, "GIT_OBJECT_DIRECTORY": folder, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        oid = git(checkout, "hash-object", "-w", "--path=" + relative, "--stdin",
                  input_text=text, environment=env).strip()
        clean = git(checkout, "cat-file", "blob", oid, environment=env)

    after, notices = _merge_settings(relative, show(checkout, head, relative), clean, incoming, text)
    return text, after, notices


def _merge_settings(relative: str, original: str, clean: str, incoming: str, text: str) -> tuple[str, list[str]]:
    missing: EllipsisType = ...
    notices: list[str] = []

    def fields(value: _SettingsValue) -> dict[str, _SettingsValue]:
        return value if isinstance(value, dict) else {}

    def same(left: _SettingsValue, right: _SettingsValue) -> bool:
        if left is missing or right is missing:
            return left is right
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)

    def merge(base: _SettingsValue, live: _SettingsValue, new: _SettingsValue,
              keys: tuple[str, ...]) -> _SettingsValue:
        if isinstance(new, dict) and isinstance(live, dict) and (isinstance(base, dict) or base is missing):
            old = fields(base)
            result: dict[str, _SettingsValue] = {}
            for key in dict.fromkeys((*new, *live)):
                value = merge(old.get(key, missing), live.get(key, missing), new.get(key, missing), (*keys, key))
                if value is not missing:
                    result[key] = value
            return result
        if same(live, base) or same(live, new):
            return new
        if same(new, base):
            return live
        if isinstance(live, list) and isinstance(new, list):
            def entry(value: _SettingsValue) -> str:
                return json.dumps(value, sort_keys=True)

            previous = {entry(item) for item in base} if isinstance(base, list) else set[str]()
            removed = previous - {entry(item) for item in live}
            seen = previous | {entry(item) for item in new}
            combined = [item for item in new if entry(item) not in removed]
            for item in live:
                if (token := entry(item)) not in seen:
                    combined.append(item)
                    seen.add(token)
            return combined
        name = ".".join(key if key.isidentifier() else json.dumps(key) for key in keys)
        notices.append(f"settings: kept the live value of {relative} {name}; the update value differs")
        return live

    def keep_local(raw: _SettingsValue, shared: _SettingsValue, merged: _SettingsValue) -> _SettingsValue:
        if shared is missing and merged is missing:
            return raw
        if same(raw, shared):
            return merged
        if isinstance(raw, dict) and (merged is missing or isinstance(merged, dict)):
            result = fields(merged).copy()
            for key, value in raw.items():
                kept = keep_local(value, fields(shared).get(key, missing), result.get(key, missing))
                if kept is not missing:
                    result[key] = kept
            return result if result else merged
        if isinstance(raw, list) and (merged is missing or isinstance(merged, list)):
            shared_items = shared if isinstance(shared, list) else []
            items = merged if isinstance(merged, list) else []
            return items + [item for item in raw if not any(same(item, other) for other in shared_items + items)]
        return raw

    versions = (original, clean, incoming, text)
    try:
        base, live, new, raw = (cast(_SettingsValue, json.loads(data)) for data in versions)
    except json.JSONDecodeError:
        return text, [f"settings: kept {relative} because a version has invalid JSON"]
    if not all(isinstance(value, dict) for value in (base, live, new, raw)):
        return text, [f"settings: kept {relative} because a version is not an object"]
    result = keep_local(raw, live, merge(base, live, new, ()))
    after = incoming if same(result, new) else json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    return after, notices


def hold(checkout: Path, move: CheckoutMove, pending: LockedJournal, *,
         replace_registry: bool, replay_registry: RegistryReplay,
         configuration_pair: bool = False) -> MovePlan:
    """Plan writes for paths that Git must leave in place."""
    target = move.tip
    changed = changed_paths(checkout, move.head, target, WAITING_PATHS, *SETTINGS_PATHS)
    managed = pending_files(checkout, pending)
    orders = published_orders(checkout, target)
    plan = MovePlan(source=move.head, target=target, before={}, after={})
    for relative in SETTINGS_PATHS:
        if relative in changed and (settings := replay_settings_json(checkout, move.head, target, relative)):
            plan["before"][relative], plan["after"][relative], notices = settings
            plan.setdefault("kept_settings", []).extend(notices)
    forced = {REGISTRY_PATH} if replace_registry else set[str]()
    if configuration_pair:
        forced.update(ROLE_CONFIGURATION_PATHS)
    touched = (changed & set(waiting_files(checkout))) | managed.keys() | forced
    for path in sorted(touched):
        stem, saves = Path(path).stem, managed.get(path, {})
        published = orders.get(stem, {})
        settled = {key: order for key, save in saves.items() if isinstance(save, AcceptedSave)
                   and published_save(checkout, target, stem, key, save, order := published.get(key, 0))}
        if path not in changed and not settled and path not in forced:
            continue
        incoming = tree_text(checkout, target, path)
        head = tree_text(checkout, move.head, path)
        local = live_text(checkout / path)
        plan["before"][path] = local
        if configuration_pair and path in ROLE_CONFIGURATION_PATHS:
            if local != head:
                raise worktree_edit(path)
            plan["after"][path] = incoming
        elif path == REGISTRY_PATH and incoming is not None:
            plan["after"][path] = incoming if replace_registry else replay_registry(head or "", local or "", incoming)
        else:
            plan["after"][path] = replay_settings(path, head or "", local or "", incoming, saves, settled)
    return plan


def replay_settings(path: str, head: str, local: str, target: str | None,
                    saves: dict[str, AcceptedOrder], settled: dict[str, int]) -> str | None:
    stem = Path(path).stem
    for key, save in saves.items():
        if not isinstance(save, AcceptedSave):
            continue
        if cli_tier_key(stem, key) and (save.action == SaveAction.INHERIT or key not in conf.settings(head)):
            head = cli_tier_text(head, key, "", SaveAction.INHERIT)
            local = cli_tier_text(local, key, "", SaveAction.INHERIT)
        elif key in conf.settings(local) and _previous_setting(stem, conf.settings(head), key):
            head = _saved_setting_text(head, stem, key, save.value)
    before, incoming = conf.settings(head), conf.settings(target or "")
    lines = local.splitlines(keepends=True)
    head_lines = head.splitlines(keepends=True)
    baseline = head_lines.copy()
    target_lines = (target or "").splitlines(keepends=True)
    for key, setting in conf.settings(local).items():
        old, new = before.get(key), incoming.get(key)
        if isinstance(save := saves.get(key), AcceptedSave):
            line = lines[setting.line]
            new = new or _previous_setting(stem, incoming, key)
            same_save = new and new.value == save.value and settled.get(key) == save.order
            if key not in settled or same_save:
                _replay_inline_comment(target_lines, new, line, save.value)
            lines[setting.line] = head_lines[old.line] if old else ""
        elif old is None and new and new.value == setting.value and (
                saves or (conf.full_model_color_key(Path(path).stem, key) and model_color_value(setting.value)
                          and lines[setting.line].rstrip("\r\n") == target_lines[new.line].rstrip("\r\n"))):
            lines[setting.line] = ""
        elif old and setting.value != old.value:
            baseline[old.line] = replace_value(baseline[old.line], 0, setting.value)
            if new and new.value == old.value:
                target_lines[new.line] = replace_value(target_lines[new.line], 0, setting.value)
    # Appending a key adds a separator when the last line has no newline.
    normalized, expected = "".join(lines), "".join(baseline)
    if normalized != expected and not ("" in lines and normalized == expected + "\n" and not expected.endswith("\n")):
        raise OSError(f"{path} has local edits other than setting values")
    if target is None and expected != head:
        raise OSError(f"the target removes a file with waiting rows: {path}")
    return "".join(target_lines) if target_lines or target is not None else None


def give(checkout: Path, rows: WaitingRows, environment: dict[str, str] | None = None) -> None:
    """Give Git the checked index entries and refresh the index."""
    if rows.entries:
        _ = git(checkout, "update-index", "-z", "--index-info", input_text=rows.entries, environment=environment)
    refresh_index(checkout, environment)


def refresh_index(checkout: Path, environment: dict[str, str] | None) -> None:
    # Refresh records matching files. Git checks changes during the merge.
    _ = subprocess.run(["git", "-C", str(checkout), "update-index", "-q", "--refresh"], env=environment,
                       capture_output=True, pass_fds=build_folders.held_build_folder_descriptors(), check=False)


@dataclass(frozen=True)
class CheckoutMove:
    head: str
    tip: str


class Diverged(OSError):
    """The target does not descend from the required parent."""


def move_target(checkout: Path, target: str, pending: LockedJournal, *, fast_forward: bool,
                allow_contained: bool = False, expected_head: str = "") -> CheckoutMove:
    """Check the target against HEAD while the caller holds the journal lock."""
    if Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip()).exists():
        raise OSError("an unfinished merge must be completed first")
    if git(checkout, "ls-files", "--unmerged").strip():
        raise OSError("unmerged index entries must be resolved first")
    head = git(checkout, "rev-parse", "HEAD").strip()
    pending.restore(checkout, head)
    if expected_head and head != expected_head:
        raise Diverged("HEAD changed while the publisher prepared the move")
    tip = head if target == "HEAD" else git(checkout, "rev-parse", f"{target}^{{commit}}").strip()
    if head == tip:
        return CheckoutMove(head, head)
    if fast_forward:
        result = subprocess.run(["git", "-C", str(checkout), "merge-base", head, tip],
                                capture_output=True, text=True, check=False)
        ancestor = result.stdout.strip()
        if allow_contained and ancestor == tip:
            return CheckoutMove(head, head)
        if ancestor != head:
            raise Diverged(f"{target} is not a fast-forward of HEAD")
    return CheckoutMove(head, tip)


def move_marker(checkout: Path) -> Path:
    return Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "waiting-rows.move").strip())


class FileVersion(TypedDict):
    device: int
    inode: int
    changed_ns: int


def file_version(path: Path) -> FileVersion | None:
    try:
        state = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return FileVersion(device=state.st_dev, inode=state.st_ino, changed_ns=state.st_ctime_ns)


class MoveWrites(TypedDict):
    index_before: str
    expected_index: str
    files_before: dict[str, FileVersion | None]
    index_after_give: NotRequired[str]
    index_after_git: NotRequired[str]
    files_written_by_git: NotRequired[dict[str, FileVersion | None]]


class IndexLock(TypedDict):
    device: int
    inode: int


class MovePlan(TypedDict):
    source: str
    target: str
    before: dict[str, str | None]
    after: dict[str, str | None]
    kept_settings: NotRequired[list[str]]
    before_index_write: NotRequired[Literal[True]]
    writes: NotRequired[MoveWrites]
    index_lock: NotRequired[IndexLock]


def changed_paths(checkout: Path, before: str, after: str, *paths: str) -> set[str]:
    if before == after:
        return set()
    return set(git(checkout, "diff", "--name-only", "--no-renames", "-z",
                   before, after, "--", *paths).split("\0")) - {""}


def index_path(checkout: Path) -> Path:
    return Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())


def private_index(checkout: Path) -> Path:
    """The index that a move writes before HEAD moves; it replaces the live index after HEAD moves."""
    return Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "waiting-rows.index").strip())


def take_index_lock(checkout: Path) -> IndexLock:
    """Hold Git's index lock for the whole move, so a Git command or a lock-aware reader waits for HEAD."""
    lock = index_path(checkout).with_suffix(".lock")
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise OSError(f"{lock} exists: another Git command changes the index. Move again after it ends") from None
    try:
        state = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return IndexLock(device=state.st_dev, inode=state.st_ino)


def _end_index_lock(checkout: Path, plan: MovePlan, head: str) -> None:
    """Put the moved index in place when HEAD moved, or drop it, then remove the move's own index lock."""
    if (held := plan.get("index_lock")) is None:
        return
    private = private_index(checkout)
    if head == plan["target"] and private.exists():
        os.replace(private, index_path(checkout))
    else:
        private.unlink(missing_ok=True)
        if (writes := plan.get("writes")) is not None:
            # The live index was never written, so the rollback starts from the index before the move.
            _ = writes.pop("index_after_give", None)
    lock = index_path(checkout).with_suffix(".lock")
    current = file_version(lock)
    if current is not None and (current["device"], current["inode"]) == (held["device"], held["inode"]):
        lock.unlink()
    del plan["index_lock"]


def staged_paths(checkout: Path, tree: str) -> set[str]:
    return set(git(checkout, "diff", "--cached", "--name-only", "--no-renames", "-z",
                   tree, "--").split("\0")) - {""}


def worktree_edit(path: str) -> OSError:
    return OSError(f"{path} changed after the move started. Inspect it with git diff HEAD -- {shlex.quote(path)}")


def staged_overlap(path: str) -> OSError:
    return OSError(f"{path}: staged edit overlaps the interrupted move. "
                   + f"Inspect it with git diff --cached -- {shlex.quote(path)}")


def recover_move(checkout: Path, head: str) -> None:
    """Recover an interrupted move with the journal lock held."""
    marker = move_marker(checkout)
    if os.path.lexists(marker):
        with checkout_move_lock.exclusive():
            _recover_move(checkout, head, marker)


def _recover_move(checkout: Path, head: str, marker: Path) -> None:
    """Recover only changes that the move recorded."""
    if (record := live_text(marker)) is None:
        return
    plan = cast(MovePlan, json.loads(record))
    if head == "HEAD":
        head = git(checkout, "rev-parse", "HEAD").strip()
    _end_index_lock(checkout, plan, head)
    if head == plan["source"] and plan.get("before_index_write"):
        marker.unlink()
        return
    if head not in (plan["source"], plan["target"]):
        raise OSError("HEAD is outside the pending settings move")
    # production_doc costs about 40 percent of this file's start, so only a move loads it.
    from scripts.production.production_doc import require_no_live_file_conflicts
    require_no_live_file_conflicts(checkout, plan["source"])
    if plan["target"] != plan["source"]:
        require_no_live_file_conflicts(checkout, plan["target"])

    if (writes := plan.get("writes")) is None:
        check_move_without_receipt(checkout, plan, head)
    elif head == plan["source"]:
        rollback_move(checkout, plan, writes)
    else:
        for path, after in plan["after"].items():
            current = live_text(checkout / path)
            if current != after and (current != plan["before"][path]
                                     or file_version(checkout / path) != writes["files_before"][path]):
                raise worktree_edit(path)
        write_files(checkout, plan["after"])
        for notice in plan.get("kept_settings", []):
            print(notice, flush=True)
    marker.unlink()


def check_move_without_receipt(checkout: Path, plan: MovePlan, head: str) -> None:
    """Keep any path that an older marker cannot account for."""
    if head == plan["source"]:
        paths = changed_paths(checkout, head, plan["target"]) | plan["before"].keys()
        if staged := staged_paths(checkout, head) & paths:
            raise staged_overlap(min(staged))
        dirty = set(git(checkout, "diff", "--name-only", "-z", head, "--").split("\0"))
        for path in sorted(dirty & paths):
            if path not in plan["before"] or live_text(checkout / path) != plan["before"][path]:
                raise worktree_edit(path)
    else:
        for path, after in plan["after"].items():
            if live_text(checkout / path) != after:
                raise worktree_edit(path)


def index_entry(checkout: Path, tree: str, path: str) -> str:
    return git(checkout, "--literal-pathspecs", "ls-tree", "-z", tree, "--", path)


def matching_worktree_entries(repo: Path, target: str, paths: set[str],
                              pass_fds: tuple[int, ...] = ()) -> dict[str, str]:
    """Return target index entries, including deletions, that match the worktree."""
    if not paths:
        return {}
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    _ = environment.pop("GIT_INDEX_FILE", None)
    cwd = repo

    def read(*arguments: str, data: bytes = b"") -> bytes:
        result = subprocess.run(["git", *arguments], cwd=cwd, input=data or None, env=environment,
                                capture_output=True, pass_fds=pass_fds, check=False)
        if result.returncode:
            raise OSError(f"git {arguments[0]}: {os.fsdecode(result.stderr).strip()}")
        return result.stdout

    cwd = Path(os.fsdecode(read("rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve()
    target_entries: dict[str, str] = {}
    for entry in os.fsdecode(read("ls-tree", "-rz", "--full-tree", target)).split("\0")[:-1]:
        name = entry.split("\t", 1)[1]
        if name in paths:
            target_entries[name] = entry + "\0"

    matches: dict[str, str] = {}
    regular: dict[str, str] = {}
    for name in sorted(paths):
        entry = target_entries.get(name, "")
        path = cwd / name
        if path.parent.resolve() != path.parent:
            continue
        try:
            file_mode = path.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            if not entry:
                matches[name] = ""
            continue
        mode, _, blob = entry.split("\t", 1)[0].split() if entry else ("", "", "")
        if mode == "120000" and stat.S_ISLNK(file_mode):
            if read("cat-file", "blob", blob) == os.fsencode(os.readlink(path)):
                matches[name] = entry
        elif stat.S_ISREG(file_mode) and mode == ("100755" if file_mode & stat.S_IXUSR else "100644"):
            regular[name] = blob

    if regular:
        # Git accepts C-quoted paths, including paths with line breaks.
        quoted = "".join('"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(name)) + '"\n' for name in regular)
        hashes = read("hash-object", "--stdin-paths", data=quoted.encode("ascii")).decode("ascii").splitlines()
        if len(hashes) != len(regular):
            raise ValueError("Git returned an incomplete list of worktree hashes")
        matches.update((name, target_entries[name]) for (name, blob), digest in zip(regular.items(), hashes)
                       if blob == digest)
    return matches


def merge_index_entry(checkout: Path, current: str, base: str, other: str, path: str) -> str:
    """Keep the staged edit when Git can merge it with the move."""
    if current in (base, other):
        return other
    if base == other:
        return current
    current_info, base_info, other_info = (entry.split("\t", 1)[0].split() for entry in (current, base, other))
    if (len(current_info) != 3 or len(base_info) != 3 or len(other_info) != 3
            or current_info[:2] != base_info[:2] or base_info[:2] != other_info[:2]
            or base_info[0] not in ("100644", "100755")):
        raise staged_overlap(path)
    if path in SETTINGS_PATHS:
        staged, original, incoming = (git(checkout, "cat-file", "blob", info[2])
                                      for info in (current_info, base_info, other_info))
        merged, _ = _merge_settings(path, original, staged, incoming, staged)
        blob = git(checkout, "hash-object", "-w", "--stdin", input_text=merged).strip()
        return f"{base_info[0]} blob {blob}\t{path}\0"
    try:
        blob = git(checkout, "merge-file", "--object-id", "--quiet",
                   current_info[2], base_info[2], other_info[2]).strip()
    except OSError:
        raise staged_overlap(path) from None
    return f"{base_info[0]} blob {blob}\t{path}\0"


def index_changes(tree: str, entries: Mapping[str, str]) -> str:
    return "".join(entry or f"0 {'0' * len(tree)}\t{path}\0" for path, entry in entries.items())


def write_index_tree(checkout: Path, tree: str, entries: Mapping[str, str],
                     environment: dict[str, str]) -> str:
    _ = git(checkout, "read-tree", tree, environment=environment)
    _ = git(checkout, "update-index", "-z", "--index-info",
            input_text=index_changes(tree, entries), environment=environment)
    return git(checkout, "write-tree", environment=environment).strip()


def rollback_move(checkout: Path, plan: MovePlan, writes: MoveWrites) -> None:
    """Reverse the recorded writes while the move lock is held."""
    with tempfile.TemporaryDirectory(prefix="waiting-rows-rollback-") as directory:
        index = Path(directory) / "index"
        trial = {**os.environ, "GIT_INDEX_FILE": str(index)}
        before = writes["index_before"]
        gave = writes.get("index_after_give", before)
        written = writes.get("index_after_git", gave)
        git_index.private_copy(index_path(checkout), index)
        current = git(checkout, "write-tree", environment=trial).strip()
        if "index_after_git" not in writes:
            possible = changed_paths(checkout, written, writes["expected_index"]) & writes["files_before"].keys()
            if uncertain := changed_paths(checkout, written, current) & possible:
                path = min(uncertain)
                raise OSError(f"{path}: the move did not record the index write. "
                              + f"Inspect it with git diff --cached -- {shlex.quote(path)}")
        entries: dict[str, str] = {}
        for path in sorted(changed_paths(checkout, before, written)):
            original = index_entry(checkout, before, path)
            staged = index_entry(checkout, current, path)
            if staged != original:
                entries[path] = merge_index_entry(checkout, staged, index_entry(checkout, written, path), original, path)

        files = writes.get("files_written_by_git", {})
        for path, version in writes["files_before"].items():
            current_version = file_version(checkout / path)
            if path in files:
                if current_version != files[path]:
                    raise worktree_edit(path)
            elif current_version != version and (path not in plan["before"]
                                                 or live_text(checkout / path) != plan["before"][path]):
                raise worktree_edit(path)

        restored_index = write_index_tree(checkout, current, entries, trial) if entries else current
        if files:
            restored = {path: index_entry(checkout, gave, path) for path in files}
            worktree_before = write_index_tree(checkout, written, restored, trial)
            _ = git(checkout, "read-tree", written, environment=trial)
            refresh_index(checkout, trial)
            _ = git(checkout, "read-tree", "-m", "-u", written, worktree_before, environment=trial)
        if restored_index != current:
            _ = git(checkout, "read-tree", "-i", "-m", current, restored_index)


def tree_without(checkout: Path, tree: str, paths: Iterable[str], environment: dict[str, str]) -> str:
    return write_index_tree(checkout, tree, dict.fromkeys(paths, ""), environment)


def check_move(checkout: Path, move: CheckoutMove, pending: LockedJournal, *,
               replace_registry: bool = False, registry_move: bool = False,
               configuration_pair: bool = False,
               replay_registry: RegistryReplay = registry_rows.replay_pending) -> WaitingRows:
    """Check the move on a private index before Git changes the checkout."""
    from scripts.production.production_doc import require_no_live_file_conflicts
    require_no_live_file_conflicts(checkout, move.tip)
    index = index_path(checkout)
    folder = (build_folders.tool_folder("models-ff-index") if registry_move
              else tempfile.TemporaryDirectory(prefix="waiting-rows-index-"))
    with folder as directory:
        trial = Path(directory) / "index"
        environment = {**os.environ, "GIT_INDEX_FILE": str(trial)}
        git_index.private_copy(index, trial)
        index_before = git(checkout, "write-tree", environment=environment).strip()
        staged = changed_paths(checkout, move.head, index_before)
        if configuration_pair and (overlap := staged.intersection(ROLE_CONFIGURATION_PATHS)):
            raise staged_overlap(min(overlap))
        plan = hold(checkout, move, pending, replace_registry=replace_registry, replay_registry=replay_registry,
                    configuration_pair=configuration_pair)
        target_entries = {path: index_entry(checkout, move.tip, path) for path in plan["after"]}
        merged_entries: dict[str, str] = {}
        for path in sorted(staged & target_entries.keys()):
            try:
                merged_entries[path] = merge_index_entry(checkout, index_entry(checkout, index_before, path),
                                                         index_entry(checkout, move.head, path), target_entries[path], path)
            except OSError:
                raise OSError(f"staged settings prevent the move: {path}. "
                              + f"Inspect it with git diff --cached -- {shlex.quote(path)}") from None
        target = write_index_tree(checkout, move.tip, merged_entries, environment) if merged_entries else move.tip
        target_entries.update(merged_entries)
        removed = [path for path, entry in target_entries.items() if not entry]
        source = tree_without(checkout, move.head, removed, environment) if removed else move.head
        dirty = set(git(checkout, "diff-files", "--name-only", "--no-renames", "-z", "--").split("\0"))
        # Git skips these entries in diff-files but checks them during the move.
        flags = git(checkout, "ls-files", "-v", "-z").split("\0")
        hidden = {item[2:] for item in flags if item and (item[0].islower() or item[0] == "S")}
        candidates = (changed_paths(checkout, move.head, move.tip) & (dirty | hidden)) - staged - target_entries.keys()
        versions = {name: file_version(checkout / name) for name in candidates}
        matches = matching_worktree_entries(checkout, move.tip, candidates,
                                           build_folders.held_build_folder_descriptors())
        entries = index_changes(target, {**target_entries, **matches})
        git_index.private_copy(index, trial)
        rows = WaitingRows(source, target, index_before, index_before, index_before, entries,
                           {name: versions[name] for name in matches}, plan)
        give(checkout, rows, environment)
        gave = git(checkout, "write-tree", environment=environment).strip()
        _ = git(checkout, "read-tree", "--dry-run", "-m", "-u", source, target, environment=environment)
        _ = git(checkout, "read-tree", "-i", "-m", source, target, environment=environment)
        written = git(checkout, "write-tree", environment=environment).strip()
    return replace(rows, index_after_give=gave, index_after_git=written)


def apply_move(checkout: Path, rows: WaitingRows, pending: LockedJournal) -> None:
    """Move HEAD and restore settings while the caller holds the journal lock."""
    plan = rows.plan
    source, target = plan["source"], plan["target"]
    marker = move_marker(checkout)
    paths = changed_paths(checkout, source, target) | plan["before"].keys()
    with checkout_move_lock.exclusive():
        before = {path: file_version(checkout / path) for path in paths}
        for path, version in rows.matching_files.items():
            if before[path] != version:
                raise worktree_edit(path)
        writes = MoveWrites(index_before=rows.index_before, expected_index=rows.index_after_git, files_before=before)
        write_text_atomic(marker, json.dumps({**plan, "before_index_write": True}) + "\n", new_file_mode=0o600)
        if changed := staged_paths(checkout, rows.index_before):
            raise staged_overlap(min(changed))
        plan["writes"] = writes
        try:
            write_text_atomic(marker, json.dumps(plan) + "\n")
            # Until HEAD moves, other processes read the old index; the lock makes Git commands wait (List 5889).
            plan["index_lock"] = take_index_lock(checkout)
            write_text_atomic(marker, json.dumps(plan) + "\n")
            private = private_index(checkout)
            git_index.private_copy(index_path(checkout), private)
            environment = {**os.environ, "GIT_INDEX_FILE": str(private)}
            give(checkout, rows, environment)
            writes["index_after_give"] = rows.index_after_give
            write_text_atomic(marker, json.dumps(plan) + "\n")
            _ = git(checkout, "read-tree", "-m", "-u", rows.merge_source, rows.merge_target, environment=environment)
            writes["index_after_git"] = rows.index_after_git
            written_paths = changed_paths(checkout, rows.index_after_give, rows.index_after_git)
            writes["files_written_by_git"] = {
                path: version for path in (written_paths & before.keys()) - plan["before"].keys()
                if (version := file_version(checkout / path)) != before[path]
            }
            write_text_atomic(marker, json.dumps(plan) + "\n")
            _ = git(checkout, "update-ref", "-m", f"waiting_rows: move to {target}", "HEAD", target, source)
            os.replace(private, index_path(checkout))
        finally:
            _recover_move(checkout, "HEAD", marker)
            pending.restore_rows(checkout, "HEAD")


def move_to(checkout: Path, target: str, *, fast_forward: bool = False, expected_head: str = "") -> None:
    with locked_journal(journal_path()) as pending:
        move = move_target(checkout, target, pending, fast_forward=fast_forward, expected_head=expected_head)
        if move.head != move.tip:
            apply_move(checkout, check_move(checkout, move, pending), pending)


def restore_live(checkout: Path) -> None:
    with locked_journal(journal_path()) as pending:
        pending.restore(checkout, "HEAD")


def main(arguments: list[str] | None = None) -> int:
    """Fast-forward the checkout in the current folder: `waiting_rows.py fast-forward <tip>`."""
    argv = sys.argv[1:] if arguments is None else arguments
    if len(argv) != 2 or argv[0] != "fast-forward":
        print("usage: waiting_rows.py fast-forward <tip>", file=sys.stderr)
        return 2
    checkout = Path.cwd()
    try:
        move_to(checkout, argv[1], fast_forward=True)
    except (OSError, UnicodeError) as error:
        print(f"waiting_rows: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

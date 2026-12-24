#!/usr/bin/env python3
"""Make an approved settings change live at once; the commit, push and Mac pull follow."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
import json
import os
import platform
from pathlib import Path, PurePosixPath
import shlex
import sys
import tempfile
from typing import Literal, NamedTuple, NoReturn

from scripts.lib import conf, mac_wake, main_publish, main_push_lock, models_registry
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, write_text_atomic
from scripts.lib.main_publish import start_readers as start_readers
from scripts.lib.waiting_rows import (
    CLI_TIER_LIMIT, NAMED_ROWS, ORDER_PATH, AcceptedSave, LockedJournal, SaveAction, SaveOrders,
    WaitingChange as WaitingChange, append_setting, apply_move, check_move, cli_tier_key, cli_tier_text, git,
    journal_path as journal_path, live_text, locked_journal, migrated_setting_name, model_color_host, model_color_key,
    model_color_value, move_target, named_row, publish_setting_text, published_orders, replace_value, show, tree_value,
)
from scripts.production import producer_map_rows
from scripts.whoami import agent_accounts
from scripts.whoami.note_file import InvalidAccountLabel, NumberedAccountLabel, parse_account_label

SAVE_ORDER_ENV = "LIVE_SETTINGS_SAVE_ORDER"
CREDIT_USE_STEM = "accounts"
CREDIT_USE_KEY = "codex_credit_accounts"


@dataclass(frozen=True)
class ExistingSetting:
    """The line and current value of an editable setting."""

    line: int
    value: str


@dataclass(frozen=True)
class NewModelColor:
    """The model color has no line yet and can be added."""


@dataclass(frozen=True)
class NamedRow:
    """A producer_map row: its current value, None when new."""

    value: str | None


class InheritedCliTier(Enum):
    INHERITED = "inherit"


@dataclass(frozen=True)
class CliTierSetting:
    value: str | InheritedCliTier


type Setting = ExistingSetting | NewModelColor | NamedRow | CliTierSetting


@dataclass(frozen=True)
class StagedSaves:
    """The old value of each changed key and the one order recorded for all new values."""

    replaced_values: Mapping[str, str]
    order: int


@dataclass(frozen=True)
class StagedSave:
    """The old value and the order recorded for the new value."""

    replaced_value: str
    order: int


@dataclass(frozen=True)
class UnchangedSave:
    """The requested value is already live under the journal lock."""


def check_value_line(stem: str, key: str, value: str) -> None:
    if value and value.splitlines() != [value]:
        raise conf.Unusable(f"{stem}: {key}: value must fit on one line")
    if stem == CREDIT_USE_STEM and key == agent_accounts.CLAUDE_CREDIT_USE_KEY:
        _ = _claude_credit_accounts(value)


def _claude_credit_accounts(value: str) -> agent_accounts.AllClaudeCreditAccounts | agent_accounts.NamedClaudeCreditAccounts:
    try:
        return agent_accounts.parse_claude_credit_accounts(value)
    except ValueError as error:
        raise conf.Unusable(f"{agent_accounts.CLAUDE_CREDIT_USE_KEY}: {error}") from error


@dataclass(frozen=True)
class StagedCreditUse:
    """The live credit account list and its Save order."""

    value: str
    order: int


def editable_setting(stem: str, key: str, value: str, *, accepted: bool = False,
                     checked_on_natedev: bool = False) -> ExistingSetting | NewModelColor | NamedRow:
    """Validate the change and identify the current setting; only the Mac takes a producer_map row natedev checked."""
    current_stem, _ = migrated_setting_name(stem, key)
    if current_stem != stem:
        raise conf.Unusable(f"Use {current_stem} for this Save.")
    check_value_line(stem, key, value)
    if stem == NAMED_ROWS:
        current = conf.settings(conf.path(stem).read_text(encoding="utf-8")).get(key)
        if not (checked_on_natedev and platform.system() == "Darwin"):
            producer_map_rows.check_row(key, value)
        return NamedRow(current.value if current else None)
    if stem == "statusline" and key.startswith("model."):
        if host := model_color_host(key):
            raise conf.Unusable(f"{stem}: {key}: .{host} is a host override, not a model color")
        settings = conf.settings(conf.path(stem).read_text(encoding="utf-8"))
        if (key not in settings and conf.host_override(settings, key) is None
                and conf.full_model_color_key(stem, key) and (accepted or model_color_key(stem, key))):
            if not model_color_value(value):
                raise conf.Unusable(f"{stem}: {key}: use a color in #rrggbb format")
            return NewModelColor()
    index, old = conf.editable_line(stem, key)
    conf.check(stem, key, value)
    return ExistingSetting(index, old)


def write_live(stem: str, key: str, value: str, *, accepted: bool = False) -> str:
    """Write one value now and return the value it replaced, if any."""
    setting = editable_setting(stem, key, value, accepted=accepted)
    source = conf.path(stem)
    before = source.read_text(encoding="utf-8")
    if (text := _setting_text(before, key, value, setting)) != before:
        write_text_atomic(source, text)
    return _replaced_value(setting)


def _setting_text(source: str, key: str, value: str, setting: Setting, action: SaveAction = SaveAction.SET) -> str:
    match setting:
        case ExistingSetting():
            return replace_value(source, setting.line, value) if setting.value != value else source
        case NewModelColor():
            return append_setting(source, key, value)
        case NamedRow():
            return named_row(source, key, value)
        case CliTierSetting():
            return cli_tier_text(source, key, value, action)


def _replaced_value(setting: Setting) -> str:
    value = None if isinstance(setting, NewModelColor) else setting.value
    return value.value if isinstance(value, InheritedCliTier) else value or ""


def stage_save(change: WaitingChange, *, describe: Callable[[str], str] | None = None) -> StagedSave | UnchangedSave:
    """Validate the requested value, then decide and issue its order under the lock."""
    saved = stage_saves(change.stem, (change,), describe=None if describe is None else lambda _change, old: describe(old))
    return saved if isinstance(saved, UnchangedSave) else StagedSave(saved.replaced_values[change.key], saved.order)


def stage_saves(stem: str, changes: Sequence[WaitingChange], *,
                check: Callable[[str, str], None] | None = None,
                describe: Callable[[WaitingChange, str], str] | None = None) -> StagedSaves | UnchangedSave:
    """Save several settings of one file in one step: all of them change, or none.

    `check` gets each key with its live value, also when the value is already live. An error from it stops the whole save.
    `describe` gives the message of each change from the live value.
    """
    checkout = main_publish.checkout_of(conf.path(stem))
    with locked_journal(journal_path()) as pending:
        pending.restore(checkout, "HEAD")
        rows: list[tuple[WaitingChange, Setting]] = []
        for change in changes:
            setting = _editable_change(change)
            current = None if isinstance(setting, NewModelColor) else setting.value
            previous = "<missing>" if current is None else _replaced_value(setting)
            if check is not None:
                check(change.key, previous)
            if current == (InheritedCliTier.INHERITED if change.action == SaveAction.INHERIT else change.value):
                continue
            if describe is not None:
                change = replace(change, message=describe(change, previous))
            rows.append((change, setting))
        if not rows:
            return UnchangedSave()
        order = _record_saves(pending, stem, rows)
        return StagedSaves({change.key: _replaced_value(setting) for change, setting in rows}, order)


def _editable_change(change: WaitingChange) -> ExistingSetting | NewModelColor | NamedRow | CliTierSetting:
    stem, key, value = change.stem, change.key, change.value
    if not cli_tier_key(stem, key):
        if change.action == SaveAction.INHERIT:
            raise conf.Unusable(f"{stem}.{key}: this setting cannot inherit")
        return editable_setting(stem, key, value, accepted=False)
    source = conf.path(stem)
    settings = conf.settings(source.read_text(encoding="utf-8"))
    model_key = key.removesuffix(".service_tier") + ".model"
    if model_key not in settings:
        raise conf.Unusable(f"{stem}.{key}: {model_key} is missing")
    if override := conf.host_override(settings, key):
        raise conf.Unusable(f"{stem}.{key}: {override} is a host override")
    setting = settings.get(key)
    if change.action == SaveAction.SET:
        check_value_line(stem, key, value)
        choices = CLI_TIER_LIMIT.removeprefix("# one of: ").split(", ")
        if value not in choices:
            raise conf.Unusable(f"{stem}.{key}: expected one of {', '.join(choices)}")
        if setting is not None:
            conf.check(stem, key, value)
    return CliTierSetting(setting.value if setting is not None else InheritedCliTier.INHERITED)


def credit_use_account(label: str) -> NumberedAccountLabel | InvalidAccountLabel:
    """Check the canonical numbered label used in a credit list."""
    try:
        parsed = parse_account_label(label)
    except ValueError:
        return InvalidAccountLabel(label)
    return parsed if isinstance(parsed, NumberedAccountLabel) and parsed.label == label else InvalidAccountLabel(label)


def is_credit_account_label(label: str, tool: Literal["claude", "codex"]) -> bool:
    account = credit_use_account(label)
    return isinstance(account, NumberedAccountLabel) and account.tool == tool


def is_codex_credit_label(label: str) -> bool:
    return is_credit_account_label(label, "codex")


def credit_use_key(tool: Literal["claude", "codex"]) -> str:
    return agent_accounts.CLAUDE_CREDIT_USE_KEY if tool == "claude" else CREDIT_USE_KEY


def stage_credit_use(label: str, enabled: bool, *,
                     describe: Callable[[str, str], str]) -> StagedCreditUse | UnchangedSave:
    """Change one account in the live list under the settings journal lock."""
    account = credit_use_account(label)
    if isinstance(account, InvalidAccountLabel):
        raise conf.Unusable("Use a codexN label or a claudeN label for credit use.")
    stem, key = CREDIT_USE_STEM, credit_use_key(account.tool)
    checkout = main_publish.checkout_of(conf.path(stem))
    with locked_journal(journal_path()) as pending:
        pending.restore(checkout, "HEAD")
        line, current = conf.editable_line(stem, key)
        all_claude = False
        labels: set[str]
        if account.tool == "claude":
            allowed = _claude_credit_accounts(current)
            all_claude = isinstance(allowed, agent_accounts.AllClaudeCreditAccounts)
            labels = set(allowed.labels) if isinstance(allowed, agent_accounts.NamedClaudeCreditAccounts) else set()
        else:
            labels = set(current.split()) - {"none"}
        if (all_claude or label in labels) == enabled:
            return UnchangedSave()
        if all_claude:
            from scripts.accounts.accounts import claude_status_labels

            labels = set(claude_status_labels())
        updated = labels | {label} if enabled else labels - {label}
        value = " ".join(sorted(updated)) or "none"
        check_value_line(stem, key, value)
        conf.check(stem, key, value)
        change = WaitingChange(stem, key, value, describe(current, value))
        return StagedCreditUse(value, _record_saves(pending, stem, [(change, ExistingSetting(line, current))]))


def _record_saves(pending: LockedJournal, stem: str, rows: Sequence[tuple[WaitingChange, Setting]]) -> int:
    """Give one order to the validated changes of one file, then record and apply them under the journal lock."""
    order = pending.last_order + 1
    _write_rows(pending, stem,
                [(change.key, setting, AcceptedSave(order, change.value, action=change.action)) for change, setting in rows],
                waiting=[replace(change, save_order=order) for change, _ in rows])
    return order


def _write_rows(pending: LockedJournal, stem: str, rows: Sequence[tuple[str, Setting, AcceptedSave]],
                *, waiting: Sequence[WaitingChange] = ()) -> None:
    """Record all rows in the journal, then write the file one time.

    After a stop between the two writes, the next restore applies all rows. After a failed write of the journal
    or the file, the earlier journal returns, so no later restore applies a row of the failed save.
    """
    path = conf.path(stem)
    source = text = path.read_text(encoding="utf-8")
    before = deepcopy(pending)
    # An existing setting has a line number from the unchanged file, so the rows that can move lines come last.
    for key, setting, save in sorted(rows, key=lambda row: not isinstance(row[1], ExistingSetting)):
        text = _setting_text(text, key, save.value, setting, save.action)
        _ = pending.accept(stem, key, save)
    pending.changes.extend(waiting)
    try:
        pending.save()
    except AtomicDurabilityUnconfirmed as error:
        # The journal on disk has the new rows, but the file does not have their values.
        _return_journal(before, error)
    if text == source:
        return
    try:
        write_text_atomic(path, text)
    except AtomicDurabilityUnconfirmed:
        # The file has all the new values, so the journal keeps them.
        raise
    except OSError as error:
        _return_journal(before, error)


def _return_journal(before: LockedJournal, error: OSError) -> NoReturn:
    """Save the earlier journal, then raise the error of the failed save, also when this write fails."""
    try:
        before.save()
    except OSError as second:
        raise error from second
    raise error


def _commit_row(checkout: Path, relative: str, change: WaitingChange, orders: SaveOrders, pending: LockedJournal) -> None:
    """Commit only this row onto HEAD; other waiting rows stay live and uncommitted."""
    entry = git(checkout, "ls-tree", "HEAD", "--", relative)
    head = show(checkout, "HEAD", relative) if entry else ""
    if change.stem == NAMED_ROWS:
        text = named_row(head, change.key, change.value)
    else:
        text = publish_setting_text(head, live_text(checkout / relative) or "", change)
    mode = entry.split()[0] if entry else "100644"
    orders.setdefault(change.stem, {})[change.key] = change.save_order
    parent = git(checkout, "rev-parse", "HEAD").strip()
    with tempfile.TemporaryDirectory(prefix="live-settings-index-") as directory:
        environment = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        _ = git(checkout, "read-tree", parent, environment=environment)
        for path, permissions, contents in (
                (relative, mode, text), (ORDER_PATH, "100644", json.dumps(orders, indent=2, sort_keys=True) + "\n")):
            blob = git(checkout, "hash-object", "-w", "--stdin", input_text=contents).strip()
            _ = git(checkout, "update-index", "--add", "--cacheinfo", f"{permissions},{blob},{path}", environment=environment)
        tree = git(checkout, "write-tree", environment=environment).strip()
    commit = git(checkout, "commit-tree", tree, "-p", parent, input_text=change.message).strip()
    move = move_target(checkout, commit, pending, fast_forward=True)
    apply_move(checkout, check_move(checkout, move, pending), pending)


def _publish_rows(checkout: Path, pending: LockedJournal, changes: list[WaitingChange]) -> list[str]:
    """Commit each Save whose order is still current and has not reached HEAD."""
    lines: list[str] = []
    orders = published_orders(checkout, "HEAD")
    for change in changes:
        committed = orders.get(change.stem, {}).get(change.key, 0)
        if change.save_order < pending.order(change.stem, change.key):
            lines.append(f"main: {change.key}={change.value} has a newer live value; no commit")
        elif change.save_order > committed:
            relative = str(conf.path(change.stem).resolve().relative_to(checkout.resolve()))
            _commit_row(checkout, relative, change, orders, pending)
    return lines


def publish(checkout: Path, *, wait: bool, sync_mac: bool = True) -> list[str] | None:
    """Publish waiting changes. Return None if the lock is busy and wait is False."""
    with ExitStack() as locks:
        try:
            locks.enter_context(main_push_lock.main_push_lock(checkout, wait=wait))
        except BlockingIOError:
            return None
        main_publish.ready(checkout, fetch_limit=main_publish.CommandTimeLimit(_seconds("fetch_seconds")))
        with locked_journal(journal_path()) as pending:
            pending.restore(checkout, "HEAD")
            changes = list(pending.changes)
            lines = _publish_rows(checkout, pending, changes)
        pushed, detail = main_publish.push(checkout, time_limit=main_publish.CommandTimeLimit(_seconds("push_seconds")))
        if not pushed:
            raise main_publish.Refusal(f"main: {detail}")
        lines.append(f"main: {detail}")
        with locked_journal(journal_path()) as pending:
            retained = [change for change in pending.changes if change not in changes]
            if retained != pending.changes:
                pending.changes = retained
                pending.save()
    if not sync_mac:
        return lines
    label = " ".join(f"{change.stem}.{change.key}" for change in changes) or "main"
    return [*lines, pull_mac(checkout, label)]


def publish_waiting() -> list[str]:
    """Publish waiting /tune changes and registry rows when no merge runs and main is free; never wait."""
    lines: list[str] = []
    try:
        with locked_journal(journal_path()) as pending:
            first = next((change for change in pending.changes if change.publish_on_main), None)
        if first is not None:
            checkout = main_publish.checkout_of(conf.path(first.stem).resolve())
            if main_push_lock.merge_running(checkout):
                lines.append("settings wait for the running merge, which adds them to main")
            else:
                lines += publish(checkout, wait=False) or []
    except (OSError, main_publish.Refusal, conf.Unusable) as error:
        lines.append(f"settings not on main yet: {' '.join(str(error).split())}")
    try:
        if models_registry.publish_pending(models_registry.registry_path(), leave_to_merge=True):
            lines.append("registry rows published")
    except OSError as error:
        lines.append(f"registry rows not on main yet: {' '.join(str(error).split())}")
    return lines


class MergePublication(NamedTuple):
    """What a merge push did with the waiting rows."""

    lines: list[str]
    failed: bool


def _shares_git(path: Path, common: Path) -> bool:
    """True when `path` is in the repository whose Git common directory is `common`."""
    try:
        return main_push_lock.common_directory(path) == common
    except OSError:
        return False


def publish_in_merge(repository: Path) -> MergePublication:
    """Publish the waiting rows of `repository` inside a merge's main push lock hold; never raise.

    Rows of another repository wait for the notes timer. A failure leaves the rows waiting for it.
    """
    lines: list[str] = []
    failed = False
    try:
        common = main_push_lock.common_directory(repository)
    except OSError as error:
        return MergePublication([f"settings not on main yet: {' '.join(str(error).split())}"], True)
    try:
        with locked_journal(journal_path()) as pending:
            first = next((change for change in pending.changes if change.publish_on_main), None)
        if first is not None and _shares_git(conf.path(first.stem).resolve().parent, common):
            checkout = main_publish.checkout_of(conf.path(first.stem).resolve())
            lines += publish(checkout, wait=True, sync_mac=False) or []
    except (OSError, main_publish.Refusal, conf.Unusable) as error:
        lines.append(f"settings not on main yet: {' '.join(str(error).split())}; the notes timer tries again")
        failed = True
    try:
        registry = models_registry.registry_path()
        if _shares_git(registry.resolve().parent, common) and models_registry.publish_pending(registry):
            lines.append("registry rows published")
    except OSError as error:
        lines.append(f"registry rows not on main yet: {' '.join(str(error).split())}; the notes timer tries again")
        failed = True
    return MergePublication(lines, failed)


def pull_mac(checkout: Path, label: str) -> str:
    outcome = main_publish.pull_mac(checkout, ssh_program=os.environ.get("ZONE_SSH") or "ssh",
                                    time_limit=main_publish.CommandTimeLimit(_seconds("mac_pull_seconds")))
    if isinstance(outcome, main_publish.MacPulled):
        main_publish.clear_pull_only()
        return "mac: pulled"
    main_publish.queue_pull_only(label, outcome.reason,
                                 pulls=(main_publish.MacCheckoutPull(PurePosixPath("~/.claude"), checkout),))
    _ = mac_wake.start()
    return f"mac: queued ({outcome.reason}); it goes out as soon as the Mac answers"


# natedev checked the producer_map row against its staff record; the Mac has none.
CHECKED_ON_NATEDEV = "--checked-on-natedev"


class MacWriteSuperseded(StrEnum):
    NEWER_SAVE = "mac: a newer Save is already live"


def write_mac(stem: str, key: str, value: str, *, order: int) -> str | MacWriteSuperseded:
    """Write the value live on the Mac now; the Mac pull brings the commit later."""
    return write_mac_values(stem, {key: value}, order=order)


def write_mac_values(stem: str, values: Mapping[str, str], *, order: int) -> str | MacWriteSuperseded:
    """Write all values of one save live on the Mac in one step."""
    from scripts.mac_test import mac_transport

    arguments = [stem, *(word for row in values.items() for word in row)]
    if any(conf.full_model_color_key(stem, key) for key in values):
        arguments.insert(0, "--accepted-model-color")
    if stem == NAMED_ROWS:
        arguments.insert(0, CHECKED_ON_NATEDEV)
    command = (f'{SAVE_ORDER_ENV}={order} "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/live_settings.py" '
               + shlex.join(arguments))
    done = mac_transport.run_mac_command((), command, lambda argv: main_publish.ssh(
        argv[-1], ssh_program=os.environ.get("ZONE_SSH") or "ssh",
        time_limit=main_publish.CommandTimeLimit(_seconds("mac_write_seconds"))))
    if not isinstance(done, mac_transport.MacCommandExited) or done.status:
        reason = done if isinstance(done, str) else mac_transport.failure_line(done)
        return f"mac: not live yet ({reason}); the Mac pull brings it"
    if done.output.strip() == MacWriteSuperseded.NEWER_SAVE:
        return MacWriteSuperseded.NEWER_SAVE
    return "mac: live now: " + " ".join(f"{key}={value}" for key, value in values.items())


def _seconds(key: str) -> int:
    return conf.read_or_repository("live_settings").whole(key)


def _cli_edit(command: str, action_word: str, reason: str, *rows: str) -> int:
    action = SaveAction(action_word)
    if len(rows) < 2 or len(rows) % 2:
        raise ValueError("CLI changes need key and value pairs")
    changes = [WaitingChange("cli", key, value, "", action=action)
               for key, value in zip(rows[::2], rows[1::2], strict=True)]
    if command == "cli-check":
        for change in changes:
            _ = _editable_change(change)
        return 0
    for change in changes:
        value_label = change.value if change.action == SaveAction.SET else "inherit"
        _ = stage_save(change, describe=lambda old: f"tune(cli): {change.key} {old} -> {value_label}\n\n{reason}")
    print("main: waiting; the next merge or the notes timer adds this row")
    return 0


def main(arguments: list[str] | None = None) -> int:
    argv = sys.argv[1:] if arguments is None else arguments
    if len(argv) >= 3 and argv[0] in ("cli-check", "cli-save"):
        try:
            return _cli_edit(argv[0], argv[1], argv[2], *argv[3:])
        except (conf.InvalidKey, OSError, ValueError, main_publish.Refusal) as error:
            print(f"default_models: {error}", file=sys.stderr)
            return 1
    accepted = argv[:1] == ["--accepted-model-color"]
    if accepted:
        argv = argv[1:]
    checked_on_natedev = argv[:1] == [CHECKED_ON_NATEDEV]
    if checked_on_natedev:
        argv = argv[1:]
    if len(argv) < 3 or len(argv) % 2 == 0:
        print(f"usage: live_settings.py [--accepted-model-color | {CHECKED_ON_NATEDEV}] <stem> <key> <value> [<key> <value> ...]",
              file=sys.stderr)
        return 2
    try:
        stem, values = argv[0], dict(zip(argv[1::2], argv[2::2], strict=True))
        order = int(os.environ.get(SAVE_ORDER_ENV, "0"))
        if order < 0 or (order == 0 and platform.system() == "Darwin"):
            raise ValueError("the Mac needs a positive Save order from natedev")
        checkout = main_publish.checkout_of(conf.path(stem))
        with locked_journal(journal_path()) as pending:
            pending.restore(checkout, "HEAD")
            if all(order < pending.order(stem, key) for key in values):
                print(MacWriteSuperseded.NEWER_SAVE)
            rows: list[tuple[str, Setting, AcceptedSave]] = []
            for key, value in values.items():
                current = pending.order(stem, key)
                if current and order <= current:
                    # A newer Save of this key stays.
                    continue
                setting = editable_setting(stem, key, value, accepted=accepted, checked_on_natedev=checked_on_natedev)
                if not order and not isinstance(setting, NewModelColor) and setting.value == value:
                    continue
                base = tree_value(checkout, "HEAD", stem, key) if not order else None
                rows.append((key, setting, AcceptedSave(order, value, base)))
            if rows:
                _write_rows(pending, stem, rows)
    except (conf.InvalidKey, OSError, ValueError, main_publish.Refusal) as error:
        print(f"live_settings: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

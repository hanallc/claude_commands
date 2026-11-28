#!/usr/bin/env python3
"""Make an approved settings change live at once; the commit, push and Mac pull follow."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from enum import StrEnum
import json
import os
import platform
from pathlib import Path, PurePosixPath
import shlex
import subprocess
import sys
import tempfile

from scripts.lib import conf, mac_wake, main_publish, main_push_lock, models_registry
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.waiting_rows import (
    NAMED_ROWS, ORDER_PATH, RUN_LIMIT_PREFIX, AcceptedSave, LockedJournal, RemoveValue, SaveOrders,
    SettingEdit, SetValue, WaitingChange as WaitingChange, apply_move, check_move, git,
    journal_path as journal_path, live_text, locked_journal, migrated_setting_name, model_color_host, model_color_key,
    model_color_value, move_target, named_row, publish_setting_text, published_orders, remove_setting, run_limit_key,
    run_limit_mark, run_limit_template, setting_matches, setting_text, show, tree_value,
)
from scripts.production import producer_map_rows

SAVE_ORDER_ENV = "LIVE_SETTINGS_SAVE_ORDER"


@dataclass(frozen=True)
class SettingValue:
    """The current value of an editable setting."""

    value: str | None


@dataclass(frozen=True)
class NamedRow:
    """A producer_map row: its current value, None when new, and the name comment at the end of its line."""

    value: str | None
    comment: str


@dataclass(frozen=True)
class StagedSave:
    """The old value and the order recorded for the new value."""

    replaced_value: str
    order: int
    added_run_limit: bool = False


@dataclass(frozen=True)
class UnchangedSave:
    """The requested value is already live under the journal lock."""


def editable_setting(stem: str, key: str, value: str, *, accepted: bool = False,
                     comment: str | None = None, natedev_run_limit: bool = False) -> SettingValue | NamedRow:
    """Validate the change and identify the current setting; only the Mac takes natedev's name comment unchecked."""
    current_stem, _ = migrated_setting_name(stem, key)
    if current_stem != stem:
        raise conf.Unusable(f"Use {current_stem} for this Save.")
    if stem == NAMED_ROWS:
        current = conf.settings(conf.path(stem).read_text(encoding="utf-8")).get(key)
        trusted = comment if comment is not None and platform.system() == "Darwin" else None
        return NamedRow(current.value if current else None,
                        trusted if trusted is not None else producer_map_rows.checked_comment(key, value))
    if stem == "statusline" and key.startswith("model."):
        if host := model_color_host(key):
            raise conf.Unusable(f"{stem}: {key}: .{host} is a host override, not a model color")
        settings = conf.settings(conf.path(stem).read_text(encoding="utf-8"))
        if (key not in settings and conf.host_override(stem, settings, key) is None
                and conf.full_model_color_key(stem, key) and (accepted or model_color_key(stem, key))):
            if not model_color_value(value):
                raise conf.Unusable(f"{stem}: {key}: use a color in #rrggbb format")
            return SettingValue(None)
    if run_limit_key(stem, key):
        source = conf.path(stem)
        text = source.read_text(encoding="utf-8")
        settings = conf.settings(text)
        if key not in settings:
            if (candidate := conf.host_override(stem, settings, key)) is not None:
                raise conf.Unusable(f"{stem}: {key}: has host override {candidate}")
            lines = text.splitlines()
            limit = run_limit_template(lines, run_limit_mark(lines))
            if not limit:
                raise conf.Unusable(f"{stem}: {key}: the run limit template is missing")
            config = conf.ConfigRead(stem, source, {key: conf.Setting(value, limit, 0)}, repository_allowed=False)
            _ = config.value(key, int, recover_invalid=False)
            name = key.removeprefix(RUN_LIMIT_PREFIX)
            if not natedev_run_limit and not _known_repository(name):
                raise conf.Unusable(f"{stem}: {key}: unknown repository {name}")
            return SettingValue(None)
    _, old = conf.editable_line(stem, key)
    conf.check(stem, key, value)
    return SettingValue(old)


def _editable_removal(stem: str, key: str) -> SettingValue:
    current_stem, _ = migrated_setting_name(stem, key)
    if current_stem != stem:
        raise conf.Unusable(f"Use {current_stem} for this Save.")
    if not run_limit_key(stem, key):
        raise conf.Unusable(f"{stem}: {key}: removal is not allowed")
    text = conf.path(stem).read_text(encoding="utf-8")
    if run_limit_mark(text.splitlines()) is None:
        raise conf.Unusable(f"{stem}: {key}: removal is not allowed")
    settings = conf.settings(text)
    if key not in settings:
        if (candidate := conf.host_override(stem, settings, key)) is not None:
            raise conf.Unusable(f"{stem}: {key}: has host override {candidate}")
        return SettingValue(None)
    if key in conf.settings(remove_setting(stem, text, key)):
        raise conf.Unusable(f"{stem}: {key}: multiple rows have this key")
    _, old = conf.editable_line(stem, key)
    return SettingValue(old)


def _known_repository(name: str) -> bool:
    from scripts.build_queue import limits_view

    return limits_view.known_repository(name)


def write_live(stem: str, key: str, edit: SetValue, *, accepted: bool = False) -> str:
    """Write one value now and return the value it replaced, if any."""
    setting = editable_setting(stem, key, edit.value, accepted=accepted)
    if setting.value is None and run_limit_key(stem, key):
        raise conf.Unusable(f"{stem}: {key}: use Save to add a run limit")
    return _write_setting(stem, key, edit, setting)


def _write_setting(stem: str, key: str, edit: SettingEdit, setting: SettingValue | NamedRow) -> str:
    source = conf.path(stem)
    if isinstance(setting, NamedRow):
        assert isinstance(edit, SetValue)
        write_text_atomic(source, named_row(source.read_text(encoding="utf-8"), key, edit.value, setting.comment))
    elif not setting_matches(edit, setting.value):
        write_text_atomic(source, setting_text(stem, source.read_text(encoding="utf-8"), key, edit))
    return setting.value or ""


def stage_save(change: WaitingChange, *, describe: Callable[[str], str] | None = None) -> StagedSave | UnchangedSave:
    """Validate the requested value, then decide and issue its order under the lock."""
    stem, key, edit = change.stem, change.key, change.edit
    checkout = main_publish.checkout_of(conf.path(stem))
    with locked_journal(journal_path()) as pending:
        pending.restore(checkout, "HEAD")
        setting = (_editable_removal(stem, key) if isinstance(edit, RemoveValue)
                   else editable_setting(stem, key, edit.value, accepted=False))
        current = setting.value
        if setting_matches(edit, current):
            return UnchangedSave()
        old = "<missing>" if current is None else current
        order = pending.last_order + 1
        _ = pending.accept_edit(stem, key, order, edit, current=current)
        accepted = pending.accepted[stem][key]
        assert isinstance(accepted, AcceptedSave)
        message = change.message if describe is None else describe(old)
        pending.changes.append(replace(change, message=message, save_order=order))
        pending.save()
        return StagedSave(_write_setting(stem, key, edit, setting), order, added_run_limit=accepted.added_run_limit)


def _commit_row(checkout: Path, relative: str, change: WaitingChange, orders: SaveOrders, pending: LockedJournal) -> None:
    """Commit only this row onto HEAD; other waiting rows stay live and uncommitted."""
    entry = git(checkout, "ls-tree", "HEAD", "--", relative)
    head = show(checkout, "HEAD", relative) if entry else ""
    if change.stem == NAMED_ROWS:
        assert isinstance(change.edit, SetValue)
        value = change.edit.value
        text = named_row(head, change.key, value, producer_map_rows.name_comment(change.key, value))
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
            detail = f"{change.key}={change.edit.value}" if isinstance(change.edit, SetValue) else f"{change.key} removed"
            lines.append(f"main: {detail} has a newer live value; no commit")
        elif change.save_order > committed:
            relative = str(conf.path(change.stem).resolve().relative_to(checkout.resolve()))
            _commit_row(checkout, relative, change, orders, pending)
    return lines


def publish(checkout: Path, *, wait: bool) -> list[str] | None:
    """Publish waiting changes and request a Mac pull. Return None if the lock is busy and wait is False."""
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
            tip = git(checkout, "rev-parse", "HEAD").strip()
        pushed, detail = main_publish.push(checkout, time_limit=main_publish.CommandTimeLimit(_seconds("push_seconds")))
        if not pushed:
            raise main_publish.Refusal(f"main: {detail}")
        lines.append(f"main: {detail}")
        with locked_journal(journal_path()) as pending:
            pending.restore(checkout, "HEAD", confirmed_main=tip)
            retained = [change for change in pending.changes if change not in changes]
            if retained != pending.changes:
                pending.changes = retained
                pending.save()
    label = " ".join(f"{change.stem}.{change.key}" for change in changes) or "main"
    return [*lines, pull_mac(checkout, label)]


def publish_waiting() -> list[str]:
    """Publish waiting /tune changes and registry rows when main is free; never wait for main."""
    lines: list[str] = []
    try:
        with locked_journal(journal_path()) as pending:
            first = next((change for change in pending.changes if change.publish_on_main), None)
        if first is not None:
            lines += publish(main_publish.checkout_of(conf.path(first.stem).resolve()), wait=False) or []
    except (OSError, main_publish.Refusal, conf.Unusable) as error:
        lines.append(f"settings not on main yet: {' '.join(str(error).split())}")
    try:
        if models_registry.publish_pending(models_registry.registry_path()):
            lines.append("registry rows published")
    except OSError as error:
        lines.append(f"registry rows not on main yet: {' '.join(str(error).split())}")
    return lines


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


class MacWriteSuperseded(StrEnum):
    NEWER_SAVE = "mac: a newer Save is already live"


def write_mac(stem: str, key: str, edit: SettingEdit, *, order: int,
              added_run_limit: bool = False) -> str | MacWriteSuperseded:
    """Write the value live on the Mac now; the Mac pull brings the commit later."""
    arguments = ["--remove", stem, key] if isinstance(edit, RemoveValue) else [stem, key, edit.value]
    if conf.full_model_color_key(stem, key):
        arguments.insert(0, "--accepted-model-color")
    if added_run_limit:
        arguments.insert(0, "--natedev-run-limit")
    if stem == NAMED_ROWS:
        assert isinstance(edit, SetValue)
        arguments[:0] = ["--name-comment", producer_map_rows.name_comment(key, edit.value)]
    command = (f'{SAVE_ORDER_ENV}={order} "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/live_settings.py" '
               + shlex.join(arguments))
    done = main_publish.ssh(command, ssh_program=os.environ.get("ZONE_SSH") or "ssh",
                            time_limit=main_publish.CommandTimeLimit(_seconds("mac_write_seconds")))
    if isinstance(done, str) or done.returncode:
        reason = done if isinstance(done, str) else main_publish.first_line(done)
        return f"mac: not live yet ({reason}); the Mac pull brings it"
    if done.stdout.strip() == MacWriteSuperseded.NEWER_SAVE:
        return MacWriteSuperseded.NEWER_SAVE
    return f"mac: live now: {key} removed" if isinstance(edit, RemoveValue) else f"mac: live now: {key}={edit.value}"


def start_readers(stem: str) -> list[str]:
    """Run each notes part that reads this file now, in its own session; do not wait for it."""
    pairs = (pair.partition(":") for pair in conf.read_or_repository("live_settings").words("readers"))
    job = Path(__file__).resolve().parents[1] / "maintenance/agent_notes_job.py"
    lines: list[str] = []
    for part in (part for file, _, part in pairs if file == stem):
        _ = subprocess.Popen([str(Path(__file__).resolve().parent / "py"), str(job), "--now", part],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        lines.append(f"started now: the {part} pass")
    return lines


def _seconds(key: str) -> int:
    return conf.read_or_repository("live_settings").whole(key)


def main(arguments: list[str] | None = None) -> int:
    argv = sys.argv[1:] if arguments is None else arguments
    # Natedev checks the repository before it sends this flag.
    # A local call changes only the Mac. Natedev's journal never publishes that change.
    natedev_run_limit = argv[:1] == ["--natedev-run-limit"]
    accepted_model_color = argv[:1] == ["--accepted-model-color"]
    if accepted_model_color or natedev_run_limit:
        argv = argv[1:]
    comment = argv[1] if argv[:1] == ["--name-comment"] and len(argv) > 1 else None
    if comment is not None:
        argv = argv[2:]
    remove = argv[:1] == ["--remove"]
    if len(argv) != 3 or (remove and (accepted_model_color or natedev_run_limit or comment is not None)):
        print("usage: live_settings.py [--accepted-model-color | --name-comment <comment> | --natedev-run-limit]"
              + " <stem> <key> <value>\n"
              + "       live_settings.py --remove <stem> <key>",
              file=sys.stderr)
        return 2
    try:
        order = int(os.environ.get(SAVE_ORDER_ENV, "0"))
        on_mac = platform.system() == "Darwin"
        if order < 0 or (order == 0 and on_mac):
            raise ValueError("the Mac needs a positive Save order from natedev")
        stem, key = argv[1:] if remove else argv[:2]
        edit = RemoveValue() if remove else SetValue(argv[2])
        if natedev_run_limit and (not on_mac or not run_limit_key(stem, key)):
            raise ValueError("--natedev-run-limit needs a run limit value on the Mac")
        checkout = main_publish.checkout_of(conf.path(stem))
        with locked_journal(journal_path()) as pending:
            pending.restore(checkout, "HEAD")
            committed = published_orders(checkout, "HEAD").get(stem, {}).get(key, 0)
            current = max(pending.order(stem, key), committed)
            if order < current:
                print(MacWriteSuperseded.NEWER_SAVE)
            elif not current or order > current:
                setting = (_editable_removal(stem, key) if isinstance(edit, RemoveValue) else editable_setting(
                    stem, key, edit.value, accepted=accepted_model_color, comment=comment,
                    natedev_run_limit=natedev_run_limit))
                if not order and setting_matches(edit, setting.value):
                    return 0
                base = tree_value(checkout, "HEAD", stem, key) if not order else None
                _ = pending.accept_edit(stem, key, order, edit, current=setting.value, legacy_base=base)
                pending.save()
                _ = _write_setting(stem, key, edit, setting)
    except (conf.InvalidKey, OSError, ValueError, main_publish.Refusal) as error:
        print(f"live_settings: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

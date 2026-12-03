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
from enum import Enum, StrEnum
import json
import os
import platform
from pathlib import Path, PurePosixPath
import shlex
import subprocess
import sys
import tempfile
from typing import Literal, NamedTuple, TypedDict, cast

from scripts.lib import conf, mac_wake, main_publish, main_push_lock, models_registry
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.lib.waiting_rows import (
    CLI_TIER_LIMIT, NAMED_ROWS, ORDER_PATH, AcceptedSave, CheckoutMove, LockedJournal, SaveAction, SaveOrders,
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
    """A producer_map row: its current value, None when new, and the name comment at the end of its line."""

    value: str | None
    comment: str


class InheritedCliTier(Enum):
    INHERITED = "inherit"


@dataclass(frozen=True)
class CliTierSetting:
    value: str | InheritedCliTier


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
                     comment: str | None = None) -> ExistingSetting | NewModelColor | NamedRow:
    """Validate the change and identify the current setting; only the Mac takes natedev's name comment unchecked."""
    current_stem, _ = migrated_setting_name(stem, key)
    if current_stem != stem:
        raise conf.Unusable(f"Use {current_stem} for this Save.")
    check_value_line(stem, key, value)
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
            return NewModelColor()
    index, old = conf.editable_line(stem, key)
    conf.check(stem, key, value)
    return ExistingSetting(index, old)


def write_live(stem: str, key: str, value: str, *, accepted: bool = False) -> str:
    """Write one value now and return the value it replaced, if any."""
    setting = editable_setting(stem, key, value, accepted=accepted)
    return _write_setting(stem, key, value, setting)


def _write_setting(stem: str, key: str, value: str, setting: ExistingSetting | NewModelColor | NamedRow) -> str:
    source = conf.path(stem)
    if isinstance(setting, NewModelColor):
        write_text_atomic(source, append_setting(source.read_text(encoding="utf-8"), key, value))
        return ""
    if isinstance(setting, NamedRow):
        write_text_atomic(source, named_row(source.read_text(encoding="utf-8"), key, value, setting.comment))
        return setting.value or ""
    if setting.value != value:
        write_text_atomic(source, replace_value(source.read_text(encoding="utf-8"), setting.line, value))
    return setting.value


def stage_save(change: WaitingChange, *, describe: Callable[[str], str] | None = None) -> StagedSave | UnchangedSave:
    """Validate the requested value, then decide and issue its order under the lock."""
    stem, value = change.stem, change.value
    checkout = main_publish.checkout_of(conf.path(stem))
    with locked_journal(journal_path()) as pending:
        pending.restore(checkout, "HEAD")
        setting = _editable_change(change)
        current = None if isinstance(setting, NewModelColor) else setting.value
        requested = InheritedCliTier.INHERITED if change.action == SaveAction.INHERIT else value
        if current == requested:
            return UnchangedSave()
        if describe is not None:
            previous = "<missing>" if current is None else current
            change = replace(change, message=describe(previous.value if isinstance(previous, InheritedCliTier) else previous))
        return _record_save(pending, change, setting)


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
    if override := conf.host_override(source, settings, key):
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
            from scripts.accounts.accounts import claude_status_labels_on_both_machines

            labels = set(claude_status_labels_on_both_machines())
        updated = labels | {label} if enabled else labels - {label}
        value = " ".join(sorted(updated)) or "none"
        check_value_line(stem, key, value)
        conf.check(stem, key, value)
        change = WaitingChange(stem, key, value, describe(current, value))
        saved = _record_save(pending, change, ExistingSetting(line, current))
        return StagedCreditUse(value, saved.order)


def _record_save(pending: LockedJournal, change: WaitingChange,
                 setting: ExistingSetting | NewModelColor | NamedRow | CliTierSetting) -> StagedSave:
    stem, key, value = change.stem, change.key, change.value
    order = pending.last_order + 1
    _ = pending.accept(stem, key, AcceptedSave(order, value, action=change.action))
    pending.changes.append(replace(change, save_order=order))
    pending.save()
    if isinstance(setting, CliTierSetting):
        path = conf.path(stem)
        text = path.read_text(encoding="utf-8")
        write_text_atomic(path, cli_tier_text(text, key, value, change.action))
        previous = setting.value
        return StagedSave(previous.value if isinstance(previous, InheritedCliTier) else previous, order)
    return StagedSave(_write_setting(stem, key, value, setting), order)


def _commit_row(checkout: Path, relative: str, change: WaitingChange, orders: SaveOrders, pending: LockedJournal) -> None:
    """Commit only this row onto HEAD; other waiting rows stay live and uncommitted."""
    entry = git(checkout, "ls-tree", "HEAD", "--", relative)
    head = show(checkout, "HEAD", relative) if entry else ""
    if change.stem == NAMED_ROWS:
        text = named_row(head, change.key, change.value, producer_map_rows.name_comment(change.key, change.value))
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
        pushed, detail = main_publish.push(checkout, time_limit=main_publish.CommandTimeLimit(_seconds("push_seconds")))
        if not pushed:
            raise main_publish.Refusal(f"main: {detail}")
        lines.append(f"main: {detail}")
        with locked_journal(journal_path()) as pending:
            retained = [change for change in pending.changes if change not in changes]
            if retained != pending.changes:
                pending.changes = retained
                pending.save()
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
            lines += publish(main_publish.checkout_of(conf.path(first.stem).resolve()), wait=True) or []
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


class MacWriteSuperseded(StrEnum):
    NEWER_SAVE = "mac: a newer Save is already live"


def write_mac(stem: str, key: str, value: str, *, order: int) -> str | MacWriteSuperseded:
    """Write the value live on the Mac now; the Mac pull brings the commit later."""
    arguments = [stem, key, value]
    if conf.full_model_color_key(stem, key):
        arguments.insert(0, "--accepted-model-color")
    if stem == NAMED_ROWS:
        arguments[:0] = ["--name-comment", producer_map_rows.name_comment(key, value)]
    command = (f'{SAVE_ORDER_ENV}={order} "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/live_settings.py" '
               + shlex.join(arguments))
    done = main_publish.ssh(command, ssh_program=os.environ.get("ZONE_SSH") or "ssh",
                            time_limit=main_publish.CommandTimeLimit(_seconds("mac_write_seconds")))
    if isinstance(done, str) or done.returncode:
        reason = done if isinstance(done, str) else main_publish.first_line(done)
        return f"mac: not live yet ({reason}); the Mac pull brings it"
    if done.stdout.strip() == MacWriteSuperseded.NEWER_SAVE:
        return MacWriteSuperseded.NEWER_SAVE
    return f"mac: live now: {key}={value}"


def readers_for(stems: set[str]) -> list[str]:
    pairs = (pair.partition(":") for pair in conf.read_or_repository("live_settings").words("readers"))
    return list(dict.fromkeys(reader for stem, separator, reader in pairs if stem in stems and separator and reader))


def launch_reader(reader: str) -> None:
    scripts = Path(__file__).resolve().parents[1]
    if reader == "aws-page":
        command = [str(scripts / "aws_target/aws_page.py"), "publish", "--quiet"]
    elif reader == "builds-report":
        command = [str(scripts / "build_queue/memory_feed.py"), "refresh-report"]
    else:
        command = [str(scripts / "maintenance/agent_notes_job.py"), "--now", reader]
    environment = [f"--setenv={key}={os.environ[key]}" for key in (
        "CONF_DIR", "HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "BUILD_TARGETS_STATE_DIR", "ZONE_STATE",
    ) if key in os.environ]
    done = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--service-type=exec",
                           *environment, "--", str(scripts / "lib/py"), *command],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=15)
    if done.returncode:
        raise OSError(failure_detail(done, lines=1))


class ReaderStart(NamedTuple):
    started: bool
    notice: str


def reader_start_notice(reader: str) -> ReaderStart:
    names = {"aws-page": "the AWS page", "builds-report": "the Builds report"}
    name = names.get(reader, f"the {reader} pass")
    try:
        launch_reader(reader)
    except (OSError, subprocess.TimeoutExpired) as error:
        return ReaderStart(False, f"could not start {name}: {error}")
    return ReaderStart(True, f"started now: {name}")


def start_readers(*stems: str) -> list[str]:
    """Start each reader for the changed files in a transient user service."""
    return [reader_start_notice(reader).notice for reader in readers_for(set(stems))]


class PendingConfigReaders(TypedDict):
    stems: list[str]
    started: list[str]


def reader_journal(checkout: Path) -> Path:
    return Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "live-settings-readers.json").strip())


def pending_readers(path: Path) -> dict[str, PendingConfigReaders]:
    try:
        contents = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(contents, dict):
        raise ValueError(f"{path} must contain the pending readers by commit")
    return cast(dict[str, PendingConfigReaders], contents)


def changed_config_stems(checkout: Path, move: CheckoutMove) -> list[str]:
    command = ["git", "-C", str(checkout), "diff", "--name-only", "--no-renames", "-z",
               move.head, move.tip, "--", ":(glob)config/*.conf"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, errors="surrogateescape", check=False, timeout=30)
    except subprocess.TimeoutExpired as error:
        raise OSError("The config diff took more than 30 seconds") from error
    if done.returncode:
        raise OSError(f"Cannot list the changed config files: {failure_detail(done, lines=1)}")
    return [Path(name).stem for name in done.stdout.split("\0") if name]


def retry_live_readers(checkout: Path) -> None:
    """Start pending readers for installed commits under the settings journal lock."""
    if (checkout / "config").resolve() != conf.directory().resolve():
        return
    try:
        path = reader_journal(checkout)
        pending = pending_readers(path)
        ready = {tip: batch for tip, batch in pending.items()
                 if git(checkout, "merge-base", tip, "HEAD").strip() == tip}
        readers = {tip: readers_for(set(batch["stems"])) for tip, batch in ready.items()}
        starts: dict[str, list[PendingConfigReaders]] = {}
        for tip, batch in ready.items():
            for reader in readers[tip]:
                if reader not in batch["started"]:
                    starts.setdefault(reader, []).append(batch)
        for reader, batches in starts.items():
            started, notice = reader_start_notice(reader)
            print(notice)
            if started:
                for batch in batches:
                    batch["started"].append(reader)
                write_text_atomic(path, json.dumps(pending) + "\n", new_file_mode=0o600)
        complete = [tip for tip, batch in ready.items() if set(readers[tip]) <= set(batch["started"])]
        if complete:
            for tip in complete:
                del pending[tip]
            write_text_atomic(path, json.dumps(pending) + "\n", new_file_mode=0o600)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Could not finish the config reader journal: {error}", file=sys.stderr)


def apply_live_move(checkout: Path, move: CheckoutMove, pending: LockedJournal) -> None:
    """Record changed stems before moving HEAD under the settings journal lock."""
    rows = check_move(checkout, move, pending)
    if (checkout / "config").resolve() == conf.directory().resolve():
        stems = changed_config_stems(checkout, move)
        if stems:
            path = reader_journal(checkout)
            readers = pending_readers(path)
            readers[move.tip] = PendingConfigReaders(stems=stems, started=[])
            write_text_atomic(path, json.dumps(readers) + "\n", new_file_mode=0o600)
    apply_move(checkout, rows, pending)
    retry_live_readers(checkout)


def install_live_checkout(checkout: Path, target: str, *, expected_head: str) -> None:
    """Install the approved commit and start its readers."""
    with locked_journal(journal_path()) as pending:
        move = move_target(checkout, target, pending, fast_forward=True, expected_head=expected_head)
        if move.head != move.tip:
            apply_live_move(checkout, move, pending)
        else:
            retry_live_readers(checkout)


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
    comment = argv[1] if argv[:1] == ["--name-comment"] and len(argv) > 1 else None
    if comment is not None:
        argv = argv[2:]
    if len(argv) != 3:
        print("usage: live_settings.py [--accepted-model-color | --name-comment <comment>] <stem> <key> <value>",
              file=sys.stderr)
        return 2
    try:
        stem, key, value = argv
        order = int(os.environ.get(SAVE_ORDER_ENV, "0"))
        if order < 0 or (order == 0 and platform.system() == "Darwin"):
            raise ValueError("the Mac needs a positive Save order from natedev")
        checkout = main_publish.checkout_of(conf.path(stem))
        with locked_journal(journal_path()) as pending:
            pending.restore(checkout, "HEAD")
            current = pending.order(stem, key)
            if order < current:
                print(MacWriteSuperseded.NEWER_SAVE)
            elif not current or order > current:
                setting = editable_setting(stem, key, value, accepted=accepted, comment=comment)
                if not order and not isinstance(setting, NewModelColor) and setting.value == value:
                    return 0
                base = tree_value(checkout, "HEAD", stem, key) if not order else None
                _ = pending.accept(stem, key, AcceptedSave(order, value, base))
                pending.save()
                _ = _write_setting(stem, key, value, setting)
    except (conf.InvalidKey, OSError, ValueError, main_publish.Refusal) as error:
        print(f"live_settings: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

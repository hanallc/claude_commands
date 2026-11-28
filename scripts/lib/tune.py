#!/usr/bin/env python3
"""Make one approved configuration value live at once, then publish it to main and the Mac."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import shlex
import sys

from scripts.lib import atomic_file, conf, live_settings, main_publish, waiting_rows
from scripts.build_hold.override_guard import refuse_overrides

SUBJECT = "tune("
COLOR_RECEIPTS = "accounts-color-receipts"
COLOR_ABSENCE_GUARDS = "accounts-color-absence-guards"


class RequestedValueChange(argparse.Namespace):
    file: str = ""
    key: str = ""
    value: str = ""
    why: str = ""
    user_words: str = ""
    accounts_attempt: str = ""


@dataclass(frozen=True)
class AccountsColorReceipt:
    key: str
    attempt: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[0-9a-f]{32}", self.attempt) is None:
            raise main_publish.Refusal("The Accounts attempt ID is invalid.")

    @property
    def journal_key(self) -> str:
        return f"{self.key}:{self.attempt}"


def _local_color_receipt(receipt: AccountsColorReceipt, *, guard_absence: bool) -> bool:
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        if receipt.journal_key in pending.accepted.get(COLOR_RECEIPTS, {}):
            atomic_file.sync_folder(pending.path.parent)
            return True
        if guard_absence:
            guards = pending.accepted.setdefault(COLOR_ABSENCE_GUARDS, {})
            if receipt.journal_key in guards:
                atomic_file.sync_folder(pending.path.parent)
            else:
                guards[receipt.journal_key] = waiting_rows.AcceptedOrder(pending.last_order)
                pending.save()
        return False


def confirms_accounts_color(key: str, attempt: str, *, guard_absence: bool = False) -> bool:
    """Read the exact acceptance and, if requested, prevent a late write."""
    receipt = AccountsColorReceipt(key, attempt)
    if platform.system() != "Darwin":
        return _local_color_receipt(receipt, guard_absence=guard_absence)
    command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/tune.py" '
    command += shlex.join(("--resolve-accounts-receipt" if guard_absence else "--accounts-receipt", key, attempt))
    limit = main_publish.CommandTimeLimit(conf.read_or_repository("live_settings").whole("natedev_forward_seconds"))
    done = main_publish.ssh(command, ssh_program=os.environ.get("ZONE_SSH") or "ssh", host="natedev", time_limit=limit)
    if isinstance(done, str):
        raise OSError(done)
    if done.returncode != 0:
        raise OSError(main_publish.first_line(done))
    if done.stdout.strip() not in ("saved", "missing"):
        raise OSError("The tune host gave no Accounts receipt result.")
    return done.stdout.strip() == "saved"


def _stage_accounts_color(checkout: Path, change: waiting_rows.WaitingChange, receipt: AccountsColorReceipt,
                          describe: Callable[[str], str]) -> live_settings.StagedSave | live_settings.UnchangedSave:
    """Accept the value and its receipt in one journal write."""
    stem, key, value = change.stem, change.key, change.value
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        if receipt.journal_key in pending.accepted.get(COLOR_ABSENCE_GUARDS, {}):
            raise main_publish.Refusal("The Accounts report closed this attempt before the color save.")
        pending.restore(checkout, "HEAD")
        setting = live_settings.editable_setting(stem, key, value)
        current = "<missing>" if isinstance(setting, live_settings.NewModelColor) else setting.value
        receipts = pending.accepted.setdefault(COLOR_RECEIPTS, {})
        if current == value:
            receipts[receipt.journal_key] = waiting_rows.AcceptedOrder(pending.last_order)
            pending.save()
            return live_settings.UnchangedSave()
        order = pending.last_order + 1
        _ = pending.accept(stem, key, waiting_rows.AcceptedSave(order, value))
        # Acceptance orders have no value to replay into configuration files.
        receipts[receipt.journal_key] = waiting_rows.AcceptedOrder(order)
        pending.changes.append(waiting_rows.WaitingChange(stem, key, value, describe(current or "<missing>"), save_order=order))
        pending.save()
        return live_settings.StagedSave(live_settings.write_live(stem, key, value, accepted=True), order)


def _one_line(name: str, value: str) -> None:
    if not value.strip() or "\n" in value or "\r" in value:
        raise main_publish.Refusal(f"{name} must be one nonempty line")


def change(args: RequestedValueChange) -> int:
    """Make the value live here and on the Mac at once; main and the Mac pull follow."""
    source = conf.path(args.file).resolve()
    checkout = main_publish.checkout_of(source)

    def describe(old: str) -> str:
        return (f"{SUBJECT}{args.file}): {args.key} {old} -> {args.value}\n\n"
                + f"{args.why}\n\nUser-Approved: {args.user_words}")

    change = live_settings.WaitingChange(args.file, args.key, args.value, "")
    if args.accounts_attempt:
        if args.file != "statusline":
            raise main_publish.Refusal("An Accounts attempt can save only a statusline color.")
        saved = _stage_accounts_color(checkout, change, AccountsColorReceipt(args.key, args.accounts_attempt), describe)
    else:
        saved = live_settings.stage_save(change, describe=describe)
    if isinstance(saved, live_settings.UnchangedSave):
        print(f"already {args.key}={args.value}")
    else:
        print(f"live now: {args.key}={args.value}")
        if args.file in ("hana_aws", "build_targets", "build_folders"):
            from scripts.aws_target import hana_render

            if hana_render.affects_guest_config(args.key, source):
                print("The Hana image is now stale. Build and register a current Hana image.")
        for line in live_settings.start_readers(args.file):
            print(line)
        print(live_settings.write_mac(args.file, args.key, args.value, order=saved.order))
    try:
        lines = live_settings.publish(checkout, wait=True) or []
    except (main_publish.Refusal, OSError) as error:
        print(f"tune: {' '.join(str(error).split())}", file=sys.stderr)
        print(f"tune: {args.key}={args.value} stays live; main does not have it; the notes timer tries again",
              file=sys.stderr)
        return 2
    for line in lines:
        if isinstance(saved, live_settings.StagedSave) or line.startswith("mac: queued"):
            print(line)
    return 0


def main(arguments: list[str] | None = None) -> int:
    refuse_overrides(Path(__file__), "lib/tune.py")
    argv = sys.argv[1:] if arguments is None else arguments
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("file", "key", "value"):
        _ = parser.add_argument(name)
    _ = parser.add_argument("--why", required=True)
    _ = parser.add_argument("--user-words", required=True)
    _ = parser.add_argument("--accounts-attempt", default="")
    try:
        if len(argv) == 3 and argv[0] in ("--accounts-receipt", "--resolve-accounts-receipt"):
            saved = _local_color_receipt(AccountsColorReceipt(argv[1], argv[2]),
                                         guard_absence=argv[0] == "--resolve-accounts-receipt")
            print("saved" if saved else "missing")
            return 0
        args = parser.parse_args(argv, namespace=RequestedValueChange())
        _one_line("--why", args.why)
        _one_line("--user-words", args.user_words)
        _one_line("file", args.file)
        _one_line("key", args.key)
        if "\n" in args.value or "\r" in args.value:
            raise main_publish.Refusal("value must fit on one line")
        if re.search(r"\s#", args.value) or args.value != args.value.strip():
            raise main_publish.Refusal("value must have no whitespace comment marker or outer whitespace")
        if platform.system() == "Darwin":
            return main_publish.forward("lib/tune.py", argv, label="tune", ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        return change(args)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 2
    except (conf.InvalidKey, conf.Unusable, main_publish.Refusal, OSError, UnicodeError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

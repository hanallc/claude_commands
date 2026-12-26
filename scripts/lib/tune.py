#!/usr/bin/env python3
"""Make one approved configuration value live at once; the next merge or the notes timer adds it to main."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import os
from pathlib import Path
import platform
import re
import sys

from scripts.lib import conf, live_settings, main_publish, ssh_command
from scripts.build_hold.override_guard import refuse_overrides

SUBJECT = "tune("
AT_A_TERMINAL = "nate at a terminal"
ON_THE_CONSOLE = "nate on the console"


class RequestedValueChange(argparse.Namespace):
    file: str = ""
    key: str = ""
    value: str = ""
    why: str = ""
    user_words: str = ""
    credit_use_for: str | None = None
    changed_by: str = ""


def changed_by() -> str:
    """Name who runs this change: an agent by its staff name and session, or nate at a terminal."""
    from scripts.production import staff

    session = staff.caller_identity()
    if not session:
        return AT_A_TERMINAL
    try:
        row = staff.by_current_session(session)
    except (staff.StaffUnreadable, conf.Unusable, OSError):
        # A name the staff record cannot give does not stop the change: the session still names the agent.
        row = None
    return f"{row.name} (agent session {session})" if row is not None else f"an agent with session {session}"


def add_changed_by(parser: argparse.ArgumentParser) -> None:
    """Accept the change author from a Mac forward or a console Save; a direct run names its own caller."""
    _ = parser.add_argument("--changed-by", default="", help=argparse.SUPPRESS)


def with_changed_by(args: RequestedValueChange, argv: list[str]) -> list[str]:
    """Fill in the change author and return the arguments that carry it to natedev."""
    if args.changed_by:
        return argv
    args.changed_by = changed_by()
    return [*argv, "--changed-by", args.changed_by]


def _one_line(name: str, value: str) -> None:
    if not value.strip() or "\n" in value or "\r" in value:
        raise main_publish.Refusal(f"{name} must be one nonempty line")


def change(args: RequestedValueChange) -> int:
    """Make the value live on both machines and put its row on the waiting list for main."""
    source = conf.path(args.file).resolve()
    _ = main_publish.checkout_of(source)  # The row reaches main later, so the file must be in a checkout now.
    args.key = conf.full_name(args.file, args.key)

    def describe(old: str, value: str) -> str:
        return (f"{SUBJECT}{args.file}): {args.key} {old} -> {value}\n\n"
                + f"{args.why}\n\nUser-Approved: {args.user_words}\nChanged-By: {args.changed_by}")

    value = args.value
    display_key = args.key
    if args.credit_use_for is None:
        saved = live_settings.stage_save(live_settings.WaitingChange(args.file, args.key, value, ""),
                                         describe=lambda old: describe(old, args.value))
    else:
        saved = live_settings.stage_credit_use(args.credit_use_for, value == "on", describe=describe)
        if isinstance(saved, live_settings.UnchangedSave):
            display_key = f"{args.credit_use_for} credit use"
        else:
            value = saved.value
    if isinstance(saved, live_settings.UnchangedSave):
        print(f"already {display_key}={value}")
    else:
        print(f"live now: {args.key}={value}")
        for line in live_settings.start_readers(args.file):
            print(line)
        print(live_settings.write_mac(args.file, args.key, value, order=saved.order))
    if not isinstance(saved, live_settings.UnchangedSave):
        print("main: waiting; the next merge or the notes timer adds this row")
    return 0


def main(arguments: list[str] | None = None) -> int:
    refuse_overrides(Path(__file__), "lib/tune.py")
    argv = sys.argv[1:] if arguments is None else arguments
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("file", help="Config file stem, for example accounts.")
    _ = parser.add_argument("key", help="Exact key in the file, for example move.next_percent. "
                        + "In a file with sections, section.key, for example code_mode.unit.")
    _ = parser.add_argument("value")
    _ = parser.add_argument("--why", required=True)
    _ = parser.add_argument("--user-words", required=True)
    _ = parser.add_argument("--credit-use-for", metavar="CODEX_LABEL", help="Set credit use on or off for this account.")
    add_changed_by(parser)
    try:
        args = parser.parse_args(argv, namespace=RequestedValueChange())
        _one_line("--why", args.why)
        _one_line("--user-words", args.user_words)
        argv = with_changed_by(args, argv)
        _one_line("--changed-by", args.changed_by)
        _one_line("file", args.file)
        _one_line("key", args.key)
        live_settings.check_value_line(args.file, args.key, args.value)
        if re.search(r"\s#", args.value) or args.value != args.value.strip():
            raise main_publish.Refusal("value must have no whitespace comment marker or outer whitespace")
        if args.credit_use_for is not None:
            if ((args.file, args.key) != (live_settings.CREDIT_USE_STEM, live_settings.CREDIT_USE_KEY)
                    or args.value not in ("on", "off") or not live_settings.is_codex_credit_label(args.credit_use_for)):
                raise main_publish.Refusal("Use --credit-use-for with accounts codex_credit_accounts on|off and a codexN label.")
        if platform.system() == "Darwin":
            return ssh_command.forward("lib/tune.py", argv, label="tune", ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        return change(args)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 2
    except (conf.InvalidKey, conf.Unusable, main_publish.Refusal, OSError, UnicodeError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

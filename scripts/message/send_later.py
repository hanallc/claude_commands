#!/usr/bin/env python3
"""Send one send.py message later: `send_later.py (--in SPAN | --at "YYYY-MM-DD HH:MM") [--run send|silence] -- <args>`.

A transient systemd user timer on natedev runs send.py (or, with --run silence, silence.py) once
at that time. On the Mac the timer is
made on natedev over ssh, so a delayed message survives the Mac's sleep. SPAN is a systemd time
span (10min, 1h30min); --at is a time in the user's zone (user_zone.py), which the timer takes
in UTC, so it holds whatever zone natedev's clock is in.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import platform
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import cast
from pathlib import Path

from scripts.lib.user_zone import user_zone
from scripts.message import session_send

Runner = Callable[[Sequence[str]], int]
SCRIPTS = {"send": session_send.SEND_SCRIPT, "silence": Path.home() / ".claude/scripts/notify/silence.py"}
PY = Path.home() / ".claude/scripts/lib/py"


def timer_argv(span: str | None, at: str | None, send_args: Sequence[str], stamp: int, script: str = "send") -> list[str]:
    """The systemd-run command that runs the script once, at `at` (in the user's zone) or `span` from now."""
    when = f"--on-active={span}" if span else f"--on-calendar={calendar(at or '')}"
    # Keep the original CLI arguments, including any urgency flag.
    command = (session_send.send_argv(*send_args, urgent=False, send_script=SCRIPTS[script], python_interpreter=PY)
               if script == "send" else [str(PY), str(SCRIPTS[script]), *send_args])
    return ["systemd-run", "--user", "--collect", f"--unit={script}-later-{stamp}", when,
            "--timer-property=AccuracySec=1s", *command]


def calendar(at: str) -> str:
    """`at`, a "YYYY-MM-DD HH:MM" in the user's zone, as a systemd calendar time in UTC."""
    moment = datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=user_zone())
    return f"{moment.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC"


def run(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), check=False).returncode


def main(argv: Sequence[str] | None = None, runner: Runner = run, system: str | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    when = parser.add_mutually_exclusive_group(required=True)
    _ = when.add_argument("--in", dest="span", help="a systemd time span: 10min, 1h30min")
    _ = when.add_argument("--at", help='a time in the user\'s zone: "YYYY-MM-DD HH:MM"')
    _ = parser.add_argument("--run", choices=sorted(SCRIPTS), default="send", help="the script to run")
    _ = parser.add_argument("send_args", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    span, at = cast(str | None, options.span), cast(str | None, options.at)
    send_args = cast(list[str], options.send_args)
    if send_args[:1] == ["--"]:
        send_args = send_args[1:]
    if not send_args:
        parser.error("give the script's arguments after --")
    if at is not None:
        try:
            _ = calendar(at)
        except ValueError:
            parser.error('--at takes "YYYY-MM-DD HH:MM"')
    command = timer_argv(span, at, send_args, time.time_ns(), cast(str, options.run))
    if (system or platform.system()) == "Darwin":
        # The Mac's ~ is not natedev's: natedev expands its own paths.
        remote = [part.replace(str(Path.home()), "$HOME") for part in command]
        command = ["ssh", "natedev", " ".join(part if part.startswith("$HOME") else shlex.quote(part) for part in remote)]
    return runner(command)


if __name__ == "__main__":
    sys.exit(main())

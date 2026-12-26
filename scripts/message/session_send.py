"""Build commands that send messages to sessions."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import cache
import logging
import os
from pathlib import Path
import shlex
import subprocess
import sys
from typing import TYPE_CHECKING

from scripts.lib import conf
from scripts.lib.conf import UseConfiguredValue
from scripts.message import send_result

if TYPE_CHECKING:
    from scripts.production import staff


SEND_SCRIPT: Path = Path(__file__).resolve().with_name("send.py")
PYTHON_LAUNCHER: Path = Path(__file__).resolve().parents[1] / "lib/py"
# The options that `cargo-courier send` accepts. It refuses each other option of send.py.
COURIER_VALUE_OPTIONS = frozenset({"--file", "--from", "--machine", "--summary", "--text", "--timeout", "--to"})
COURIER_FLAGS = frozenset({"--here", "--human", "--urgent"})
RECORD_COPY_REFUSAL = "This program uses a copy of the List. It sends no message."
LOG = logging.getLogger(__name__)


class SendFault(Enum):
    """A fault that stops the sends to a member and that no sender can correct."""

    UNKNOWN_MAILBOX = auto()
    MISSING_PROGRAM = auto()


def _test_environment(environment: Mapping[str, str]) -> bool:
    from scripts.lib import build_folders

    return any(marker in environment for marker in (
        build_folders.GATE_MODULE_FOLDER_ENV, build_folders.GATE_MODULE_TEMP_DIR, build_folders.TEST_RUN_FOLDER_ENV))


def sender_override(variable: str) -> Path | UseConfiguredValue:
    """Keep an explicit sender and let send_argv resolve the default at each call."""
    override = os.environ.get(variable)
    return Path(override) if override else UseConfiguredValue.CURRENT


def default_send_script(environment: Mapping[str, str] = os.environ) -> Path:
    """Use the installed sender for live messages from build copies and worktrees."""
    home = Path(environment["HOME"]) if "HOME" in environment else Path.home()
    installed = home / ".claude/scripts/message/send.py"
    if not _test_environment(environment) and installed.is_file():
        return installed
    return SEND_SCRIPT


def notice_environment() -> dict[str, str]:
    """Keep test isolation and let live notices use the installed herdr."""
    from scripts.herdr.missing_binary import MISSING_HERDR_BIN
    from scripts.lib import file_lock

    environment = os.environ.copy()
    _ = environment.pop(file_lock.HELD_FDS_ENV, None)
    # The merge command can set the test path before the gate creates any test modules.
    if _test_environment(environment):
        if not environment.get("HERDR_BIN"):
            environment["HERDR_BIN"] = MISSING_HERDR_BIN
    elif environment.get("HERDR_BIN") == MISSING_HERDR_BIN:
        del environment["HERDR_BIN"]
    return environment


def send_arguments(*arguments: str, urgent: bool) -> list[str]:
    """Add the selected urgency to the sender arguments."""
    return [*arguments, "--urgent"] if urgent else list(arguments)


@dataclass(frozen=True)
class CourierForm:
    """Sender arguments that `cargo-courier send` accepts, without their one recipient."""

    to: str
    others: tuple[str, ...]


class PythonSenderOnly(Enum):
    """Only send.py can take these arguments."""

    REQUIRED = auto()


def _courier_form(arguments: Sequence[str]) -> CourierForm | PythonSenderOnly:
    """Separate the recipient from arguments that both senders accept."""
    recipients: list[str] = []
    others: list[str] = []
    remaining = iter(arguments)
    for argument in remaining:
        name, equals, value = argument.partition("=")
        if argument in COURIER_FLAGS:
            others.append(argument)
            continue
        if name not in COURIER_VALUE_OPTIONS:
            return PythonSenderOnly.REQUIRED
        if not equals:
            try:
                value = next(remaining)
            except StopIteration:
                return PythonSenderOnly.REQUIRED
        if name == "--to":
            recipients.append(value)
        else:
            others.extend((name, value))
    return CourierForm(recipients[0], tuple(others)) if len(recipients) == 1 else PythonSenderOnly.REQUIRED


def courier_command(program: str, action: str, member: str, *options: str) -> list[str]:
    """Build a command of cargo-courier for one staff member."""
    return [program, action, "--to", f"staff:{member}", *options]


def _refusal_command(python: list[str], member: staff.StaffRow, fault: str) -> list[str]:
    """Build the command that refuses the send, so each caller sees the refusal as the result of its sender."""
    program = Path(__file__).resolve().with_name("refused_send.py")
    return [python[0], str(program), member.id, f"{member.name} ({member.id}): {fault}"]


def _select_sender(arguments: Sequence[str], python: list[str]) -> list[str]:
    """Select the program that owns the mailbox of the recipient.

    This read only selects a program. The owner of the mailbox checks the staff row again before it writes.
    """
    form = _courier_form(arguments)
    if isinstance(form, PythonSenderOnly):
        return [*python, *arguments]
    from scripts.production import staff

    try:
        member = staff.local_recipient(form.to)
    except (OSError, ValueError, staff.StaffRefused):
        # send.py reads the record again and reports the fault.
        return [*python, *arguments]
    if isinstance(member, staff.UnresolvedStaffName):
        return [*python, *arguments]
    match member.mailbox_owner:
        case staff.MailboxOwner.SEND_PY:
            return [*python, *arguments]
        case staff.MailboxOwner.CARGO_COURIER:
            from scripts.production import courier_index

            try:
                program = courier_index.find_courier()
            except courier_index.CourierAbsent:
                # send.py keeps the message until the program is back.
                return [*python, *arguments]
            return courier_command(program, "send", member.id, *form.others)
        case staff.UnknownMailboxOwner() as owner:
            from scripts.message import mailbox_guard

            return _refusal_command(python, member, mailbox_guard.owner_fault(owner))


def send_argv(*arguments: str, urgent: bool, send_script: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
              python_interpreter: str | Path = sys.executable) -> list[str]:
    """Build a sender command. An explicit script or an option that only send.py accepts selects send.py."""
    selected = send_arguments(*arguments, urgent=urgent)
    if isinstance(send_script, UseConfiguredValue):
        return _select_sender(selected, [str(python_interpreter), str(default_send_script())])
    return [str(python_interpreter), str(send_script), *selected]


@cache
def report_record_copy() -> None:
    """Write one line for each program, not one for each message."""
    LOG.warning(RECORD_COPY_REFUSAL)


def refuses_on_record_copy() -> bool:
    """A copy of the List can hold the addresses of real sessions, so a program on a copy sends nothing."""
    from scripts.lib import showrunner_state

    if refused := showrunner_state.on_record_copy():
        report_record_copy()
    return refused


def send_words(words: str, *arguments: str, urgent: bool, timeout: float | None = None,
               environment: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the sender and give it the words on stdin. One command argument cannot hold 128 KiB."""
    if refuses_on_record_copy():
        return subprocess.CompletedProcess([], send_result.EXIT["refused"], f"REFUSED: {RECORD_COPY_REFUSAL}\n", "")
    return subprocess.run(send_argv(*arguments, urgent=urgent), input=words, capture_output=True, text=True,
                          errors="replace", check=False, timeout=timeout, env=environment)


def installed_sender_command(*arguments: str, urgent: bool) -> str:
    """Build the remote shell command for the installed sender."""
    options = shlex.join(send_arguments(*arguments, urgent=urgent))
    return '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/send.py" ' + options


def session_send_argv(to: str, *options: str,
    urgent: bool,
    sender: str = "disk_floor",
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    once_key: str = "",
) -> list[str]:
    """Build the session message command. Read the message text from stdin.

    Give each more option here. An option that a caller adds to the command can go to a program that refuses it.
    """
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    key: tuple[str, ...] = ()
    if once_key:
        # send.py refuses --once-per-key with --urgent (List 2893), so an urgent send keeps a plain key.
        key = ("--key", once_key) if urgent else ("--key", once_key, "--once-per-key")
    return send_argv("--to", to, "--from", sender,
                     "--timeout", f"{lint_settings.number("sweep_sender_timeout_seconds"):g}", *options, *key, urgent=urgent)


def main() -> None:
    """Run the sender with the urgency selected by a shell caller."""
    arguments = sys.argv[1:]
    if not arguments or arguments[0] not in {"--routine", "--urgent"}:
        raise SystemExit("usage: session_send {--routine|--urgent} SENDER_ARGUMENTS...")
    command = send_argv(*arguments[1:], urgent=arguments[0] == "--urgent", python_interpreter=PYTHON_LAUNCHER)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()

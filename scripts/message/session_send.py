"""Build commands that send messages to sessions."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, StrEnum, auto
from hashlib import sha256
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from scripts.lib import conf
from scripts.lib.conf import UseConfiguredValue

if TYPE_CHECKING:
    from scripts.production import staff


SEND_SCRIPT: Path = Path(__file__).resolve().with_name("send.py")
PYTHON_LAUNCHER: Path = Path(__file__).resolve().parents[1] / "lib/py"
# The options that `cargo-courier send` accepts. It refuses each other option of send.py.
COURIER_VALUE_OPTIONS = frozenset({"--file", "--from", "--machine", "--summary", "--text", "--timeout", "--to"})
COURIER_FLAGS = frozenset({"--here", "--human", "--urgent"})


class Refusal(StrEnum):
    """The cause of a refused send. The value is the option that makes this program refuse the send."""

    UNKNOWN_MAILBOX = "--refuse-unknown-mailbox"
    MISSING_PROGRAM = "--refuse-missing-program"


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


def _refusal_command(python: list[str], refusal: Refusal, member: staff.StaffRow, fault: str) -> list[str]:
    """Build the command that refuses the send, so each caller sees the refusal as the result of its sender."""
    return [python[0], str(Path(__file__).resolve()), refusal, member.id, f"{member.name} ({member.id}): {fault}"]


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
            except courier_index.CourierAbsent as error:
                return _refusal_command(python, Refusal.MISSING_PROGRAM, member, str(error))
            return [program, "send", "--to", f"staff:{member.id}", *form.others]
        case staff.UnknownMailboxOwner(value):
            return _refusal_command(python, Refusal.UNKNOWN_MAILBOX, member,
                                    f"the staff row names an unknown mailbox owner: {value!r}")


def send_argv(*arguments: str, urgent: bool, send_script: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
              python_interpreter: str | Path = sys.executable) -> list[str]:
    """Build a sender command. An explicit script or an option that only send.py accepts selects send.py."""
    selected = send_arguments(*arguments, urgent=urgent)
    if isinstance(send_script, UseConfiguredValue):
        return _select_sender(selected, [str(python_interpreter), str(default_send_script())])
    return [str(python_interpreter), str(send_script), *selected]


def send_words(words: str, *arguments: str, urgent: bool, timeout: float | None = None,
               environment: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the sender and give it the words on stdin. One command argument cannot hold 128 KiB."""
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


def _report_refusal(refusal: Refusal, member: str, reason: str) -> None:
    """Tell the holder of the message notices about a refused send. The sender cannot correct the fault.

    Each wrong mailbox value gives one notice. A missing program gives one notice for each machine, program name and
    day (UTC), for all members together. Thus a later loss of the same program gives a new notice.
    """
    from scripts.lib import machines
    from scripts.message import send
    from scripts.production import courier_index, staff

    match refusal:
        case Refusal.UNKNOWN_MAILBOX:
            key = f"missing-recipient:owner:mailbox:{sha256(reason.encode()).hexdigest()}"
            advice = "Each send to this member is refused. Correct the mailbox field of its staff row."
        case Refusal.MISSING_PROGRAM:
            machine, program = machines.this_machine(), courier_index.courier_program()
            day = datetime.fromtimestamp(time.time(), UTC).date().isoformat()
            key = f"missing-recipient:owner:courier-program:{machine}:{sha256(program.encode()).hexdigest()}:{day}"
            advice = (f"Sends from {machine} to members whose mailbox belongs to cargo-courier are refused. "
                      + f"Install cargo-courier on {machine}, or correct courier.program in send.conf.")
    target = f"staff:{member}"
    if send.once_accepted(key):
        return
    record = staff.snapshot()
    reader, _role = send.notice_reader(record, target)
    _ = send.queue_reader_notice(reader, record, key, target, "session_send.py", f"REFUSED: {reason}.", advice)


def _refuse(refusal: Refusal, member: str, reason: str) -> None:
    """Refuse the send, and report the fault. No fault in the notice changes the exit code of a refusal."""
    print(f"REFUSED: {reason}", flush=True)
    try:
        _report_refusal(refusal, member, reason)
    except Exception as error:
        print(f"session_send: no notice about {member}: {error}", file=sys.stderr)
    raise SystemExit(2)


def main() -> None:
    """Run the sender with the urgency selected by a shell caller."""
    arguments = sys.argv[1:]
    if len(arguments) == 3 and arguments[0] in Refusal:
        _refuse(Refusal(arguments[0]), arguments[1], arguments[2])
    if not arguments or arguments[0] not in {"--routine", "--urgent"}:
        raise SystemExit("usage: session_send {--routine|--urgent} SENDER_ARGUMENTS...")
    command = send_argv(*arguments[1:], urgent=arguments[0] == "--urgent", python_interpreter=PYTHON_LAUNCHER)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()

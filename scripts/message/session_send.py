"""Build commands that send messages to sessions."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import shlex
import subprocess
import sys

from scripts.lib import conf
from scripts.lib.conf import UseConfiguredValue


SEND_SCRIPT: Path = Path(__file__).resolve().with_name("send.py")
PYTHON_LAUNCHER: Path = Path(__file__).resolve().parents[1] / "lib/py"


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


def send_argv(*arguments: str, urgent: bool, send_script: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
              python_interpreter: str | Path = sys.executable) -> list[str]:
    """Build a sender command with the selected Python interpreter."""
    script = default_send_script() if isinstance(send_script, UseConfiguredValue) else send_script
    return [str(python_interpreter), str(script), *send_arguments(*arguments, urgent=urgent)]


def send_words(words: str, *arguments: str, urgent: bool, timeout: float | None = None,
               environment: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the sender and give it the words on stdin. One command argument cannot hold 128 KiB."""
    return subprocess.run(send_argv(*arguments, urgent=urgent), input=words, capture_output=True, text=True,
                          errors="replace", check=False, timeout=timeout, env=environment)


def installed_sender_command(*arguments: str, urgent: bool) -> str:
    """Build the remote shell command for the installed sender."""
    options = shlex.join(send_arguments(*arguments, urgent=urgent))
    return '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/send.py" ' + options


def session_send_argv(to: str, *,
    urgent: bool,
    sender: str = "disk_floor",
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    once_key: str = "",
) -> list[str]:
    """Build the session message command. Read the message text from stdin."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    command = send_argv("--to", to, "--from", sender,
                        "--timeout", f"{lint_settings.number("sweep_sender_timeout_seconds"):g}", urgent=urgent)
    if once_key:
        # send.py refuses --once-per-key with --urgent (List 2893), so an urgent send keeps a plain key.
        command.extend(("--key", once_key) if urgent else ("--key", once_key, "--once-per-key"))
    return command


def main() -> None:
    """Run the sender with the urgency selected by a shell caller."""
    arguments = sys.argv[1:]
    if not arguments or arguments[0] not in {"--routine", "--urgent"}:
        raise SystemExit("usage: session_send {--routine|--urgent} SENDER_ARGUMENTS...")
    command = send_argv(*arguments[1:], urgent=arguments[0] == "--urgent", python_interpreter=PYTHON_LAUNCHER)
    os.execv(command[0], command)


if __name__ == "__main__":
    main()

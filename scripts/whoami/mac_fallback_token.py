"""Prepare and renew the Mac relay token."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import termios
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import BinaryIO

from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.lib.agent_program import CLAUDE_OAUTH_TOKEN_ENV as ENV_NAME, CLAUDE_PROVIDER_OVERRIDES
from scripts.whoami import note_file


class Unknown(Enum):
    VALUE = "unknown"


class TokenUnavailable(Enum):
    ABSENT = "no encrypted token"


class RelayLogin(Enum):
    GOOD = "good"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"


class TokenDecryptFailed(OSError):
    """GPG returned a nonzero exit status."""


def configured_account(value: str) -> note_file.NumberedAccountLabel | Unknown:
    label = note_file.parse_account_label(value)
    return label if isinstance(label, note_file.NumberedAccountLabel) and label.tool == "claude" else Unknown.VALUE


def on_mac() -> bool:
    return sys.platform == "darwin"


def encrypted_path() -> Path:
    return Path.home() / ".config/claude/oauth-token.gpg"


def made_at(path: Path) -> datetime | TokenUnavailable:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except FileNotFoundError:
        return TokenUnavailable.ABSENT


def prepare_child(environment: dict[str, str]) -> datetime | TokenUnavailable:
    """Put the decrypted value in the child environment and return its file date."""
    path = encrypted_path()
    try:
        made = made_at(path)
        if isinstance(made, TokenUnavailable):
            return made
        result = subprocess.run(["gpg", "--pinentry-mode", "error", "--quiet", "--decrypt", str(path)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10, check=False)
        if result.returncode:
            raise TokenDecryptFailed()
        if made_at(path) != made:
            raise ValueError("the encrypted Mac token file changed")
        value = result.stdout.strip()
        if not value:
            raise ValueError("GPG returned no Mac fallback token")
    except UnicodeError:
        raise ValueError("GPG returned unreadable Mac token data") from None
    for name in CLAUDE_PROVIDER_OVERRIDES:
        _ = environment.pop(name, None)
    environment["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"] = "1"
    environment[ENV_NAME] = value
    return made


class RenewalRefused(Exception):
    """Report a fixed message that contains no token data."""


class ClipboardClearFailed(Exception):
    """The clipboard could not be cleared."""


def _clear_clipboard() -> None:
    try:
        result = subprocess.run(["pbcopy"], input=b"", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                check=False)
    except OSError:
        raise ClipboardClearFailed from None
    if result.returncode:
        raise ClipboardClearFailed


def _read_new_token(terminal: BinaryIO) -> bytes:
    original = termios.tcgetattr(terminal)
    hidden = original.copy()
    hidden[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(terminal, termios.TCSAFLUSH, hidden)
        _ = terminal.write(b"\033[?2004hPaste the new token, then press Enter: ")
        line = terminal.readline()
        start, end = b"\033[200~", b"\033[201~"
        if not line.startswith(start):
            raise RenewalRefused("Paste the token. Do not type it.")
        line = line.removeprefix(start)
        lines: list[bytes] = []
        while line:
            content, marker, _ = line.partition(end)
            lines.append(content.translate(None, b"\r\n"))
            if marker:
                return b"".join(lines)
            line = terminal.readline()
        raise RenewalRefused("The paste did not finish.")
    finally:
        termios.tcsetattr(terminal, termios.TCSAFLUSH, original)

def _encrypt_replacement(path: Path, value: bytes, recipient: str) -> datetime:
    text = value.decode("utf-8", errors="surrogateescape").strip()
    if not text:
        raise RenewalRefused("No token entered.")
    if any(character.isspace() for character in text):
        raise RenewalRefused("The token contains whitespace.")
    value = text.encode("utf-8", errors="surrogateescape")
    del text
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".oauth-token.", dir=path.parent)
    temporary = Path(name)
    try:
        os.close(descriptor)
        try:
            result = subprocess.run(["gpg", "--batch", "--yes", "--encrypt", "--recipient", recipient,
                                     "--output", str(temporary)], input=value, umask=0o077,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        finally:
            del value
        if result.returncode:
            raise RenewalRefused("GPG encryption failed.")
        info = temporary.stat()
        if not info.st_size:
            raise RenewalRefused("GPG produced no encrypted data.")
        made = datetime.fromtimestamp(info.st_mtime, timezone.utc)
        _ = temporary.replace(path)
        return made
    finally:
        temporary.unlink(missing_ok=True)


def renew() -> int:
    if not on_mac():
        print("Run this command in a Mac terminal.", file=sys.stderr)
        return 1
    if (os.environ.get("TERM_PROGRAM") not in ("iTerm.app", "Apple_Terminal")
            or any(name in os.environ for name in ("SSH_CONNECTION", "TMUX", "HERDR_ENV"))):
        print("Run mac-token-renew in a plain Terminal or iTerm window, not in a herdr pane.", file=sys.stderr)
        return 1
    if "CLAUDECODE" in os.environ or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run mac-token-renew yourself in a Mac terminal.", file=sys.stderr)
        return 1
    try:
        settings = conf.read("showrunners")
        account = configured_account(settings.values("mac_token.account").get("mac_token.account", ""))
        recipient = settings.values("mac_token.gpg_recipient").get("mac_token.gpg_recipient", "")
    except (OSError, ValueError):
        account = Unknown.VALUE
        recipient = ""
    if isinstance(account, Unknown):
        print("Set mac_token.account to a numbered Claude account first.", file=sys.stderr)
        return 1
    if re.fullmatch(r"[0-9a-fA-F]{40}", recipient) is None:
        print("Set mac_token.gpg_recipient to a 40-digit hexadecimal fingerprint.", file=sys.stderr)
        return 1

    try:
        zone = user_zone()
    except (OSError, ValueError):
        print("Cannot read the configured user zone.", file=sys.stderr)
        return 1

    scripts = Path(__file__).resolve().parents[1]
    command = [str(scripts / "lib/py"), str(scripts / "accounts/accounts.py"), "exec", account.label, "setup-token"]
    made: datetime | None = None
    clipboard_failed = False
    try:
        with open("/dev/tty", "r+b", buffering=0) as terminal, ExitStack() as cleanup:
            _ = cleanup.callback(_clear_clipboard)
            _ = cleanup.callback(terminal.write, b"\033[?2004l\n\033[3J\033[H\033[2J\033]1337;ClearScrollback\a")
            try:
                setup = subprocess.run(command, check=False)
            except OSError:
                raise RenewalRefused(f"Cannot start {account.label} setup-token.") from None
            if setup.returncode:
                raise RenewalRefused(f"{account.label} setup-token failed.")
            made = _encrypt_replacement(encrypted_path(), _read_new_token(terminal), recipient)
    except ClipboardClearFailed:
        clipboard_failed = True
    except RenewalRefused as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, termios.error):
        print("Cannot read or store the new Mac fallback token.", file=sys.stderr)
        return 1

    if clipboard_failed:
        file_status = "Replaced the encrypted file." if made is not None else "The encrypted file did not change."
        print(f"Could not clear the Mac clipboard. {file_status}", file=sys.stderr)
        return 1
    assert made is not None
    expires = (made + timedelta(days=365)).astimezone(zone).date()
    print(f"{account.label} expires {expires}.")
    return 0


def main() -> int:
    if sys.argv[1:] != ["renew"]:
        print("Usage: mac_fallback_token.py renew", file=sys.stderr)
        return 2
    try:
        return renew()
    except KeyboardInterrupt:
        print("Renewal interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

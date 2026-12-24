"""Define the Claude login command and recognize reports of expiry."""

import re

COMMAND = "login"
_LOGIN_EXPIRED_LINE = re.compile(
    r"^[ \t]*(?:failed to authenticate: this )?(?:login expired|login reached its time limit)\b",
    re.IGNORECASE | re.MULTILINE)


def step(label: str) -> str:
    return f"Run {label} {COMMAND} in a terminal."


def reports_expiry(output: bytes | str | None) -> bool:
    """Check Claude output for an explicit report that the login ended."""
    message = output.decode(errors="replace") if isinstance(output, bytes) else output or ""
    return _LOGIN_EXPIRED_LINE.search(message) is not None

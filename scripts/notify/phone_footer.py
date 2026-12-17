"""The sender and template footer of a phone message, and the message room it leaves.

This module imports no notify or production module, so a low module can fit a text to the phone.
"""
from __future__ import annotations

from scripts.lib import conf

MESSAGE_MAX = 1024
# send.py's default_sender: the Claude session that ran send.py follows this prefix.
SESSION_SOURCE = "send.py in "
FREE_TEXT = "none (free text)"


def sender_name(source: str) -> str:
    """Return the sender on one line. Use the session name for a send.py source."""
    limit = conf.read("notify").whole("pushover.max_source_chars")
    return " ".join(source.removeprefix(SESSION_SOURCE).split())[:limit]


def phone_footer(sender: str, text_id: str) -> str:
    """Return the footer the phone shows after the message."""
    return f"\n\nSent by: {sender} · Template: {text_id or FREE_TEXT}"


def phone_message_limit(source: str, text_id: str) -> int:
    """Return the message space before the phone footer."""
    return MESSAGE_MAX - len(phone_footer(sender_name(source), text_id))

"""Mark generated prose with its source."""

import re

SCRIPT_ENVELOPE_START = '<system-reminder source="script">'
SCRIPT_ENVELOPE_END = "</system-reminder>"

WHOLE_PASTE = re.compile(
    r'<pasted_content id="(?P<id>[^"]+)">'
    + rf'(?P<text>\s*{re.escape(SCRIPT_ENVELOPE_START)}'
    + rf'(?:(?!{re.escape(SCRIPT_ENVELOPE_END)}).)*{re.escape(SCRIPT_ENVELOPE_END)}\s*'
    + r'|(?:(?!</?pasted_content\b).)*)'
    + r'</pasted_content(?: id="(?P=id)")?>\s*', re.DOTALL,
)


def without_paste_tag(text: str) -> str:
    """Remove one paste tag only when it encloses the entire prompt."""
    # A complete script envelope can contain literal paste tags.
    paste = WHOLE_PASTE.fullmatch(text.lstrip())
    return paste.group("text") if paste is not None else text


def script_prompt(text: str) -> str:
    """Mark generated prose without changing slash commands or an existing envelope."""
    if not text.strip() or text.lstrip().startswith(("/", SCRIPT_ENVELOPE_START)):
        return text
    separator = "\n" if "\n" in text else " "
    return f"{SCRIPT_ENVELOPE_START}{separator}{text}{separator}{SCRIPT_ENVELOPE_END}"

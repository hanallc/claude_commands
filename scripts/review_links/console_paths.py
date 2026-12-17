"""Name console pages and places."""

from urllib.parse import urlencode

CONSOLE_FOLDER = "console"
CONSOLE_PLACE_PREFIX = "at."


def console_place_query(identity: str, place: str) -> str:
    """Return the query that opens a place in a console page."""
    return "?" + urlencode({"page": identity, CONSOLE_PLACE_PREFIX + identity: place})


def console_place_url(identity: str, place: str) -> str:
    """Return the URL that opens a place in a console page."""
    return f"/{CONSOLE_FOLDER}/" + console_place_query(identity, place)

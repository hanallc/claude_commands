"""Read the source files for the console proof-of-concept pages."""
from __future__ import annotations

from pathlib import Path

from scripts.lib import conf
from scripts.review_links import change_page

PAGE_NAME = "placement-disk.html"
PAGE_PATH = f"/{change_page.CONSOLE_FOLDER}/{PAGE_NAME}"
JACK_PANEL_PATH = f"/{change_page.CONSOLE_FOLDER}/jack-panel.html"


def page_url() -> str:
    """Return the fixed page path for config/console.conf."""
    return PAGE_PATH


def jack_panel_url() -> str:
    """Return the Jack panel path for config/console.conf."""
    return JACK_PANEL_PATH


def source(page: str = "placement_disk") -> Path:
    """Read and expand the configured path for the page."""
    key = f"{page}.file"
    try:
        return Path(conf.read("console").text(key)).expanduser()
    except RuntimeError as error:
        raise ValueError(f"{key}: {error}") from error


def render(page: str = "placement_disk") -> bytes:
    """Read the page file now, so an edit shows after a refresh."""
    return source(page).read_bytes()

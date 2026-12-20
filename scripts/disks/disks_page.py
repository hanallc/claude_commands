"""Publish the Disks page and give its link."""
from __future__ import annotations

import argparse
import html
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple, TypedDict
from urllib.parse import urlencode

from scripts.build_queue import memory_files
from scripts.lib import conf, session_folder
from scripts.lib.atomic_file import write_text_atomic
from scripts.review_links import console_theme, page_frame, record_table, review_link
from scripts.review_links import staff_names

PAGE_NAME = "disks.html"
SIZES_NAME = "sizes.json"
# The page posts to this name beside it to ask for a measure.
MEASURE_NAME = "measure"
NAME_KEY = "name."
# The Builds page marks its step tooltip rules and code with these words; the Disks page uses both as they are.
STEP_TIP_START = "shared:step-tip:start"
STEP_TIP_END = "shared:step-tip:end"


class PageSettings(TypedDict):
    slider_min_gib: float
    slider_default_gib: float
    cache_seconds: int
    poll_seconds: int
    wait_seconds: int
    names: dict[str, str]


class StepTip(NamedTuple):
    style: str
    script: str


def output_folder() -> Path:
    return Path(os.path.expanduser(conf.read("disks").text("output_folder")))


def page_settings() -> PageSettings:
    """The config values the page reads: the slider, the cache time, the measure wait and each drive's name."""
    settings = conf.read("disks")
    names = {key.removeprefix(NAME_KEY): name for key, name in settings.values().items() if key.startswith(NAME_KEY)}
    return {"slider_min_gib": settings.number("slider.min_gib"), "slider_default_gib": settings.number("slider.default_gib"),
            "cache_seconds": settings.whole("cache_seconds"), "poll_seconds": settings.whole("page.poll_seconds"),
            "wait_seconds": settings.whole("measure.timeout_seconds"),
            "names": names}


def shared_step_tip(source: str) -> StepTip:
    """The Builds page's step tooltip rules and code: the text between each start and end mark, rules first."""
    parts: list[str] = []
    at = 0
    while (start := source.find(STEP_TIP_START, at)) >= 0:
        body = source.index("\n", start) + 1
        end = source.index(STEP_TIP_END, body)
        parts.append(source[body:source.rindex("\n", 0, end) + 1])
        at = end
    if len(parts) != 2:
        raise ValueError(f"the Builds page needs one marked rules part and one marked code part, not {len(parts)}")
    return StepTip(parts[0], parts[1])


def current_session_folders() -> list[session_folder.SessionFolder]:
    """The session folders on this machine, or none when the session root cannot be read."""
    try:
        root = session_folder.session_root()
        return session_folder.session_folders(root) if root is not None else []
    except (OSError, conf.Unusable):
        return []


def session_name_registry(folders: Sequence[session_folder.SessionFolder]) -> dict[str, str]:
    """Read current staff names and color session folders by their recorded owner."""
    names = staff_names.read()
    registry = names.registry()
    for folder, record in folders:
        if record is not None:
            owner = names.members.by_member_reference(record['owner'])
            if owner is not None:
                registry[folder.name] = names.html(owner.id, folder.name)
            elif folder.name in registry:
                registry[folder.name] = html.escape(folder.name)
    return registry


def publish(folder: Path, settings: PageSettings) -> Path:
    source = Path(__file__).with_name(PAGE_NAME).read_text(encoding="utf-8")
    tip = shared_step_tip(memory_files.PAGE_SOURCE.read_text(encoding="utf-8"))
    source = source.replace("__PAGE_FRAME_STYLE__", console_theme.TOKENS + "__PAGE_FRAME_STYLE__")
    button = ('<button type="button" id="measure-now" aria-label="Measure now" title="Measure now">'
              + page_frame.icon_svg("refresh-cw") + '<span data-measure-label>Measure now</span></button>')
    title = page_frame.title("Disks", "disks").replace('<span class="page-status-state">',
                                                    '<span class="page-status-state">' + button)
    source = source.replace("__PAGE_TITLE__", title)
    source = source.replace("__REPORT_HOST__", html.escape(conf.local_host_key_name()))
    # A '</' in a name must not end the script element.
    page = (page_frame.template(source, "Disks", "disks")
            .replace("__STEP_TIP_STYLE__", tip.style).replace("__STEP_TIP_SCRIPT__", tip.script)
            .replace("__DISKS_SETTINGS__", json.dumps(settings).replace("</", "<\\/")))
    page = record_table.with_empty_result(page)
    page = page.replace('</head>', staff_names.script(session_name_registry(current_session_folders())) + '</head>', 1)
    folder.mkdir(parents=True, exist_ok=True)
    page_path = folder / PAGE_NAME
    try:
        unchanged = page_path.read_text(encoding="utf-8") == page
    except OSError:
        unchanged = False
    # The console reads page_url on each load, so the page is written only when it changes.
    if not unchanged:
        write_text_atomic(page_path, page, new_file_mode=0o644)
    return page_path


def page_url() -> str:
    """Publish the page with the current config, and return its URL for config/console.conf."""
    page = publish(output_folder(), page_settings())
    return review_link.snapshot_url(review_link.review_root().resolve(), page.resolve())


def data_path(root: Path, name: str) -> str:
    """Return the server path of a Disks endpoint."""
    return "/" + (output_folder().resolve() / name).relative_to(root.resolve()).as_posix()


def repair_url() -> str:
    """Open Disks in the Console at the repair steps."""
    path = data_path(review_link.review_root(), PAGE_NAME) + "#disks-repair"
    return "/console/?" + urlencode({"page": "disks", "at.disks": path})


def main(argv: Sequence[str] | None = None) -> int:
    _ = argparse.ArgumentParser(description="Publish the Disks page and print its link.").parse_args(argv)
    print(page_url())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

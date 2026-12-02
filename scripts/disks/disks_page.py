"""Publish the Disks page beside its data file and give its link, or start a measure for it."""
from __future__ import annotations

import argparse
import enum
import html
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

from scripts.build_queue import memory_files
from scripts.lib import conf, file_lock, session_folder
from scripts.lib.atomic_file import write_text_atomic
from scripts.review_links import console_theme, page_frame, record_table, review_link
from scripts.review_links import staff_names

PAGE_NAME = "disks.html"
DATA_FILE = "disks.json"
LOCK_FILE = "disks.lock"
ACTIVE_FILE = "disks.active"
COORD_FILE = "disks.coord"
# The page posts to this name beside it to ask for a measure.
MEASURE_NAME = "measure"
NAME_KEY = "name."
# The Builds page marks its step tooltip rules and code with these words; the Disks page uses both as they are.
STEP_TIP_START = "shared:step-tip:start"
STEP_TIP_END = "shared:step-tip:end"
REPOSITORY = Path(__file__).resolve().parents[2]


class MeasureStart(enum.Enum):
    STARTED = "started"
    RUNNING = "running"
    CURRENT = "current"


class MeasureRequest(NamedTuple):
    state: MeasureStart
    target: int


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
    drives = settings.words("drives")
    names = {mount: name for mount in drives if (name := settings.values().get(NAME_KEY + mount))}
    return {"slider_min_gib": settings.number("slider.min_gib"), "slider_default_gib": settings.number("slider.default_gib"),
            "cache_seconds": settings.whole("cache_seconds"), "poll_seconds": settings.whole("page.poll_seconds"),
            "wait_seconds": settings.whole("measure.timeout_seconds") * len(drives),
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
              + page_frame.icon_svg("refresh-cw") + 'Measure now</button>')
    title = page_frame.title("Disks", "disks").replace('<span class="page-status-state">',
                                                    '<span class="page-status-state">' + button)
    source = source.replace("__PAGE_TITLE__", title)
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


def measure_path(root: Path) -> str:
    """The server path that starts a measure: the measure name beside the page."""
    return "/" + (output_folder().resolve() / MEASURE_NAME).relative_to(root.resolve()).as_posix()


def measured_at(folder: Path) -> float | None:
    try:
        data = cast(object, json.loads((folder / DATA_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    value = cast(dict[str, object], data).get("measured_at") if isinstance(data, dict) else None
    return float(value) if isinstance(value, int | float) else None


def sizes_change(folder: Path) -> bool:
    """Whether the last measure's sizes still change: cargo-tonnage walks a drive, or a walk that Measure now asked
    for has not shown yet. Each request then measures again, so the page follows the walk."""
    try:
        data = cast(object, json.loads((folder / DATA_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    record = cast(dict[str, object], data)
    drives = record.get("drives")
    walking = isinstance(drives, list) and any(isinstance(drive, dict) and cast(dict[str, object], drive).get("sizes") == "walking"
                                                for drive in cast(list[object], drives))
    return walking or record.get("rewalk_at") is not None


def launch_measure(generation: int, lock: file_lock.ExclusiveLock, rewalk: bool) -> None:
    """Start measure.py with its reserved generation and inherited lock; a thread collects its exit status.
    Rewalk asks cargo-tonnage for a new walk first."""
    process = subprocess.Popen([sys.executable, "-m", "scripts.disks.measure", "--generation", str(generation),
                                "--lock-fd", str(lock.descriptor), *(["--rewalk"] if rewalk else [])],
                               cwd=REPOSITORY, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                               pass_fds=(lock.descriptor,))
    reap_measure(process)


def reap_measure(process: subprocess.Popen[bytes]) -> None:
    """Collect the child's exit status without delaying the request."""
    try:
        threading.Thread(target=process.wait, name="disks-measure", daemon=True).start()
    except Exception as error:
        print(f"review-links disks reaper: {error}", file=sys.stderr)


def published_generation(folder: Path) -> int:
    """Read the last published generation. Legacy data has generation 0."""
    try:
        data = cast(object, json.loads((folder / DATA_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return 0
    return cast(int, cast(dict[str, object], data).get("generation", 0)) if isinstance(data, dict) else 0


def start_measure(now: float, launch: Callable[[int, file_lock.ExclusiveLock, bool], None] = launch_measure,
                  *, force: bool = False) -> MeasureRequest:
    """Start a measure without waiting. Force skips the cache check and asks cargo-tonnage for a new walk;
    a running measure still prevents a launch."""
    folder = output_folder()
    last = measured_at(folder)
    if (not force and last is not None and now - last < conf.read("disks").whole("cache_seconds")
            and not sizes_change(folder)):
        return MeasureRequest(MeasureStart.CURRENT, published_generation(folder))
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / COORD_FILE):
        lock = file_lock.take_exclusive(folder / LOCK_FILE)
        if lock is file_lock.LockResult.BUSY:
            target = int((folder / ACTIVE_FILE).read_text(encoding="utf-8"))
            return MeasureRequest(MeasureStart.RUNNING, target)
        try:
            target = published_generation(folder) + 1
            write_text_atomic(folder / ACTIVE_FILE, str(target) + "\n", new_file_mode=0o644)
            launch(target, lock, force)
        finally:
            lock.close()
    return MeasureRequest(MeasureStart.STARTED, target)


def main(argv: Sequence[str] | None = None) -> int:
    _ = argparse.ArgumentParser(description="Publish the Disks page and print its link.").parse_args(argv)
    print(page_url())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

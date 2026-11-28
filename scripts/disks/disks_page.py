"""Publish the Disks page beside its data file and give its link, or start a measure for it."""
from __future__ import annotations

import argparse
import enum
from hashlib import sha256
import hmac
import html
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from scripts.build_queue import memory_files
from scripts.lib import conf, file_lock, session_folder
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.review_links import change_browser, change_page, console_theme, page_frame, review_link
from scripts.review_links import save_attempts, staff_names

PAGE_NAME = "disks.html"
DATA_FILE = "disks.json"
LOCK_FILE = "disks.lock"
ACTIVE_FILE = "disks.active"
COORD_FILE = "disks.coord"
# The page posts to this name beside it to ask for a measure.
MEASURE_NAME = "measure"
MEASURE_RECEIPTS = ".review-link-measure-receipts"
MEASURE_REPORT_SCOPE = "disks/measure/measure"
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


class MeasureCacheState(enum.Enum):
    CURRENT = "current"
    STALE = "stale"


class MeasureCacheCheck(NamedTuple):
    state: MeasureCacheState
    target: int



class NoMeasureReceipt(enum.Enum):
    UNRECORDED = "measure request is unrecorded"


class MeasureWithoutAttempt(enum.Enum):
    LEGACY_REQUEST = "measure request has no save attempt"


class MeasureLaunchRefused(OSError):
    """The launcher could not start the measure process."""


class PageSettings(TypedDict):
    slider_min_gib: float
    slider_default_gib: float
    cache_seconds: int
    poll_seconds: int
    wait_seconds: int
    names: dict[str, str]
    measure_report_token: NotRequired[str]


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


def measure_report_token(root: Path) -> str:
    browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(root)))
    return change_browser.row_token(browser, MEASURE_REPORT_SCOPE)


def register_measure_save(attempts: save_attempts.SaveAttempts, root: Path) -> None:
    def authorize(item: save_attempts.ItemIdentity, token: str) -> bool:
        if item != MEASURE_NAME or not token.isascii():
            return False
        try:
            return hmac.compare_digest(token, measure_report_token(root))
        except (OSError, ValueError):
            return False

    def read_receipt(attempt: save_attempts.SaveAttempt) -> save_attempts.SaveOutcome:
        if (isinstance(attempt.receipt, save_attempts.NativeReceipt)
                and attempt.receipt.request_key == attempt.attempt
                and isinstance(read_measure_receipt(output_folder(), attempt.attempt), MeasureRequest)):
            return save_attempts.Saved(False)
        return save_attempts.SaveState.UNKNOWN

    attempts.register(save_attempts.PageId("disks"), save_attempts.ActionKind(MEASURE_NAME),
                      authorize, read_receipt, word_limit=0)


def measure_save_attempt(attempt: str, body: bytes) -> save_attempts.SaveAttempt:
    return save_attempts.SaveAttempt(
        save_attempts.PageId("disks"), save_attempts.ActionKind(MEASURE_NAME), save_attempts.ItemIdentity(MEASURE_NAME),
        save_attempts.AttemptId(attempt), save_attempts.NoWords(), save_attempts.NativeReceipt(attempt),
        save_attempts.AdmittedPayloadDigest(sha256(body).hexdigest()), save_attempts.DirectSave(),
        save_attempts.SaveState.PENDING)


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
    page = page.replace("__PAGE_SAVE_ACTION_SCRIPT__", page_frame.PAGE_SAVE_ACTION_SCRIPT)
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
    root = review_link.review_root().resolve()
    settings = page_settings()
    settings["measure_report_token"] = measure_report_token(root)
    page = publish(output_folder(), settings)
    return review_link.snapshot_url(root, page.resolve())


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


def launch_measure(generation: int, lock: file_lock.ExclusiveLock) -> None:
    """Start measure.py with its reserved generation and inherited lock; a thread collects its exit status."""
    process = subprocess.Popen([sys.executable, "-m", "scripts.disks.measure", "--generation", str(generation),
                                "--lock-fd", str(lock.descriptor)], cwd=REPOSITORY, stdin=subprocess.DEVNULL,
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


def measure_is_current(folder: Path, now: float) -> bool:
    last = measured_at(folder)
    return last is not None and now - last < conf.read("disks").whole("cache_seconds")


def check_measure(now: float) -> MeasureCacheCheck:
    folder = output_folder()
    state = MeasureCacheState.CURRENT if measure_is_current(folder, now) else MeasureCacheState.STALE
    return MeasureCacheCheck(state, published_generation(folder))


def measure_receipt_path(folder: Path, attempt: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", attempt):
        raise ValueError("Invalid Disks measure attempt.")
    return folder / MEASURE_RECEIPTS / f"{attempt}.json"


def read_measure_receipt(folder: Path, attempt: str) -> MeasureRequest | NoMeasureReceipt:
    path = measure_receipt_path(folder, attempt)
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoMeasureReceipt.UNRECORDED
    match value:
        case {"attempt": str(recorded), "state": str(state), "target": int(target)} if (
                recorded == attempt and type(target) is int and target >= 0):
            return MeasureRequest(MeasureStart(state), target)
        case _:
            raise ValueError("Invalid Disks measure receipt.")


def write_measure_receipt(path: Path, attempt: str, accepted: MeasureRequest) -> None:
    write_text_atomic(path, json.dumps({"attempt": attempt, "state": accepted.state.value, "target": accepted.target}),
                      new_file_mode=0o600)


def start_measure(now: float, launch: Callable[[int, file_lock.ExclusiveLock], None] = launch_measure,
                  *, force: bool = False,
                  attempt: str | MeasureWithoutAttempt = MeasureWithoutAttempt.LEGACY_REQUEST) -> MeasureRequest:
    """Start a measure without waiting. Force skips the cache check; a running measure still prevents a launch."""
    folder = output_folder()
    if isinstance(attempt, MeasureWithoutAttempt) and not force and measure_is_current(folder, now):
        return MeasureRequest(MeasureStart.CURRENT, published_generation(folder))
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / COORD_FILE):
        if isinstance(attempt, MeasureWithoutAttempt):
            return reserve_measure(folder, launch)
        path = measure_receipt_path(folder, attempt)
        previous = read_measure_receipt(folder, attempt)
        if isinstance(previous, MeasureRequest):
            return previous

        def record(accepted: MeasureRequest) -> None:
            write_measure_receipt(path, attempt, accepted)

        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            sync_folder(folder)
            if not force and measure_is_current(folder, now):
                accepted = MeasureRequest(MeasureStart.CURRENT, published_generation(folder))
                record(accepted)
                return accepted
            return reserve_measure(folder, launch, record=record)
        except (OSError, subprocess.SubprocessError) as error:
            if path.exists():
                path.unlink()
                sync_folder(path.parent)
            raise MeasureLaunchRefused("The measure could not start.") from error


def reserve_measure(folder: Path, launch: Callable[[int, file_lock.ExclusiveLock], None], *,
                    record: Callable[[MeasureRequest], None] = lambda _request: None) -> MeasureRequest:
    lock = file_lock.take_exclusive(folder / LOCK_FILE)
    if lock is file_lock.LockResult.BUSY:
        target = int((folder / ACTIVE_FILE).read_text(encoding="utf-8"))
        accepted = MeasureRequest(MeasureStart.RUNNING, target)
        record(accepted)
        return accepted
    try:
        target = published_generation(folder) + 1
        write_text_atomic(folder / ACTIVE_FILE, str(target) + "\n", new_file_mode=0o644)
        accepted = MeasureRequest(MeasureStart.STARTED, target)
        record(accepted)
        launch(target, lock)
    finally:
        lock.close()
    return accepted


def main(argv: Sequence[str] | None = None) -> int:
    _ = argparse.ArgumentParser(description="Publish the Disks page and print its link.").parse_args(argv)
    print(page_url())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

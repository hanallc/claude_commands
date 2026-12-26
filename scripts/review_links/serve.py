#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Serve review snapshots only on this machine's Tailscale IPv4 address."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import base64
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache, partial
from uuid import uuid4
import html
import http.client
import shlex
import gzip
import hashlib
import json
import math
import os
import re
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
import time
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from enum import Enum, StrEnum
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from io import BufferedIOBase, BytesIO
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO, Literal, NamedTuple, cast, override
from weakref import finalize, ref
from urllib.parse import SplitResult, parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit

# Detect file changes before the first stamp, including changes during imports.
STARTED_NS = time.time_ns()

from scripts.review_links import loaded_revision, start_steps

START_STEPS = start_steps.StartSteps.begin(STARTED_NS)
LOADED_REVISION = loaded_revision.read(Path(__file__).resolve().parents[2], STARTED_NS)
START_STEPS.end("code revision")

from scripts.production import delivery_store, item_changes, list_records, unrouted_alert, update_registration, workflow
from scripts.production.production_doc import Production
from scripts.review_links import review_events
from scripts.accounts import accounts, moves, next_moves
from scripts.alerts import aws_reads
from scripts.aws_target import aws_page, quota_amounts
from scripts.build_queue import admission_client, admission_protocol as admission, kill_action, memory_feed, memory_files
from scripts.build_queue import scheduled_runs
from scripts.disks import capacity, disks_page, measure, report_health, sessions
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.lib import atomic_file, conf, models_registry, scratch, session_folder, tailscale, zone
from scripts.lib.file_lock import exclusive
from scripts.lib.process_group import run_process_group
from scripts.lib.user_zone import user_zone
from scripts.production import change_routing, change_review, investigation, record_store, staff, the_list, tidy_wrapped
from scripts.production.development_roles import is_test_kind
from scripts.list_stop import admission as list_admission
from scripts.review_links import capture_profile, stop_view
from scripts.review_links import accounts_ready
from scripts.review_links.accounts_ready import ModuleStampUnavailable, ReadyProgram
from scripts.review_links import accounts_page, alerts_page, branch_page, change_page, change_browser, console, for_you, image_store, images, list_page, review_items, review_page
from scripts.review_links import console_tune, form_nonce, full_cleanup, go_ledger, item_details, linked_review_reads, machines_page, new_item, new_item_dialog, page_frame, pasted_image, picture_saves, placement_disk, profile_move_runs, question_record, receipt_alert, reply_tokens, review_actions, review_link, review_save_bug, review_submissions, send_hold, settings_page, studio_cache, studio_page, unapplied_saves, waiting_presses, workflow_page
from scripts.review_links.item_details import ScreenshotFailure, UnavailableScreenshot
from scripts.review_links.repair_check import RepairCheck
from scripts.review_links.review_link import private_name, tailscale_ip as tailscale_ip
from scripts.review_links import for_you_page, moved_saves, old_addresses, org_chart, pause_actions, press_order, record_table, refusal_answer_index, save_fault, save_log, settings_zone
from scripts.review_links.sequence_unlinks import HeldSequenceUnlink, SequenceUnlinkTarget
from scripts.review_links.start_order import StartJob
from scripts.whoami import agent_accounts, usage_store

# A restart passes the listening socket to the new process in this variable.
LISTEN_FD = "REVIEW_LINKS_LISTEN_FD"
STUDIO_PAGE_FD = "REVIEW_LINKS_STUDIO_PAGE_FD"
QUEUE_MOVE_PATH = "/console/builds/queue-move"
# The AWS page saves the quota request amounts the user tracks; nothing goes to AWS.
QUOTA_AMOUNTS_PATH = "/console/aws/quota-amounts"
AWS_IMAGE_READ_PATH = "/console/aws/image-read"
# A send to one of these pages, or to a change browser, can wait for Undo. The largest is a New item with its images.
NEW_ITEM_PATHS = frozenset((review_page.NEW_ITEM_PATH, new_item_dialog.NEW_ITEM_PATH))
CARD_SAVE_PATHS = frozenset((review_page.PAGE_PATH, list_page.STUDIO_CARD_PATH))
ATTACHMENT_PATHS = frozenset((review_page.ATTACHMENT_PATH, review_page.SAVED_ATTACHMENT_PATH))
HELD_SEND_PATHS = CARD_SAVE_PATHS | NEW_ITEM_PATHS | frozenset((
    list_page.PAGE_PATH, studio_page.PAGE_PATH, images.PAGE_PATH, for_you_page.CLEAR_PATH, console_tune.PAGE_PATH))
# These forms carry the console token in a field. Their stored sends replay with no other token check.
CONSOLE_TOKEN_FORMS = frozenset((kill_action.PATH, for_you_page.CLEAR_PATH, console_tune.PAGE_PATH))
SCREENSHOT_RELOAD = "Reload the page to send the screenshot."
STALE_NEW_ITEM_TOKEN = "The New item token expired. Try Send again."
ATTACHMENT_MEDIA = {f"image.{extension}": media for media, extension in new_item_dialog.IMAGE_FORMATS.items()}
GZIP_FILE_SUFFIXES = frozenset({".html", ".htm", ".css", ".js", ".json", ".svg", ".txt"})


def _retry_failure_text(reason: str) -> str:
    print(f"review-links: could not start the move retry: {moves.move_failure_reason(reason)}", file=sys.stderr)
    return accounts_page.move_failure_text(moves.MoveFailureKind.OTHER)


def _scheduled_accounts_profile_preview(request: console.AccountsMoveRequest) -> moves.ModelPreview:
    if request.scope.member and not moves.is_profile_pilot_registry(models_registry.registry_path()):
        raise ValueError("Use the configured pilot registry to schedule a member move.")
    if request.profile_key or request.family not in ("claude", "codex") or not request.target.account or not request.target.model:
        raise ValueError("Select a member or role, a profile and an account.")
    if request.scope.member:
        row = staff.initial_snapshot().by_id(staff.StaffId(request.scope.member))
        if row is None or not moves.is_test_profile_member(row, request.scope.role):
            raise ValueError("Select a current test member by its ID.")
    report = accounts.preview_move(request.scope, request.target, request.request_id, pilot=True, scheduled=True)
    if report["profile"]["family"] != request.family:
        raise ValueError("The selected model belongs to a different family.")
    return report


def _accounts_failure(state: Literal["refused", "unknown"], reason: str) -> dict[str, object]:
    """Give the full reason, and the text of the row for it."""
    return {"state": state, "reason": reason, "short_reason": accounts.move_reason_sentence(reason)}


def _accounts_error_reply(request: console.AccountsMoveRequest, error: Exception) -> profile_move_runs.MoveReply:
    reason = str(error) or "The Accounts move failed."
    print(f"review-links accounts POST: {reason}", file=sys.stderr)
    if not isinstance(error, (ValueError, staff.StaffRefused)):
        return profile_move_runs.MoveReply(503, _accounts_failure("unknown", reason))
    status = 409 if isinstance(request, console.AccountsMoveSubmission) else 400
    return profile_move_runs.MoveReply(status, _accounts_failure("refused", reason))


def _accounts_move_error(request: console.AccountsMoveSubmission, error: Exception) -> profile_move_runs.MoveReply:
    """Give the saved pending move, or the error reply, for a move that raised."""
    reply = _accounts_error_reply(request, error)
    reason = str(reply.payload["reason"])
    try:
        pending = console.pending_accounts_move(request, reason)
    except Exception as read_error:
        print(f"review-links accounts POST: {read_error}", file=sys.stderr)
        return profile_move_runs.MoveReply(503, {"state": "unknown", "reason": reason})
    return reply if pending is None else profile_move_runs.MoveReply(200, pending)


def _queue_accounts_profile(request: console.AccountsMoveSubmission,
                            trigger: next_moves.ProfilePercent | next_moves.TargetReset) -> None:
    registry = models_registry.registry_path().resolve()
    family = request.family
    if request.profile_key or family not in ("claude", "codex") or not request.target.account or not request.target.model:
        raise ValueError("Select a member or role, a profile and an account.")
    now = datetime.now(UTC)
    entry = next_moves.ProfileNextMove(request.request_id, registry, request.scope, request.target, family, trigger, now,
                                       registry_host=next_moves.profile_registry_host())
    if any(next_moves.matches_profile_next_move(saved, entry)
           for saved in next_moves.read_profile_next_moves(include_finished=True)):
        return
    report = _scheduled_accounts_profile_preview(request)
    if moves.profile_preview_digest(report["preview_id"]) != request.preview_id:
        raise ValueError("The preview is stale or belongs to a different request.")
    if not report["eligible"] or report["profile"]["family"] != family or report["account"] != request.target.account:
        raise ValueError(report["reason"] or "The profile or account is unavailable.")
    reading = accounts.read_status(source=accounts.StoredUsageOnly(), include_upcoming_move_lines=False)
    if isinstance(trigger, next_moves.TargetReset):
        target = next((row for row in reading.rows if row.label == request.target.account), None)
        if target is None or accounts.profile_account_reset(target, now) != trigger.at:
            raise ValueError("The account reset changed. Reload the page.")
    else:
        if request.scope.member:
            source = report.get("actual_account", "")
        else:
            group = ("workers" if request.scope.role == "worker" else
                     next((group for role, group, _, _ in moves.PROFILE_ROLES if role == request.scope.role), ""))
            source = reading.role_accounts.get(group, {}).get(report["actual_profile"]["family"], "")
        if trigger.source != source:
            raise ValueError("Select a source account for this move.")
    next_moves.add_profile_next_move(entry)


def retry_account_move(batch_id: str, member: str) -> accounts_page.Saved | accounts_page.Refused | accounts_page.SaveFailed:
    from scripts.agents import stop_resume

    try:
        result = stop_resume.start_console_retry(batch_id, member)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        diagnostic = cast(object, error.stderr) if isinstance(error, subprocess.CalledProcessError) else None
        detail = diagnostic.strip() if isinstance(diagnostic, str) and diagnostic.strip() else str(error)
        return accounts_page.SaveFailed(_retry_failure_text(f"{type(error).__name__}: {detail}"))
    if isinstance(result, stop_resume.ConsoleRetryRefused):
        if isinstance(result.reason, moves.MoveRetryRefusal):
            return accounts_page.Refused(result.reason.value)
        return accounts_page.Refused(_retry_failure_text(result.reason))
    return accounts_page.Saved()


class ListedKillRows(NamedTuple):
    """Hold the Kill references of the published Builds rows; outside is a subset of listed."""
    listed: frozenset[str]
    outside: frozenset[str]


def listed_kill_rows() -> ListedKillRows:
    """Read all listed Kill references and identify the outside rows."""
    folder = memory_files.configured_output_folder(conf.read("memory_feed"))
    data = cast(object, json.loads((folder / memory_files.DATA_NAME).read_bytes()))
    if not isinstance(data, dict):
        raise ValueError("the Builds reading is not an object")
    reading = cast(dict[str, object], data)
    queued: set[str] = set()
    outside: set[str] = set()
    for table, references in (("walk", queued), ("outside_queue", outside)):
        rows = reading.get(table, []) if table == "outside_queue" else reading.get(table)
        if not isinstance(rows, list):
            raise ValueError(f"the Builds reading has no {table} list")
        for row in cast(list[object], rows):
            if not isinstance(row, dict):
                raise ValueError(f"the Builds reading has an invalid {table} row")
            reference = cast(dict[str, object], row).get("kill_ref")
            if isinstance(reference, str) and re.fullmatch(r"[0-9a-f]{64}", reference):
                references.add(reference)
    return ListedKillRows(frozenset(queued | outside), frozenset(outside))


def mark_builds_view(data: Path) -> None:
    """Tell the feed that a browser reads the Builds data. A failed mark does not stop the read."""
    try:
        settings = conf.read("memory_feed")
        if memory_files.configured_output_folder(settings).resolve() == data.parent:
            memory_files.mark_view(data.parent, settings.number("interval_seconds"))
    except (OSError, ValueError) as error:
        print(f"review-links Builds view: {error}", file=sys.stderr)


def published_console_page(root: Path, path: str) -> str:
    """Recognize the decoded path of a published console page."""
    leaf = path.rsplit("/", 1)[-1]
    try:
        match leaf:
            case aws_page.PAGE_NAME:
                page, folder = "aws", aws_page.output_folder()
            case disks_page.PAGE_NAME:
                page, folder = "disks", disks_page.output_folder()
            case memory_files.PAGE_NAME:
                page, folder = "builds", memory_files.configured_output_folder(conf.read("memory_feed"))
            case _:
                return ""
        relative = (folder.resolve() / leaf).relative_to(root.resolve())
    except (OSError, ValueError):
        return ""
    return page if path == f"/{relative.as_posix()}" else ""


POC_DOCUMENTS = {
    placement_disk.PAGE_PATH: ("placement_disk", "Placement disk POC"),
    placement_disk.JACK_PANEL_PATH: ("jack_panel", "Jack panel"),
}
CONSOLE_DOCUMENTS = {
    accounts_page.PAGE_PATH: "accounts", alerts_page.PAGE_PATH: "alerts", images.PAGE_PATH: "images", list_page.PAGE_PATH: "list",
    review_page.PAGE_PATH: "review", f"/console/{change_page.REBUILDS_NAME}": "rebuilds",
    settings_page.PAGE_PATH: "settings", studio_page.PAGE_PATH: "list", for_you_page.PAGE_PATH: "review",
    workflow_page.PAGE_PATH: "workflow", machines_page.PAGE_PATH: machines_page.PAGE,
    **{path: page for path, (page, _) in POC_DOCUMENTS.items()},
}

# Keep the old action path for open tabs and held sends.
LIST_ACTION_PATHS = frozenset((list_page.PAGE_PATH, studio_page.PAGE_PATH))
PRIORITY_ACTIONS = frozenset(("top", "clear-top"))
HOLD_ID_HEADER = "X-Send-Hold-Id"
STORED_LIST_FIELDS = frozenset((b"failure_attempt", list_page.PICTURE_DELETE_SOURCE.encode()))
FOLLOW_HOLD_PATHS = LIST_ACTION_PATHS | NEW_ITEM_PATHS | frozenset((
    go_ledger.GO_PATH, go_ledger.GO_NO_PATH, images.PAGE_PATH, kill_action.PATH, console_tune.PAGE_PATH))
CONSOLE_NEWS_PATH = f"/{change_page.CONSOLE_FOLDER}/{console.NEWS_NAME}"
FIXTURE_CONSOLE_PAGES = {"studio": studio_page.PAGE_PATH}
# These sends change no List record, so a List stop does not hold them.
SETTING_PATHS = frozenset((settings_page.PAGE_PATH, accounts_page.PAGE_PATH, alerts_page.PAGE_PATH))
OTHER_POST_PATHS = ATTACHMENT_PATHS | frozenset((
    kill_action.PATH, page_frame.PAGE_SAVE_REPORT_PATH, QUOTA_AMOUNTS_PATH, AWS_IMAGE_READ_PATH, CONSOLE_NEWS_PATH,
    go_ledger.GO_WORDS_PATH))
OUTSIDE_LIST = OTHER_POST_PATHS | SETTING_PATHS | {pause_actions.PATH, console_tune.PAGE_PATH}
LIST_STOP_WAIT = "The server saved your action. It applies when the List is released."
LEGACY_DELIVERED_PATH = f"/{change_page.CONSOLE_FOLDER}/delivered.html"
LEGACY_DELIVERED_ITEM_PATH = f"/{change_page.CONSOLE_FOLDER}/delivered-item/"
STUDIO_DELIVERED_PLACE = f"{studio_page.PAGE_PATH}?show={list_page.ListChip.DELIVERED}"


def capture_page_key(root: Path, place: str) -> str:
    """Identify the console document that supplied the snapshot."""
    route = urlsplit(place)
    if route.netloc or route.scheme:
        return ""
    key = CONSOLE_DOCUMENTS.get(route.path) or published_console_page(root, unquote(route.path))
    if key == "review" and {"body", "version", "index"} & parse_qs(route.query, keep_blank_values=True).keys():
        return ""
    return key


def capture_matches_page(root: Path, place: str, page: str) -> bool:
    """Match old Studio capture requests to the List page."""
    return capture_page_key(root, place) == ("list" if new_item_dialog.is_list_submission_page(page) else page)


def with_image_tools(content: bytes) -> bytes:
    """Add image paste and zoom to a console document."""
    return page_frame.with_zoom(pasted_image.with_assets(content))


def new_item_first_delivery(fields: Mapping[str, object], list_draft: str,
                            evidence_origin: str) -> review_submissions.InitialDelivery:
    assignee: review_submissions.ListCommandAssignee | review_submissions.ListWindowAssignee
    assignee = review_submissions.ListWindowAssignee.RECIPIENT
    if "list_assignee" in fields:
        if not list_draft or fields.get("page_recipient") == new_item_dialog.PageRecipient.PRODUCER:
            raise record_store.SubmissionError("Send a List assignee with a List draft.")
        assignee = review_submissions.list_command_assignee(fields["list_assignee"])
    return review_submissions.InitialDelivery(evidence_origin, assignee)


def owned_document(content: bytes, page: str, actions: tuple[str, ...] = ()) -> bytes:
    """Read the current owner when serving a console document."""
    content = with_image_tools(content)
    try:
        members = staff.local_snapshot()
        settings = conf.read_or_repository("console")
        owner = console.page_owner_control(page, settings, members)
        if isinstance(owner.shown, staff.StaffRow) and is_test_kind(owner.shown.kind):
            members = staff.authority_snapshot()
            owner = console.page_owner_control(page, settings, members)
        if (isinstance(owner.shown, page_frame.NoShownOwner) and owner.recipient is page_frame.OwnerNewItem.UNAVAILABLE
                and not actions):
            return content
        dialog = new_item_dialog.render_studio if page == "studio" else new_item_dialog.render
        return page_frame.with_owner(content, page, owner.shown, members, dialog,
                                     recipient=owner.recipient, actions=actions)
    except (OSError, ValueError) as error:
        print(f"review-links page owner for {page}: {error}", file=sys.stderr)
    return content


def gzip_content(content: bytes) -> bytes:
    return gzip.compress(content, compresslevel=1, mtime=0)


_cached_gzip_content = lru_cache(maxsize=8)(gzip_content)


_LAYOUT_CAPTURE = """
function prepare(snapshot, source, depth = 0) {
 const captured = new DOMParser().parseFromString(snapshot, 'text/html');
 captured.querySelectorAll('script,base,meta[http-equiv],frame,object,embed,template,link:not([rel~="stylesheet"])')
  .forEach(node => node.remove());
 const base = captured.createElement('base');
 const address = new URL(source);
 address.pathname = captured.documentElement.dataset.captureDocumentPath ?? address.pathname;
 base.href = address.href;
 captured.head.prepend(base);
 for (const frame of captured.querySelectorAll('iframe')) {
  const document = frame.getAttribute('srcdoc');
  const path = frame.dataset.captureFramePath;
  frame.removeAttribute('src');
  frame.removeAttribute('srcdoc');
  if (!document || !path || depth >= 3) continue;
  let address;
  try { address = new URL(path, source); } catch (_) { continue; }
  if (address.origin !== new URL(source).origin) continue;
  frame.setAttribute('sandbox', 'allow-same-origin');
  frame.removeAttribute('loading');
  frame.srcdoc = prepare(document, address.href, depth + 1);
 }
 return '<!doctype html>' + captured.documentElement.outerHTML;
}

function layout(frame, main = false) {
 const view = frame.contentWindow, doc = frame.contentDocument;
 if (!doc) return;
 if (main) {
  const background = view.getComputedStyle(doc.body).backgroundColor;
  frame.style.backgroundColor = background === 'rgba(0, 0, 0, 0)'
   ? view.getComputedStyle(doc.documentElement).backgroundColor : background;
  doc.documentElement.style.setProperty('scrollbar-color', 'transparent transparent');
 }
 const position = element => (element.dataset.captureScroll ?? '0 0').split(' ').map(Number);
 const restore = () => {
  for (const element of doc.querySelectorAll('[data-capture-scroll]')) {
   if (element === doc.documentElement) continue;
   const [left, top] = position(element);
   element.scrollTo({left, top, behavior:'instant'});
  }
  const [left, top] = position(doc.documentElement);
  view.scrollTo({left, top, behavior:'instant'});
 };
 const windows = [...doc.querySelectorAll('dialog[data-capture-modal][open]')];
 windows.sort((first, second) => first.dataset.captureModal - second.dataset.captureModal);
 for (const dialog of windows) {
  dialog.removeAttribute('open');
  dialog.showModal();
 }
 for (const input of doc.querySelectorAll('input[data-capture-indeterminate]')) input.indeterminate = true;
 for (const child of doc.querySelectorAll('iframe[srcdoc]')) layout(child);
 restore();
 void doc.fonts.ready.then(restore);
}

function restoreFocus(frame) {
 const target = frame.contentDocument?.querySelector('[data-capture-focus]');
 if (!target) return;
 target.focus({preventScroll:true, focusVisible:target.dataset.captureFocus === 'visible'});
 if (target.matches('iframe[srcdoc]')) restoreFocus(target);
}

const frame = document.createElement('iframe');
frame.setAttribute('sandbox', 'allow-same-origin');
frame.addEventListener('load', () => {
 layout(frame, true);
 restoreFocus(frame);
}, {once:true});
frame.srcdoc = prepare(snapshot, source);
document.body.append(frame);
"""

def _capture_markup(base: str, snapshot: str, dark: bool) -> str:
    """Keep the supplied document in a frame that cannot run scripts."""
    address = urlsplit(base)
    origin = f"{address.scheme}://{address.netloc}"
    nonce = secrets.token_urlsafe(16)
    policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; base-uri {origin}; "
              f"img-src {origin} data:; font-src {origin} data:; style-src {origin} 'unsafe-inline'; "
              "frame-src 'self'; form-action 'none'")
    source, document = (json.dumps(value).replace("<", "\\u003c") for value in (base, snapshot))
    theme = "dark" if dark else "light"
    return ('<!doctype html><meta charset="utf-8">'
            f'<meta name="color-scheme" content="{theme}">'
            f'<meta http-equiv="Content-Security-Policy" content="{html.escape(policy)}">'
            '<style>body{margin:0}iframe{display:block;width:100vw;height:100vh;border:0}</style>'
            f'<body><script nonce="{nonce}">const source={source},snapshot={document};'
            f'{_LAYOUT_CAPTURE}</script>')


class UnusableScreenshot(OSError):
    """Firefox finished without a usable PNG."""


def page_screenshot(firefox: str, render_url: str, capture: new_item_dialog.LivePageCapture) -> bytes:
    """Render the live snapshot at its original viewport size."""
    request = capture.request
    limit = new_item_dialog.read_stored_image_byte_limit()
    settings = (f'user_pref("ui.systemUsesDarkTheme", {int(request.dark)});\n'
                + 'user_pref("layout.css.devPixelsPerPx", "1.0");\n'
                + 'user_pref("ui.prefersReducedMotion", 1);\n'
                + 'user_pref("network.proxy.type", 0);\n')
    capture_profile.remove_left_profiles()
    with capture_profile.capture_profile(settings) as profile:
        output = profile.folder / "page.png"
        run_process_group([firefox, "--headless", "--no-remote", "--profile", str(profile.folder),
                           "--window-size", f"{request.width},{request.height}", "--screenshot", str(output), render_url],
                          timeout=PAGE_CAPTURE_FIREFOX_SECONDS, pass_fds=(profile.lock,)).check_returncode()
        try:
            with output.open("rb") as stream:
                image = stream.read(limit + 1)
        except OSError as error:
            raise UnusableScreenshot("Firefox did not return a readable PNG.") from error
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > limit:
        raise UnusableScreenshot("Firefox did not return a PNG within the attachment limit.")
    return image


def page_capture_failure(error: OSError | subprocess.SubprocessError) -> str:
    """Name why a picture failed. The error text of a command holds the page address, so do not use it."""
    match error:
        case subprocess.TimeoutExpired():
            return f"Firefox did not finish in {error.timeout:g} s"
        case subprocess.CalledProcessError():
            return f"Firefox ended with status {error.returncode}"
        case OSError():
            return error.strerror or " ".join(str(error).splitlines())
        case _:
            return type(error).__name__


PAGE_CAPTURE_FIREFOX_SECONDS = 15
PAGE_CAPTURE_TTL_SECONDS = 600
PAGE_CAPTURE_PREVIEW_SECONDS = 20
PAGE_CAPTURE_FOLDER = ".review-link-page-captures"
PAGE_CAPTURE_RENDER_PATH = "/console/capture-render/"
REVIEW_SAVE_ATTEMPTS_FOLDER = ".review-link-save-attempts"
PAGE_TOKEN_FILE = ".review-link-page-token"
PAGE_TOKEN_LENGTH = len(secrets.token_urlsafe())
PAGE_ATTACHMENT_RETRY_SECONDS = 5
FALLBACK_SAVE_BYTES = 100_000


@dataclass(frozen=True)
class PageCapturePending:
    capture: new_item_dialog.LivePageCapture


@dataclass(frozen=True)
class PageCaptureToResume:
    capture: new_item_dialog.LivePageCapture


class NoPageCaptureToResume(Enum):
    ABSENT = "no capture to resume"


class PagePreviewPending(Enum):
    PENDING = "preview pending"


@dataclass(frozen=True)
class PageCaptureForSavedItem:
    saved: review_submissions.SavedSubmission


class UnavailableBoundCapture(Enum):
    UNAVAILABLE = "screenshot unavailable"


class CaptureReservation(Enum):
    STARTED = "new capture"
    PRESENT = "capture already exists"
    FULL = "capture store is full"


@dataclass
class PageCapture:
    expires: float
    state: (PageCapturePending | PageCaptureToResume | PageCaptureForSavedItem
            | new_item_dialog.PageScreenshot | new_item_dialog.FiledPageScreenshot | UnavailableScreenshot)
    target: (new_item_dialog.ScopedSubmissionKey
             | new_item_dialog.NoBoundCaptureTarget) = new_item_dialog.NoBoundCaptureTarget.UNBOUND
    failure_items: tuple[new_item_dialog.ScopedSubmissionKey, ...] = ()
    completed: threading.Event = field(default_factory=threading.Event)
    sent: bool = False
    filing: bool = False
    discard_after_filing: bool = False
    attaching: bool = False
    filed_image: new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot = new_item_dialog.NO_PAGE_SCREENSHOT


def capture_evidence_key(target: new_item_dialog.ScopedSubmissionKey) -> str:
    # Studio keeps the Question source key in the row. It omits the registration.
    if target.kind is new_item_dialog.SubmissionKind.QUESTION:
        return f"submission/question/{target.request_id}"
    return f"investigation/{target.recipient_id}/{target.item_id}"


class PageCaptures:
    def __init__(self, folder: Path) -> None:
        self._folder: Path = folder
        self._lock: threading.Lock = threading.Lock()
        self._sessions: dict[str, PageCapture] = {}
        self._failures: dict[str, UnavailableScreenshot] = {}
        self._restore()

    def _restore(self) -> None:
        try:
            paths = sorted(self._folder.iterdir())
        except FileNotFoundError:
            return
        except OSError as error:
            print(f"review-links page captures: {error}", file=sys.stderr)
            return
        for path in paths:
            if not new_item_dialog.PAGE_CAPTURE_KEY.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open("rb") as stream:
                    header = cast(object, json.loads(stream.readline(32 * 1024)))
                    if not isinstance(header, dict):
                        raise ValueError("Invalid capture record.")
                    values = cast(dict[str, object], header)
                    expires = values.get("expires")
                    target = values.get("target")
                    now = time.time()
                    if type(expires) not in (int, float) or (
                            not isinstance(target, str)
                            and not now < cast(float, expires) <= now + PAGE_CAPTURE_TTL_SECONDS):
                        raise ValueError("Expired capture record.")
                    state: (PageCaptureToResume | new_item_dialog.PageScreenshot
                            | new_item_dialog.FiledPageScreenshot | UnavailableScreenshot)
                    failure_items: tuple[new_item_dialog.ScopedSubmissionKey, ...] = ()
                    match values.get("kind"):
                        case "pending":
                            request = new_item_dialog.read_page_capture(
                                values.get("request"), limits=new_item_dialog.read_saved_item_limits().capture)
                            limit = new_item_dialog.read_stored_capture_document_limit()
                            size = values.get("document_bytes", limit + 1)
                            if type(size) is not int or not 0 < size <= limit + 1:
                                raise ValueError("Invalid saved document length.")
                            document = stream.read(size)
                            if len(document) > limit or not document.strip():
                                raise ValueError("Invalid saved live page.")
                            capture = new_item_dialog.LivePageCapture(request, document.decode("utf-8"))
                            state = PageCaptureToResume(capture)
                        case "ready":
                            viewport = new_item_dialog.read_capture_viewport(
                                values.get("viewport"), limits=new_item_dialog.read_saved_item_limits().capture)
                            limit = new_item_dialog.read_stored_image_byte_limit()
                            png = stream.read(limit + 1)
                            if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > limit:
                                raise ValueError("Invalid saved screenshot.")
                            state = new_item_dialog.PageScreenshot(png, viewport)
                        case "filed" | "attached":
                            digest = values.get("digest")
                            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                                raise ValueError("Invalid screenshot digest.")
                            state = new_item_dialog.FiledPageScreenshot(digest)
                        case "unavailable" if isinstance(target, str) or values.get("sent") is True:
                            seconds = values.get("seconds", 0)
                            try:
                                cause = ScreenshotFailure(values.get("cause", ""))
                            except ValueError:
                                cause = ScreenshotFailure.UNKNOWN
                            if cause is ScreenshotFailure.TIMEOUT and (type(seconds) is not int or seconds <= 0):
                                cause = ScreenshotFailure.UNKNOWN
                            state = UnavailableScreenshot(cause, seconds if type(seconds) is int else 0)
                        case _:
                            raise ValueError("Invalid capture state.")
                    if isinstance(state, (PageCaptureToResume, UnavailableScreenshot)):
                        failure_items = tuple(new_item_dialog.read_submission_key(line.decode().strip())
                                              for line in stream)
                capture = PageCapture(cast(float, expires), state, failure_items=failure_items,
                                      sent=values.get("sent") is True)
                if values.get("filed") and isinstance(state, new_item_dialog.PageScreenshot):
                    capture.filed_image = state
                    capture.state = new_item_dialog.FiledPageScreenshot(state.digest)
                if isinstance(target, str):
                    capture.target = new_item_dialog.read_submission_key(target)
                if not isinstance(state, PageCaptureToResume):
                    capture.completed.set()
                self._sessions[path.name] = capture
                if isinstance(state, UnavailableScreenshot) and state.cause:
                    self._record_failure(capture, state)
            except conf.Unusable as error:
                print(f"review-links page captures: {error}", file=sys.stderr)
            except (OSError, ValueError, RecursionError):
                self._forget(path.name)

    def _forget(self, key: str) -> None:
        try:
            (self._folder / key).unlink()
            atomic_file.sync_folder(self._folder)
        except FileNotFoundError:
            pass
        except OSError as error:
            print(f"review-links page capture cleanup: {error}", file=sys.stderr)

    def _record_failure(self, capture: PageCapture, state: UnavailableScreenshot) -> None:
        if isinstance(capture.target, new_item_dialog.ScopedSubmissionKey):
            for item in (capture.target, *capture.failure_items):
                evidence = capture_evidence_key(item)
                if state.cause is not ScreenshotFailure.BROWSER_SENT_NO_COPY or evidence not in self._failures:
                    self._failures[evidence] = state

    def _save(self, key: str, capture: PageCapture) -> None:
        state = capture.state
        header: dict[str, object] = {"expires": capture.expires}
        if isinstance(capture.target, new_item_dialog.ScopedSubmissionKey):
            target = capture.target
            header["target"] = new_item_dialog.submission_key(
                target.kind, target.recipient_id, target.item_id, target.request_id)
        elif capture.sent:
            header["sent"] = True
        payload = b""
        match state:
            case PageCapturePending(live) | PageCaptureToResume(live):
                header.update(kind="pending", request=asdict(live.request))
                payload = live.document.encode("utf-8")
            case new_item_dialog.PageScreenshot(payload, viewport):
                header.update(kind="ready", viewport=asdict(viewport))
            case new_item_dialog.FiledPageScreenshot(digest):
                if isinstance(image := capture.filed_image, new_item_dialog.PageScreenshot):
                    header.update(kind="ready", viewport=asdict(image.viewport), filed=True)
                    payload = image.png
                else:
                    header.update(kind="filed", digest=digest)
            case UnavailableScreenshot(cause, seconds):
                header.update(kind="unavailable")
                if cause:
                    header.update(cause=cause.value, seconds=seconds)
                    # A render can still use the previous snapshot.
                    self._failures = self._failures.copy()
                    self._record_failure(capture, state)
            case PageCaptureForSavedItem():
                self._forget(key)
                return
        # Keep the items outside the fixed-size header, after any pending document.
        if capture.failure_items and isinstance(state, (PageCapturePending, PageCaptureToResume, UnavailableScreenshot)):
            if payload:
                header["document_bytes"] = len(payload)
            payload += b"".join(new_item_dialog.submission_key(
                item.kind, item.recipient_id, item.item_id, item.request_id).encode() + b"\n"
                for item in capture.failure_items)
        try:
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_file.write_bytes_atomic(self._folder / key, json.dumps(header).encode() + b"\n" + payload, mode=0o600)
        except OSError as error:
            print(f"review-links page capture save: {error}", file=sys.stderr)

    def failures(self) -> item_details.ScreenshotFailures:
        with self._lock:
            return MappingProxyType(self._failures)

    def mark_sent(self, key: str) -> None:
        """Keep a preview failure until Send supplies the saved target."""
        with self._lock:
            capture = self._active(key)
            if capture is not None:
                capture.sent = True

    def shows_failures(self, detail: item_details.ItemDetail) -> bool:
        with self._lock:
            return all(self._failures.get(key, item_details.NO_SCREENSHOT_FAILURE) == outcome
                       for key, outcome in detail.screenshots.items())

    def _remove(self, key: str) -> None:
        self._sessions.pop(key).completed.set()
        self._forget(key)

    def _active(self, key: str) -> PageCapture | None:
        capture = self._sessions.get(key)
        if (capture is not None and capture.target is new_item_dialog.NoBoundCaptureTarget.UNBOUND
                and not (capture.failure_items and isinstance(capture.state, (PageCapturePending, PageCaptureToResume)))
                and not capture.filing and capture.expires <= time.time()):
            self._remove(key)
            return None
        return capture

    def _expire(self) -> None:
        for key in tuple(self._sessions):
            _ = self._active(key)

    def expire(self) -> None:
        with self._lock:
            self._expire()

    def start(self, capture: new_item_dialog.LivePageCapture, *, limit: int) -> str:
        """Reserve space for a dialog capture."""
        key = secrets.token_hex(16)
        return key if self.reserve(key, PageCapturePending(capture), limit=limit) is CaptureReservation.STARTED else ""

    def reserve(self, key: str, pending: PageCapturePending | PageCaptureToResume, *,
                limit: int, failure_items: tuple[new_item_dialog.ScopedSubmissionKey, ...] = ()) -> CaptureReservation:
        """Reserve one worker for the key from the dialog."""
        with self._lock:
            self._expire()
            current = self._sessions.get(key)
            if current and failure_items and isinstance(current.state, UnavailableScreenshot):
                # The old reason stays with every item until a picture or a new failure arrives.
                saved_key = secrets.token_hex(16)
                self._sessions[saved_key] = current
                self._save(saved_key, current)
                self._remove(key)
            elif current:
                if (failure_items and current.failure_items != failure_items
                        and isinstance(current.state, (PageCapturePending, PageCaptureToResume))):
                    current.failure_items = failure_items
                    self._save(key, current)
                if isinstance(pending, PageCaptureToResume):
                    current.sent = True
                return CaptureReservation.PRESENT
            active = sum(1 for capture in self._sessions.values() if not isinstance(
                capture.state, (new_item_dialog.FiledPageScreenshot, UnavailableScreenshot)))
            if active >= limit:
                if failure_items:
                    for item in failure_items:
                        self._clear_failure(item)
                    failed = PageCapture(time.time(), UnavailableScreenshot(ScreenshotFailure.FULL),
                                         failure_items[0], failure_items[1:])
                    failed.completed.set()
                    self._sessions[key] = failed
                    self._save(key, failed)
                return CaptureReservation.FULL
            capture = self._sessions[key] = PageCapture(time.time() + PAGE_CAPTURE_TTL_SECONDS, pending,
                                                        failure_items=failure_items, sent=isinstance(pending, PageCaptureToResume))
            self._save(key, capture)
            return CaptureReservation.STARTED

    def target(self, key: str) -> new_item_dialog.ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget:
        """Read the saved target before Send can file another item."""
        with self._lock:
            capture = self._active(key)
            return capture.target if capture is not None else new_item_dialog.NoBoundCaptureTarget.UNBOUND

    def bind(self, key: str, submitted_draft_id: str,
             target: new_item_dialog.ScopedSubmissionKey
             ) -> new_item_dialog.SubmissionScreenshot | UnavailableBoundCapture:
        """Keep the item with the capture so the worker can attach the screenshot."""
        if not new_item_dialog.capture_key_matches_draft(key, submitted_draft_id):
            raise record_store.SubmissionConflict("The screenshot belongs to another draft.")
        with self._lock:
            capture = self._active(key)
            if capture is None:
                return UnavailableBoundCapture.UNAVAILABLE
            if capture.target not in (new_item_dialog.NoBoundCaptureTarget.UNBOUND, target):
                raise record_store.SubmissionConflict("This screenshot belongs to another item.")
            if capture.target is new_item_dialog.NoBoundCaptureTarget.UNBOUND:
                capture.target = target
                self._save(key, capture)
            if isinstance(capture.state, new_item_dialog.PageScreenshot):
                return capture.state
            return new_item_dialog.NO_PAGE_SCREENSHOT

    def missing_copy(self, key: str, submission: str) -> None:
        self.unavailable(key, new_item_dialog.read_submission_key(submission), ScreenshotFailure.BROWSER_SENT_NO_COPY)

    def _clear_failure(self, item: new_item_dialog.ScopedSubmissionKey) -> None:
        """Remove one item from all its failure records. The caller holds the lock."""
        evidence = capture_evidence_key(item)
        for key, capture in tuple(self._sessions.items()):
            if (not isinstance(capture.state, UnavailableScreenshot)
                    or not isinstance(capture.target, new_item_dialog.ScopedSubmissionKey)
                    or item != capture.target and item not in capture.failure_items):
                continue
            if self._failures.get(evidence) == capture.state:
                self._failures = self._failures.copy()
                del self._failures[evidence]
            remaining = tuple(target for target in (capture.target, *capture.failure_items) if target != item)
            if remaining:
                capture.target, capture.failure_items = remaining[0], remaining[1:]
                self._save(key, capture)
            else:
                self._remove(key)

    def picture_arrived(self, key: str, submission: str = "") -> None:
        """Record a stored picture or the arrival of a missing page copy."""
        with self._lock:
            capture = self._sessions.get(key)
            if submission:
                item = new_item_dialog.read_submission_key(submission)
                self._clear_failure(item)
                if (capture and isinstance(capture.state, (PageCapturePending, PageCaptureToResume))
                        and item in capture.failure_items):
                    capture.failure_items = tuple(target for target in capture.failure_items if target != item)
                    self._save(key, capture)
            elif (capture and isinstance(capture.state, UnavailableScreenshot)
                  and capture.state.cause is ScreenshotFailure.BROWSER_SENT_NO_COPY
                  and isinstance(capture.target, new_item_dialog.ScopedSubmissionKey)):
                self._failures = self._failures.copy()
                for item in (capture.target, *capture.failure_items):
                    evidence = capture_evidence_key(item)
                    if self._failures.get(evidence) == capture.state:
                        del self._failures[evidence]
                self._remove(key)

    def unavailable(self, key: str, target: new_item_dialog.ScopedSubmissionKey,
                    cause: ScreenshotFailure = ScreenshotFailure.UNKNOWN) -> None:
        """Keep the outcome when the committed capture cannot produce an image."""
        with self._lock:
            if cause is ScreenshotFailure.BROWSER_SENT_NO_COPY and capture_evidence_key(target) in self._failures:
                return
            capture = self._sessions.get(key)
            if capture is None:
                capture = self._sessions[key] = PageCapture(time.time(), UnavailableScreenshot(cause), target)
            elif cause is ScreenshotFailure.BROWSER_SENT_NO_COPY:
                if (not isinstance(capture.state, UnavailableScreenshot)
                        or capture.state.cause is not ScreenshotFailure.BROWSER_SENT_NO_COPY):
                    return
                capture.failure_items += (target,)
            elif capture.target in (target, new_item_dialog.NoBoundCaptureTarget.UNBOUND):
                if isinstance(capture.state, new_item_dialog.FiledPageScreenshot):
                    return
                if capture.target == target and isinstance(capture.state, UnavailableScreenshot):
                    return
                capture.target = target
                if not isinstance(capture.state, UnavailableScreenshot):
                    capture.state = UnavailableScreenshot(cause)
            else:
                raise record_store.SubmissionConflict("This screenshot belongs to another item.")
            capture.completed.set()
            self._save(key, capture)

    def restore_ready(self, key: str, target: new_item_dialog.ScopedSubmissionKey,
                      image: new_item_dialog.PageScreenshot) -> None:
        """Restore a missing lookup from the screenshot on the native record."""
        with self._lock:
            if key not in self._sessions:
                capture = self._sessions[key] = PageCapture(time.time(), image, target)
                capture.completed.set()
                self._save(key, capture)

    def pending_page_copies(self) -> tuple[str, ...]:
        """Find late copies that still need a worker after a restart."""
        with self._lock:
            return tuple(key for key, capture in self._sessions.items()
                         if capture.failure_items and isinstance(capture.state, PageCaptureToResume))

    def bound_work(self) -> tuple[tuple[str, PageCaptureToResume | new_item_dialog.PageScreenshot,
                                        new_item_dialog.ScopedSubmissionKey], ...]:
        """Find unfinished attachments after a restart."""
        with self._lock:
            self._expire()
            return tuple((key, capture.state, capture.target) for key, capture in self._sessions.items()
                         if isinstance(capture.target, new_item_dialog.ScopedSubmissionKey)
                         and not capture.attaching
                         and isinstance(capture.state, (PageCaptureToResume, new_item_dialog.PageScreenshot)))

    @contextmanager
    def for_attachment(self, key: str, image: new_item_dialog.PageScreenshot) -> Generator[bool]:
        """Allow one worker at a time to attach this image."""
        with self._lock:
            capture = self._active(key)
            if capture is not None and capture.state is image and not capture.attaching:
                capture.attaching = True
            else:
                capture = None
        try:
            yield capture is not None
        finally:
            if capture is not None:
                with self._lock:
                    capture.attaching = False

    def resume(self, key: str) -> PageCaptureToResume | NoPageCaptureToResume:
        """Reserve an unfinished capture from the previous server."""
        with self._lock:
            capture = self._active(key)
            if capture is None or not isinstance(capture.state, PageCaptureToResume):
                return NoPageCaptureToResume.ABSENT
            resume = capture.state
            capture.state = PageCapturePending(resume.capture)
            return resume

    def discard(self, key: str) -> None:
        with self._lock:
            capture = self._sessions.get(key)
            if (capture is None or isinstance(capture.state, PageCaptureForSavedItem)
                    or isinstance(capture.target, new_item_dialog.ScopedSubmissionKey)):
                return
            if capture.filing:
                capture.discard_after_filing = True
            else:
                self._remove(key)

    def copy_draft(self, source: str, destination: str) -> None:
        """Keep a separate screenshot for a second set of words from the same draft."""
        with self._lock:
            capture = self._active(source)
            if capture is None or destination in self._sessions:
                return
            state = capture.state
            if isinstance(state, new_item_dialog.FiledPageScreenshot):
                state = capture.filed_image
            if isinstance(state, (PageCapturePending, PageCaptureToResume)):
                copy = PageCapture(capture.expires, PageCaptureToResume(state.capture))
            elif isinstance(state, new_item_dialog.PageScreenshot):
                copy = PageCapture(capture.expires, state)
                copy.completed.set()
            else:
                return
            self._sessions[destination] = copy
            self._save(destination, copy)

    def mark_filed(self, key: str, image: new_item_dialog.PageScreenshot) -> None:
        """Keep the screenshot digest for Send retries."""
        filed = new_item_dialog.FiledPageScreenshot(image.digest)
        with self._lock:
            capture = self._sessions.get(key)
            if capture is not None and capture.state is image:
                capture.filed_image = image
                capture.state = filed
                self._save(key, capture)

    def file(self, key: str, saved: review_submissions.SavedSubmission, *, allow_pending: bool = False
             ) -> new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot:
        """Claim a finished image or reserve the pending image for this item."""
        with self._lock:
            capture = self._active(key)
            if capture is None or not capture.filing or (allow_pending and capture.discard_after_filing):
                return new_item_dialog.NO_PAGE_SCREENSHOT
            state = capture.state
            if isinstance(state, new_item_dialog.PageScreenshot):
                capture.filed_image = state
                capture.state = new_item_dialog.FiledPageScreenshot(state.digest)
                self._save(key, capture)
                return state
            if allow_pending and isinstance(state, PageCapturePending):
                capture.state = PageCaptureForSavedItem(saved)
                self._save(key, capture)
            return new_item_dialog.NO_PAGE_SCREENSHOT

    def queued(self, key: str) -> bool:
        """Check whether a queued capture still has a destination."""
        with self._lock:
            capture = self._active(key)
            return capture is not None and isinstance(capture.state, (PageCapturePending, PageCaptureForSavedItem))

    def preview(self, key: str) -> new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot | PagePreviewPending:
        """Wait briefly for a preview and report whether it is still pending."""
        with self._lock:
            capture = self._active(key)
            if capture is None or isinstance(capture.state, PageCaptureToResume):
                return new_item_dialog.NO_PAGE_SCREENSHOT
        _ = capture.completed.wait(max(0, min(PAGE_CAPTURE_PREVIEW_SECONDS, capture.expires - time.time())))
        with self._lock:
            current = self._active(key)
            if current is not None and isinstance(current.state, new_item_dialog.PageScreenshot):
                return current.state
            if current is capture and not capture.completed.is_set():
                return PagePreviewPending.PENDING
        return new_item_dialog.NO_PAGE_SCREENSHOT

    @contextmanager
    def for_filing(self, key: str, *, allow_pending: bool = False
                   ) -> Generator[new_item_dialog.SubmissionScreenshot | PageCapturePending | PageCaptureForSavedItem]:
        """Reserve the capture while Send files the item."""
        if not key:
            yield new_item_dialog.NO_PAGE_SCREENSHOT
            return
        screenshot: (new_item_dialog.SubmissionScreenshot | PageCapturePending
                     | PageCaptureForSavedItem) = new_item_dialog.NO_PAGE_SCREENSHOT
        with self._lock:
            capture = self._active(key)
            if capture is not None and (
                    (isinstance(capture.state, new_item_dialog.PageScreenshot)
                     and capture.target is new_item_dialog.NoBoundCaptureTarget.UNBOUND)
                    or (allow_pending and isinstance(capture.state, PageCapturePending))):
                if capture.filing:
                    raise record_store.SubmissionConflict("This screenshot is in use. Try Send again.")
                screenshot = capture.state
                capture.filing = True
            else:
                if capture is not None and isinstance(capture.state, (
                        new_item_dialog.FiledPageScreenshot, PageCaptureForSavedItem)):
                    screenshot = capture.state
                capture = None

        if capture is None:
            yield screenshot
            return

        try:
            yield screenshot
        finally:
            with self._lock:
                if capture.discard_after_filing:
                    self._remove(key)
                else:
                    capture.expires = time.time() + PAGE_CAPTURE_TTL_SECONDS
                    capture.filing = False
                    self._save(key, capture)

    def complete(self, key: str, image: new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot | UnavailableScreenshot
                 ) -> review_submissions.SavedSubmission | new_item_dialog.ScopedSubmissionKey | None:
        """Hold the finished image or return the item that needs it."""
        with self._lock:
            capture = self._active(key)
            if capture is None or not isinstance(capture.state, (PageCapturePending, PageCaptureForSavedItem)):
                return None
            if not isinstance(image, new_item_dialog.PageScreenshot):
                # The outbox owns the picture. Use its first item as the target only on failure.
                if capture.failure_items and capture.target is new_item_dialog.NoBoundCaptureTarget.UNBOUND:
                    if isinstance(image, UnavailableScreenshot) and image.cause:
                        for item in capture.failure_items:
                            self._clear_failure(item)
                    capture.target, capture.failure_items = capture.failure_items[0], capture.failure_items[1:]
                if capture.sent or isinstance(capture.target, new_item_dialog.ScopedSubmissionKey):
                    capture.state = image if isinstance(image, UnavailableScreenshot) else UnavailableScreenshot()
                    capture.completed.set()
                    self._save(key, capture)
                elif capture.filing:
                    capture.discard_after_filing = True
                    capture.completed.set()
                else:
                    self._remove(key)
                return None
            if isinstance(capture.state, PageCaptureForSavedItem):
                saved = capture.state.saved
                capture.state = new_item_dialog.FiledPageScreenshot(image.digest)
                self._save(key, capture)
                capture.completed.set()
                return saved
            capture.state = image
            self._save(key, capture)
            capture.completed.set()
            return capture.target if isinstance(capture.target, new_item_dialog.ScopedSubmissionKey) else None


@dataclass(frozen=True)
class AccountsFileRevision:
    device: int
    inode: int
    modified_ns: int
    size: int


class MissingAccountsFile(Enum):
    ABSENT = "accounts input file absent"


@dataclass(frozen=True)
class AccountsRevision:
    """The inputs that require a new Accounts render when they change."""

    usage: AccountsFileRevision | MissingAccountsFile
    models: AccountsFileRevision | MissingAccountsFile
    moves: tuple[tuple[str, int, int], ...]


class AccountsRevisionUnavailable(OSError):
    """The server cannot check for a change in the Accounts data."""


def _accounts_file_revision(path: Path, label: str) -> AccountsFileRevision | MissingAccountsFile:
    try:
        info = path.stat()
    except FileNotFoundError:
        return MissingAccountsFile.ABSENT
    except OSError as error:
        raise AccountsRevisionUnavailable(f"Cannot check the {label} file.") from error
    return AccountsFileRevision(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def _accounts_revision() -> AccountsRevision:
    usage = _accounts_file_revision(usage_store.store_file(), "usage store")
    models = _accounts_file_revision(models_registry.registry_path(), "model registry")
    try:
        return AccountsRevision(usage, models, moves.progress_revision())
    except OSError as error:
        raise AccountsRevisionUnavailable("Cannot check the move progress files.") from error


@dataclass(frozen=True)
class AccountsRenderAttempt:
    revision: AccountsRevision
    response: Future[bytes]
    context_save_version: int
    following_response: Future[bytes] = field(default_factory=Future[bytes])


class NoAccountsRender(Enum):
    YET = "no render started"


@dataclass
class AccountsPageCache:
    """Keep the last good page and allow one render at a time."""

    render_page: Callable[[], accounts_page.AccountsRender] = field(default=lambda: accounts_page.render_with_facts())
    page: bytes = b""
    rendered_at: float = 0.0
    page_revision: AccountsRevision | None = None
    render_failed: bool = False
    recent_times: deque[float] = field(default_factory=page_frame.recent_render_times)
    rendering: bool = False
    render_attempt: AccountsRenderAttempt | NoAccountsRender = NoAccountsRender.YET
    condition: threading.Condition = field(default_factory=threading.Condition)
    context_save_lock: threading.Lock = field(default_factory=threading.Lock)
    context_save_version: int = 0
    context_saves: dict[models_registry.CompactRole, models_registry.CompactWindow] = field(default_factory=dict)

    def save_context(self, role: str, tokens: str) -> accounts_page.ContextWindowSaved | accounts_page.Refused | accounts_page.SaveFailed:
        with self.context_save_lock:
            result = accounts_page.save_context(role, tokens)
            if isinstance(result, accounts_page.ContextWindowSaved):
                with self.condition:
                    self.context_save_version += 1
                    self.context_saves[result.role] = result.window
                    self.page = accounts_page.with_saved_context(self.page, result.role, result.window)
            return result

    def get(self) -> bytes:
        try:
            refresh_seconds = conf.read("review_links").number("page_refresh_seconds")
        except (OSError, ValueError) as error:
            with self.condition:
                return self._read_error(error, "The Accounts refresh setting could not be read.")
        try:
            return self._get_for_period(refresh_seconds)
        except AccountsRevisionUnavailable as error:
            with self.condition:
                return self._read_error(error, "The Accounts data could not be checked.")

    def _get_for_period(self, refresh_seconds: float) -> bytes:
        with self.condition:
            revision = _accounts_revision()
            previous = self.render_attempt
            current = (bool(self.page) and self.page_revision == revision
                       and time.monotonic() - self.rendered_at <= refresh_seconds)
            if current:
                if self.rendering:
                    return self._response()
                background = self._begin_render(revision)
                try:
                    threading.Thread(target=self._render, args=(background,), daemon=True).start()
                except RuntimeError:
                    self.rendering = False
                    self.render_attempt = previous
                    raise
                return self._response()
            attempt = (previous if self.rendering and isinstance(previous, AccountsRenderAttempt)
                       else self._begin_render(revision))

        if attempt is not previous:
            return self._render(attempt)
        if attempt.revision == revision:
            page = attempt.response.result()
            if revision == _accounts_revision():
                return page
        return self._render_after(attempt)

    def _render_after(self, previous: AccountsRenderAttempt) -> bytes:
        with self.condition:
            _ = self.condition.wait_for(lambda: not self.rendering or self.render_attempt is not previous)
            attempt = (self._begin_render(_accounts_revision()) if self.render_attempt is previous
                       else NoAccountsRender.YET)
        if isinstance(attempt, AccountsRenderAttempt):
            return self._render(attempt)
        return previous.following_response.result()

    def _begin_render(self, revision: AccountsRevision) -> AccountsRenderAttempt:
        previous = self.render_attempt
        # Give requests that waited for the previous attempt this render's response.
        response = previous.following_response if isinstance(previous, AccountsRenderAttempt) else Future[bytes]()
        attempt = AccountsRenderAttempt(revision, response, self.context_save_version)
        self.render_attempt = attempt
        self.rendering = True
        return attempt

    @full_cleanup.PAGE_SERVER.work()
    def _render(self, attempt: AccountsRenderAttempt) -> bytes:
        try:
            page = self._replace(attempt)
        except BaseException as error:
            attempt.response.set_exception(error)
            raise
        else:
            attempt.response.set_result(page)
            return page
        finally:
            with self.condition:
                self.rendering = False
                self.condition.notify_all()

    def _response(self) -> bytes:
        if self.render_failed:
            return self._page_with_error("The Accounts render failed.")
        return self.page

    def _page_with_error(self, message: str) -> bytes:
        mark = f'data-page-facts data-read-error="{html.escape(message, quote=True)}"'
        return self.page.replace(b'data-page-facts', mark.encode(), 1)

    def _read_error(self, error: OSError | ValueError, message: str) -> bytes:
        if not self.page:
            raise error
        print(f"review-links accounts: {error}", file=sys.stderr)
        return self._page_with_error(message)

    def _replace(self, attempt: AccountsRenderAttempt) -> bytes:
        try:
            rendered = self.render_page()
            with self.condition:
                self.render_failed = False
                self.recent_times.append(rendered.seconds)
                self.page = rendered.with_recent_times(tuple(self.recent_times))
                if self.context_save_version == attempt.context_save_version:
                    self.context_saves.clear()
                for role, window in self.context_saves.items():
                    self.page = accounts_page.with_saved_context(self.page, role, window)
                self.rendered_at = time.monotonic()
                self.page_revision = attempt.revision
                return self.page
        except (OSError, ValueError) as error:
            with self.condition:
                if not self.page:
                    raise
                self.render_failed = True
                print(f"review-links accounts: {error}", file=sys.stderr)
                return self._response()


class TailscaleAddressLost(RuntimeError):
    """The server's bound address is no longer this machine's Tailscale address."""


class CodeChanged(RuntimeError):
    """A loaded module changed and the server must restart."""


class FixtureStoreRemoved(Exception):
    """The List fixture folder was removed."""


def journal_line(line: str) -> None:
    print(f"review-links {line}", file=sys.stderr, flush=True)


class ServerMode(Enum):
    LIVE = "live console"
    LIST_FIXTURE = "List fixture"


class CardRequest(Enum):
    PAGE = "page"
    ATTACHMENT = "attachment"


class ListSignature(Enum):
    NOT_REQUIRED = "not required"
    CHECKED = "checked"
    DEFERRED = "check on replay"

    @classmethod
    def check(cls, root: Path, fields: dict[str, list[str]], *, all_fields: bool = False) -> ListSignature:
        if not all_fields:
            fields = {key: fields[key] for key in ("keeper", "id", "request", "token") if key in fields}
        return cls.of(lambda: list_page.ListActionRequest.read(root, fields))

    @classmethod
    def of(cls, check: Callable[[], object]) -> ListSignature:
        try:
            _ = check()
        except OSError:
            return cls.DEFERRED
        return cls.CHECKED


class ReviewSaveAttemptState(StrEnum):
    MISSING = "missing"
    PENDING = "pending"
    UNDONE = "undone"
    UNKNOWN = "unknown"
    REPLAY_INTERRUPTED = "replay interrupted"


class ReviewHoldAbsent(Enum):
    DIRECT_SAVE = "direct save"


class ReviewSaveNotInterrupted(Enum):
    ACTIVE_OR_RECORDED = "active or recorded"


class ReviewDeliveryFailureAbsent(Enum):
    NO_REPORTED_FAILURE = "no reported failure"


@dataclass(frozen=True)
class ReviewDeliveryFailure:
    message: str
    failure_attempt: str


@dataclass(frozen=True)
class ReviewDeliveryInProgress:
    failure_attempt: str
    last_failure: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent = ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE

    def failure_after_interruption(self) -> ReviewDeliveryFailure:
        if isinstance(self.last_failure, ReviewDeliveryFailure):
            return self.last_failure
        attempt = hashlib.sha256(f'{self.failure_attempt}:unconfirmed'.encode()).hexdigest()[:32]
        return ReviewDeliveryFailure("The sender has not confirmed delivery.", attempt)


class ReviewDeliveryIdAbsent(Enum):
    NO_MESSAGE = "no message"


class ReviewDeliveryRetryAbsent(Enum):
    NO_SAVED_RESPONSE = "no saved response"


@dataclass(frozen=True)
class ResponseFeedbackDeliveryTarget:
    card_key: str
    source: Path
    words: str
    answer: str = "feedback sent"

    def receipt_fields(self) -> dict[str, str]:
        return {'card': self.card_key, 'source': str(self.source), 'words': self.words, 'answer': self.answer}

    def native_outcome(self, status: change_page.DeliveryStatus, attempt: str
                       ) -> change_page.DeliveryOutcome | Literal[ReviewSaveAttemptState.PENDING]:
        row = self.source.stem
        target = change_page.ReviewPage(self.source, self.source.parent, (row,), '')
        with status.locked():
            page = status.metadata_page(target)
            if not isinstance(page, change_page.UserQuestionPage) or page.saved.get('kind') not in ('feedback', 'question'):
                return ReviewSaveAttemptState.PENDING
            if status.owns_live_claim(page, row, attempt):
                return ReviewSaveAttemptState.PENDING
            closeout = status.closeout_fields(page, row)
            dispatch = closeout.get('question_dispatch') if page.saved.get('kind') == 'question' else closeout.get('review_dispatch')
            if dispatch is not None and dispatch['attempt'] == attempt and dispatch['state'] in ('finished', 'failed'):
                failed = closeout.get('failed_delivery')
                if failed is None:
                    return change_page.DeliveryConfirmed()
                if failed['attempt'] == attempt:
                    return change_page.FailedDelivery(attempt, self.source, row, failed['last_error'])
            intent = status.slots(page, row).verdict
            if (not status.startup_recovery_pending.is_set() and isinstance(intent, change_page.DeliveryIntent)
                    and intent.attempt == attempt and (page.saved['saved'] or status.has_review_save_receipt(page, row, intent))):
                return change_page.DeliveryUnconfirmed()
            return ReviewSaveAttemptState.PENDING

    def claim(self, status: change_page.DeliveryStatus, attempt: str
              ) -> change_page.MessageDelivery | change_page.DeliveryConfirmed | Literal[ReviewSaveAttemptState.PENDING]:
        """Claim the original delivery ID without changing the closed Response."""
        row = self.source.stem
        target = change_page.ReviewPage(self.source, self.source.parent, (row,), '')
        with status.locked():
            page = status.metadata_page(target)
            if (not isinstance(page, change_page.UserQuestionPage) or page.saved.get('kind') not in ('feedback', 'question')
                    or not page.saved['saved']):
                raise ValueError('The saved Response delivery is unavailable.')
            slots = status.slots(page, row)
            closeout = status.closeout_fields(page, row)
            dispatch = closeout.get('question_dispatch') if page.saved.get('kind') == 'question' else closeout.get('review_dispatch')
            failed = closeout.get('failed_delivery')
            if attempt in status.request_attempts:
                return ReviewSaveAttemptState.PENDING
            if isinstance(slots.verdict, change_page.DeliveryIntent) and slots.verdict.attempt != attempt:
                raise ValueError('The saved Response delivery changed.')
            if dispatch is not None and dispatch['attempt'] == attempt and dispatch['state'] in ('finished', 'failed'):
                if failed is None:
                    return change_page.DeliveryConfirmed()
                if failed['attempt'] != attempt:
                    raise ValueError('The saved Response delivery changed.')
            elif not isinstance(slots.verdict, change_page.DeliveryIntent):
                raise ValueError('The saved Response delivery is unavailable.')
            owner = staff.StaffId(page.saved['owner'])
            intent = change_page.DeliveryIntent(attempt, 'verdict', recipients=(owner,))
            status.write_slots(page, row, slots.updated('verdict', intent))
            if page.saved.get('kind') == 'feedback':
                started: change_page.StoredDeliveryCloseout = {**closeout, 'review_dispatch': {
                    'attempt': attempt, 'state': 'started', 'keyed': True}}
                status.save_dispatch_start(page, row, closeout, started)
            status.request_attempts[attempt] = change_page.AttemptOwnership(status.path(page, row), 'claimed')
            return change_page.MessageDelivery(page, row, (owner,), page.saved['message'], attempt, (owner,))


@dataclass(frozen=True)
class SavedReviewDelivery:
    """Locate the delivery of a saved action that Got it cannot retry."""

    source: Path
    row: str

    def receipt_fields(self) -> dict[str, str]:
        return {'source': str(self.source), 'row': self.row}

    def native_outcome(self, status: change_page.DeliveryStatus, attempt: str
                       ) -> change_page.DeliveryOutcome | Literal[ReviewSaveAttemptState.PENDING]:
        target = change_page.ReviewPage(self.source, self.source.parent, (self.row,), '')
        with status.locked():
            page = status.metadata_page(target)
            if status.owns_live_claim(page, self.row, attempt):
                return ReviewSaveAttemptState.PENDING
            if any(intent.attempt == attempt for intent in status.slots(page, self.row).intents()):
                return (ReviewSaveAttemptState.PENDING if status.startup_recovery_pending.is_set()
                        else change_page.DeliveryUnconfirmed())
            failed = status.failed_delivery(page, self.row)
            if isinstance(failed, change_page.FailedDelivery) and failed.attempt == attempt:
                return failed
            closeout = status.closeout_fields(page, self.row)
            finished = any(dispatch is not None and dispatch['attempt'] == attempt and dispatch['state'] == 'finished'
                           for dispatch in (closeout.get('review_dispatch'), closeout.get('question_dispatch')))
            # A Change delivery keeps no dispatch. Its sender clears the intent after the result.
            if finished or not isinstance(page, (change_page.UserQuestionPage, change_page.ReviewMessagePage)):
                return change_page.DeliveryConfirmed()
            return ReviewSaveAttemptState.PENDING


@dataclass(frozen=True)
class SavedReviewAttempt:
    words_saved: bool
    hold_id: str | ReviewHoldAbsent = ReviewHoldAbsent.DIRECT_SAVE
    delivery_id: str | ReviewDeliveryIdAbsent = ReviewDeliveryIdAbsent.NO_MESSAGE
    response_delivery: ResponseFeedbackDeliveryTarget | SavedReviewDelivery | ReviewDeliveryRetryAbsent = (
        ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE)
    delivery_outcome: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent | ReviewDeliveryInProgress = (
        ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE)
    studio_url: str = ""

    def last_failure(self) -> ReviewDeliveryFailure | ReviewDeliveryFailureAbsent:
        if isinstance(self.delivery_outcome, ReviewDeliveryInProgress):
            return self.delivery_outcome.last_failure
        return self.delivery_outcome

    def with_delivery_result(self, outcome: change_page.DeliveryOutcome, failure_attempt: str) -> SavedReviewAttempt:
        reason = held_delivery_result(outcome).get('send_failure')
        delivery = (ReviewDeliveryFailure(reason, failure_attempt) if isinstance(reason, str)
                    else ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE)
        return replace(self, delivery_outcome=delivery)

    def pending_response(self) -> bool:
        return (self.words_saved and isinstance(self.response_delivery, ResponseFeedbackDeliveryTarget)
                and self.delivery_outcome is not ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE)

    def reply_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {'words_saved': self.words_saved}
        if self.studio_url:
            fields.update(studio_url=self.studio_url, answer="Saved", detail_closed=True)
        if isinstance(self.hold_id, str):
            fields['hold'] = self.hold_id
        if self.pending_response() and isinstance(self.response_delivery, ResponseFeedbackDeliveryTarget):
            fields.update(delivery_pending=True, detail_closed=True, answer=self.response_delivery.answer)
        elif isinstance(self.delivery_outcome, ReviewDeliveryFailure):
            fields['send_failure'] = self.delivery_outcome.message
        return fields


@dataclass(frozen=True)
class RefusedReviewSave:
    status: int
    reason: str
    attempt: str

    def receipt_fields(self) -> dict[str, object]:
        return {'refused': self.status, 'reason': self.reason, 'attempt': self.attempt}


@dataclass(frozen=True)
class ReservedResponseSave:
    hold_id: str | ReviewHoldAbsent
    delivery_id: str
    response_delivery: ResponseFeedbackDeliveryTarget
    failure_attempt: str

    def feedback_saved(self, record: update_registration.QuestionRecord) -> bool:
        events = review_events.decode(record.item.get("review_log", ""))
        return (record.status == "closed" and bool(events)
                and events[-1].words == "feedback sent: " + self.response_delivery.words.strip())

    def resume(self, status: change_page.DeliveryStatus, fields: dict[str, list[str]]) -> bool:
        """Complete the reserved write before the original delivery can start."""
        target = self.response_delivery
        if (fields["row"] != [target.card_key] or fields["feedback"] != [target.words]
                or fields["outcome"] != ["read"]):
            raise ValueError("The reserved Response changed.")
        path = target.source
        row = path.stem
        members = staff.snapshot()
        with status.locked():
            if self.delivery_id in status.request_attempts:
                return False
            owner = update_registration.read_review_question(path).owner
            scope = review_submissions.sent_question_scope(owner, members)
            with update_registration.outstanding_lock(update_registration.outstanding_path(scope)):
                record = update_registration.read_review_question(path)
                if owner != record.owner:
                    raise review_actions.ReviewActionChanged(review_page.REVIEW_REVISION_CHANGED)
                item = review_items.question_item(record, members)
                complete = self.feedback_saved(record)
                if not complete:
                    assets: dict[str, str] = {}
                    review_page.retain_asset(item, assets)
                    if (item.key != target.card_key or "read" not in item.actions or
                            fields.get("revision") != [review_page.record_revision(item, assets, members)]):
                        raise review_actions.ReviewActionChanged(review_page.REVIEW_REVISION_CHANGED)
                document = scope.doc if isinstance(scope, Production) else path.parent
                words = new_item_dialog.read_words(target.words, "Your words")
                message = change_browser.question_message("feedback", scope.name, item.title, "", words, item.key)
                page = change_page.UserQuestionPage(path, document, (row,), "", {
                    "saved": complete, "source": str(path), "production": str(document), "owner": record.owner,
                    "question": item.title, "answer": "", "message": message, "kind": "feedback"})
                slots = status.slots(page, row)
                if isinstance(slots.verdict, change_page.DeliveryIntent) and slots.verdict.attempt != self.delivery_id:
                    raise review_actions.ReviewActionChanged(review_page.REVIEW_REVISION_CHANGED)
                intent = change_page.DeliveryIntent(self.delivery_id, "verdict", recipients=(record.owner,))
                slots = slots.updated("verdict", intent)
                if not complete:
                    status.write_slots(page, row, slots)
                    update_registration.review_sent_question(record, scope, "feedback", words)
                    page = replace(page, saved={**page.saved, "saved": True})
                status.mark_review_saved(page, row, slots, intent)
                return True

    def confirmed_save(self) -> SavedReviewAttempt:
        return SavedReviewAttempt(True, self.hold_id, self.delivery_id, self.response_delivery,
                                  ReviewDeliveryInProgress(self.failure_attempt))


class FormDigestAbsent(Enum):
    UNRECORDED = "no recorded form digest"


@dataclass(frozen=True)
class InterruptedReviewSave:
    since: datetime
    hold_id: str | ReviewHoldAbsent
    digest: str | FormDigestAbsent


class HoldOriginAttemptAbsent(Enum):
    LEGACY_HOLD = "legacy hold"


type HeldReviewReplayState = Literal[ReviewSaveAttemptState.PENDING, ReviewSaveAttemptState.UNKNOWN,
                                     ReviewSaveAttemptState.REPLAY_INTERRUPTED]


@dataclass(frozen=True)
class HeldReviewSave:
    hold_id: str
    origin_attempt: str | HoldOriginAttemptAbsent
    digest: str | FormDigestAbsent
    replay_started: bool = False
    replay_state: HeldReviewReplayState = ReviewSaveAttemptState.PENDING


class ReviewSaveAdmission(Enum):
    ACCEPTED = "accepted"
    UNRECORDED = "unrecorded"


@dataclass(frozen=True)
class ReviewAttemptHoldReference:
    """An attempt that shares the record of its hold. Until the hold has a record, the attempt has its own receipt."""
    hold_id: str
    own: RefusedReviewSave | Literal[ReviewSaveAdmission.UNRECORDED] = ReviewSaveAdmission.UNRECORDED


LEGACY_INTERRUPTED_RESULT = send_hold.failed("The send may have left. Check before you send again.")


class ReviewHoldReceiptFailed(OSError):
    """The receipt could not reserve a hold before admission."""


type ReviewSaveOutcome = ReviewSaveAttemptState | SavedReviewAttempt | RefusedReviewSave
type ReviewSaveReceipt = ReviewSaveOutcome | HeldReviewSave | ReservedResponseSave
type ReviewAttemptEntry = ReviewSaveReceipt | ReviewAttemptHoldReference | Literal[ReviewSaveAdmission.UNRECORDED]


class ReviewSaveAttempts:
    """Keep Review outcomes after the HTTP reply and any Undo result expire."""

    def __init__(self, folder: Path) -> None:
        self.folder: Path = folder
        self._lock: threading.Lock = threading.Lock()
        self._active: dict[str, object] = {}
        self._unwritten: dict[str, ReviewSaveReceipt | ReviewAttemptHoldReference] = {}

    def _read(self, attempt: str) -> ReviewAttemptEntry:
        if attempt in self._unwritten:
            return self._unwritten[attempt]
        try:
            fields = cast(object, json.loads(self._path(attempt).read_text(encoding='utf-8')))
        except FileNotFoundError:
            return ReviewSaveAdmission.UNRECORDED
        match fields:
            case {"outcome": "response_reserved", "delivery_id": str(delivery_id),
                  "response_delivery": {"card": str(card), "source": str(source), "words": str(words)},
                  "failure_attempt": str(failure_attempt)}:
                hold_id = cast(dict[str, object], fields).get('hold')
                return ReservedResponseSave(hold_id if isinstance(hold_id, str) else ReviewHoldAbsent.DIRECT_SAVE,
                                            delivery_id, ResponseFeedbackDeliveryTarget(card, Path(source), words), failure_attempt)
            case {"outcome": "saved", "words_saved": bool(words_saved)}:
                saved = cast(dict[str, object], fields)
                hold_id = saved.get('hold')
                delivery_id = saved.get('delivery_id')
                target: ResponseFeedbackDeliveryTarget | SavedReviewDelivery | ReviewDeliveryRetryAbsent = (
                    ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE)
                match saved.get('response_delivery'):
                    case {'card': str(card), 'source': str(source), 'words': str(words), 'answer': str(answer)}:
                        target = ResponseFeedbackDeliveryTarget(card, Path(source), words, answer)
                    case {'card': str(card), 'source': str(source), 'words': str(words)}:
                        target = ResponseFeedbackDeliveryTarget(card, Path(source), words)
                    case {'source': str(source), 'row': str(row)}:
                        target = SavedReviewDelivery(Path(source), row)
                    case _:
                        pass
                failure: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent = ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE
                match saved.get('delivery_failure'):
                    case {'reason': str(reason), 'attempt': str(failed_attempt)}:
                        failure = ReviewDeliveryFailure(reason, failed_attempt)
                    case _:
                        pass
                running = saved.get('delivery_running')
                delivery_outcome = ReviewDeliveryInProgress(running, failure) if isinstance(running, str) else failure
                return SavedReviewAttempt(words_saved, hold_id if isinstance(hold_id, str) else ReviewHoldAbsent.DIRECT_SAVE,
                                          delivery_id if isinstance(delivery_id, str) else ReviewDeliveryIdAbsent.NO_MESSAGE,
                                          target, delivery_outcome, str(saved.get("studio_url", "")))
            case {"refused": int(status), "reason": str(reason), "attempt": str(refused_attempt)}:
                refused = RefusedReviewSave(status, reason, refused_attempt)
                hold_id = cast(dict[str, object], fields).get('hold_reference')
                return (ReviewAttemptHoldReference(hold_id, refused)
                        if isinstance(hold_id, str) and send_hold.valid_hold_id(hold_id) else refused)
            case {"hold": str(hold_id), "replay_started": bool(started)} if send_hold.valid_hold_id(hold_id):
                held = cast(dict[str, object], fields)
                origin = held.get('origin_attempt')
                digest = held.get('digest')
                replay_state = (ReviewSaveAttemptState.REPLAY_INTERRUPTED if held.get('replay_interrupted') is True
                                else ReviewSaveAttemptState.UNKNOWN if held.get('replay_unconfirmed') is True
                                else ReviewSaveAttemptState.PENDING)
                return HeldReviewSave(hold_id, origin if isinstance(origin, str) else HoldOriginAttemptAbsent.LEGACY_HOLD,
                                      digest if isinstance(digest, str) else FormDigestAbsent.UNRECORDED, started, replay_state)
            case {"hold_reference": str(hold_id)} if send_hold.valid_hold_id(hold_id):
                return ReviewAttemptHoldReference(hold_id)
            case str(state):
                return ReviewSaveAttemptState(state)
            case _:
                raise ValueError('Invalid Review save receipt.')

    def _path(self, attempt: str) -> Path:
        return self.folder / attempt[:2] / f'{attempt}.json'

    def _record(self, attempt: str) -> tuple[str, ReviewSaveReceipt | Literal[ReviewSaveAdmission.UNRECORDED]]:
        entry = self._read(attempt)
        if not isinstance(entry, ReviewAttemptHoldReference):
            return attempt, entry
        record = self._read(entry.hold_id)
        if isinstance(record, ReviewAttemptHoldReference):
            raise ValueError('A Review hold cannot refer to another hold.')
        return (attempt, entry.own) if record is ReviewSaveAdmission.UNRECORDED else (entry.hold_id, record)

    def _write(self, attempt: str, receipt: ReviewSaveReceipt | ReviewAttemptHoldReference) -> None:
        fields: dict[str, object] | str
        match receipt:
            case ReviewAttemptHoldReference(hold_id, own):
                fields = {'hold_reference': hold_id}
                if isinstance(own, RefusedReviewSave):
                    fields.update(own.receipt_fields())
            case HeldReviewSave(hold_id, origin_attempt, digest, replay_started, replay_state):
                fields = {'hold': hold_id, 'replay_started': replay_started}
                if isinstance(digest, str):
                    fields['digest'] = digest
                if isinstance(origin_attempt, str):
                    fields['origin_attempt'] = origin_attempt
                if replay_state is not ReviewSaveAttemptState.PENDING:
                    fields['replay_unconfirmed'] = True
                if replay_state is ReviewSaveAttemptState.REPLAY_INTERRUPTED:
                    fields['replay_interrupted'] = True
            case ReservedResponseSave():
                fields = {'outcome': 'response_reserved', 'delivery_id': receipt.delivery_id,
                          'response_delivery': receipt.response_delivery.receipt_fields(),
                          'failure_attempt': receipt.failure_attempt}
                if isinstance(receipt.hold_id, str):
                    fields['hold'] = receipt.hold_id
            case SavedReviewAttempt():
                fields = {'outcome': 'saved', 'words_saved': receipt.words_saved}
                if receipt.studio_url:
                    fields['studio_url'] = receipt.studio_url
                if isinstance(receipt.hold_id, str):
                    fields['hold'] = receipt.hold_id
                if isinstance(receipt.delivery_id, str):
                    fields['delivery_id'] = receipt.delivery_id
                if not isinstance(target := receipt.response_delivery, ReviewDeliveryRetryAbsent):
                    fields['response_delivery'] = target.receipt_fields()
                if isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress):
                    fields['delivery_running'] = receipt.delivery_outcome.failure_attempt
                if isinstance(failure := receipt.last_failure(), ReviewDeliveryFailure):
                    fields['delivery_failure'] = {'reason': failure.message, 'attempt': failure.failure_attempt}
            case RefusedReviewSave():
                fields = receipt.receipt_fields()
            case ReviewSaveAttemptState():
                fields = receipt.value
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text_atomic(self._path(attempt), json.dumps(fields), new_file_mode=0o600)
        _ = self._unwritten.pop(attempt, None)

    def _remember(self, attempt: str, receipt: ReviewSaveReceipt | ReviewAttemptHoldReference) -> None:
        try:
            self._write(attempt, receipt)
        except OSError as error:
            self._unwritten[attempt] = receipt
            print(f"review-links Review save receipt: {error}", file=sys.stderr)

    def _persist_pending(self, attempt: str, receipt: HeldReviewSave | ReviewAttemptHoldReference |
                         Literal[ReviewSaveAttemptState.PENDING]) -> None:
        self._write(attempt, receipt)
        # The atomic write syncs the shard. Sync the entries for its parent folders.
        atomic_file.sync_folder(self.folder)
        atomic_file.sync_folder(self.folder.parent)

    @contextmanager
    def processing(self, attempt: str, *, from_hold: bool = False, admitting_hold: bool = False
                   ) -> Generator[ReviewSaveOutcome | Literal[ReviewSaveAdmission.ACCEPTED]]:
        if not attempt:
            yield ReviewSaveAdmission.ACCEPTED
            return
        admitted: ReviewSaveOutcome | Literal[ReviewSaveAdmission.ACCEPTED]
        lease = object()
        with self._lock:
            record, receipt = self._record(attempt)
            if admitting_hold and isinstance(receipt, HeldReviewSave):
                admitted = ReviewSaveAdmission.ACCEPTED
            elif (record in self._active
                  or isinstance(receipt, (HeldReviewSave, ReservedResponseSave)) and not from_hold
                  or isinstance(receipt, HeldReviewSave) and receipt.replay_state is ReviewSaveAttemptState.REPLAY_INTERRUPTED
                  or isinstance(receipt, SavedReviewAttempt) and isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress)):
                admitted = ReviewSaveAttemptState.PENDING
            elif (receipt is ReviewSaveAdmission.UNRECORDED or isinstance(receipt, (HeldReviewSave, ReservedResponseSave))
                  or from_hold and (receipt is ReviewSaveAttemptState.PENDING
                                    or isinstance(receipt, RefusedReviewSave) and receipt.status >= 500)):
                self._active[record] = lease
                admitted = ReviewSaveAdmission.ACCEPTED
            else:
                admitted = receipt
        try:
            yield admitted
        finally:
            if admitted is ReviewSaveAdmission.ACCEPTED:
                with self._lock:
                    if self._active.get(record) is lease:
                        del self._active[record]

    def link_direct(self, attempt: str, key: str, *, first: bool, list_read: bool = False,
                    digest: str | FormDigestAbsent = FormDigestAbsent.UNRECORDED) -> None:
        """Use one receipt for all browser attempts of this direct request."""
        def remember(identity: str, receipt: HeldReviewSave | ReviewAttemptHoldReference |
                     Literal[ReviewSaveAttemptState.PENDING]) -> None:
            try:
                self._persist_pending(identity, receipt)
            except OSError as error:
                self._unwritten[identity] = receipt
                print(f"review-links Review save receipt: {error}", file=sys.stderr)

        with self._lock:
            if self._read(attempt) is not ReviewSaveAdmission.UNRECORDED:
                return
            if self._read(key) is ReviewSaveAdmission.UNRECORDED:
                remember(key, HeldReviewSave(key, attempt, digest) if list_read or not first
                         else ReviewSaveAttemptState.PENDING)
            remember(attempt, ReviewAttemptHoldReference(key))

    def original_request(self, attempt: str) -> str:
        """Use the original hold ID for each attempt that refers to the hold."""
        with self._lock:
            request, _ = self._record(attempt)
            return request

    def reservation(self, attempt: str) -> ReservedResponseSave | Literal[ReviewSaveAdmission.UNRECORDED]:
        with self._lock:
            _, receipt = self._record(attempt)
            return receipt if isinstance(receipt, ReservedResponseSave) else ReviewSaveAdmission.UNRECORDED

    def start_save(self, attempt: str) -> str | ReviewHoldAbsent:
        """Persist the pending attempt before the Review action can write."""
        if attempt:
            with self._lock:
                record, receipt = self._record(attempt)
                if isinstance(receipt, HeldReviewSave):
                    self._persist_pending(record, replace(receipt, replay_started=True))
                    return receipt.hold_id
                self._persist_pending(record, ReviewSaveAttemptState.PENDING)
        return ReviewHoldAbsent.DIRECT_SAVE

    def interrupted(self, attempt: str) -> InterruptedReviewSave | ReviewSaveNotInterrupted:
        """Find a save that started and ended with no recorded result."""
        with self._lock:
            record, receipt = self._record(attempt)
            started = (receipt is ReviewSaveAttemptState.PENDING or isinstance(receipt, HeldReviewSave)
                       and receipt.replay_started and receipt.replay_state is ReviewSaveAttemptState.PENDING)
            if not started or record in self._active or record in self._unwritten:
                return ReviewSaveNotInterrupted.ACTIVE_OR_RECORDED
            # The start of the save is the last write of the receipt.
            since = datetime.fromtimestamp(int(self._path(record).stat().st_mtime), UTC)
            if isinstance(receipt, HeldReviewSave):
                return InterruptedReviewSave(since, receipt.hold_id, receipt.digest)
            return InterruptedReviewSave(since, ReviewHoldAbsent.DIRECT_SAVE, FormDigestAbsent.UNRECORDED)

    def finish(self, attempt: str, outcome: ReviewSaveOutcome) -> None:
        if attempt:
            with self._lock:
                self._finish_locked(attempt, outcome)

    def recover_kept(self, attempt: str, words_saved: bool, studio_url: str = "") -> None:
        """Complete the handler receipt after recovery confirms a saved request."""
        if attempt:
            with self._lock:
                _, receipt = self._record(attempt)
                hold = receipt.hold_id if isinstance(receipt, HeldReviewSave) else ReviewHoldAbsent.DIRECT_SAVE
                self._finish_locked(attempt, SavedReviewAttempt(words_saved, hold, studio_url=studio_url))

    def _finish_locked(self, attempt: str, outcome: ReviewSaveOutcome) -> None:
        record, receipt = self._record(attempt)
        if (receipt in (ReviewSaveAdmission.UNRECORDED, ReviewSaveAttemptState.PENDING)
                or isinstance(receipt, (HeldReviewSave, ReservedResponseSave))):
            self._remember(record, outcome)

    def refuse_hold(self, attempt: str, request_id: str, refused: RefusedReviewSave,
                    has_hold: Callable[[str], bool]) -> None:
        """Record a refused admission. If a different attempt gets this hold, the refused attempt follows the hold."""
        if attempt:
            with self._lock:
                record, receipt = self._record(attempt)
                if receipt is ReviewSaveAdmission.UNRECORDED and send_hold.valid_hold_id(request_id):
                    self._remember(attempt, ReviewAttemptHoldReference(request_id, refused))
                    return
                if record != attempt and has_hold(record):
                    # An accepted hold still saves. A late refusal must not replace its record.
                    return
                # Keep the lock. A retry must not get the hold between the check and this write.
                self._finish_locked(attempt, refused)

    def reserve_response(self, attempt: str, reservation: ReservedResponseSave) -> None:
        with self._lock:
            record, _ = self._record(attempt)
            self._write(record, reservation)

    def prepare_delivery(self, attempt: str, receipt: SavedReviewAttempt) -> None:
        if attempt:
            with self._lock:
                record, _ = self._record(attempt)
                self._write(record, receipt)

    def record_delivery(self, attempt: str, receipt: SavedReviewAttempt) -> None:
        if attempt:
            with self._lock:
                record, _ = self._record(attempt)
                self._remember(record, receipt)

    @contextmanager
    def retrying(self, attempt: str) -> Generator[ReviewSaveOutcome]:
        with self._lock:
            record, receipt = self._record(attempt)
            current: ReviewSaveOutcome = ReviewSaveAttemptState.MISSING
            if record in self._active:
                current = ReviewSaveAttemptState.PENDING
            elif isinstance(receipt, ReservedResponseSave):
                current = ReviewSaveAttemptState.PENDING
            elif isinstance(receipt, SavedReviewAttempt):
                current = receipt
                self._active[record] = current
        try:
            yield current
        finally:
            if isinstance(current, SavedReviewAttempt):
                with self._lock:
                    del self._active[record]

    def hold(self, attempt: str, request_id: str, submit: Callable[[str], send_hold.HeldFields], *,
             digest: str | FormDigestAbsent = FormDigestAbsent.UNRECORDED
             ) -> send_hold.HeldFields | ReviewSaveOutcome:
        if not attempt:
            return submit(request_id)
        with self._lock:
            record, receipt = self._record(attempt)
            hold_id = record if record != attempt else request_id or send_hold.new_hold_id()
            try:
                if record == attempt and receipt is ReviewSaveAdmission.UNRECORDED:
                    _, receipt = self._record(hold_id)
                    # The hold has a record only after its first attempt refers to it.
                    self._persist_pending(attempt, ReviewAttemptHoldReference(hold_id))
                    if receipt is ReviewSaveAdmission.UNRECORDED:
                        receipt = HeldReviewSave(hold_id, attempt, digest)
                        self._persist_pending(hold_id, receipt)
            except OSError as error:
                raise ReviewHoldReceiptFailed(str(error)) from error
            if isinstance(receipt, (ReviewSaveAttemptState, SavedReviewAttempt, RefusedReviewSave)):
                return receipt
            if isinstance(receipt, ReservedResponseSave):
                return ReviewSaveAttemptState.PENDING
            if isinstance(receipt, HeldReviewSave) and (receipt.replay_started
                                                       or receipt.replay_state is not ReviewSaveAttemptState.PENDING):
                return {'hold': hold_id, 'seconds': 0}
            try:
                held = submit(hold_id)
            except OSError as error:
                raise ReviewHoldReceiptFailed(str(error)) from error
            _ = self._active.pop(attempt, None)
            return held

    def record_hold_replay(self, hold_id: str, outcome: send_hold.RecordedHoldReplay) -> send_hold.HeldResponse:
        """Resolve a held receipt if the Review handler did not record the save."""
        response = send_hold.replay_response(hold_id, outcome)
        try:
            with self._lock:
                receipt = self._read(hold_id)
                if isinstance(receipt, HeldReviewSave):
                    if (isinstance(outcome, send_hold.HoldReplayRefused) and not receipt.replay_started
                            and isinstance(receipt.origin_attempt, str)):
                        refused = RefusedReviewSave(response.status, "The server could not release the hold.",
                                                    receipt.origin_attempt)
                        self._remember(hold_id, refused)
                        return replace(response, body=b'{"review_save_record": true}')
                    replay_state = (ReviewSaveAttemptState.REPLAY_INTERRUPTED
                                    if response == LEGACY_INTERRUPTED_RESULT else ReviewSaveAttemptState.UNKNOWN)
                    if receipt.replay_state is not replay_state:
                        self._remember(hold_id, replace(receipt, replay_state=replay_state))
        except (OSError, ValueError) as error:
            print(f"review-links Review hold outcome {hold_id}: {error}", file=sys.stderr)
        return response

    def pending_response_fields(self, hold_id: str) -> dict[str, object]:
        with self._lock:
            _, receipt = self._record(hold_id)
            return receipt.reply_fields() if isinstance(receipt, SavedReviewAttempt) and receipt.pending_response() else {}

    def outcome(self, attempt: str, status: change_page.DeliveryStatus) -> ReviewSaveOutcome:
        with self._lock:
            record, receipt = self._record(attempt)
            if isinstance(receipt, SavedReviewAttempt) and not isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress):
                if (receipt.delivery_outcome is ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE or record in self._active
                        or isinstance(receipt.response_delivery, ReviewDeliveryRetryAbsent)):
                    return receipt
            if isinstance(receipt, (ReviewSaveAttemptState, RefusedReviewSave)):
                return receipt
            if record in self._active:
                return ReviewSaveAttemptState.PENDING
            if isinstance(receipt, HeldReviewSave):
                return receipt.replay_state
            if receipt is ReviewSaveAdmission.UNRECORDED:
                self._remember(record, ReviewSaveAttemptState.MISSING)
                return ReviewSaveAttemptState.MISSING
        target, delivery_id = receipt.response_delivery, receipt.delivery_id
        if isinstance(target, ReviewDeliveryRetryAbsent) or not isinstance(delivery_id, str):
            return ReviewSaveAttemptState.PENDING
        outcome = target.native_outcome(status, delivery_id)
        saved = receipt.confirmed_save() if isinstance(receipt, ReservedResponseSave) else receipt
        running = saved.delivery_outcome
        if isinstance(running, ReviewDeliveryFailure):
            if outcome is ReviewSaveAttemptState.PENDING and status.startup_recovery_pending.is_set():
                return outcome
            if not isinstance(outcome, change_page.DeliveryConfirmed):
                return saved
            # Startup recovery delivered the message after this failure.
            running = ReviewDeliveryInProgress(running.failure_attempt)
        if outcome is ReviewSaveAttemptState.PENDING:
            return outcome
        if not isinstance(running, ReviewDeliveryInProgress):
            return saved
        unconfirmed = isinstance(outcome, change_page.DeliveryUnconfirmed)
        resolved = saved if unconfirmed else saved.with_delivery_result(outcome, running.failure_attempt)
        with self._lock:
            if record in self._active or self._read(record) != receipt:
                return ReviewSaveAttemptState.PENDING
            if resolved != receipt:
                self._remember(record, resolved)
        return replace(saved, delivery_outcome=running.failure_after_interruption()) if unconfirmed else resolved

    def undo(self, hold_id: str) -> None:
        with self._lock:
            if isinstance(self._read(hold_id), HeldReviewSave):
                self._remember(hold_id, ReviewSaveAttemptState.UNDONE)

    def expire(self, oldest: float, holds: Path) -> None:
        """Remove each receipt last written before `oldest`. A hold record and its references go together."""
        with self._lock:
            written: dict[Path, float] = {}
            for path in self.folder.glob('??/*'):
                # A write can rename its temporary file at any time.
                with suppress(FileNotFoundError):
                    written[path] = path.stat().st_mtime
            if all(changed >= oldest for changed in written.values()):
                return
            groups: dict[Path, list[Path]] = {}
            for path in written:
                record = path
                if path.suffix == '.json':
                    try:
                        if isinstance(entry := self._read(path.stem), ReviewAttemptHoldReference):
                            record = self._path(entry.hold_id)
                    except (OSError, ValueError):
                        # An unreadable receipt has no hold record.
                        pass
                groups.setdefault(record, []).append(path)
            for record, paths in groups.items():
                if send_hold.valid_hold_id(record.stem) and (holds / record.name).is_file():
                    continue
                names = {path.stem for path in (record, *paths)}
                if any(written[path] >= oldest for path in paths) or names & (self._active.keys() | self._unwritten.keys()):
                    continue
                try:
                    # The hold record goes last, so no reference loses its record.
                    for path in sorted(paths, key=lambda path: path == record):
                        path.unlink()
                except OSError as error:
                    print(f"review-links Review receipt expiry: {record}: {error}", file=sys.stderr)

type ModuleStamp = tuple[int, int] | ModuleStampUnavailable


def first_changed_module(stamps: Mapping[Path, ModuleStamp], recorded: Mapping[Path, ModuleStamp]) -> Path | None:
    for path, stamp in stamps.items():
        if (stamp is ModuleStampUnavailable.UNREADABLE or stamp[0] >= STARTED_NS
                or (path in recorded and recorded[path] != stamp)):
            return path
    return None


def loaded_module_stamps() -> dict[Path, ModuleStamp]:
    return accounts_ready.loaded_module_stamps(Path(__file__).resolve().parents[2])


def inherited_listener(address: tuple[str, int]) -> socket.socket | None:
    """Take the socket a restart passed on when it still listens on this address."""
    descriptor = os.environ.pop(LISTEN_FD, None)
    if descriptor is None:
        return None
    try:
        listener = socket.socket(fileno=int(descriptor))
    except (ValueError, OSError) as error:
        print(f"review-links: inherited socket {descriptor}: {error}", file=sys.stderr)
        return None
    if tuple(cast(tuple[str, int], listener.getsockname())[:2]) != address:
        listener.close()
        return None
    return listener


def inherit_studio_page(cache: studio_cache.StudioPageCache) -> None:
    """Take the start page that a restart passed on. A page load does not wait then, so the start jobs wait.
    Without this page, a page load waits for the first render, so only the later jobs wait."""
    descriptor = os.environ.pop(STUDIO_PAGE_FD, None)
    if descriptor is not None:
        try:
            cache.inherit_page(int(descriptor))
            cache.readers.start_order.hold()
            return
        except (OSError, ValueError, KeyError) as error:
            print(f"review-links Studio page of the last server: {error!r}", file=sys.stderr)
    if cache.warm_start:
        cache.readers.start_order.need(StartJob.REVIEW, StartJob.STUDIO)
        cache.readers.start_order.hold()


def save_read_rows() -> None:
    """Save the rows that the first item needs, so that the new server reads only the changed files (List 5924)."""
    for name, save in (("link rows", the_list.save_link_rows), ("delivery records", delivery_store.save_read_files)):
        try:
            save()
        except Exception as error:  # A saved file only saves time, so no fault of it can stop the restart.
            journal_line(f"{name} not saved: {' '.join(str(error).split()) or type(error).__name__}")


def restart(server: ReviewLinksServer) -> None:
    """Run the changed code in this process. Pass on the listening socket, so no request is refused, and the Studio page."""
    for line in full_cleanup.PAGE_SERVER.short_lines():
        journal_line(line)
    save_read_rows()
    descriptor = server.socket.fileno()
    os.set_inheritable(descriptor, True)
    with server.studio_cache.page_for_restart() as page:
        passed = {LISTEN_FD: str(descriptor)} | ({} if page is None else {STUDIO_PAGE_FD: str(page)})
        passed[start_steps.EXEC_NS] = str(time.time_ns())
        os.execve(sys.executable, sys.orig_argv, os.environ | passed)


def reap_children_from_previous_image() -> None:
    """Take ownership of children whose waiters ended at exec."""
    if sys.platform != "linux" or LISTEN_FD not in os.environ:
        return
    # Collect the exact children before the server starts any new work.
    children = tuple(int(pid) for pid in Path("/proc/thread-self/children").read_text().split())
    if not children:
        return

    def wait_for_children() -> None:
        waiting = select.poll()
        pending: dict[int, int] = {}
        try:
            for pid in children:
                descriptor = os.pidfd_open(pid)
                pending[descriptor] = pid
                waiting.register(descriptor, select.POLLIN)
            while pending:
                for descriptor, _ in waiting.poll():
                    with suppress(ChildProcessError):
                        _ = os.waitpid(pending[descriptor], 0)
                    waiting.unregister(descriptor)
                    del pending[descriptor]
                    os.close(descriptor)
        finally:
            for descriptor in pending:
                os.close(descriptor)

    threading.Thread(target=wait_for_children, name="review-restart-children", daemon=True).start()


def sweep_snapshots(root: Path, now: float, *, stopping: Callable[[], bool] = lambda: False) -> int:
    """Expire flat snapshots and legacy session snapshots without following symlinks. Keep each change picture."""
    retention = conf.read("review_links").number("snapshot_retention_seconds")
    removed = 0
    if not root.exists():
        return removed
    try:
        entries = list(root.iterdir())
    except OSError as error:
        print(f"review-links sweep: {root}: {error}", file=sys.stderr)
        return removed
    for entry in entries:
        if stopping():
            return removed
        try:
            # Keep the console token and the registered pictures at any age.
            if (entry.name in (change_page.CONSOLE_FOLDER, image_store.IMAGES_FOLDER, image_store.CHANGE_FOLDER,
                               REVIEW_SAVE_ATTEMPTS_FOLDER) or entry.is_symlink() or not entry.is_dir()):
                continue
            children = list(entry.iterdir())
            # New snapshots contain regular files. Check symlinks before their
            # targets; a legacy session may contain only inaccessible links.
            flat = re.fullmatch(r"[a-z0-9]{6}", entry.name) is not None and not any(
                child.is_symlink() or child.is_dir() for child in children
            )
        except OSError as error:
            print(f"review-links sweep: {entry}: {error}", file=sys.stderr)
            continue
        for folder in [entry] if flat else children:
            if stopping():
                return removed
            try:
                if folder.is_symlink() or not folder.is_dir():
                    continue
                if folder.stat().st_mtime < now - retention:
                    shutil.rmtree(folder)
                    removed += 1
            except FileNotFoundError:
                continue
            except OSError as error:
                print(f"review-links sweep: {folder}: {error}", file=sys.stderr)
    return removed


def moved_card(key: str) -> bool:
    return review_items.moved_change(key) or moved_saves.is_moved(key)


def old_console_link(root: Path, path: str) -> str:
    """Give the fixed console address for an older console, browser or rebuild link."""
    parts = urlsplit(path)
    match = re.fullmatch(r"/([a-z0-9]{6})/(" + "|".join(map(re.escape, (
        console.PAGE_NAME, change_page.PAGE_NAME, change_page.REBUILDS_NAME))) + ")", parts.path)
    # A selected-row page keeps its own signed link.
    if match is None or (match[2] == change_page.PAGE_NAME and (root / match[1] / change_page.MANIFEST).exists()):
        raise FileNotFoundError("not an older console link")
    page = "" if match[2] == console.PAGE_NAME else match[2]
    return f"/{change_page.CONSOLE_FOLDER}/{page}" + (f"?{parts.query}" if parts.query else "")


def accepts_gzip(header: str) -> bool:
    """Use the gzip quality if present. Otherwise, use the wildcard quality."""
    wildcard = False
    for part in header.split(','):
        encoding, *parameters = part.split(';')
        encoding = encoding.strip().lower()
        if encoding not in ('gzip', '*'):
            continue
        accepted = True
        for parameter in parameters:
            key, _, value = parameter.partition('=')
            if key.strip().lower() == 'q':
                accepted = re.fullmatch(r'(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)', value.strip()) is not None and float(value) > 0
                break
        if encoding == 'gzip':
            return accepted
        wildcard = accepted
    return wildcard


def builds_operator(peer: tuple[str, int]) -> bool:
    """Authenticate the TCP peer through Tailscale."""
    def read(timeout: float, *args: str) -> dict[str, object]:
        result = subprocess.run(tailscale.argv(*args), capture_output=True, text=True,
                                timeout=timeout, check=True)
        return cast(dict[str, object], json.loads(result.stdout))

    try:
        settings = conf.read_or_repository("review_links")
        timeout = settings.number("tailscale_timeout_seconds")
        login = settings.value("operator_login", str, allow_blank=True)
        if not login:
            return False
        address, port = peer
        source = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
        identity = read(timeout, "whois", "--json", "--proto=tcp", source)
        node = cast(dict[str, object], identity["Node"])
        user = cast(dict[str, object], identity["UserProfile"])
        if node.get("Tags"):
            return False
        if login != "local-node-owner":
            return user.get("LoginName") == login
        local = cast(dict[str, object], read(timeout, "status", "--json")["Self"])
        owner = local.get("UserID")
        return not local.get("Tags") and type(owner) is int and owner > 0 and user.get("ID") == owner
    except (OSError, KeyError, TypeError, AttributeError, ValueError, subprocess.SubprocessError):
        return False


@dataclass(frozen=True)
class SendFault(change_page.DeliveryUnconfirmed):
    """The send of a saved action ended with an error of the server."""

    label: str = ""


def held_delivery_result(outcome: change_page.DeliveryOutcome, no_message: bool = False) -> dict[str, object]:
    """Report the transport result without changing the status of the saved action."""
    if no_message:
        return {"no_message": True}
    if isinstance(outcome, change_page.FailedDelivery):
        return {"send_failure": "Delivery failed: " + outcome.last_error}
    if isinstance(outcome, change_page.DeliveryUnconfirmed):
        text = (f"The server saved {outcome.label} but could not confirm delivery." if isinstance(outcome, SendFault) else
                "The sender has not confirmed delivery.")
        return {"send_failure": text, "delivery_unconfirmed": True}
    return {}


LOST_GO_WORDS: dict[str, object] = {"words_receipt": True, "words_delivery": "lost"}


def words_delivery_result(outcome: change_page.DeliveryOutcome) -> dict[str, object]:
    state = ("delivered" if isinstance(outcome, change_page.DeliveryConfirmed) else
             "failed" if isinstance(outcome, change_page.FailedDelivery) else "unconfirmed")
    return {"words_receipt": True, "words_delivery": state, **held_delivery_result(outcome)}


@dataclass(frozen=True)
class SendSubject:
    """The List item and the request or ask of one send."""

    keeper: str
    identity: str
    request: str

    @classmethod
    def of(cls, fields: dict[str, list[str]], name: Literal["request", "ask"]) -> SendSubject:
        return cls(*(fields.get(key, [""])[0] for key in ("keeper", "id", name)))


# The send of a saved action still runs, so the page asks again.
SEND_CONTINUES: dict[str, object] = {"words_receipt": True, "words_delivery": "pending"}


def page_token(folder: Path) -> str:
    """Read the token that each page sends with a save, or make it. It stays the same after a server restart.

    Only the owner can read the file. A server that cannot use the file makes a token for its own life.
    """
    path = folder / PAGE_TOKEN_FILE
    try:
        with suppress(FileNotFoundError):
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, encoding="ascii") as stream:
                status = os.fstat(stream.fileno())
                token = stream.read(PAGE_TOKEN_LENGTH + 1) if stat.S_ISREG(status.st_mode) else ""
                if stat.S_IMODE(status.st_mode) == 0o600 and re.fullmatch(r"[A-Za-z0-9_-]{%d}" % PAGE_TOKEN_LENGTH, token):
                    return token
            print("review-links page token: The file is not valid. The server makes a new token.", file=sys.stderr)
            path.unlink()
        token = secrets.token_urlsafe()
        atomic_file.write_bytes_atomic(path, token.encode("ascii"), mode=0o600)
        return token
    except (OSError, ValueError) as error:
        print(f"review-links page token: {type(error).__name__}. The token ends with this server.", file=sys.stderr)
        return secrets.token_urlsafe()


def with_saved_link(content: bytes, target: str) -> bytes:
    """Only the top window follows a saved link. A frame keeps the original content."""
    if not target:
        return content
    script = (f'<script data-saved-link="{html.escape(target, quote=True)}">'
              + 'if(window.top === window) location.replace(document.currentScript.dataset.savedLink);'
              + '</script>').encode()
    if b'<head>' in content:
        return content.replace(b'<head>', b'<head>' + script, 1)
    return script + content


def record_address(route: SplitResult) -> bool:
    path = route.path
    if path in ("/console", "/console/"):
        page = parse_qs(route.query).get("page", [""])[0]
        return page in ("", "studio", "list", "for-you", "delivered", "images") or page in old_addresses.PAGES
    if path == "/console/for-you.json":
        return route.query != "view=badges"
    return (re.fullmatch(change_browser.FOLDER + "/" + re.escape(change_page.PAGE_NAME), path) is not None
            or path in LIST_ACTION_PATHS or path in CARD_SAVE_PATHS or path in NEW_ITEM_PATHS
            or path in ATTACHMENT_PATHS or path in old_addresses.PAGES.values()
            or old_addresses.navigation(path, route.query)
            or path.startswith((send_hold.HOLD_PATH + "/", LEGACY_DELIVERED_ITEM_PATH, studio_page.AVATAR_PATH + "/",
                                f"/{image_store.IMAGES_FOLDER}/", f"/{image_store.CHANGE_FOLDER}/"))
            or path in (images.PAGE_PATH, CONSOLE_NEWS_PATH, pasted_image.PATH, pasted_image.PICTURE_PATH, LEGACY_DELIVERED_PATH,
                        review_page.SAVE_FAILURE_PATH, page_frame.PAGE_SAVE_REPORT_PATH, go_ledger.GO_PATH,
                        go_ledger.GO_NO_PATH, go_ledger.GO_CHECK_PATH, go_ledger.GO_RETURN_PATH, go_ledger.GO_WORDS_PATH,
                        for_you_page.PAGE_PATH, for_you_page.CLEAR_PATH, settings_page.PAGE_PATH))


def owner_tokens(timeout: float) -> tuple[str, str]:
    code = (
        "from scripts.production.change_routing import review_root; "
        "from scripts.review_links import change_browser, change_page; "
        f"print((review_root() / {PAGE_TOKEN_FILE!r}).read_text(), "
        "change_browser.browser_manifest(review_root() / change_page.CONSOLE_FOLDER)[0], end='')"
    )
    command = '"$HOME/.claude/scripts/lib/py" -B -c ' + shlex.quote(code)
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", staff.OWNER_MACHINE, command],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True)
    token = rb"[A-Za-z0-9_-]{%d}" % PAGE_TOKEN_LENGTH
    if not re.fullmatch(token + b" " + token, result.stdout):
        raise ValueError(f"Cannot read the form tokens from {staff.OWNER_MACHINE}.")
    page, browser = result.stdout.decode().split()
    return page, browser


def token_refused(status: int, body: bytes) -> bool:
    return (status == 403 and (b"stale_token" in body or b"token expired" in body
                               or b"The capture preview is not authorized." in body)
            or status == 400 and b"token does not match this page" in body)


type Headers = list[tuple[str, str]]


def end_to_end_headers(headers: Headers) -> Headers:
    skip = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
            "te", "trailer", "transfer-encoding", "upgrade"}
    for name, value in headers:
        if name.lower() == "connection":
            skip.update(word.strip().lower() for word in value.split(","))
    return [(name, value) for name, value in headers if name.lower() not in skip]


class AnswerLost(OSError):
    """The request can have reached natedev, but its answer did not come back."""


@dataclass(repr=False)
class RecordForwarder:
    root: Path
    page: str
    timeout: float
    cached: tuple[str, str] = ("", "")
    lock: threading.Lock = field(default_factory=threading.Lock)

    def tokens(self) -> tuple[str, str]:
        with self.lock:
            if not self.cached[0]:
                self.cached = owner_tokens(self.timeout)
            return self.cached

    def translate(self, path: str, fields: dict[str, str]) -> dict[str, str]:
        """Give the new value of each field that the Mac signed."""
        token = fields.get("token", "")
        if not token or not token.isascii():
            return {}
        if secrets.compare_digest(token, self.page):
            return {"token": self.tokens()[0]}
        if "row" in fields or "image" in fields:
            match = re.fullmatch(change_browser.FOLDER + "/" + re.escape(change_page.PAGE_NAME), path)
            folder = self.root / (match[1] if match else change_page.CONSOLE_FOLDER)
            try:
                local = change_page.ReviewBrowser(*change_browser.browser_manifest(folder))
            except FileNotFoundError:
                return {}
            if "image" in fields:
                return images.sign_form_again(fields, local.token, lambda: self.tokens()[1])
            if secrets.compare_digest(token, change_browser.row_token(local, fields["row"])):
                return {"token": change_browser.row_token(change_page.ReviewBrowser(self.tokens()[1], ""), fields["row"])}
        # The save report of a List form has a row and the signature of the form.
        if "keeper" in fields and "id" in fields:
            if "ask" in fields:
                prefix = go_ledger.token_prefix(fields["ask"])
            elif "request" in fields:
                try:
                    prefix = list_page.ListFormRequestPrefix.parse(fields["request"])[0].format()
                except question_record.AnswerRefused:
                    return {}
            else:
                return {}
            def sign(secret: str) -> str:
                return list_page.signed_token(secret, fields["keeper"], fields["id"], prefix)
            if any(secrets.compare_digest(token, sign(secret)) for secret in
                   (list_page.form_secret(self.root), list_page.bootstrap_form_secret(self.root))):
                return {"token": sign(self.tokens()[1])}
        return {}

    def form(self, path: str, body: bytes, content_type: str) -> bytes:
        if "application/json" in content_type:
            try:
                value = cast(object, json.loads(body))
            except ValueError:
                return body
            if isinstance(value, dict):
                data = cast(dict[str, object], value)
                token = data.get("token")
                if isinstance(token, str) and token.isascii() and secrets.compare_digest(token, self.page):
                    data["token"] = self.tokens()[0]
                    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        elif "application/x-www-form-urlencoded" in content_type:
            try:
                pairs = parse_qsl(body.decode(), keep_blank_values=True, strict_parsing=True, errors="strict")
            except ValueError:
                return body
            fields = dict(pairs)
            if (sum(name == "token" for name, _ in pairs) == 1
                    and all(sum(name == key for name, _ in pairs) <= 1 for key in
                            ("row", "keeper", "id", "request", "ask", "image", "owner_reference"))):
                if signed := self.translate(path, fields):
                    return urlencode([(name, signed.get(name, value)) for name, value in pairs]).encode()
        return body

    def send(self, method: str, route: SplitResult, headers: Headers, body: bytes, *,
             document: bool = False) -> tuple[int, Headers, bytes]:
        """Return the answer of natedev. AnswerLost means that natedev can have the request. Any other error means
        that natedev did not get it."""
        address = for_you.console_address()
        host = f"{address.host}:{address.port}"
        origin = "http://" + host
        target = route.path + ("?" + route.query if route.query else "")
        if document:
            return 303, [("Location", origin + target), ("Content-Length", "0")], b""
        refreshed = False
        while True:
            outgoing: Headers = [("Host", host)]
            content_type = ""
            translated = False
            for name, value in end_to_end_headers(headers):
                key = name.lower()
                if key in ("host", "content-length"):
                    continue
                if key == "origin":
                    value = origin
                elif key == "referer":
                    referrer = urlsplit(value)
                    value = referrer._replace(scheme="http", netloc=host).geturl()
                elif key == "content-type":
                    content_type = value.lower()
                elif key == "x-review-token" and value.isascii() and secrets.compare_digest(value, self.page):
                    value = self.tokens()[0]
                    translated = True
                outgoing.append((name, value))
            data = self.form(route.path, body, content_type) if body else body
            if method == "POST" or data:
                outgoing.append(("Content-Length", str(len(data))))
            connection = http.client.HTTPConnection(address.host, address.port, timeout=self.timeout)
            connection.connect()
            try:
                connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
                for name, value in outgoing:
                    connection.putheader(name, value)
                connection.endheaders(data)
                response = connection.getresponse()
                result = response.read()
                received = end_to_end_headers(response.getheaders())
            except (OSError, http.client.HTTPException) as error:
                raise AnswerLost(str(error)) from error
            finally:
                connection.close()
            # Only a definite token refusal permits another send.
            if not refreshed and (translated or data != body) and token_refused(response.status, result):
                refreshed = True
                with self.lock:
                    self.cached = ("", "")
                continue
            for index, (name, value) in enumerate(received):
                if name.lower() == "location" and value.startswith(origin + "/"):
                    received[index] = (name, value[len(origin):])
            return response.status, received, result


def video_range(header: str, size: int) -> tuple[int, int]:
    """Return the first and last byte of one HTTP range."""
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", header, re.IGNORECASE)
    if not match or not size:
        raise ValueError("Invalid video range")
    first, last = match.groups()
    if not first:
        start, end = max(0, size - int(last)), size - 1
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start > end:
        raise ValueError("Empty video range")
    return start, end


class MissingListReview(LookupError):
    """The requested List file is absent or does not name this review."""


class ReviewLinksHandler(SimpleHTTPRequestHandler):
    """Serve regular files within the snapshot root, without directory indexes."""

    close_connection: bool
    rfile: BufferedIOBase
    direct_save: send_hold.DirectSave | None = None
    # The hold of this save. Its ID differs from the ID of the request when an earlier save already has that ID.
    named_hold: str = ""
    # The read of the shown answers that this action carries. The first reply of a saved action completes it.
    answer_read: list_page.ShownAnswerRead | list_page.StoppedAnswerRead | None = None
    error_message_format: str = page_frame.complete_detail(SimpleHTTPRequestHandler.error_message_format.encode()).decode()

    @override
    def send_response(self, code: int, message: str | None = None) -> None:
        if self.direct_save is not None:
            self.direct_save.reply_started = True
        super().send_response(code, message)
        if self.named_hold:
            self.send_header(HOLD_ID_HEADER, self.named_hold)

    @override
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        if getattr(self, "path", "").partition("?")[0].endswith(PAGE_CAPTURE_RENDER_PATH):
            # Keep the render token out of the access log.
            self.log_message('"%s %s %s" %s %s', self.command, PAGE_CAPTURE_RENDER_PATH,
                             self.request_version, str(code), str(size))
        else:
            super().log_request(code, size)

    def forward_record(self, route: SplitResult) -> bool:
        server = cast(ReviewLinksServer, self.server)
        forward = server.forward
        if forward is None or not record_address(route):
            return False
        hold = route.path.startswith(send_hold.HOLD_PATH + "/")
        picture = route.path == pasted_image.PICTURE_PATH
        if hold or picture:
            # A picture goes to the machine that has its words.
            identity = (parse_qs(route.query).get("hold", [""])[0] if picture
                        else route.path.removeprefix(send_hold.HOLD_PATH + "/").partition("/")[0])
            if send_hold.valid_hold_id(identity) and server.send_holds.knows_hold(identity):
                owner = cast(MacSendHolds, server.send_holds).picture_owner(identity) if picture else ""
                if not owner:
                    return False
                fields = parse_qsl(route.query, keep_blank_values=True)
                route = route._replace(query=urlencode([(name, owner if name == "hold" else value) for name, value in fields]))
        post = self.command == "POST"
        required = post and (hold or picture or route.path in (pasted_image.PATH, for_you_page.CLEAR_PATH, settings_page.PAGE_PATH,
                            page_frame.PAGE_SAVE_REPORT_PATH, review_page.SAVE_FAILURE_PATH)
                            or route.path == studio_page.PAGE_PATH and route.query == list_page.DELIVERED_SEEN_QUERY
                            or self.headers.get(send_hold.HOLD_HEADER) in ("1", list_page.PICTURE_DELETE_HOLD))
        refusal = self.tailscale_refusal()
        if refusal or not self.same_origin(required=required):
            self.json_response(403, {"reason": refusal or "Open this page on this console."})
            return True
        body = b""
        if post:
            lengths = self.headers.get_all("Content-Length", ["0"])
            if (len(lengths) != 1 or self.headers.get("Transfer-Encoding")
                    or not re.fullmatch(r"[0-9]{1,10}", lengths[0]) or int(lengths[0]) > server.largest_save_bytes):
                self.json_response(400, {"error": "Invalid request size."})
                return True
            body = self.rfile.read(int(lengths[0]))
            if len(body) != int(lengths[0]):
                self.json_response(400, {"error": "The send is incomplete."})
                return True
            if (route.path in LIST_ACTION_PATHS and self.headers.get(send_hold.REQUEST_HEADER)
                    and parse_qs(body.decode(errors="replace")).get("action") == [list_records.ReportVerdict.NOT_FIXED]
                    and not self.same_origin(required=True)):
                self.hold_admission_refusal(route.path, 403, "Send from the console page.")
                return True
        # The console permits only frames of its own address, so each page in a frame needs its content from here.
        document = not post and route.path in ("/console", "/console/") and self.may_open_document()
        try:
            status, headers, result = forward.send(self.command, route, list(self.headers.items()), body, document=document)
        except AnswerLost as error:
            # natedev can have the press. With no answer, the page reads the result again or keeps the words.
            self.log_error("No answer from %s: %s", staff.OWNER_MACHINE, error)
            self.close_connection = True
            return True
        except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException, conf.Unusable):
            reason = f"The Mac cannot connect to {staff.OWNER_MACHINE}. Nothing was sent. Your words stay on this page."
            self.json_response(503, {"reason": reason, "error": reason}, fault=save_fault.SaveFault.NO_ANSWER)
            return True
        # A held answer has the time to the end of Undo, and not the setting.
        if post and status == 200 and (route.path == settings_page.PAGE_PATH or hold and route.path.endswith("/undo")):
            self.copy_settings(result)
        self.send_response_only(status)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            _ = self.wfile.write(result)
        return True

    def copy_settings(self, reply: bytes) -> None:
        """Give the pages that stay on the Mac the theme and the Undo time that natedev uses now."""
        server = cast(ReviewLinksServer, self.server)
        try:
            saved = cast(object, json.loads(reply))
            if isinstance(saved, dict):
                settings_page.copy_choices(server.store_folder, cast(dict[str, object], saved))
        except (OSError, ValueError) as error:
            self.log_error("The settings of the Mac pages: %s", error)

    @override
    def send_head(self) -> BinaryIO | None:
        if self.forward_record(urlsplit(self.path)):
            return None
        path = urlsplit(self.path).path
        if (path not in LIST_ACTION_PATHS and path not in (
                "/console/", "/console/for-you.json", for_you_page.PAGE_PATH, review_page.PAGE_PATH,
                list_page.STUDIO_CARD_PATH, LEGACY_DELIVERED_PATH, images.PAGE_PATH,
                "/console/investigations.html", "/console/questions.html", "/console/changes.html")
                and not path.startswith(LEGACY_DELIVERED_ITEM_PATH)
                and not re.fullmatch(change_browser.FOLDER + r"/changes\.html", path)):
            return self._send_page()

        def render() -> tuple[bytes, BinaryIO | None]:
            # Keep the headers and body together until the view passes the final check.
            stream = self.wfile
            try:
                self.wfile = output = BytesIO()
                body = self._send_page()
                return output.getvalue(), body
            finally:
                self.wfile = stream

        response, body = record_store.stable_list_read(render)
        _ = self.wfile.write(response)
        return body

    def _send_page(self) -> BinaryIO | None:
        request_started = time.monotonic()
        server = cast(ReviewLinksServer, self.server)
        root = server.root
        route = urlsplit(self.path)
        if route.path == "/console/health" and self.command == "GET":
            try:
                atomic_file.write_bytes_atomic(root / send_hold.HOLD_FOLDER / "health", b"ok", mode=0o600)
            except OSError:
                self.json_response(503, {"code": "console_down"})
            else:
                self.json_response(200, {"ok": True})
            return None
        if route.path == PAGE_CAPTURE_RENDER_PATH:
            if (document := server.capture_documents.get(route.query)) is not None:
                self.send_encoded_response(200, document, "text/html; charset=utf-8",
                                           {"Content-Security-Policy": "frame-ancestors 'none'",
                                            "Referrer-Policy": "no-referrer"}, b"")
            else:
                self.send_error(404)
            return None
        fixture_options = route.path in NEW_ITEM_PATHS and route.query == "page=list"
        held = route.path.startswith(send_hold.HOLD_PATH + "/")
        delivered_item = route.path.startswith(LEGACY_DELIVERED_ITEM_PATH)
        fixture_page = (route.path in LIST_ACTION_PATHS or delivered_item
                        or route.path in ("/console", "/console/", LEGACY_DELIVERED_PATH)
                        or route.path.startswith(f"{studio_page.AVATAR_PATH}/"))
        if server.mode is ServerMode.LIST_FIXTURE and not fixture_page and not fixture_options and not held:
            self.send_error(404)
            return None
        if held:
            # A result read is used once by the page, so HEAD gets no answer.
            if self.command == "GET":
                self.hold_result(route.path.removeprefix(send_hold.HOLD_PATH + "/"))
            else:
                self.send_error(405)
            return None
        if route.path == "/console/loaded-revision":
            changed = first_changed_module(loaded_module_stamps(), server.module_stamps)
            self.json_response(200, LOADED_REVISION.response(changed is not None))
            return None
        if route.path == AWS_IMAGE_READ_PATH and route.query == "status=1":
            self.json_response(200, asdict(server.image_read_status()))
            return None
        if self.is_disks_endpoint(disks_page.SIZES_NAME):
            self.disks_sizes()
            return None
        if self.is_disks_endpoint(capacity.DATA_FILE):
            return self.disks_capacity()
        if route.path == pause_actions.PATH:
            self.pause_action_status(route.query)
            return None
        if route.path == f"/{change_page.CONSOLE_FOLDER}":
            self.redirect(f"/{change_page.CONSOLE_FOLDER}/" + (f"?{route.query}" if route.query else ""))
            return None
        if old_addresses.navigation(route.path, route.query):
            try:
                with server.staff_read_scope():
                    if moved := old_addresses.moved_families():
                        if self.is_page_load() and old_addresses.needs_fragment(route.path, route.query, moved):
                            self.html_response(200, old_addresses.FRAGMENT_PAGE)
                            return None
                        target = old_addresses.resolve_moved(root, route.path, route.query, server.review_cache.get(), moved)
                        if isinstance(target, (old_addresses.Studio, old_addresses.Card)):
                            self.redirect(target.url)
                            return None
                        if isinstance(target, old_addresses.Message):
                            self.html_response(404, change_page.document(
                                f'<p>{html.escape(target.text)}</p><a href="{page_frame.STUDIO_PAGE_PATH}">Open Studio</a>',
                                'Review'))
                            return None
            except (OSError, ValueError) as error:
                print(f"review-links old address: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The server cannot open this link.</p>", "Review"))
                return None
            if place := old_addresses.wrapped_place(route.path, route.query):
                self.redirect(place)
                return None
        if route.path == f"/{change_page.CONSOLE_FOLDER}/":
            fields = parse_qs(route.query)
            saved_link = ""
            if (self.may_open_document() and fields.get("page") == ["studio"]
                    and len(fields.get("at.studio", [])) == 1):
                place = fields["at.studio"][0]
                if place.startswith(list_page.STUDIO_CARD_PATH + "?"):
                    card = parse_qs(urlsplit(place).query, keep_blank_values=True)
                    if card.keys() == {"body"} and len(card["body"]) == 1:
                        server.studio_cache.readers.read_studio()
                        try:
                            url = server.review_cache.get().saved_item_url(card["body"][0])
                        except (OSError, ValueError):
                            self.html_response(503, change_page.document("<p>The Review page is not available.</p>"))
                            return None
                        if url:
                            saved = [(key, url if key == "at.studio" else value)
                                     for key, value in parse_qsl(route.query, keep_blank_values=True)]
                            saved_link = f"{route.path}?{urlencode(saved)}"
                            if self.is_document_navigation():
                                self.redirect(saved_link)
                                return None
            if fields.get("page") == ["delivered"]:
                saved = [(key, value) for key, value in parse_qsl(route.query, keep_blank_values=True)
                         if key not in ("page", "at.delivered", "at.studio")]
                query = urlencode([("page", "studio"), ("at.studio", STUDIO_DELIVERED_PLACE), *saved])
                self.redirect(f"{route.path}?{query}")
                return None
            try:
                with server.list_store_access(), server.staff_read_scope():
                    content = with_saved_link(console.render(server.console_pages(), server.console_rebuilds()), saved_link)
            except (OSError, ValueError, ImportError) as error:
                print(f"review-links console: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The console is not available.</p>"))
                return None
            self.html_response(200, content, content_security_policy="default-src 'self'; script-src 'unsafe-inline'; "
                               + "style-src 'unsafe-inline'; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'")
            return None
        if route.path == LEGACY_DELIVERED_PATH or delivered_item:
            if self.tailscale_refusal() or not self.same_origin():
                self.send_error(403)
                return None
            if (not delivered_item and self.command == "GET" and self.headers.get("Accept") == "*/*"
                    and self.headers.get("Sec-Fetch-Mode") != "navigate"):
                published = server.delivered_draft_keys
                try:
                    with server.staff_read_scope():
                        current = the_list.list_record_keys()
                        if isinstance(record_store.list_view().backup, Path):
                            scan = the_list.list_projections(require_root=True)
                            published = DeliveredDraftKeys(frozenset(row.summary.key for row in scan.rows),
                                                           not scan.unindexed and not scan.unreadable)
                except (OSError, ValueError) as error:
                    print(f"review-links Delivered refresh: {error}", file=sys.stderr)
                    current = None
                # The old page keeps its drafts until it sees a new script version.
                upgrade = (f'<meta http-equiv="refresh" content="0; url={STUDIO_DELIVERED_PLACE}">'
                           + '<meta data-page-status data-script-version="studio-delivered">'
                           if current == published.keys and published.ready else "")
                keys = "".join(f'<span data-delivered-key="{html.escape(key)}"></span>'
                               for key in sorted(published.keys))
                self.html_response(200, ('<!doctype html><title>Studio</title>'
                                         + upgrade + f'<div data-delivered>{keys}</div>').encode())
                return None
            place = STUDIO_DELIVERED_PLACE
            if delivered_item:
                key = unquote(route.path.removeprefix(LEGACY_DELIVERED_ITEM_PATH))
                place += "&" + urlencode({"item": key, "reveal": "1"})
            self.redirect(place)
            return None
        if route.path == workflow_page.PAGE_PATH:
            if self.tailscale_refusal() or not self.same_origin():
                self.send_error(403)
                return None
            try:
                content = workflow_page.render().encode("utf-8")
            except (KeyError, OSError, ValueError) as error:
                print(f"review-links workflow: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The workflow page is not available.</p>", "Workflows"))
            else:
                self.html_response(200, owned_document(content, "workflow"),
                                   content_security_policy="default-src 'self'; script-src 'unsafe-inline'; "
                                   + "style-src 'unsafe-inline'; img-src 'self' blob:; frame-ancestors 'self'; base-uri 'none'")
            return None
        if route.path == settings_page.PAGE_PATH:
            if self.tailscale_refusal() or not self.same_origin():
                self.send_error(403)
                return None
            try:
                content = settings_page.render(root, conf.read("review_links"), server.new_item_token)
            except (OSError, ValueError) as error:
                print(f"review-links settings: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>Settings is not available.</p>", "Settings"))
            else:
                self.html_response(200, owned_document(content, "settings"),
                                   content_security_policy="default-src 'self'; script-src 'unsafe-inline'; "
                                   + "style-src 'unsafe-inline'; img-src 'self' blob:; frame-ancestors 'self'; base-uri 'none'")
            return None
        if route.path == for_you_page.PAGE_PATH:
            if self.tailscale_refusal() or not self.same_origin():
                self.send_error(403)
                return None
            if (reference := parse_qs(route.query, keep_blank_values=True).get("answer-failure")) is not None:
                try:
                    error = refusal_answer_index.failure_detail(server.delivery_status.root, reference[0])
                except (OSError, ValueError, RecursionError):
                    self.send_error(404)
                else:
                    self.json_response(200, {"error": error})
                return None
            waiting = waiting_presses.attribute(waiting_presses.read(server.send_holds, LIST_ACTION_PATHS))
            try:
                with server.staff_read_scope():
                    snapshot = for_you.read_for_console(include_card_details=True, delivery_status=server.delivery_status)
                    failures = record_store.RecordReadFailures()
                    go_rows = list_page.go_rows(root, snapshot.members, failures=failures) if snapshot.staff_complete else ()
                    go_complete = snapshot.staff_complete and not failures.unavailable
                    if failures.unavailable:
                        failure = for_you.UnavailableSource("List", for_you.READ_FAILURE, partial=True)
                        snapshot = replace(snapshot, unavailable=(*snapshot.unavailable, failure))
                    content = for_you_page.render(clear_token=server.new_item_token, snapshot=snapshot,
                                                  go_rows=go_rows, go_complete=go_complete, waiting=waiting)
            except (OSError, ValueError) as error:
                print(f"review-links For you: {error}", file=sys.stderr)
                self.html_response(503, for_you_page.unavailable())
            else:
                self.html_response(200, owned_document(content, CONSOLE_DOCUMENTS[route.path]))
            return None
        if route.path == "/console/for-you.json":
            extra: dict[str, object] = {}
            if route.query in ("view=console", "view=badges"):
                extra["accounts_quota"] = {"level": accounts_page.QuotaLevel.NONE, "name": ""}
                try:
                    extra["accounts_quota"] = accounts_page.nav_quota(root)
                except (accounts_page.UnreadableQuotaState, accounts_page.InvalidQuotaThresholds) as error:
                    print(f"review-links accounts: {error}", file=sys.stderr)
                except (OSError, ValueError):
                    print("review-links accounts: could not read the quota alerts", file=sys.stderr)
                extra["alerts"] = alerts_page.nav_alert()
                if route.query == "view=badges":
                    self.json_response(200, extra)
                    return None
            try:
                with server.staff_read_scope():
                    payload = console.for_you_payload(
                        delivery_status=server.delivery_status,
                        waiting=waiting_presses.read(server.send_holds, LIST_ACTION_PATHS))
            except (OSError, ValueError) as error:
                print(f"review-links actions: {error}", file=sys.stderr)
                self.json_response(503, {"available": False, **extra})
            else:
                self.json_response(200, {**payload, **extra})
            return None
        if route.path == accounts_page.PAGE_PATH:
            if route.query == "view=move-data":
                self.accounts_move_data()
                return None
            try:
                if route.query == "view=move-form":
                    with server.staff_read_scope():
                        content = accounts_page.page(document_jobs=staff.initial_snapshot(), serve_move_form=True)
                    notes = console.accounts_move_notes()
                    if notes:
                        warning = '<section class="card" aria-label="Accounts warnings">' + "".join(
                            f'<p class="warning">{html.escape(note)}</p>' for note in notes) + '</section>'
                        marker = b'<div data-accounts data-accounts-move-endpoint>'
                        content = content.replace(marker, marker + warning.encode(), 1)
                else:
                    content = server.accounts_cache.get()
            except (OSError, ValueError) as error:
                print(f"review-links accounts: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The Accounts page is not available.</p>"))
                return None
            self.html_response(200, owned_document(content, "accounts", accounts_page.page_actions()), cache_gzip=True)
            return None
        if route.path in ("/console/investigations.html", "/console/questions.html", "/console/changes.html"):
            location = ''
            if any(name in parse_qs(route.query) for name in ('item', 'row', 'jump')):
                with server.staff_read_scope():
                    try:
                        snapshot = server.review_cache.get()
                        location = review_page.legacy_completed_item(root, route.path, route.query, snapshot)
                    except (OSError, ValueError):
                        pass
            self.redirect(location or review_page.legacy_url(route.path, route.query))
            return None
        if route.path == QUEUE_MOVE_PATH:
            self.queue_move_token(route.query)
            return None
        if route.path == kill_action.PATH:
            self.build_kill_options(route.query)
            return None
        if route.path == scheduled_runs.LOG_PATH:
            self.scheduled_run_logs(route.query)
            return None
        if route.path == pasted_image.PATH:
            self.pasted_image_read(route.query)
            return None
        if route.path in (go_ledger.GO_CHECK_PATH, go_ledger.GO_RETURN_PATH):
            with list_admission.operation(wait=False) as entered:
                if entered is list_admission.Admission.STOPPED:
                    self.json_response(503, {"ok": False, "text": "The List is stopped. Run the same command again after the release."})
                else:
                    (self.go_check if route.path == go_ledger.GO_CHECK_PATH else self.go_return)(route.query)
            return None
        if route.path == console_tune.PAGE_PATH:
            self.tune_token(route.query)
            return None
        if route.path == QUOTA_AMOUNTS_PATH:
            self.tune_token(route.query)
            return None
        if route.path in NEW_ITEM_PATHS:
            return self.new_item_options()
        if route.path in ATTACHMENT_PATHS:
            return self.review_attachment(route)
        if route.path == list_page.STUDIO_CARD_PATH:
            self.studio_card_document(route.query)
            return None
        if route.path == review_page.PAGE_PATH:
            fields = parse_qs(route.query)
            if any(for_you.is_action_card(key) for name in console.ACTION_FIELDS for key in fields.get(name, ())):
                self.redirect('/console/' + FOR_YOU_QUERY)
                return None
            if 'body' in fields and fields.get('view') == [review_page.ReviewBodyView.STUDIO_INLINE.value]:
                self.write_studio_card(fields['body'][0], item=fields.get('item', [''])[0], legacy=True)
                return None
            started = time.monotonic()
            key = fields.get('body', [route.path])[0]
            status = 200
            version = location = saved_link = ""
            content = prepared = b""
            cache_gzip = False
            media = "text/html; charset=utf-8"
            filed: dict[str, object] | None = None
            try:
                cache = self.ready_review_cache(body=bool(fields.keys() & {"body", "filed", "index", "version"}))
                snapshot = cache.get() if 'body' in fields or 'filed' in fields else cache.current()
                if 'filed' in fields:
                    item = fields['filed'][0]
                    url = moved_saves.link(item, snapshot)
                    if not url and 'indexed' not in fields:
                        url = snapshot.filed_item_url(root, item, include_done=True,
                                                      allow_shown_id=fields.get('item-kind') == ['id'])
                        if not url and review_items.change_key(item):
                            url = review_page.card_url(item)
                    filed = {"url": url}
                elif 'version' not in fields and 'index' not in fields:
                    item = next((fields[name][0] for name in ('jump', 'item', 'body') if name in fields), '')
                    include_done_link = 'body' not in fields or fields.get('view') == ['card']
                    allow_shown_id = 'jump' not in fields and 'item' in fields and fields.get('item-kind') == ['id']
                    if item and fields.get('from') != ['studio-question']:
                        if self.may_open_document():
                            saved_link = moved_saves.link(item, snapshot)
                            if self.is_document_navigation():
                                location = saved_link
                        if not saved_link:
                            location = snapshot.filed_item_url(
                                root, item, include_done=include_done_link, allow_shown_id=allow_shown_id)
                            if (not location and 'body' not in fields
                                    and review_items.change_key(item)):
                                location = review_page.card_url(item)
                if filed is None and not location:
                    if 'body' in fields:
                        view = (review_page.ReviewBodyView.CARD if fields.get('view') == ['card']
                                else review_page.ReviewBodyView.TABLE)
                        if view is review_page.ReviewBodyView.CARD and fields.get('from') == ['studio-question']:
                            server.studio_cache.readers.read_studio()
                            view = review_page.ReviewBodyView.STUDIO_QUESTION
                        try:
                            snapshot = review_page.refresh_card_owner(root, snapshot, key)
                            include_done = view is not review_page.ReviewBodyView.TABLE or fields.get('saved') == ['1']
                            legacy = fields.get('legacy', [''])[0]
                            list_item = fields.get('list-item', [''])[0]
                            selection = (self.list_review_selection(server, snapshot, list_item, key)
                                         if view is review_page.ReviewBodyView.STUDIO_QUESTION and list_item
                                         else review_page.ListReviewCopySelection.BY_KEY)
                            content = (snapshot.linked_card(root, key, view=view, legacy=legacy, selection=selection,
                                                           list_item=list_item)
                                       if include_done else snapshot.body(key))
                        except LookupError as error:
                            status = 404
                            if view is review_page.ReviewBodyView.CARD and key.startswith("proposal/"):
                                if saved_link:
                                    # Plain HTTP uses the top window script to open the saved item.
                                    status = 200
                                elif "Sec-Fetch-Dest" not in self.headers and "Sec-Fetch-Mode" not in self.headers:
                                    location = snapshot.saved_item_url(key)
                            message = str(error)
                            content = (change_page.document(page_frame.action_failure("review-card-failure", message), 'Review card')
                                       if view is not review_page.ReviewBodyView.TABLE else html.escape(message).encode())
                        version = snapshot.version
                    elif 'index' in fields:
                        key += '?index'
                        media = "application/json; charset=utf-8"
                        response = snapshot.full_index
                        content, prepared = response.body, response.gzip_body
                    elif 'version' in fields:
                        key += '?version'
                        media = "application/json; charset=utf-8"
                        delivery = server.item_delivery_pending(fields.get('delivery', [''])[0])
                        payload = {'version': snapshot.version, 'script': review_page.SCRIPT_VERSION,
                                   'facts': snapshot.facts(), 'delivery_pending': delivery,
                                   'checking': server.review_cache.check_pending(snapshot)}
                        content = json.dumps(payload).encode("utf-8")
                    else:
                        filters = parse_qs(route.query, keep_blank_values=True)
                        show = filters.get('show', filters.get('state', ['open']))[0]
                        page = snapshot.render(show=show or 'open')
                        if server.review_cache.check_pending(snapshot):
                            page = page.replace(b' data-request-timeout-seconds=',
                                                b' data-checking data-request-timeout-seconds=', 1)
                        if old_addresses.FRAGMENT in filters:
                            page = page.replace(b"<head>", b"<head>" + old_addresses.RESTORE_PLACE, 1)
                        content = owned_document(page, "review")
                        prepared = snapshot.page_gzip if page is snapshot.page and content is page else b""
                        cache_gzip = True
            except review_page.ReviewStarting:
                self.review_starting()
                return None
            except review_page.OpenStudioReport as target:
                location = target.url
            except (OSError, ValueError) as error:
                print(f"review-links review: {error}", file=sys.stderr)
                status = 503
                media = "text/html; charset=utf-8"
                content = change_page.document("<p>The Review page is not available.</p>")
            if filed is not None:
                self.json_response(200, filed)
            elif location:
                self.redirect(location)
            else:
                self.send_detail(key, with_saved_link(content, saved_link), started, status=status,
                                 version=version, content_type=media,
                                 prepared=prepared, cache_gzip=cache_gzip)
            return None
        if route.path in LIST_ACTION_PATHS:
            self.list_document(route.path, route.query, request_started)
            return None
        if route.path.startswith(f"{studio_page.AVATAR_PATH}/"):
            return self.studio_avatar(route.path.removeprefix(f"{studio_page.AVATAR_PATH}/"))
        if route.path == images.PAGE_PATH:
            try:
                query = parse_qs(route.query)
                requested = query.get('after-answer', [])
                with server.staff_read_scope():
                    content = images.render(
                        server.delivery_status, held_bodies=lambda: server.send_holds.active_bodies(images.PAGE_PATH),
                        handled_answers=lambda sequence: server.handled_image_requests(requested, sequence),
                        linked_image=query.get('image', [''])[0])
            except (OSError, ValueError) as error:
                print(f"review-links images: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The Mockups page is not available.</p>"))
                return None
            self.html_response(200, owned_document(content, "images"))
            return None
        if route.path == machines_page.PAGE_PATH:
            try:
                content = machines_page.render(machines_page.state_directory())
            except (OSError, ValueError) as error:
                print(f"review-links Machines: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The Machines page is unavailable.</p>", "Machines"))
                return None
            self.html_response(200, owned_document(content, machines_page.PAGE))
            return None
        if route.path == machines_page.CATALOG_PATH:
            refusal = self.tailscale_refusal()
            if refusal or not self.same_origin():
                self.json_response(403, {"reason": refusal or "Open Machines on this console."})
            elif self.command != "GET" or route.query:
                self.json_response(400, {"reason": "Open the search from Machines."})
            else:
                try:
                    self.json_response(200, machines_page.catalog_payload(machines_page.state_directory()))
                except (OSError, ValueError) as error:
                    print(f"review-links Machines catalog: {error}", file=sys.stderr)
                    self.json_response(503, {"reason": "The AWS instance catalog is unavailable."})
            return None
        if route.path == alerts_page.PAGE_PATH:
            try:
                content = alerts_page.render()
            except (OSError, ValueError) as error:
                print(f"review-links alerts: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>The Alerts page is not available.</p>", "Alerts"))
                return None
            self.html_response(200, owned_document(content, "alerts"))
            return None
        if poc := POC_DOCUMENTS.get(route.path):
            page, title = poc
            try:
                content = placement_disk.render(page)
            except (OSError, ValueError) as error:
                print(f"review-links {page.replace('_', ' ')}: {error}", file=sys.stderr)
                self.html_response(503, change_page.document(f"<p>The {title} page is not available.</p>"))
                return None
            self.html_response(200, owned_document(content, page))
            return None
        try:
            location = old_console_link(root, self.path)
        except FileNotFoundError:
            pass
        else:
            self.redirect(location)
            return None
        try:
            branches = branch_page.page_at(root, self.path)
        except FileNotFoundError:
            pass
        except branch_page.PageSubmitted:
            self.html_response(200, branch_page.empty_page())
            return None
        except (OSError, ValueError) as error:
            print(f"review-links branches: {error}", file=sys.stderr)
            self.html_response(503, branch_page.unavailable_page())
            return None
        else:
            with server.staff_read_scope():
                self.branch_response(branches)
            return None
        try:
            change_browser.rebuilds_at(root, self.path)
            with server.staff_read_scope():
                content = change_browser.render_rebuilds()
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"review-links rebuilds: {error}", file=sys.stderr)
            self.html_response(503, change_page.document("<p>The rebuild list is not available.</p>"))
            return None
        else:
            self.html_response(200, owned_document(content, "rebuilds"))
            return None
        try:
            browser = change_browser.page_at(root, self.path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"review-links browser: {error}", file=sys.stderr)
            self.html_response(503, change_page.document("<p>This review page is not available.</p>"))
            return None
        else:
            try:
                with server.staff_read_scope():
                    content = change_browser.render(browser, server.delivery_status)
            except (OSError, ValueError, change_page.change_review.ChangeReviewError, change_page.Refusal) as error:
                print(f"review-links browser: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>This review page is not available.</p>"))
                return None
            self.html_response(200, content)
            return None
        try:
            page = change_page.page_at(root, self.path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"review-links page: {error}", file=sys.stderr)
            self.html_response(503, change_page.document("<p>This review page is not available.</p>"))
            return None
        else:
            try:
                with server.staff_read_scope():
                    fields = parse_qs(route.query)
                    attempt = fields.get("delivery", [""])[0]
                    row = fields.get("row", [""])[0]
                    content = (change_page.render(page, server.delivery_status, delivery_attempt=attempt, delivery_row=row)
                               if attempt and row else change_page.render(page, server.delivery_status))
            except (OSError, ValueError, change_page.change_review.ChangeReviewError, change_page.Refusal) as error:
                print(f"review-links render: {error}", file=sys.stderr)
                self.html_response(503, change_page.document("<p>This review page is not available.</p>"))
                return None
            self.html_response(200, content)
            return None
        try:
            decoded = unquote(urlsplit(self.path).path)
            if ".." in decoded.split("/"):
                raise FileNotFoundError("parent traversal")
            if any(part == reply_tokens.KEY_NAME or private_name(part) for part in decoded.split("/")):
                raise FileNotFoundError("private publisher file")
            requested = Path(decoded.lstrip("/"))
            file = (root / requested).resolve()
            if not file.is_relative_to(root) or not file.is_file():
                raise FileNotFoundError("outside root or not a file")
            resolved = file.relative_to(root)
            if any(part == reply_tokens.KEY_NAME or private_name(part) for part in resolved.parts):
                raise FileNotFoundError("private publisher file")
            image_root = (image_store.IMAGES_FOLDER,)
            video = (requested.parts[:1] == resolved.parts[:1] == image_root
                     and requested.suffix.lower() == file.suffix.lower() in image_store.VIDEO_SUFFIXES)
            if not video and (requested.parts[:1] == image_root or resolved.parts[:1] == image_root) and (
                requested.suffix.lower() not in image_store.SUFFIXES or file.suffix.lower() not in image_store.SUFFIXES
            ):
                raise FileNotFoundError("not a Mockups picture file")
            if self.command == "GET" and file.name == memory_files.DATA_NAME:
                mark_builds_view(file)
            stream: BinaryIO = file.open("rb")
        except (OSError, ValueError, RuntimeError):
            self.html_response(404, change_page.document("<p>This review page is not available.</p>"))
            return None
        identity = published_console_page(root, decoded)
        if identity:
            version = ""
            with stream:
                content = stream.read()
                if identity == "builds":
                    stat = os.fstat(stream.fileno())
                    version = f"{stat.st_ino:x}-{stat.st_mtime_ns:x}-{stat.st_ctime_ns:x}-{stat.st_size:x}"
            if version:
                marker = f'<meta name="builds-page-version" content="{version}">\n'
                content = content.replace(b"</head>", marker.encode() + b"</head>", 1)
            self.html_response(200, owned_document(content, identity), builds_version=version)
            return None
        try:
            stat = os.fstat(stream.fileno())
            content_type = self.guess_type(str(file))
            is_html = content_type.startswith("text/html")
            headers = self.gzip_headers() if file.suffix.lower() in GZIP_FILE_SUFFIXES else {}
            compressed = "Content-Encoding" in headers
            encoding = "-gzip" if compressed else ""
            # Use a new ETag for HTML with the marker in the body.
            representation = "-html-body-end" if is_html else ""
            etag = (f'"{stat.st_dev:x}-{stat.st_ino:x}-{stat.st_size:x}'
                    f'-{stat.st_mtime_ns:x}-{stat.st_ctime_ns:x}{representation}{encoding}"')
            modified = stat.st_mtime_ns // 1_000_000_000
            unchanged = self.static_file_unchanged(etag)
            size = stat.st_size
            status = 200
            if video:
                content_type = "video/" + file.suffix[1:].lower()
                headers["Accept-Ranges"] = "bytes"
                requested_range = self.headers.get("Range")
                if (not unchanged and self.command == "GET" and requested_range is not None
                        and "," not in requested_range and self.headers.get("If-Range", etag) == etag):
                    try:
                        first, last = video_range(requested_range, size)
                    except ValueError:
                        headers["Content-Range"] = f"bytes */{size}"
                        status, size = 416, 0
                    else:
                        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
                        _ = stream.seek(first)
                        status, size = 206, last - first + 1
            if (is_html or compressed) and not unchanged:
                with stream:
                    body = stream.read()
                if is_html:
                    body = page_frame.complete_detail(body)
                wire = gzip_content(body) if compressed else body
                stream = BytesIO(wire)
                size = len(wire)
            self.send_response(304 if unchanged else status)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", self.date_time_string(modified))
            if unchanged:
                _ = headers.pop("Content-Encoding", None)
            else:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(size))
                self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if status == 206:
                while size and (chunk := stream.read(min(size, 64 * 1024))):
                    _ = self.wfile.write(chunk)
                    size -= len(chunk)
            if unchanged or status != 200:
                stream.close()
                return None
        except BaseException:
            stream.close()
            raise
        return stream

    def static_file_unchanged(self, etag: str) -> bool:
        """Check If-None-Match for the selected static representation."""
        return any(
            value.strip() == "*"
            or any(tag.strip().removeprefix("W/") == etag for tag in value.split(","))
            for value in self.headers.get_all("If-None-Match", [])
        )

    def gzip_headers(self) -> dict[str, str]:
        """Select the encoding headers for a response that can use gzip."""
        headers = {"Vary": "Accept-Encoding"}
        accepts = ",".join(self.headers.get_all("Accept-Encoding", []))
        if accepts_gzip(accepts):
            headers["Content-Encoding"] = "gzip"
        return headers

    def html_response(self, status: int, content: bytes, *, delivery_pending: bool | None = None,
                      builds_version: str = "", content_security_policy: str = "", cache_gzip: bool = False,
                      prepared: bytes = b"") -> None:
        headers: dict[str, str] = {}
        if delivery_pending is not None:
            headers["X-Item-Delivery-Pending"] = str(delivery_pending).lower()
        if builds_version:
            headers["X-Builds-Page-Version"] = builds_version
        if content_security_policy:
            headers["Content-Security-Policy"] = content_security_policy
        self.encoded_response(status, content, "text/html; charset=utf-8", headers, prepared, cache_gzip=cache_gzip)

    def send_detail(self, key: str, content: bytes, started: float, *, status: int = 200,
                    version: str = "", delivery_pending: bool | None = None,
                    content_type: str = "text/html; charset=utf-8", prepared: bytes = b"",
                    cache_gzip: bool = False, headers: Mapping[str, str] | None = None) -> None:
        """Send a built detail response. Log a write failure and close the connection."""
        headers = dict(headers or {})
        if version:
            headers["X-Review-Version"] = version
        if delivery_pending is not None:
            headers["X-Item-Delivery-Pending"] = str(delivery_pending).lower()
        self.encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip,
                              detail=(key, time.monotonic() - started))

    def encoded_response(self, status: int, content: bytes, content_type: str,
                         headers: dict[str, str], prepared: bytes = b"", *, cache_gzip: bool = False,
                         apply_theme: bool = True, detail: tuple[str, float] | None = None) -> None:
        try:
            if content_type.startswith("text/html"):
                page = page_frame.complete_detail(content)
                if apply_theme:
                    server = cast(ReviewLinksServer, self.server)
                    page = settings_page.with_theme(page, settings_page.theme(server.store_folder))
                if page is not content:
                    content, prepared = page, b""
            self.send_encoded_response(status, content, content_type, headers, prepared, cache_gzip=cache_gzip)
        except (OSError, ValueError) as error:
            if detail is None:
                raise
            key, render_seconds = detail
            self.close_connection = True
            self.log_error("Detail write failed for %s: render %.3f s, body %d bytes: %s",
                           key, render_seconds, len(content), error)

    def send_encoded_response(self, status: int, content: bytes, content_type: str,
                              headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
        if (self.direct_save is not None
                and self.direct_save.defer_reply(send_hold.HeldResponse(status, content_type, content))):
            return
        headers.update(self.gzip_headers())
        if "Content-Encoding" in headers:
            compress = _cached_gzip_content if cache_gzip else gzip_content
            content = prepared or compress(content)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            _ = self.wfile.write(content)

    def failed_answer(self, page: change_page.ReviewPage, body: str, status: int, reason: str,
                      error: Exception) -> None:
        print(f"review-links answer: {error}", file=sys.stderr)
        server = cast(ReviewLinksServer, self.server)
        try:
            content = change_page.render(page, server.delivery_status, change_page.answer_notice(page, body, reason))
        except (OSError, ValueError, change_page.change_review.ChangeReviewError, change_page.Refusal) as render_error:
            print(f"review-links error page: {render_error}", file=sys.stderr)
            content = change_page.fallback_answer(page, change_page.answer_notice(page, body, reason))
        self.html_response(status, content)

    def is_document_navigation(self) -> bool:
        return (self.headers.get("Sec-Fetch-Dest") == "document"
                and self.headers.get("Sec-Fetch-Mode") == "navigate")

    def accepts_html_without_metadata(self) -> bool:
        # Plain HTTP can omit both fetch headers. A frame also accepts HTML.
        return ("Sec-Fetch-Dest" not in self.headers and "Sec-Fetch-Mode" not in self.headers
                and any(part.partition(";")[0].strip().lower() == "text/html"
                        for part in self.headers.get("Accept", "").split(",")))

    def is_page_load(self) -> bool:
        return self.headers.get("Sec-Fetch-Mode") == "navigate" or self.accepts_html_without_metadata()

    def may_open_document(self) -> bool:
        return self.is_document_navigation() or self.accepts_html_without_metadata()

    def redirect(self, location: str) -> None:
        if self.direct_save is not None:
            self.direct_save.result = send_hold.HeldResponse(303, "text/plain", b"", location)
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.wfile.flush()

    _save_reply_pending: bool = False

    @override
    def flush_headers(self) -> None:
        if self._save_reply_pending:
            self._save_reply_pending = False
            cast(ReviewLinksServer, self.server).studio_cache.before_save_reply()
        super().flush_headers()

    @override
    @full_cleanup.PAGE_SERVER.request()
    def do_GET(self) -> None:
        super().do_GET()

    @override
    @full_cleanup.PAGE_SERVER.request()
    def do_HEAD(self) -> None:
        super().do_HEAD()

    @full_cleanup.PAGE_SERVER.request()
    def do_POST(self) -> None:
        route = urlsplit(self.path)
        if self.forward_record(route):
            return
        request_id = ''
        if route.path == images.PAGE_PATH and self.headers.get(send_hold.HOLD_HEADER) == '1':
            request_ids = self.headers.get_all(send_hold.REQUEST_HEADER, [])
            if len(request_ids) == 1 and send_hold.valid_hold_id(request_ids[0]):
                request_id = request_ids[0]
        if request_id:
            cast(ReviewLinksServer, self.server).start_image_request(request_id)
        # News, scheduled logs and the state of kept Go words use POST for reads.
        # An agent files an item, but no page load of nate waits for it.
        no_save = (route.path in (CONSOLE_NEWS_PATH, scheduled_runs.LOG_PATH, go_ledger.GO_WORDS_PATH)
                   or self.headers.get(send_hold.AGENT_HEADER) == "1")
        cache = cast(ReviewLinksServer, self.server).studio_cache
        replay = self.headers.get(send_hold.REPLAY_HEADER) == "1"
        save = nullcontext() if no_save else cache.record_save() if replay else cache.saving()
        try:
            with save:
                self._save_reply_pending = not no_save
                self._post_route(route)
        finally:
            self._save_reply_pending = False
            if not no_save and not replay:
                cast(ReviewLinksServer, self.server).review_cache.wake_for_check()
            if request_id:
                cast(ReviewLinksServer, self.server).finish_image_request(request_id)

    def _post_route(self, route: SplitResult) -> None:
        server = cast(ReviewLinksServer, self.server)
        if (server.mode is ServerMode.LIST_FIXTURE and route.path not in LIST_ACTION_PATHS
                and route.path not in (CONSOLE_NEWS_PATH, for_you_page.CLEAR_PATH)
                and not route.path.startswith(send_hold.HOLD_PATH + "/")):
            self.send_error(404)
            return
        if route.path == pause_actions.PATH:
            self.pause_action_start(route.query)
            return
        if route.path == QUEUE_MOVE_PATH:
            # Only the open page repeats a queue move. An older server can have a stored move, which must not apply late.
            if self.headers.get(send_hold.REPLAY_HEADER) == "1":
                self.json_response(409, {"reason": "The queue move was not applied."})
            else:
                self.queue_move_post(route.query)
            return
        if route.path == scheduled_runs.LOG_PATH:
            self.scheduled_run_logs(route.query)
            return
        if route.path == kill_action.PATH:
            if self.headers.get(send_hold.HOLD_HEADER) == "1":
                self.build_kill_hold(route)
            elif self.headers.get(send_hold.REPLAY_HEADER) == "1" or not self.build_kill_allowed(required_origin=True):
                self.build_kill_post(route.query)
            else:
                self.store_direct(route, lambda: self.build_kill_post(route.query))
            return
        refusal = self.tailscale_refusal()
        if refusal:
            if (route.path in (console_tune.PAGE_PATH, settings_page.PAGE_PATH, alerts_page.PAGE_PATH,
                               for_you_page.CLEAR_PATH, AWS_IMAGE_READ_PATH,
                               page_frame.PAGE_SAVE_REPORT_PATH)
                    or route.path.startswith(send_hold.HOLD_PATH + "/")):
                self.json_response(403, {"reason": refusal})
            elif route.path in NEW_ITEM_PATHS:
                self.json_response(403, {"error": refusal})
            else:
                self.html_response(403, change_page.document(f"<p>{html.escape(refusal)}</p>"))
            return
        if route.path == pasted_image.PICTURE_PATH:
            self._write_post(lambda: self.picture_post(route.query))
            return
        if route.path == pasted_image.PATH:
            self.pasted_image_save(route.query)
            return
        if route.path.startswith(send_hold.HOLD_PATH + "/"):
            self.undo_post(route)
            return
        if route.path in SETTING_PATHS:
            if self.headers.get(send_hold.REPLAY_HEADER) == "1" or not self.hold_request_id():
                self.apply_post(route)
            else:
                self.store_direct(route, lambda: self.apply_post(route))
            return
        if route.path in OUTSIDE_LIST:
            self._send_or_save(route, stopped=False)
            return
        with list_admission.operation(wait=False) as entered:
            self._send_or_save(route, stopped=entered is list_admission.Admission.STOPPED)

    def _send_or_save(self, route: SplitResult, *, stopped: bool) -> None:
        """Hold a marked send for Undo, or save it now. A List stop holds each send until the List is released."""
        server = cast(ReviewLinksServer, self.server)
        hold_kind = self.headers.get(send_hold.HOLD_HEADER)
        picture_delete = hold_kind == list_page.PICTURE_DELETE_HOLD and route.path in LIST_ACTION_PATHS
        if picture_delete or (hold_kind == "1" and self.held_send_path(route.path)):
            request_ids = self.headers.get_all(send_hold.REQUEST_HEADER, [])
            if request_ids and (len(request_ids) != 1 or not send_hold.valid_hold_id(request_ids[0])):
                self.hold_admission_refusal(route.path, 400, "The send has no valid request ID.")
                return
            request_id = request_ids[0] if request_ids else ""
            settings = conf.read("review_links")
            seconds = 0 if picture_delete else settings_page.undo_seconds(server.store_folder, settings)
            try:
                existing = bool(request_id and server.send_holds.has_hold(request_id))
            except send_hold.StoreError as error:
                print(f"review-links send hold {request_id}: {error}", file=sys.stderr)
                self.hold_admission_refusal(route.path, 503, "The server could not record the hold.")
                return
            if picture_delete or seconds or existing or stopped or route.path in LIST_ACTION_PATHS:
                allow_direct = route.path in LIST_ACTION_PATHS and not (picture_delete or seconds or existing or stopped)
                if allow_direct:
                    self.hold_post(route, seconds, request_id, "", allow_direct=True)
                    return
                attempt = (self.review_save_attempt() if not picture_delete and
                           (route.path in CARD_SAVE_PATHS or route.path in LIST_ACTION_PATHS) else '')
                self.hold_post(route, seconds, request_id, attempt, picture_delete=picture_delete)
                return
        if stopped:
            self.save_for_list_release(route)
            return
        if (self.headers.get(send_hold.REPLAY_HEADER) != "1" and
                (route.path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH) or route.path == review_page.SAVE_FAILURE_PATH
                 or self.held_send_path(route.path))):
            self.store_direct(route, lambda: self.apply_post(route))
            return
        self.apply_post(route)

    @item_changes.press
    def apply_post(self, route: SplitResult) -> None:
        server = cast(ReviewLinksServer, self.server)
        if route.path == studio_page.PAGE_PATH and route.query == list_page.DELIVERED_SEEN_QUERY:
            self.delivered_seen_post()
            return
        if route.path == for_you_page.CLEAR_PATH:
            self.for_you_clear_post(route.query)
            return
        if route.path in NEW_ITEM_PATHS:
            self._write_post(self.new_item_post)
            return
        if route.path == review_page.SAVE_FAILURE_PATH:
            self._write_post(lambda: self.review_failure_post(route.query))
            return
        if route.path == page_frame.PAGE_SAVE_REPORT_PATH:
            self.page_save_report_post(route.query)
            return
        if route.path in ATTACHMENT_PATHS:
            self.html_response(405, change_page.document("<p>Use GET to open this attachment.</p>", "Review attachment"))
            return
        if route.path == console_tune.PAGE_PATH:
            self.tune_post(route.query)
            return
        if route.path == settings_page.PAGE_PATH:
            self.settings_post(route.query)
            return
        if route.path == accounts_page.PAGE_PATH:
            self.accounts_post(route.query)
            return
        if route.path == alerts_page.PAGE_PATH:
            self.alerts_post(route.query)
            return
        if route.path == QUOTA_AMOUNTS_PATH:
            self.quota_amounts_post(route.query)
            return
        if route.path == AWS_IMAGE_READ_PATH:
            self.aws_image_read_post(route.query)
            return
        if not self.same_origin():
            self.send_error(403)
            return
        if route.query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.html_response(400, change_page.document("<p>Use the answer form on the review page.</p>"))
            return
        if route.path in CARD_SAVE_PATHS:
            self._write_post(self.review_post)
            return
        if route.path == images.PAGE_PATH:
            if self.headers.get(send_hold.REPLAY_HEADER) == "1":
                proof = self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")
                with server.send_holds.replay_handler(proof) as accepted:
                    if not accepted:
                        self.send_error(409, "The hold is no longer active.")
                        return
                    saved = self._write_post(self.image_post)
            else:
                saved = self._write_post(self.image_post)
            if saved is not None and saved.claim is not None:
                self._write_post(lambda: self.deliver_image_answer(saved))
            return
        if route.path in LIST_ACTION_PATHS:
            self._write_post(self.list_post)
            return
        if route.path == go_ledger.GO_PATH:
            self._write_post(self.go_post)
            return
        if route.path == go_ledger.GO_NO_PATH:
            self._write_post(self.go_no_post)
            return
        if route.path == go_ledger.GO_WORDS_PATH:
            self.go_words_post()
            return
        if route.path == CONSOLE_NEWS_PATH:
            self.news_post()
            return
        if self.is_disks_endpoint(disks_page.MEASURE_NAME):
            self.disks_measure_post()
            return
        try:
            _ = branch_page.page_at(server.root, self.path)
        except FileNotFoundError:
            pass
        except branch_page.PageSubmitted:
            self.html_response(200, branch_page.empty_page())
            return
        except (OSError, ValueError) as error:
            print(f"review-links branches: {error}", file=sys.stderr)
            self.html_response(404, branch_page.unavailable_page())
            return
        else:
            self._write_post(self.delete_branches)
            return
        try:
            browser = change_browser.page_at(server.root, self.path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"review-links browser: {error}", file=sys.stderr)
            self.html_response(404, change_page.document("<p>This review page is not available.</p>"))
            return
        else:
            self._write_post(partial(self.browser_answer, browser))
            return
        try:
            page = change_page.page_at(server.root, self.path)
        except (OSError, ValueError) as error:
            print(f"review-links page: {error}", file=sys.stderr)
            self.html_response(404, change_page.document("<p>This review page is not available.</p>"))
            return
        self._write_post(partial(self._change_post, page))

    def _write_post[Result](self, action: Callable[[], Result]) -> Result:
        server = cast(ReviewLinksServer, self.server)
        try:
            return action()
        finally:
            self.answer_read = None
            server.clear_staff_snapshot()

    def take_answer_read(self, body: bytes) -> bytes:
        """Compare the shown answers before the save, and give the form of the action without them."""
        action, signed = list_page.split_answer_read(body)
        if signed:
            server = cast(ReviewLinksServer, self.server)
            with server.list_store_access():
                self.answer_read = list_page.prepare_answer_read(server.root, signed)
        return action

    def save_answer_read(self, status: int, fields: Mapping[str, object]) -> Mapping[str, object]:
        """Read the shown answers after the save of the action and before its reply."""
        read = self.answer_read
        if read is None or not list_page.action_was_saved(status, fields):
            return fields
        self.answer_read = None
        try:
            with cast(ReviewLinksServer, self.server).list_store_access():
                return {**fields, **read.save()}
        except OSError as error:
            return {**fields, **list_page.StoppedAnswerRead.failed(error).save()}

    def _change_post(self, page: change_page.ReviewPage) -> None:
        server = cast(ReviewLinksServer, self.server)
        body = ""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("Empty answer")
            body = self.rfile.read(length).decode("utf-8")
            if parse_qs(body).get("outcome") == ["next"]:
                location = change_page.publish_next(page, body)
                self.redirect(location)
                return
            with change_page.file_change_actions(review_actions.file_change_work):
                delivery = change_page.submit(page, body, server.delivery_status)
        except change_review.VerdictDurabilityUnconfirmed as error:
            try:
                self.failed_answer(page, body, 503, "The verdict was written. Durability is unconfirmed.", error)
            finally:
                change_page.recover_pending(server.delivery_status, only=error.cleanup)
            return
        except (ValueError, change_page.change_review.ChangeReviewError) as error:
            reason = str(error) if isinstance(error, change_page.ChangeHandoffRefused) else "Check the answer and submit it again."
            self.failed_answer(page, body, 400, reason, error)
            return
        except change_page.FeatureLogFailed as error:
            self.failed_answer(page, body, 503, "The feature log could not be updated.", error)
            return
        except (OSError, RuntimeError, subprocess.SubprocessError, change_page.Refusal) as error:
            self.failed_answer(page, body, 503, "The answer could not be saved. Try again.", error)
            return
        location = urlsplit(self.path).path
        if isinstance(delivery, change_page.SavedVerdictDelivery):
            self.redirect(location + "?" + urlencode({"row": delivery.row, "delivery": delivery.attempt}))
            return
        if isinstance(delivery, change_page.MessageDelivery) and delivery.show_delivery_result:
            try:
                result = change_page.deliver_with_outcome(
                    change_page.finish_verdict_cleanup(delivery, server.delivery_status), server.delivery_status)
            except OSError as error:
                print(f"review-links delivery status: {error}", file=sys.stderr)
                result = change_page.DeliveryUnconfirmed()
            if not isinstance(result, change_page.DeliveryConfirmed):
                location += "?" + urlencode({"row": delivery.row, "delivery": delivery.attempt})
            self.redirect(location)
            return
        try:
            self.redirect(location)
        finally:
            # The request thread sends messages after it flushes the response.
            try:
                change_page.deliver(change_page.finish_verdict_cleanup(delivery, server.delivery_status), server.delivery_status)
            except OSError as error:
                print(f"review-links delivery status: {error}", file=sys.stderr)

    def branch_response(self, page: branch_page.BranchPage, *, status: int = 200, failure: str = "",
                        pending_delivery: str = "") -> None:
        action = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
        self.html_response(status, branch_page.render(page, failure=failure, action=action,
                                                       pending_delivery=pending_delivery))

    def delete_branches(self) -> None:
        server = cast(ReviewLinksServer, self.server)
        try:
            with server.branch_deletions_lock:
                page = branch_page.page_at(server.root, self.path)
                active = page.folder in server.branch_deletions
                if not active:
                    server.branch_deletions.add(page.folder)
        except branch_page.PageSubmitted:
            self.html_response(200, branch_page.empty_page())
            return
        except (OSError, ValueError) as error:
            print(f"review-links branches: {error}", file=sys.stderr)
            self.html_response(503, branch_page.unavailable_page())
            return
        if active:
            self.branch_response(page, status=409, failure="A branch deletion is already in progress.")
            return
        try:
            self.run_branch_deletion(page)
        finally:
            with server.branch_deletions_lock:
                server.branch_deletions.remove(page.folder)

    def run_branch_deletion(self, page: branch_page.BranchPage) -> None:
        server = cast(ReviewLinksServer, self.server)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("empty branch selection")
            body = self.rfile.read(length).decode("utf-8")
            saved = branch_page.resume_saved_deletion(server.root, self.path, body)
            deletion = branch_page.submit(page, body) if isinstance(saved, branch_page.NoBranchResult) else saved
        except ValueError as error:
            self.branch_response(page, status=400, failure=str(error))
            return
        except OSError as error:
            print(f"review-links branch delete: {error}", file=sys.stderr)
            self.branch_response(page, status=503, failure="The branch request could not be read.")
            return
        result = branch_page.finish_deletion(deletion) if isinstance(deletion, branch_page.BranchDeletion) else deletion
        deleted, notice = set(result.deleted), result.send()
        pending = branch_page.retry_delivery_form(urlsplit(self.path).path, body) if notice.pending else ""
        try:
            remaining = branch_page.page_at(server.root, self.path)
        except (OSError, ValueError) as error:
            print(f"review-links branch results: {error}", file=sys.stderr)
            confirmed = f'Deletion confirmed for {len(deleted)} branches.' if deleted else ''
            failure = '\n'.join(part for part in (confirmed, notice.failure, 'The refreshed branch results are unavailable.') if part)
            self.branch_response(branch_page.without_branches(page, deleted), status=503, failure=failure, pending_delivery=pending)
            return
        self.branch_response(branch_page.without_branches(remaining, deleted), failure=notice.failure, pending_delivery=pending)

    def recover_question_close(self, key: str, fields: dict[str, list[str]], *, browser_signed: bool = False) -> None:
        """Finish pending answers before the save takes the delivery and question locks."""
        if not key.startswith(("question/", "submission/question/")) or "feedback_retry" in fields:
            return
        try:
            outcome = fields.get("outcome", [""])[0]
            if outcome == "read" and not browser_signed:
                # Read closes a Response. Acknowledging an unread answer only records the read.
                snapshot = cast(ReviewLinksServer, self.server).review_cache.published()
                if isinstance(snapshot, review_page.ReviewSnapshot):
                    item = snapshot.records.get(key)
                    if item is None or item.type != review_items.ReviewType.RESPONSE or "read" not in item.actions:
                        return
                elif not fields["feedback"][0].strip():
                    return
            elif outcome not in ("answer", "feedback") or not fields.get("feedback", [""])[0].strip():
                return
            if browser_signed or self.signed_review_save(fields):
                from scripts.review_links.answer_sources import filed_question_row

                members = staff.snapshot()
                record = update_registration.MissingStaffQuestion.ABSENT
                if key.startswith("question/"):
                    _, owner, filename = key.split("/", 2)
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", owner) or filename != Path(filename).name:
                        return
                    record = update_registration.read_filed_staff_question(
                        staff.StaffId(owner), filename, members, use_default_on_folder_error=True)
                if isinstance(record, update_registration.MissingStaffQuestion):
                    cache = cast(ReviewLinksServer, self.server).review_cache
                    try:
                        target = review_items.read_reply_target(cache.root, key, members)
                    except review_items.ReviewRecordMissing:
                        snapshot = cache.published()
                        if not isinstance(snapshot, review_page.ReviewSnapshot):
                            return
                        retained = snapshot.records.get(key)
                        if retained is None or not isinstance(retained.source, review_items.QuestionSource):
                            return
                        # The save can still read the exact path on the signed card without the question link.
                        target = review_items.read_current(cache.root, retained, members)
                    if not isinstance(target.source, review_items.QuestionSource):
                        return
                    record = target.source.record
                row = filed_question_row(record)
                if row is not None:
                    the_list.recover_item_answers(row)
        except Exception as error:
            print(f"review-links found work recovery: {error}", file=sys.stderr)

    def browser_answer(self, browser: change_browser.ReviewBrowser) -> None:
        server = cast(ReviewLinksServer, self.server)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("empty answer")
            body = self.rfile.read(length).decode("utf-8")
            fields = parse_qs(body, keep_blank_values=True)
            key = fields.get("row", [""])[0]
            signed = "outcome" in fields and secrets.compare_digest(
                fields.get("token", [""])[0].encode(), change_browser.row_token(browser, key).encode())
            if signed:
                self.recover_question_close(key, fields, browser_signed=True)
            moved = signed and moved_saves.is_moved(key)
            if moved and self.moved_action(key, fields, self.moved_request(body)):
                return
            token = change_page.studio_request.set(self.moved_request(body) if review_items.moved_change(key) else "")
            try:
                with change_page.file_change_actions(review_actions.file_change_work):
                    delivery, answer = change_browser.submit(browser, body, server.delivery_status,
                                                              request=self.answer_request())
            except (review_items.ReviewRecordChanged, change_page.QuestionAnswerRefused, question_record.AnswerRefused) as error:
                if isinstance(error, change_page.QuestionClosed) and self.repeated_answer(fields):
                    return
                if not moved:
                    raise
                if review_items.moved_change(key):
                    # The change has one item, so its refusal is no message. The page shows "Not saved" and the words.
                    self.keep_action(fields, str(error), status=409)
                    return
                _ = self.moved_action(key, fields, self.moved_request(body), message_only=True)
                return
            finally:
                change_page.studio_request.reset(token)
        except review_items.ReviewRecordChanged as error:
            self.browser_failure(409, str(error), error)
            return
        except change_review.VerdictDurabilityUnconfirmed as error:
            try:
                self.browser_failure(503, "The verdict was written. Durability is unconfirmed.", error)
            finally:
                change_page.recover_pending(server.delivery_status, only=error.cleanup)
            return
        except (ValueError, change_page.change_review.ChangeReviewError) as error:
            self.browser_failure(400, str(error) if isinstance(error, change_page.QuestionAnswerRefused) else "Check the answer and submit it again.", error)
            return
        except change_page.FeatureLogFailed as error:
            self.browser_failure(503, "The feature log could not be updated.", error)
            return
        except (OSError, RuntimeError, subprocess.SubprocessError, change_page.Refusal) as error:
            self.browser_failure(503, "The answer could not be saved. Try again.", error)
            return
        if self.headers.get(send_hold.REPLAY_HEADER) == "1":
            delivery = change_page.finish_verdict_cleanup(delivery, server.delivery_status)
            result = self.deliver_review(server, delivery, report_outcome=True)
            self.json_response(200, {"answer": answer, **held_delivery_result(result, isinstance(delivery, change_page.NoMessageDelivery))})
            return
        try:
            self.json_response(200, {"answer": answer})
        finally:
            try:
                change_page.deliver(change_page.finish_verdict_cleanup(delivery, server.delivery_status), server.delivery_status)
            except OSError as error:
                print(f"review-links delivery status: {error}", file=sys.stderr)

    def repeated_answer(self, fields: dict[str, list[str]]) -> bool:
        """Return the receipt when this same request closed the question. The first save owns its message."""
        server = cast(ReviewLinksServer, self.server)
        read = cast(Callable[[Path, dict[str, str], float, str], send_hold.Receipt],
                    import_module("scripts.review_links.save_receipts").browser_receipt)
        with server.delivery_status.locked():
            receipt = read(server.delivery_status.root, {name: values[0] for name, values in fields.items()}, 0.0,
                           self.answer_request())
        if not isinstance(receipt, send_hold.Done):
            return False
        self.json_response(receipt.status, receipt.response)
        return True

    def tailscale_refusal(self) -> str:
        server = cast(ReviewLinksServer, self.server)
        try:
            if server.bound_address != server.request_tailscale_address():
                return "Open this page through this machine's Tailscale address."
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"review-links address: {error}", file=sys.stderr)
            return "The Tailscale address is not available."
        return ""

    def accepts_host(self, host: str) -> bool:
        """Accept one Host for the bound or published address on this port."""
        if not host or self.headers.get_all("Host", []) != [host]:
            return False
        server = cast(ReviewLinksServer, self.server)
        address, port = server.bound_address, server.server_port
        if host == f"{address}:{port}" or (port == 80 and host == address):
            return True
        published = review_link.link_host(bound_address=address).lower()
        host = host.lower()
        return bool(published) and (host == f"{published}:{port}" or (port == 80 and host == published))

    def same_origin(self, *, required: bool = False) -> bool:
        origins = self.headers.get_all("Origin", [])
        host = self.headers.get("Host", "")
        return self.accepts_host(host) and ((not required and not origins) or origins == [f"http://{host}"])

    def stored_token_checked(self) -> bool:
        """Report if the server checked the token of this request before it stored the request."""
        if self.direct_save is not None:
            return self.direct_save.token_checked
        server = cast(ReviewLinksServer, self.server)
        return (self.headers.get(send_hold.REPLAY_HEADER) == "1"
                and server.send_holds.has_checked_token(self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")))

    def keep_unproved(self, error: ValueError) -> bool:
        """Keep a stored press open when no check of its List token succeeded. Its words stay in the hold file."""
        if self.headers.get(send_hold.REPLAY_HEADER) != "1" or not isinstance(error, list_page.ListTokenRefused):
            return False
        self.json_response(503, {"pending": True})
        return True

    def valid_request_token(self, token: object) -> bool:
        server = cast(ReviewLinksServer, self.server)
        if self.stored_token_checked():
            return True
        return isinstance(token, str) and token.isascii() and secrets.compare_digest(token, server.new_item_token)

    def studio_delivered_seen(self) -> str:
        """Read the saved Delivered keys for one Studio response. An empty text keeps the keys the page has."""
        server = cast(ReviewLinksServer, self.server)
        try:
            with server.list_store_access(), server.staff_read_scope():
                return json.dumps(sorted(list_page.delivered_seen(server.root)))
        except (OSError, ValueError) as error:
            self.log_error("Studio Delivered seen read: %s", error)
            return ""

    @staticmethod
    def with_page_state(content: bytes, seen: str, waiting: tuple[waiting_presses.WaitingPress, ...]) -> bytes:
        """Add the saved Delivered keys and the waiting presses to a Studio document outside the cached render."""
        state = waiting_presses.attribute(waiting) + " "
        if seen:
            state += f'{list_page.DELIVERED_SEEN_ATTRIBUTE}="{html.escape(seen, quote=True)}" '
        return content.replace(b'<div data-list ', f'<div data-list {state}'.encode(), 1)

    def delivered_seen_post(self) -> None:
        """Save the Delivered keys that the browser displayed."""
        delivered = workflow.read().word(list_records.ItemState.DELIVERED)
        server = cast(ReviewLinksServer, self.server)
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": f"Open the Studio {delivered} pill."})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or self.headers.get("Transfer-Encoding")
                    or self.headers.get_content_type() != "application/json"
                    or not 0 < int(lengths[0]) <= new_item_dialog.read_new_item_limits().body_read_bytes):
                raise ValueError("Use the Studio Delivered pill.")
            payload = cast(object, json.loads(self.rfile.read(int(lengths[0]))))
            if not isinstance(payload, dict):
                raise ValueError("Use the Studio Delivered pill.")
            fields = cast(dict[str, object], payload)
            if not self.valid_request_token(fields.get("token")):
                self.json_response(403, {"reason": f"The {delivered} token expired. Refresh the page."})
                return
            keys = fields.get("keys")
            if not isinstance(keys, list) or not all(isinstance(key, str) for key in cast(list[object], keys)):
                raise ValueError("Use Delivered item keys.")
            shown = frozenset(cast(list[str], keys))
            with server.list_store_access(), server.staff_read_scope():
                list_page.mark_delivered_seen(server.root, shown)
        except ValueError as error:
            self.browser_failure(400, f"Use the Studio {delivered} pill.", error)
        except OSError as error:
            self.browser_failure(503, "The seen items could not save.", error)
        else:
            self.json_response(200, {})

    def for_you_clear_form(self, body: bytes, *, token_checked: bool = False) -> str:
        """Read the signed Clear form for one card."""
        if not 0 < len(body) <= 1024 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise ValueError("Use the For you Clear button.")
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=2, errors="strict")
        if set(fields) != {"token", "card"} or any(len(values) != 1 for values in fields.values()):
            raise ValueError("Use the For you Clear button.")
        if not token_checked and not self.valid_request_token(fields["token"][0]):
            raise PermissionError("The clear token expired. Refresh For you.")
        return fields["card"][0]

    def for_you_clear_post(self, query: str) -> None:
        """Record a Clear after its hold or when Settings disables Undo."""
        refusal = self.tailscale_refusal()
        if refusal or query or not self.same_origin(required=True):
            self.json_response(403, {"reason": refusal or "Clear the card from For you."})
            return
        server = cast(ReviewLinksServer, self.server)
        replay = self.headers.get(send_hold.REPLAY_HEADER) == "1"
        proof = self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")
        token_checked = replay and server.send_holds.has_checked_token(proof)
        try:
            with server.send_holds.replay_handler(proof) if replay else nullcontext(True) as accepted:
                if not accepted:
                    self.json_response(409, {"reason": "The hold is no longer active."})
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if (len(lengths) != 1 or self.headers.get("Transfer-Encoding")
                        or not re.fullmatch(r"[0-9]{1,4}", lengths[0]) or not 0 < int(lengths[0]) <= 1024):
                    raise ValueError("Use the For you Clear button.")
                length = int(lengths[0])
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("The clear request is incomplete.")
                card = self.for_you_clear_form(body, token_checked=token_checked)
                for_you.validate_clear_id(card)
                if card.startswith("close-refusal/"):
                    owner, filename, _ = for_you.refusal_close_parts(card)
                    key = f"question/{owner}/{filename}"
                    if moved_saves.is_moved(key):
                        request = self.moved_request(card)
                        if self.moved_action(key, {"card": [card]}, request):
                            return
                        try:
                            for_you.clear_card(card)
                        except (the_list.ActionChanged, FileNotFoundError):
                            _ = self.moved_action(key, {"card": [card]}, request, message_only=True)
                            return
                        self.json_response(200, {})
                        return
                for_you.clear_card(card)
        except PermissionError as error:
            self.json_response(403, {"reason": str(error)})
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
        except OSError as error:
            print(f"review-links For you clear: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The clear could not save."}, hold=send_hold.HoldHeader.REFUSED)
        else:
            self.json_response(200, {})

    def scheduled_run_logs(self, query: str) -> None:
        if self.command != "GET":
            self.send_error(405)
            return
        if self.tailscale_refusal() or not self.same_origin():
            self.send_error(403)
            return
        try:
            page = scheduled_runs.log_page(query, datetime.now(UTC))
        except scheduled_runs.InvalidLogPage as error:
            self.json_response(400, {"error": str(error)})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"review-links Scheduled runs: {error}", file=sys.stderr)
            scheduled = workflow.read().word(list_records.ItemType.SCHEDULED)
            self.json_response(503, {"error": f"{scheduled} run logs are unavailable."})
        else:
            self.json_response(200, page)

    def build_kill_options(self, query: str) -> None:
        if query or self.command != "GET":
            self.json_response(400, {"reason": "Open Kill from the Builds page."})
            return
        if not self.build_kill_allowed():
            self.json_response(403, {"reason": "The Kill control requires the operator's Tailscale account."})
            return
        server = cast(ReviewLinksServer, self.server)
        try:
            refresh_seconds = conf.read_or_repository("review_links").number("page_refresh_seconds")
            listed, outside = listed_kill_rows()
            offers, results = server.kill_actions.options(refresh_seconds, listed)
        except (OSError, ValueError, admission.AdmissionUnavailable) as error:
            print(f"review-links build kill: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The current runs are unavailable."})
        else:
            snapshot: dict[str, object] = {"token": server.new_item_token, "listed": sorted(listed),
                                           "offers": offers, "results": results, "refresh_seconds": refresh_seconds}
            if outside:
                snapshot["outside"] = sorted(outside)
            self.json_response(200, snapshot)

    def build_kill_allowed(self, *, required_origin: bool = False) -> bool:
        if not self.same_origin(required=required_origin) or self.tailscale_refusal():
            return False
        server = cast(ReviewLinksServer, self.server)
        return server.mode is ServerMode.LIVE and builds_operator(self.client_address)

    def picture_post(self, query: str) -> None:
        server = cast(ReviewLinksServer, self.server)
        if not self.same_origin(required=True):
            self.json_response(403, {"result": "retry"})
            return
        try:
            fields = parse_qs(query, keep_blank_values=True, strict_parsing=True)
            length, = self.headers.get_all("Content-Length", [])
            size = int(length)
            if size < 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid picture size.")
            too_large = size > new_item_dialog.read_new_item_limits().image_bytes
            if too_large:
                self.close_connection = True
            data = b"" if too_large else self.rfile.read(size)
            if not too_large and len(data) != size:
                raise OSError("The picture request is incomplete.")
            with list_admission.operation(wait=False) as entered:
                if entered is list_admission.Admission.STOPPED:
                    raise OSError("The List has stopped.")
                with server.list_store_access(), server.staff_read_scope():
                    result = picture_saves.receive(
                        server.root, server.send_holds, fields["hold"][0], fields.get("number", [""])[0], fields["name"][0],
                        self.headers.get_content_type(), data,
                        picture_arrived=server.page_captures.picture_arrived, no_copy=self.headers.get("X-No-Page-Copy") == "1",
                        too_large=too_large or self.headers.get("X-Picture-Too-Large") == "1")
        except picture_saves.InvalidPicture as error:
            self.json_response(400, {"error": str(error)})
            return
        except (*change_page.SEND_ERRORS, ValueError, KeyError, TypeError, AttributeError, conf.Unusable) as error:
            print(f"review-links picture: {error}", file=sys.stderr)
            self.json_response(503, {"result": "retry"})
            return
        self.json_response(200, result)

    def pasted_image_save(self, query: str) -> None:
        """Save one image pasted into a words box and return its path."""
        if not self.same_origin(required=True):
            self.json_response(403, {"error": "Paste the image on a console page."})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (query or self.headers.get_content_type() != "application/json"
                    or self.headers.get_all("Transfer-Encoding") or len(lengths) != 1):
                raise ValueError
            limit = new_item_dialog.read_new_item_limits().base64_image_chars + 1024
            length = int(lengths[0])
            if not 0 < length <= limit:
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            fields = cast(object, json.loads(body))
            if not isinstance(fields, dict) or set(cast(dict[str, object], fields)) != {"media_type", "base64_data"}:
                raise ValueError
            media_type, data = cast(dict[str, object], fields)["media_type"], cast(dict[str, object], fields)["base64_data"]
            if not isinstance(media_type, str) or not isinstance(data, str):
                raise ValueError
        except (OSError, ValueError, UnicodeDecodeError):
            self.json_response(400, {"error": "The pasted image is invalid or too large."})
            return
        try:
            saved = review_submissions.save_pasted_image(media_type, data)
        except review_submissions.SubmissionError as error:
            self.json_response(400, {"error": str(error)})
            return
        except OSError as error:
            print(f"review-links pasted image: {error}", file=sys.stderr)
            self.json_response(503, {"error": "The image was not saved. Try again."})
            return
        self.json_response(200, {"path": str(saved)})

    def pasted_image_read(self, query: str) -> None:
        """Serve one saved pasted image for its preview."""
        refusal = self.tailscale_refusal()
        if refusal:
            self.send_error(403)
            return
        names = parse_qs(query, keep_blank_values=True).get("name", [])
        path = review_submissions.pasted_image_file(names[0]) if len(names) == 1 else None
        if self.command not in ("GET", "HEAD") or path is None:
            self.send_error(404)
            return
        media = {extension: media for media, extension in new_item_dialog.IMAGE_FORMATS.items()}
        self.encoded_response(200, path.read_bytes(), media[path.suffix.removeprefix(".")], {})

    def build_kill_hold(self, route: SplitResult) -> None:
        """Hold a confirmed Kill for Undo. With undo_seconds 0 the Kill goes at once."""
        server = cast(ReviewLinksServer, self.server)
        if not self.build_kill_allowed(required_origin=True):
            self.json_response(403, {"reason": "The Kill request is not authorized. Confirm again."})
            return
        request_ids = self.headers.get_all(send_hold.REQUEST_HEADER, [])
        if request_ids and (len(request_ids) != 1 or not send_hold.valid_hold_id(request_ids[0])):
            self.json_response(400, {"reason": "The send has no valid request ID."})
            return
        request_id = request_ids[0] if request_ids else ""
        settings = conf.read("review_links")
        seconds = settings_page.undo_seconds(server.store_folder, settings)
        if seconds or (request_id and server.send_holds.has_hold(request_id)):
            self.hold_post(route, seconds, request_id, "")
        else:
            self.store_direct(route, lambda: self.build_kill_post(route.query))

    def build_kill_post(self, query: str) -> None:
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open Kill from the Builds page."})
            return
        if self.headers.get(send_hold.REPLAY_HEADER) == "1":
            server = cast(ReviewLinksServer, self.server)
            proof = self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")
            token_checked = server.send_holds.has_checked_token(proof)
            with server.send_holds.replay_handler(proof) as accepted:
                if accepted:
                    # build_kill_hold checked the operator before the hold. The replay comes from this server.
                    self.build_kill_send(query, operator_checked=True, token_checked=token_checked)
                else:
                    self.json_response(409, {"reason": "The hold is no longer active."})
            return
        self.build_kill_send(query, operator_checked=False)

    def build_kill_send(self, query: str, *, operator_checked: bool, token_checked: bool = False) -> None:
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (query or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                    or self.headers.get_all("Transfer-Encoding") or len(lengths) != 1):
                raise ValueError
            length = int(lengths[0])
            if not 0 < length <= self.save_limit(capture=False):
                raise ValueError
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=5, errors="strict")
            if (set(fields) != {"token", "reference", "handle", "words", "kill_number"}
                    or any(len(values) != 1 for values in fields.values())):
                raise ValueError
            reference, handle = fields["reference"][0], fields["handle"][0]
            if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in (reference, handle)):
                raise ValueError
            words = fields["words"][0]
            number = fields["kill_number"][0]
            if "\0" in words or re.fullmatch(r"[0-9]+", number) is None:
                raise ValueError
            kill_number = int(number)
        except (OSError, ValueError):
            self.json_response(400, {"reason": "The Kill request is invalid or too large."})
            return
        server = cast(ReviewLinksServer, self.server)
        allowed = (server.mode is ServerMode.LIVE if operator_checked
                   else self.build_kill_allowed(required_origin=True))
        # The server checked the token before it stored the Kill. The token can change before the replay.
        if not allowed or not (token_checked or self.valid_request_token(fields["token"][0])):
            self.json_response(403, {"reason": "The Kill request is not authorized. Confirm again."})
            return
        try:
            outcome = server.kill_actions.stop(reference, handle, words, kill_number, stored=operator_checked)
        except (OSError, ValueError, admission.AdmissionUnavailable) as error:
            print(f"review-links build kill: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The current run is unavailable."})
            return
        if isinstance(outcome, kill_action.NoStopRoute):
            self.json_response(409, {"reason": "The run or its stop route changed."})
        else:
            self.json_response(200, {"result": outcome})

    def new_item_options(self) -> BinaryIO | None:
        """Return a New item token and current recipients."""
        server = cast(ReviewLinksServer, self.server)
        if self.command != "GET":
            self.send_error(405)
            return None
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if set(query) == {"capture_key"} and len(query["capture_key"]) == 1:
            return self.new_item_preview(query["capture_key"][0])
        if set(query) == {"request_id"} and len(query["request_id"]) == 1:
            self.new_item_filed(query["request_id"][0])
            return None
        selected = query.get("page", [])
        if query and (set(query) != {"page"} or len(selected) != 1 or selected[0] not in page_frame.OWNER_PAGES):
            self.json_response(400, {"error": "Open the dialog from a console page owner."})
            return None
        refusal = self.tailscale_refusal()
        if refusal or not self.same_origin():
            self.json_response(403, {"error": refusal or "Open the dialog from a console page owner."})
            return None
        try:
            fields: dict[str, object] = {"token": server.new_item_token}
            with server.list_store_access(), server.staff_read_scope():
                members = staff.snapshot()
                settings = conf.read_or_repository("console") if selected or self.headers.get("X-New-Item-Route") == "producer" else None
                if selected and settings is not None:
                    owner = review_submissions.page_owner(selected[0], settings, members)
                    if isinstance(owner, staff.StaffRow) and is_test_kind(owner.kind):
                        members = staff.authority_snapshot()
                if self.headers.get("X-New-Item-Route") == "producer":
                    assert settings is not None
                    fields["zone"] = user_zone().key
                    fields.update(review_submissions.new_item_routing(selected[0] if selected else "", settings, members))
                elif selected:
                    assert settings is not None
                    route = review_submissions.page_owners(selected[0], settings, members).route
                    if isinstance(route, review_submissions.PageOwnerRoute):
                        fields.update(page_owner=route.row.id, page_owner_reason=route.reason)
                        fields["recipients"] = review_submissions.recipient_options(members, owner=route.row)
                    else:
                        fields.update(page_owner="", page_owner_reason="")
                        fields["recipients"] = review_submissions.recipient_options(members, owner=route)
                else:
                    fields["recipients"] = review_submissions.recipient_options(members)
        except (OSError, ValueError) as error:
            print(f"review-links New item recipients: {error}", file=sys.stderr)
            self.json_response(503, {"error": "The recipients are unavailable."})
            return None
        if server.mode is ServerMode.LIST_FIXTURE:
            fields.update(token="", send_disabled="Sending is off on a practice List.")
        self.json_response(200, fields)
        return None

    def new_item_filed(self, request_id: str) -> None:
        """Read the filing receipt for one browser draft."""
        if (self.headers.get("X-New-Item-Route") != "producer"
                or not self.same_origin() or self.tailscale_refusal()):
            self.json_response(403, {"error": "Open the dialog from a console page owner."})
            return
        if not (review_submissions.is_draft_id(request_id) or new_item_dialog.SCHEDULED_DRAFT_ID.fullmatch(request_id)):
            self.json_response(400, {"error": "The New item request ID is invalid."})
            return
        try:
            filed = new_item.has_filing_record(request_id, receipt_only=True)
        except (OSError, ValueError) as error:
            print(f"review-links New item receipt: {error}", file=sys.stderr)
            self.json_response(503, {"error": "The New item receipt is unavailable."})
            return
        self.json_response(200, {"filed": filed})

    def new_item_preview(self, capture_key: str) -> BinaryIO | None:
        tokens = self.headers.get_all("X-Review-Token", [])
        if (len(tokens) != 1 or not self.valid_request_token(tokens[0])
                or not self.same_origin() or self.tailscale_refusal()):
            self.json_response(403, {"error": "The capture preview is not authorized."})
            return None
        try:
            key = new_item_dialog.read_capture_key(capture_key)
        except record_store.SubmissionError:
            self.json_response(404, {"error": "The page screenshot is unavailable."})
            return None
        server = cast(ReviewLinksServer, self.server)
        server.resume_page_capture(key)
        capture = server.page_captures.preview(key)
        if isinstance(capture, new_item_dialog.PageScreenshot):
            return self.attachment_response(capture.png, "image/png")
        if capture is PagePreviewPending.PENDING:
            self.json_response(202, {})
        else:
            self.json_response(404, {"error": "The page screenshot is unavailable."})
        return None

    def new_item_post(self) -> None:
        """File and publish a native record before sending its message."""
        server = cast(ReviewLinksServer, self.server)
        if self.path not in NEW_ITEM_PATHS or self.headers.get_content_type() != "application/json":
            self.json_response(400, {"error": "Use the New item dialog."})
            return
        if not self.same_origin():
            self.json_response(403, {"error": "Use the New item dialog."})
            return
        try:
            limits = new_item_dialog.read_new_item_limits()
        except conf.Unusable as error:
            print(f"review-links New item limits: {error}", file=sys.stderr)
            self.close_connection = True
            self.json_response(503, {"error": "New item limits are unavailable. Try Send again."})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                raise record_store.SubmissionError("Invalid New item request size.")
            size = int(lengths[0])
            if not 0 < size <= limits.body_read_bytes + limits.capture_read_chars:
                raise record_store.SubmissionError("Invalid New item request size.")
            body = self.rfile.read(size)
            if len(body) != size:
                raise record_store.SubmissionError("Incomplete New item request.")
            payload = cast(object, json.loads(body.decode("utf-8")))
            if not isinstance(payload, dict):
                raise record_store.SubmissionError("Invalid New item request.")
            fields = cast(dict[str, object], payload)
            token = fields.get("token")
            valid_token = self.valid_request_token(token)
            if fields.get("kind") == new_item_dialog.SCHEDULED_KIND:
                if not valid_token:
                    self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
                    return
                if size > limits.body_bytes:
                    raise record_store.SubmissionError("Invalid New item request size.")
                scheduled = new_item_dialog.read_scheduled_request(fields)
                self.scheduled_item_post(server, scheduled)
                return
        except new_item_dialog.ScheduledDraftRequired as error:
            self.json_response(409, {"code": "wrong_draft_kind", "error": str(error)})
            return
        except (ValueError, RecursionError) as error:
            reason = str(error) if isinstance(error, record_store.SubmissionError) else "Invalid New item JSON."
            self.json_response(400, {"error": reason})
            return
        except OSError:
            self.json_response(400, {"error": "Could not read the New item request."})
            return
        with ExitStack() as claims:
            self.review_item_post(server, fields, token, valid_token, claims, limits=limits, size=size)

    def review_item_post(self, server: ReviewLinksServer, fields: dict[str, object], token: object,
                         valid_token: bool, claims: ExitStack, *, limits: new_item_dialog.NewItemLimits,
                         size: int) -> None:
        try:
            draft = fields.get("request_id")
            list_page_request = new_item_dialog.is_list_submission_page(fields.get("page"))
            list_draft_id = (draft if list_page_request and isinstance(draft, str)
                             and review_submissions.is_draft_id(draft) else "")
            browser_draft = not list_page_request and review_submissions.is_draft_id(draft)
            # A restart retry can use the token saved with the draft.
            if not valid_token and (
                    "capture_key" not in fields or "page_capture" in fields or "discard_capture" in fields
                    or "defer_capture" in fields
                    or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
                    or not browser_draft):
                self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
                return

            def check_live_body_size() -> None:
                capture = fields.get("page_capture", fields.get("defer_capture"))
                encoded = cast(dict[str, object], capture).get("document_gzip") if isinstance(capture, dict) else None
                capture_chars = min(len(encoded), limits.capture.base64_chars) if isinstance(encoded, str) else 0
                if size > limits.body_bytes + capture_chars:
                    raise record_store.SubmissionError("Invalid New item request size.")

            if "page_capture" in fields or "discard_capture" in fields:
                check_live_body_size()
            if "page_capture" in fields:
                key = new_item_dialog.read_capture_key(fields["capture_key"]) if "capture_key" in fields else ""
                capture = new_item_dialog.read_live_page_capture(fields["page_capture"], limits=limits.capture)
                self.new_item_capture(capture, key, limit=limits.active_captures)
                return
            if "discard_capture" in fields:
                server.page_captures.discard(new_item_dialog.read_capture_key(fields["discard_capture"]))
                self.json_response(200, {})
                return
            has_capture_metadata = "defer_capture" in fields
            stage_failure = ScreenshotFailure.UNKNOWN
            deferred: new_item_dialog.SubmissionCaptureIntent = new_item_dialog.NoDeferredCapture.ABSENT
            request: new_item_dialog.NewItemRequest | new_item_dialog.UnverifiedDraftRetry | None = None
            refusal: record_store.SubmissionError | None = None

            def read_submission(submission_limits: new_item_dialog.NewItemLimits) -> new_item_dialog.NewItemRequest:
                try:
                    item = new_item_dialog.read_request(
                        fields, has_capture="capture_key" in fields and not has_capture_metadata, limits=submission_limits)
                except record_store.SubmissionError:
                    raise
                except (ValueError, RecursionError) as error:
                    raise record_store.SubmissionError("Invalid New item JSON.") from error
                if "capture_key" in fields and (not item.page or not isinstance(
                        item.evidence, (new_item_dialog.PageDataEvidence, new_item_dialog.NoEvidence))):
                    raise record_store.SubmissionError("Open the New item dialog from a page owner.")
                return item

            if not list_draft_id:
                try:
                    if not valid_token:
                        raise new_item_dialog.SubmissionScreenshotExpired()
                    check_live_body_size()
                    request = read_submission(limits)
                    if ("capture_key" not in fields and request.page_state is not None
                            and request.page_state.include_screenshot):
                        if browser_draft:
                            refusal = new_item_dialog.SubmissionScreenshotExpired()
                        elif not review_submissions.DRAFT_ID.fullmatch(request.request_id):
                            refusal = new_item_dialog.SubmissionScreenshotReload()
                except record_store.SubmissionError as error:
                    if not browser_draft or not isinstance(draft, str):
                        raise
                    request = new_item_dialog.UnverifiedDraftRetry(draft, error)
            try:
                key = new_item_dialog.read_capture_key(fields["capture_key"]) if "capture_key" in fields else ""
                if len(key) > 32 or has_capture_metadata:
                    page = fields.get("page")
                    if (not isinstance(draft, str)
                            or not (review_submissions.is_draft_id(draft) or list_page_request
                                    and review_submissions.DRAFT_ID.fullmatch(draft))
                            or not new_item_dialog.capture_key_matches_draft(key, draft)):
                        raise record_store.SubmissionError("The screenshot belongs to another draft.")
                    if valid_token:
                        server.page_captures.mark_sent(key)
                    if has_capture_metadata and isinstance(page, str) and page in page_frame.OWNER_PAGES:
                        staged, stage_failure = server.stage_page_capture(key, page, fields["defer_capture"], limits=limits)
                        deferred = new_item_dialog.DeferredCaptureIntent(key, draft, staged)
                elif key and valid_token:
                    server.page_captures.mark_sent(key)
            except record_store.SubmissionError as error:
                if not list_draft_id:
                    raise
                # Check for a saved List draft before validating a new capture.
                key, refusal = "", error
        except (ValueError, RecursionError) as error:
            reason = str(error) if isinstance(error, record_store.SubmissionError) else "Invalid New item JSON."
            self.json_response(400, {"error": reason})
            return
        except OSError:
            self.json_response(400, {"error": "Could not read the New item request."})
            return
        legacy_page_draft = (isinstance(request, new_item_dialog.NewItemRequest) and not list_page_request
                             and review_submissions.DRAFT_ID.fullmatch(request.request_id) is not None)
        authorization = None
        if browser_draft and isinstance(token, str):
            digest = hashlib.sha256(token.encode("ascii")).hexdigest()
            authorization = (review_submissions.CurrentBrowserDraftToken(digest) if valid_token
                             else review_submissions.BrowserDraftRecoveryToken(digest))
        try:
            if request is not None and new_item_dialog.SCHEDULED_DRAFT_ID.fullmatch(request.request_id):
                with server.list_store_access(), server.staff_read_scope():
                    new_item.refuse_scheduled_draft_reuse(request.request_id)
            if key and valid_token and legacy_page_draft:
                server.resume_page_capture(key)
            has_deferred = isinstance(deferred, new_item_dialog.DeferredCaptureIntent)
            preview_key = key if valid_token and not has_deferred else ""
            capture_target = (server.page_captures.target(key) if valid_token and len(key) > 32
                              else new_item_dialog.NoBoundCaptureTarget.UNBOUND)
            site = f"http://{server.bound_address}:{server.server_port}"
            evidence = fields.get("evidence")
            has_evidence = (key or fields.get("images") or fields.get("page_state")
                            or isinstance(evidence, dict) and cast(dict[str, object], evidence).get("kind") == "page-data")
            initial_delivery = new_item_first_delivery(fields, list_draft_id, site if has_evidence else "")
            if "caller" in fields and (not valid_token or not list_draft_id):
                raise new_item.StaleFilingCaller("The New item caller needs a current List draft.")

            def verify_author() -> staff.StaffRow:
                return new_item.filing_author(fields["caller"], staff.authority_snapshot())

            with ExitStack() as captures:
                screenshot: new_item_dialog.SubmissionScreenshot = new_item_dialog.NO_PAGE_SCREENSHOT
                pending = False
                if list_draft_id:
                    def prepare_list_draft(submission_limits: new_item_dialog.NewItemLimits) -> review_submissions.ListDraftFiling:
                        nonlocal request, screenshot
                        if refusal is not None:
                            raise refusal
                        item = read_submission(submission_limits)
                        request = item
                        if not key and item.page_state is not None and item.page_state.include_screenshot:
                            raise new_item_dialog.SubmissionScreenshotExpired()
                        capture = captures.enter_context(server.page_captures.for_filing(preview_key))
                        if isinstance(capture, (new_item_dialog.PageScreenshot, new_item_dialog.FiledPageScreenshot)):
                            screenshot = capture
                        return review_submissions.ListDraftFiling(item, screenshot, bool(preview_key))

                    preview = (review_submissions.RequestedListPreview(preview_key) if preview_key
                               else review_submissions.NoRequestedListPreview.ABSENT)

                    submission = review_submissions.ListDraftSend(
                        list_draft_id, prepare_list_draft, check_first_send=check_live_body_size, preview=preview,
                        verify_author=verify_author if "caller" in fields else review_submissions.NewItemAuthor.DECIDING_USER)
                    created = server.review_cache.create_submission(
                        submission, limits=limits, capture_intent=deferred, capture_target=capture_target,
                        initial_delivery=initial_delivery)
                else:
                    assert request is not None
                    capture = captures.enter_context(
                        server.page_captures.for_filing(preview_key, allow_pending=legacy_page_draft))
                    pending = isinstance(capture, PageCapturePending)
                    claimed = isinstance(capture, PageCaptureForSavedItem)
                    if not isinstance(capture, (PageCapturePending, PageCaptureForSavedItem)):
                        screenshot = capture
                    capture_requested = bool(preview_key) and (not legacy_page_draft or claimed)
                    with (review_submissions.browser_draft_token(authorization)
                          if authorization is not None else nullcontext()):
                        created = server.review_cache.create_submission(
                            request, limits=limits, screenshot=screenshot, capture_requested=capture_requested,
                            refusal=refusal,
                            capture_intent=deferred, capture_target=capture_target, initial_delivery=initial_delivery)
                saved = created.saved
                details = saved.details
                edited = isinstance(saved, review_submissions.EditedSubmission)
                response: dict[str, object] = {"id": saved.id, "key": created.key, "version": created.version}
                if self.headers.get(send_hold.PICTURES_HEADER):
                    response["picture_submission"] = saved.key
                if not review_page.shows_on_review(created.item):
                    response["studio_report"] = review_page.studio_report_url(created.item)
                if isinstance(saved.attachments, review_submissions.UnavailableAttachments):
                    if not valid_token:
                        self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
                        return
                    warnings = list(dict.fromkeys(
                        "The saved screenshot is missing or damaged." if reference == review_submissions.PAGE_SCREENSHOT
                        else "A saved pasted image is missing or damaged."
                        for reference in saved.attachments.references))
                    if edited:
                        warnings.append("The item keeps the values from the first Send.")
                    response["attachment_warning"] = "\n".join(warnings)
                on_list = bool(list_draft_id) or isinstance(request, new_item_dialog.NewItemRequest) and list_page_request
                if list_draft_id and edited:
                    request = None
                    screenshot = new_item_dialog.NO_PAGE_SCREENSHOT
                if (preview_key and not edited and isinstance(screenshot, new_item_dialog.PageScreenshot)
                        and review_submissions.PAGE_SCREENSHOT in details.images):
                    server.page_captures.mark_filed(key, screenshot)
                main_request = request if isinstance(request, new_item_dialog.NewItemRequest) and (
                    list_page_request or review_submissions.DRAFT_ID.fullmatch(request.request_id) is not None) else None
                has_saved_evidence = ((legacy_page_draft and key) or details.images
                                      or isinstance(details.page_state, new_item_dialog.BugPageState)
                                      or (main_request is not None and main_request.page_state is not None)
                                      or isinstance(details.evidence, new_item_dialog.PageDataEvidence)
                                      or isinstance(details.capture_intent, new_item_dialog.DeferredCaptureIntent))
                evidence_page = site if has_saved_evidence else ""
                status = server.delivery_status

                def prepare_notices(stack: ExitStack) -> review_actions.SubmissionDeliveries:
                    try:
                        with exclusive(review_submissions.image_folder(saved).parent / ".lock"):
                            return review_actions.prepare_submission_deliveries(
                                saved, saved.words, status, evidence_page=evidence_page, members=created.members,
                                claims=stack)
                    except review_actions.SubmissionDeliveryPending:
                        return review_actions.SubmissionDeliveries()
                    except Exception:
                        # The timer sends the first message only after this request could not claim it.
                        status.keep_first_message(review_submissions.initial_marker(saved.address))
                        raise

                record = saved.record
                report = isinstance(record, investigation.Investigation) and record.belongs_on_list
                proposal = saved.kind is new_item_dialog.SubmissionKind.PROPOSAL
                # create_submission already files reports and proposals. Other commands need their row first.
                command = isinstance(details.notice, new_item_dialog.SubmissionNotice) and details.notice.from_command
                defer_notices = bool(list_draft_id) and (report or proposal or command)
                if defer_notices and not (report or proposal):
                    review_actions.ensure_submission_list_item(saved.address)
                deliveries = review_actions.SubmissionDeliveries() if defer_notices else prepare_notices(claims)
                primary = deliveries.primary
                response["reply_owner"] = (
                    primary.page.saved["owner"] if isinstance(primary, change_page.MessageDelivery)
                    and isinstance(primary.page, change_page.ReviewMessagePage) else saved.owner)
                if (report or proposal or on_list or isinstance(request, new_item_dialog.NewItemRequest)
                        and request.page_recipient == new_item_dialog.PageRecipient.PRODUCER):
                    response.update(review_actions.submission_list_receipt(saved, created.members))
                    if proposal and "list_url" in response:
                        response["studio_report"] = response["list_url"]
                if pending or (main_request is not None and list_page_request
                               and isinstance(screenshot, new_item_dialog.PageScreenshot)):
                    if review_submissions.PAGE_SCREENSHOT not in details.images:
                        screenshot = server.page_captures.file(key, saved, allow_pending=pending)
                    elif pending:
                        server.page_captures.discard(key)
        except new_item_dialog.SubmissionScreenshotReload:
            self.json_response(409, {"code": "reload_page", "error": SCREENSHOT_RELOAD})
            return
        except new_item_dialog.SubmissionScreenshotExpired as error:
            if valid_token:
                self.json_response(409, {"code": "screenshot_expired", "error": str(error)})
            else:
                # The dialog refreshes the token and retries the same draft.
                self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
            return
        except review_submissions.DraftAlreadyFiled as error:
            self.new_item_saved({"id": error.id}, error.id, True)
            return
        except review_submissions.DraftPending:
            self.pending_draft_response()
            return
        except record_store.SubmissionConflict as error:
            self.json_response(409, {"error": str(error)})
            return
        except record_store.SubmissionError as error:
            self.json_response(400, {"error": str(error)})
            return
        except (reply_tokens.UnavailableReplyWait, review_actions.SubmissionDeliveryPending) as error:
            print(f"review-links New item Send: {error}", file=sys.stderr)
            self.json_response(503, {"error": f"{error} Try Send again."})
            return
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            print(f"review-links New item Send: {error}", file=sys.stderr)
            self.json_response(503, {"error": "Could not publish the item. Try Send again."})
            return
        respond_first = on_list or main_request is not None
        delivery = deliveries.primary
        claim = delivery if isinstance(delivery, change_page.MessageDelivery) else None

        def send_submission() -> None:
            with ExitStack() as delivery_claims:
                plan = prepare_notices(delivery_claims) if defer_notices else deliveries
                self.deliver_new_item(server, plan)
            if on_list and saved.kind == new_item_dialog.SubmissionKind.QUESTION:
                self.publish_review_delivery(server, created.key)

        has_notice = defer_notices or claim is not None or isinstance(deliveries.assignee, change_page.MessageDelivery)
        send = send_submission if has_notice else None
        try:
            try:
                if respond_first:
                    self.new_item_saved(response, saved.id, edited)
            finally:
                if respond_first:
                    if ((pending or on_list) and isinstance(screenshot, new_item_dialog.PageScreenshot)
                            and review_submissions.PAGE_SCREENSHOT not in details.images):
                        server.attach_page_screenshot(saved, screenshot.png)
                if saved.kind == new_item_dialog.SubmissionKind.BUG and (
                        isinstance(details.page_state, new_item_dialog.BugPageState)
                        or (main_request is not None and main_request.page_state is not None)):
                    server.finish_bug_evidence(created, main_request, screenshot)
            if not respond_first:
                self.new_item_saved(response, saved.id, edited, deliver=send, claim=claim)
        finally:
            try:
                if respond_first and send is not None:
                    _ = server.start_new_item_delivery(send, claim=claim)
            finally:
                if isinstance(details.capture_intent, new_item_dialog.DeferredCaptureIntent):
                    server.process_committed_capture(new_item_dialog.read_submission_key(saved.key), details.capture_intent,
                                                     attached=review_submissions.PAGE_SCREENSHOT in details.images,
                                                     stage_failure=stage_failure)

    def scheduled_item_post(self, server: ReviewLinksServer, request: new_item_dialog.ScheduledSubmission) -> None:
        """File or recover a Scheduled item under the shared draft lock."""
        try:
            with server.list_store_access(), server.staff_read_scope():
                saved = new_item.submit_scheduled(request)
        except review_submissions.DraftAlreadyFiled as error:
            self.new_item_saved({"id": error.id}, error.id, True)
            return
        except review_submissions.DraftPending:
            self.pending_draft_response()
            return
        except new_item.FilingRefused as error:
            status = 400 if error.reason is new_item.FilingRefusal.INVALID_SCHEDULE else 409
            self.json_response(status, {"error": str(error)})
            return
        except record_store.SubmissionConflict as error:
            self.json_response(409, {"error": str(error)})
            return
        except record_store.SubmissionError as error:
            self.json_response(400, {"error": str(error)})
            return
        except (OSError, ValueError, TypeError, staff.StaffRefused) as error:
            print(f"review-links Scheduled Send: {error}", file=sys.stderr)
            scheduled = workflow.read().word(list_records.ItemType.SCHEDULED)
            self.json_response(503, {"error": f"Could not confirm the {scheduled} save. Try again to recover this draft."})
            return
        claim = saved.claim
        response: dict[str, object] = {"id": saved.id, "list_key": f"{claim.keeper}/{saved.id}",
                                       "list_url": page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(
                                           claim.keeper, int(saved.id[1:])),
                                       "receipt": new_item.filing_receipt(claim.assignment, saved.id),
                                       "readback": claim.readback, "notice_warning": claim.notice_warning}
        def send() -> None:
            with server.list_store_access(), server.staff_read_scope():
                try:
                    if saved.pending_notices:
                        new_item.deliver_scheduled_notices(review_link.review_root(), request.request_id)
                finally:
                    _ = list_page.deliver_scheduled_assignee_copy(claim.keeper, saved.id, request.request_id)

        self.new_item_saved(response, saved.id, False, deliver=send)

    def pending_draft_response(self) -> None:
        self.json_response(409, {"code": "draft_pending", "error": "Retry the original Send for this draft."})

    def new_item_saved(self, response: Mapping[str, object], identity: str, edited: bool, *,
                       deliver: Callable[[], object] | None = None,
                       claim: change_page.MessageDelivery | None = None) -> None:
        try:
            if edited and "attachment_warning" not in response:
                self.json_response(409, {
                    **response, "code": "already_filed",
                    "error": f"This item was already filed as {identity}. Any change after that Send was not sent.",
                })
            else:
                self.json_response(200, response)
        finally:
            if deliver is not None:
                server = cast(ReviewLinksServer, self.server)
                _ = server.start_new_item_delivery(deliver, claim=claim)

    def new_item_capture(self, capture: new_item_dialog.LivePageCapture, key: str, *, limit: int) -> None:
        """Start a screenshot only for a known page on this server."""
        server = cast(ReviewLinksServer, self.server)
        if not capture_page_key(server.root, capture.request.place):
            self.json_response(400, {"error": "Select a console document."})
            return
        if key:
            if len(key) <= 32:
                raise record_store.SubmissionError("Use a key for this draft.")
            try:
                with server.send_holds.page_copy_turn:
                    submissions = server.send_holds.record_page_copy(key)
                    accepted = server.ensure_page_capture(key, capture, submissions, limit=limit)
            except OSError as error:
                print(f"review-links page copy receipt: {error}", file=sys.stderr)
                self.json_response(503, {"error": "The page screenshot is unavailable."})
                return
            if accepted:
                self.json_response(202, {"capture_key": key})
            else:
                self.json_response(503, {"error": "The page screenshot is unavailable."})
            return
        firefox = shutil.which("firefox")
        if not firefox or not server.capture_slot.acquire(blocking=False):
            self.json_response(503, {"error": "The page screenshot is unavailable."})
            return
        key = server.page_captures.start(capture, limit=limit)
        if not key:
            server.capture_slot.release()
            self.json_response(503, {"error": "The page screenshot is unavailable."})
            return
        if server.launch_page_capture(key, firefox, capture):
            self.json_response(202, {"capture_key": key})
        else:
            self.json_response(503, {"error": "The page screenshot is unavailable."})

    def read_card[Result](self, key: str, read: Callable[[review_page.ReviewSnapshot], Result], *,
                          saved_link: bool = False, body: bool = True, address: str = '',
                          pasted: bool = False, request: CardRequest = CardRequest.PAGE) -> Result:
        """Leave the item read before asking the first build to resolve an uncertain link."""
        server = cast(ReviewLinksServer, self.server)
        cache = server.review_cache
        published = cache.retained if request is CardRequest.ATTACHMENT else cache.get
        if isinstance(cache.published(), review_page.ReviewSnapshot):
            return read(published())
        if not (saved_link and self.may_open_document()):
            with (server.studio_cache.readers.start_order.item_read(), item_changes.named((key,)),
                  list_records.held_list_items()):
                try:
                    if address:
                        with server.list_store_access(), server.staff_read_scope():
                            linked = self.linked_list_item(address, key, pasted=pasted)
                        snapshot = cache.for_card(key, linked=linked)
                    else:
                        snapshot = cache.for_card(key)
                    if not snapshot.version:
                        return read(snapshot)
                except MissingListReview:
                    raise
                except (OSError, ValueError, LookupError, update_registration.RegistrationFailure):
                    pass
        _ = self.ready_review_cache(body=body)
        return read(published())

    def review_attachment(self, route: SplitResult) -> BinaryIO | None:
        """Serve an image named by a saved record."""
        server = cast(ReviewLinksServer, self.server)
        if self.tailscale_refusal() or not self.same_origin():
            self.html_response(403, change_page.document("<p>Access to this attachment is forbidden.</p>", "Review attachment"))
            return None
        fields = parse_qs(route.query, keep_blank_values=True)
        try:
            if (route.path == review_page.ATTACHMENT_PATH and fields.keys() in ({"key"}, {"key", "id"})
                    and all(len(values) == 1 for values in fields.values())
                    and self.may_open_document()
                    and (url := self.ready_review_cache(body=True).retained().saved_item_url(fields["key"][0]))):
                if self.is_document_navigation():
                    self.redirect(url)
                else:
                    # A frame displays the image. Its image request does not accept HTML.
                    image = f'<img src="{html.escape(self.path, quote=True)}" alt="Review attachment">'
                    self.html_response(200, with_saved_link(change_page.document(image, "Review attachment"), url))
                return None
            if (set(fields) - {"list-copy"} != {"key", "id"}
                    or any(len(values) != 1 for values in fields.values())):
                raise ValueError("Invalid attachment query.")
            key = fields["key"][0]

            def attachment(snapshot: review_page.ReviewSnapshot
                           ) -> tuple[new_item_dialog.ReviewSubmission, new_item_dialog.ImageReference]:
                if "list-copy" in fields:
                    copy = fields["list-copy"][0]
                    if not re.fullmatch(r"[0-9a-f]{20}", copy):
                        raise ValueError("Invalid Review copy.")
                    item = snapshot.resolve_list_link(
                        server.root, review_page.ListReviewLink(key, review_page.ListReviewCopy(copy)))
                else:
                    item = snapshot.records.get(key)
                    if (item is None and key.startswith(("investigation/", "question/", "proposal/"))
                            and re.fullmatch(r"[0-9a-f]{12}", fields["id"][0])):
                        item = review_page.completed_item(server.review_cache.root, key, snapshot.members,
                                                          legacy="", copies=snapshot.completed_copies)
                    if item is None:
                        raise FileNotFoundError()
                image_id = fields["id"][0]
                origin = review_items.submission_origin(item)
                # A List refresh can update the file stamp and keep an older Question.
                if ("list-copy" not in fields and route.path == review_page.SAVED_ATTACHMENT_PATH
                        and key.startswith("question/") and re.fullmatch(r"[0-9a-f]{12}", image_id)
                        and isinstance(origin, new_item_dialog.ReviewSubmission)
                        and not any(image.id == image_id for image in origin.images)):
                    current = review_items.read_current(server.review_cache.root, item, snapshot.members,
                                                        include_filed=True)
                    origin = review_items.submission_origin(current)
                if not isinstance(origin, new_item_dialog.ReviewSubmission):
                    raise FileNotFoundError()
                image = next((image for image in origin.images if image.id == image_id), None)
                if image is None:
                    raise FileNotFoundError()
                return origin, image

            origin, image = self.read_card(key, attachment, request=CardRequest.ATTACHMENT)
            folder = review_submissions.image_folder(origin)
            path = folder / image.id / image.file
            media = ATTACHMENT_MEDIA[image.file]
            if path.resolve() != path:
                raise FileNotFoundError()
            limit = new_item_dialog.read_stored_image_byte_limit()
            with path.open("rb") as stream:
                content = stream.read(limit + 1)
            if not 0 < len(content) <= limit:
                raise FileNotFoundError()
        except review_page.ReviewStarting:
            self.review_starting()
            return None
        except (LookupError, OSError, ValueError):
            self.html_response(404, change_page.document("<p>This attachment is not available.</p>", "Review attachment"))
            return None
        return self.attachment_response(content, media)

    def ready_review_cache(self, *, body: bool) -> review_page.ReviewSnapshotCache:
        """Let a page read repeat while the first Review build runs. A document waits for the build."""
        cache = cast(ReviewLinksServer, self.server).review_cache
        if body and not self.may_open_document() and self.headers.get("Sec-Fetch-Dest") != "iframe":
            cache.await_first_build()
        return cache

    def review_starting(self) -> None:
        self.json_response(503, {"code": "starting"})

    def studio_card_document(self, query: str) -> None:
        """Read the card or inline question for a Studio item."""
        fields = parse_qs(query, keep_blank_values=True)
        if fields.keys() == {"stored-question"} and len(fields["stored-question"]) == 1:
            cast(ReviewLinksServer, self.server).studio_cache.readers.read_studio()
            key = fields["stored-question"][0]
            started = time.monotonic()

            def stored(snapshot: review_page.ReviewSnapshot) -> tuple[bytes, str]:
                if moved_saves.stored_efficiency(key):
                    records = snapshot.completed_copies or review_items.records_by_key(
                        review_link.review_root(), key, snapshot.members)
                    question = next((item for item in records if item.state == review_items.ReviewState.DONE), None)
                else:
                    question = snapshot.stored_question(key)
                if question is None:
                    raise LookupError(key)
                return snapshot.render_list_history(question, review_page.list_review_copy(question)), snapshot.version

            try:
                body, version = self.read_card(key, stored)
            except review_page.ReviewStarting:
                self.review_starting()
            except LookupError:
                self.send_detail(key, b"Question unavailable.", started, status=404)
            except (OSError, ValueError):
                self.send_detail(key, b"Question unavailable.", started, status=503)
            else:
                self.send_detail(key, body, started, version=version)
            return
        if (fields.keys() not in ({"body"}, {"body", "item"}, {"body", "item-kind"},
                                 {"body", "list-copy"}, {"body", "list-item"}, {"body", "list-copy", "list-item"})
                or any(len(values) != 1 for values in fields.values())
                or fields.get("item-kind", ["id"]) != ["id"]):
            self.send_detail(list_page.STUDIO_CARD_PATH, b"Open the card from Studio.", time.monotonic(), status=400)
            return
        self.write_studio_card(fields["body"][0], item=fields["item"][0] if "item" in fields else None,
                               allow_shown_id="item-kind" in fields,
                               list_copy=fields["list-copy"][0] if "list-copy" in fields else None,
                               list_item=fields["list-item"][0] if "list-item" in fields else None)

    def write_studio_card(self, key: str, *, item: str | None, legacy: bool = False,
                          allow_shown_id: bool = False, list_copy: str | None = None,
                          list_item: str | None = None) -> None:
        """Build the card before sending its response."""
        server = cast(ReviewLinksServer, self.server)
        server.studio_cache.readers.read_studio()
        started = time.monotonic()
        version = ""
        status = 200
        media = "text/html; charset=utf-8"
        saved_link = ""
        direct = item is None and list_copy is None and list_item is None

        def render(snapshot: review_page.ReviewSnapshot) -> tuple[bytes, str]:
            nonlocal saved_link
            if direct and self.may_open_document():
                saved_link = snapshot.saved_item_url(key)
                if saved_link and self.is_document_navigation():
                    raise review_page.OpenStudioReport(saved_link)
            with server.list_store_access() if item is not None or (list_copy is not None and list_item) else nullcontext():
                if item is not None:
                    return server.review_cache.studio_inline_body(snapshot, key, item)
                selection: review_page.LinkedCardSelection = review_page.ListReviewCopySelection.BY_KEY
                if list_copy is not None:
                    if not re.fullmatch(r"[0-9a-f]{20}", list_copy):
                        raise LookupError("Invalid Review copy.")
                    selection = review_page.ListReviewCopy(list_copy)
                elif list_item is not None:
                    selection = self.list_review_selection(server, snapshot, list_item, key)
                elif allow_shown_id and not snapshot.version and key not in snapshot.records:
                    # Only the full index can rule out a second card with the same displayed number.
                    raise LookupError(key)
                card = snapshot.linked_card(server.review_cache.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION,
                                            allow_shown_id=allow_shown_id, selection=selection,
                                            list_item=list_item or "", surface=review_page.CardSurface.STUDIO_LINKED)
                return card, snapshot.version

        try:
            body, version = self.read_card(key, render, saved_link=direct, address=list_item or item or "",
                                           pasted=list_item is not None and list_copy is None)
        except review_page.ReviewStarting:
            self.review_starting()
            return
        except review_page.OpenStudioReport as target:
            self.redirect(target.url)
            return
        except LookupError as error:
            status = 404
            if legacy:
                body = html.escape(str(error)).encode()
            else:
                version = ""
                body = change_page.document(page_frame.action_failure("review-card-failure", str(error)), "Review card")
        except (OSError, ValueError) as error:
            status = 503
            version = ""
            self.log_error("Studio card build failed for %s: %s", key, error)
            if legacy:
                body = change_page.document("<p>The Review page is not available.</p>")
            else:
                body = json.dumps({"reason": "The card is not available."}).encode()
                media = "application/json; charset=utf-8"
        if media.startswith("text/html"):
            body = with_saved_link(body, saved_link)
        self.send_detail(key, body, started, version=version, status=status, content_type=media)

    def list_document(self, path: str, query: str, request_started: float) -> None:
        """Serve the Studio document and the List read routes."""
        server = cast(ReviewLinksServer, self.server)
        if query in (list_page.COUNTS_QUERY, list_page.COUNTS_AND_LINKS_QUERY, list_page.LINKS_QUERY,
                     list_page.CLOSED_REVIEWS_QUERY):
            if query != list_page.COUNTS_QUERY:
                server.studio_cache.readers.read_studio()
            self.list_counts(query, request_started)
            return
        server.studio_cache.readers.read_studio()
        if query == list_page.CLOSED_ROWS_QUERY:
            self.list_closed_rows()
            return
        if query == list_page.ROW_SEARCH_QUERY:
            started = time.monotonic()
            try:
                with server.list_store_access(), server.staff_read_scope():
                    content = json.dumps(list_page.read_search_words()).encode()
            except (OSError, ValueError) as error:
                self.log_error("Studio search words: %s", error)
                self.send_detail(self.path, b"{}", started, status=503, content_type="application/json")
            else:
                self.send_detail(self.path, content, started, content_type="application/json")
            return
        fields = parse_qs(query)
        if "change-card" in fields:
            started = time.monotonic()
            keys = fields["change-card"]
            key = keys[0]
            status = 200
            media = "text/html; charset=utf-8"
            try:
                if len(keys) != 1:
                    raise ValueError("Open one linked change.")
                (item,) = fields.get("item", [])
                with server.list_store_access(), server.staff_read_scope():
                    card = list_page.linked_change_card(server.root, item, key)
                content = card.encode()
            except (review_items.ReviewRecordChanged, ValueError):
                status = 404
                content = b"The change is unavailable."
            except OSError as error:
                self.log_error("Studio change build failed for %s: %s", key, error)
                status = 503
                media = "application/json; charset=utf-8"
                content = json.dumps({"reason": "The change cannot be read. Try again."}).encode()
            self.send_detail(key, content, started, status=status, content_type=media)
            return
        if "item-state" in fields:
            self.list_action_state(fields)
            return
        if path == studio_page.PAGE_PATH and studio_page.CHART_QUERY in fields:
            self.org_chart_document(fields)
            return
        if path == list_page.PAGE_PATH:
            self.redirect(studio_page.PAGE_PATH + (f"?{query}" if query else ""))
            return
        if "tag-fields" in fields:
            self.list_tag_fields(fields)
            return
        delivery = server.item_delivery_pending(fields.get('delivery', [''])[0])
        if fields.get("detail") == ["1"]:
            self.studio_item_detail(fields.get("item", [""])[0], delivery, request_started,
                                    copy=fields.get("copy") == ["1"])
            return
        # Read the presses before the page. A press that ends between the two reads stays hidden until the next read.
        waiting = waiting_presses.read(server.send_holds, LIST_ACTION_PATHS)
        try:
            with server.list_store_access(), server.staff_read_scope():
                if "report" in fields:
                    view = (review_page.StudioReportView.LINKED_CARD
                            if fields.get("view") == [review_page.StudioReportView.LINKED_CARD.value]
                            else review_page.StudioReportView.PAGE)
                    try:
                        key = fields["report"][0]
                        report = self.read_card(key, lambda snapshot: snapshot.studio_report(server.root, key, view=view),
                                                saved_link=view is review_page.StudioReportView.PAGE,
                                                body=view is review_page.StudioReportView.LINKED_CARD)
                    except review_page.OpenStudioReport as target:
                        self.redirect(target.url)
                    except LookupError:
                        self.send_error(404)
                    else:
                        self.html_response(200, owned_document(report, "studio")
                                           if view is review_page.StudioReportView.PAGE else report)
                    return
                if server.mode is not ServerMode.LIVE:
                    page = server.studio_document(query)
                else:
                    page = self.studio_kept_page(query, fields, request_started)
        except review_page.ReviewStarting:
            self.review_starting()
            return
        except (OSError, ValueError, studio_cache.StudioClosed) as error:
            print(f"review-links studio: {error}", file=sys.stderr)
            self.html_response(503, change_page.document(f"<p>{studio_page.TITLE} page is not available.</p>"))
            return
        seen = self.studio_delivered_seen()
        if isinstance(page, studio_cache.PendingRefresh):
            self.pending_refresh(page, self.studio_refresh_headers(delivery, seen, waiting))
        elif isinstance(page, studio_cache.StudioPage | studio_cache.OldStudioPage):
            self.studio_response(page, delivery, request_started, conditional="delivery" not in fields, seen=seen,
                                 waiting=waiting)
        else:
            self.html_response(200, self.with_page_state(self.studio_picture_deletes(page), seen, waiting),
                               delivery_pending=delivery)

    def pending_refresh(self, page: studio_cache.PendingRefresh, headers: Mapping[str, str] | None = None) -> None:
        """Ask the browser to continue the same read with another request."""
        self.send_response(202)
        self.send_header("X-Studio-Refresh", page.header)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()

    @staticmethod
    def refresh_deadline(request_started: float) -> float:
        """Answer at half of the browser's request limit."""
        return request_started + conf.read("review_links").whole("page_request_timeout_seconds") / 2

    def studio_kept_page(self, query: str, fields: dict[str, list[str]], request_started: float
                         ) -> studio_cache.StudioPage | studio_cache.OldStudioPage | studio_cache.PendingRefresh:
        """Limit the wait only for a browser that sends X-Studio-Refresh, because only it can continue a 202."""
        cache = cast(ReviewLinksServer, self.server).studio_cache
        if ("X-Studio-Rows" in self.headers
                and (shown := cache.kept_version(self.headers.get("If-Match", ""))) is not None):
            return shown
        load = self.is_page_load() and "delivery" not in fields
        if (not load and "X-Studio-Refresh" in self.headers and "X-Studio-Rows" not in self.headers
                and fields.keys() <= {"delivery"}):
            return cache.refresh(query, request_started, self.refresh_deadline(request_started),
                                 self.headers["X-Studio-Refresh"])
        if not (fields.keys() <= {"item", "reveal"} and len(fields.get("item", ())) == 1):
            return cache.load(query) if load else cache.read(query)
        # The browser opens a visible item. Hidden rows and deferred imports need their own render.
        item = fields["item"][0]
        if load:
            loaded = cache.load(studio_cache.START_QUERY)
            if (loaded.page if isinstance(loaded, studio_cache.OldStudioPage) else loaded).shows_item(item):
                return loaded
        page = cache.read(studio_cache.START_QUERY)
        return page if page.shows_item(item) else cache.read(query)

    def studio_picture_deletes(self, content: bytes) -> bytes:
        """Include the active picture holds at the time the server sends the page."""
        server = cast(ReviewLinksServer, self.server)
        deletes = server.send_holds.picture_deletes()
        if not deletes or self.tailscale_refusal() or not self.same_origin():
            return content
        state = html.escape(json.dumps(deletes), quote=True)
        return content.replace(b'<div data-list ', f'<div data-list data-picture-deletes="{state}" '.encode(), 1)

    def studio_timing(self, headers: dict[str, str], request_started: float) -> bytes:
        """Send the request time and build history without changing a cached body."""
        cache = cast(ReviewLinksServer, self.server).studio_cache
        median, count = cache.render_history()
        elapsed = time.monotonic() - request_started
        headers[studio_page.RENDER_HEADER] = f"{elapsed:.6f},{median:.6f},{count}"
        return (f'data-render-seconds="{elapsed:.6f}" data-render-median="{median:.6f}" '
                f'data-render-count="{count}"').encode()

    @staticmethod
    def studio_refresh_headers(delivery: bool, seen: str, waiting: tuple[waiting_presses.WaitingPress, ...]
                               ) -> dict[str, str]:
        headers = {"X-Item-Delivery-Pending": str(delivery).lower(), waiting_presses.HEADER: waiting_presses.text(waiting)}
        if seen:
            headers[list_page.DELIVERED_SEEN_HEADER] = seen
        return headers

    def studio_response(self, shown: studio_cache.StudioPage | studio_cache.OldStudioPage, delivery: bool,
                        request_started: float, *, conditional: bool, seen: str,
                        waiting: tuple[waiting_presses.WaitingPress, ...]) -> None:
        """Send the Studio page, its changes, or an empty confirmation."""
        page = shown.page if isinstance(shown, studio_cache.OldStudioPage) else shown
        headers = self.studio_refresh_headers(delivery, seen, waiting)
        headers["ETag"] = page.etag
        if (requested := self.headers.get("X-Studio-Rows")) is not None:
            if not requested.strip() or requested.count(",") >= record_table.MAX_WINDOW_ROWS:
                self.send_error(400)
                return
            if self.headers.get("If-Match") != page.etag or not isinstance(page.screen, studio_cache.StudioScreen):
                self.send_error(412)
                return
            spans = page.screen.deferred
            try:
                indices = [int(value) for value in requested.split(",")]
                if len(set(indices)) != len(indices) or min(indices) < 0 or max(indices) >= len(spans):
                    raise ValueError
            except ValueError:
                self.send_error(400)
                return
            rows = b"".join(page.body[start:end] for start, end in (spans[i] for i in indices))
            self.send_encoded_response(200, rows, "text/html; charset=utf-8", headers, b"")
            return
        if conditional and self.static_file_unchanged(page.etag.removeprefix("W/")):
            _ = self.studio_timing(headers, request_started)
            self.send_response(304)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Accept-Encoding")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            return
        if (conditional and self.headers.get(studio_page.DELTA_HEADER) == "1"
                and (base := self.headers.get("If-None-Match"))
                and isinstance(delta := cast(ReviewLinksServer, self.server).studio_cache.prepared_delta(page, base),
                               studio_cache.StudioDelta)):
            _ = self.studio_timing(headers, request_started)
            self.send_encoded_response(200, delta.body, studio_page.DELTA_MEDIA, headers, delta.gzip_body)
            return
        body = page.body
        if self.is_page_load() and isinstance(page.screen, studio_cache.StudioScreen):
            body = page.screen.document(body)
        content = self.studio_picture_deletes(body)
        # A page refresh reads the keys from the header, so only a navigation compresses the page again.
        if self.is_page_load():
            if isinstance(shown, studio_cache.OldStudioPage):
                # The page reads the new version at once.
                content = content.replace(b"data-page-facts ", b"data-page-facts data-studio-old ", 1)
            content = self.with_page_state(content, seen, waiting)
            content = re.sub(rb'data-render-seconds="[^"]*"', self.studio_timing(headers, request_started), content, count=1)
        else:
            _ = self.studio_timing(headers, request_started)
        prepared = page.gzip_body if content is page.body else b""
        self.encoded_response(200, content, "text/html; charset=utf-8", headers, prepared, apply_theme=False)

    def org_chart_document(self, fields: dict[str, list[str]]) -> None:
        """Serve the org chart of the Studio and the queue of the open person (List 1103)."""
        if self.tailscale_refusal() or not self.same_origin():
            self.send_error(403)
            return
        server = cast(ReviewLinksServer, self.server)
        started = time.monotonic()
        try:
            with server.list_store_access(), server.staff_read_scope():
                body = org_chart.fragment(server.root, fields.get(studio_page.PERSON_QUERY, [""])[0])
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The org chart cannot be read. Try again.", error)
            return
        self.send_detail("org-chart", body.encode(), started)

    def pause_action_start(self, query: str) -> None:
        server = cast(ReviewLinksServer, self.server)
        if (server.mode is not ServerMode.LIVE or self.tailscale_refusal()
                or not self.same_origin(required=True) or not builds_operator(self.client_address)):
            self.json_response(403, {"reason": "The pause action requires the console operator."})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (query or self.headers.get_content_type() != "application/json" or len(lengths) != 1
                    or not 0 < (length := int(lengths[0])) <= 4096):
                raise ValueError("Send one pause action as JSON.")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("The pause request is incomplete.")
            request = pause_actions.Request.read(cast(object, json.loads(raw)))
            key = self.hold_request_id()
            if send_hold.valid_hold_id(key):
                held = server.send_holds.hold(pause_actions.PATH, dict(self.headers.items()), raw, 0,
                                              request_id=key, immediate=True)
                self.json_response(202, held, hold=send_hold.HoldHeader.HELD)
                return
            identity = server.pause_actions.start(request)
        except send_hold.StoreError:
            self.hold_admission_refusal(pause_actions.PATH, 503, "The server could not record the hold.")
        except pause_actions.PauseBusy as error:
            self.json_response(409, {"reason": str(error)})
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
        except (OSError, RuntimeError) as error:
            self.log_error("Pause action: %s", error)
            self.json_response(503, {"reason": "The agents command could not start. Try again."})
        else:
            self.json_response(202, {"id": identity})

    def pause_action_status(self, query: str) -> None:
        if self.tailscale_refusal() or not self.same_origin():
            self.send_error(403)
            return
        server = cast(ReviewLinksServer, self.server)
        fields = parse_qs(query)
        if fields.keys() != {"id"} or len(fields["id"]) != 1:
            self.send_error(400)
            return
        result = server.pause_actions.status(fields["id"][0])
        if result is None:
            self.json_response(404, {"reason": "The pause action is unavailable."})
            return
        if result["state"] != "running":
            server.reset_accounts_cache()
            server.clear_staff_snapshot()
        self.json_response(200, dict(result))

    def keep_action(self, fields: dict[str, list[str]], reason: str, attempt: str = "",
                    review_hold: str | ReviewHoldAbsent = ReviewHoldAbsent.DIRECT_SAVE, *, status: int = 200) -> None:
        server = cast(ReviewLinksServer, self.server)
        request = self.save_request_id()
        if not send_hold.valid_hold_id(request):
            self.json_response(409, {"reason": reason})
            return
        try:
            received = datetime.fromtimestamp(server.send_holds.received(request), UTC)
            with server.list_store_access():
                action = unapplied_saves.button_name(urlsplit(self.path).path, fields)
                note = unapplied_saves.keep(server.store_folder, fields, request, action, reason, received)
                server.send_unapplied(note)
                if note.row:
                    server.review_cache.invalidate()
            server.review_attempts.finish(attempt, SavedReviewAttempt(bool(note.words.strip()), review_hold))
        except (OSError, ValueError, KeyError) as error:
            print(f"review-links pending feedback {request}: {error}", file=sys.stderr)
            self.json_response(503, {"pending": True})
            return
        if note.row:
            # The card loads again at the reply, before the next Review build ends.
            self.publish_review_delivery(server, note.row)
        self.json_response(status, note.reply())

    def save_queue_action(self, server: ReviewLinksServer, body: str, *, token_checked: bool) -> None:
        """Save a queue action of the org chart view. A fixture saves to its own copy and sends nothing."""
        try:
            with server.list_store_access():
                delivery = org_chart.save(server.root, body, token_checked=token_checked)
        except the_list.ActionChanged as error:
            fields = parse_qs(body, keep_blank_values=True)
            self.keep_action(fields, str(error))
            return
        except conf.Unusable:
            self.json_response(503, {"pending": True})
            return
        except ValueError as error:
            if not self.keep_unproved(error):
                self.browser_failure(400, str(error), error)
            return
        except OSError as error:
            self.browser_failure(503, "The queue could not be saved. Try again.", error)
            return
        if server.mode is ServerMode.LIST_FIXTURE or isinstance(delivery, change_page.NoMessageDelivery):
            self.json_response(200, {"state": "saved", "delivery_pending": False})
            return
        with server.item_delivery(True) as check:
            try:
                self.json_response(200, {"state": "saved", "delivery_pending": True, "delivery": check})
            finally:
                try:
                    list_page.deliver(delivery)
                except OSError as error:
                    print(f"review-links queue start message: {error}", file=sys.stderr)

    @staticmethod
    def linked_list_item(address: str, key: str, *, pasted: bool) -> list_records.ScannedListRow:
        """Only a pasted link can prove that the requested review is absent."""
        owner, _, identity = address.partition('/')
        message = 'This item is not in the current snapshot.'
        if not owner or not identity:
            raise LookupError(message)
        keeper = staff.StaffId(owner)
        try:
            item = list_records.load(keeper, identity)
        except (FileNotFoundError, list_records.ListError) as error:
            if pasted:
                try:
                    exists = record_store.saved_path_exists(list_records.item_store(keeper).path(identity))
                except (OSError, ValueError):
                    raise LookupError(message) from error
                if not exists:
                    raise MissingListReview(message) from error
            raise LookupError(message) from error
        if pasted and key not in review_page.review_detail_keys(item):
            raise MissingListReview(message)
        return list_records.ScannedListRow(keeper, item)

    @staticmethod
    def list_review_selection(server: ReviewLinksServer, snapshot: review_page.ReviewSnapshot,
                              address: str, key: str) -> review_items.ReviewItem:
        """Resolve a pasted Review key for its List item."""
        with server.list_store_access(), server.staff_read_scope():
            row = ReviewLinksHandler.linked_list_item(address, key, pasted=True)
            if review_items.change_key(key):
                change = review_page.read_linked_changes(server.root, {key}, staff.snapshot(), zone=user_zone()).get(key)
                if change is not None and review_actions.linked_change_target(row.keeper, row.item, change) is not None:
                    return change
            return snapshot.list_review_at(server.root, address, key)

    def studio_item_detail(self, key: str, delivery: bool, request_started: float, *, copy: bool) -> None:
        """Serve the details of one Studio item. A page that asks for a copy gets the last detail with no wait."""
        if self.tailscale_refusal() or not self.same_origin():
            self.send_error(403)
            return
        server = cast(ReviewLinksServer, self.server)
        keeper_id, _, identity = key.partition("/")
        if not keeper_id or not identity:
            self.send_error(404)
            return
        # Only a browser that sends the header can continue a 202.
        continuation = self.headers.get("X-Studio-Refresh")
        deadline = math.inf if continuation is None else self.refresh_deadline(request_started)
        headers: dict[str, str] = {}
        steps: item_details.DetailSteps | None = None
        try:
            detail = server.kept_item_detail(key) if copy else None
            if detail is not None:
                headers["X-Detail-Copy"] = "1"
                source = item_details.DetailSource.KEPT_COPY
            else:
                detail = server.item_details.read(key, request_started, deadline, continuation or "")
                source = (item_details.DetailSource.STILL_READING if isinstance(detail, studio_cache.PendingRefresh)
                          else item_details.DetailSource.DISK if isinstance(detail, item_details.MissingItem)
                          else detail.source)
                steps = detail.steps if isinstance(detail, item_details.ItemDetail) else None
        except (OSError, ValueError, studio_cache.StudioClosed) as error:
            self.log_error("Studio detail build failed for %s: %s", key, error)
            content = change_page.document(f"<p>{studio_page.TITLE} page is not available.</p>")
            self.send_detail(key, content, request_started, status=503)
            return
        item_details.report_slow(key, request_started, source, steps)
        if isinstance(detail, studio_cache.PendingRefresh):
            self.pending_refresh(detail)
        elif isinstance(detail, item_details.MissingItem):
            self.send_error(404)
        else:
            headers["X-Detail-Revision"] = detail.revision()
            self.send_detail(key, detail.body(), request_started, delivery_pending=delivery, headers=headers)

    def studio_avatar(self, relative: str) -> BinaryIO | None:
        """Serve one Studio picture from the avatar root."""
        if self.tailscale_refusal() or not self.same_origin():
            self.send_error(403)
            return None
        try:
            content = studio_page.avatar(relative)
        except (OSError, ValueError):
            self.send_error(404)
            return None
        return self.attachment_response(content, "image/webp", cache="max-age=86400")

    def attachment_response(self, content: bytes, media: str, *, cache: str = "no-store") -> BinaryIO:
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        return BytesIO(content)

    def signed_review_save(self, fields: dict[str, list[str]]) -> bool:
        server = cast(ReviewLinksServer, self.server)
        key, token = (fields[field][0] for field in ('row', 'token'))
        try:
            browser = change_page.ReviewBrowser(*change_browser.browser_manifest(
                server.review_cache.root / change_page.CONSOLE_FOLDER))
        except FileNotFoundError:
            return False
        return token.isascii() and secrets.compare_digest(token, change_browser.row_token(browser, key))

    def review_save_page(self) -> review_save_bug.SavePage:
        source = urlsplit(self.path).path
        if source == review_page.SAVE_FAILURE_PATH:
            try:
                source = urlsplit(self.headers.get("Referer", "")).path
            except ValueError:
                source = ""
        if source in LIST_ACTION_PATHS or source == list_page.STUDIO_CARD_PATH:
            return review_save_bug.SavePage.STUDIO
        return review_save_bug.SavePage.REVIEW

    def review_failure_fields(self, reason: str, key: str | list_page.ListActionRequest,
                              attempt: str, *, action: str = "") -> dict[str, object]:
        """Record an authenticated failure and name the current duty holder."""
        result: dict[str, object] = {}
        try:
            if isinstance(key, list_page.ListActionRequest):
                page, card = review_save_bug.SavePage.STUDIO, f"{key.keeper}/{key.identity}"
            else:
                page, card = self.review_save_page(), key
            if (notice := review_save_bug.save_failed(page, card, reason, attempt, action=action)) is not None:
                result.update(notice)
        except (OSError, ValueError, RuntimeError):
            result['alert_pending'] = True
            print("review-links could not record the save fault.", file=sys.stderr)
        return result

    def page_save_report_post(self, query: str) -> None:
        """Send a failed or a later good save on a console page to the save-faults duty (List 587)."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Report the save from the console page."})
            return
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use the page save report.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                raise ValueError("Invalid page save report size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            if fields.keys() != {"page", "outcome", "reason", "attempt"} or any(len(values) != 1 for values in fields.values()):
                raise ValueError("Use the page save report.")
            page = review_save_bug.SavePage(fields["page"][0])
            outcome, reason, attempt = (fields[name][0] for name in ("outcome", "reason", "attempt"))
            if (page in review_save_bug.CARD_PAGES or outcome not in ("failed", "saved")
                    or not re.fullmatch(r"[0-9a-f]{32}", attempt) or (outcome == "failed") != bool(reason.strip())):
                raise ValueError("Use the page save report.")
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
            return
        if outcome == "saved":
            self.clear_review_save_fault(page)
            self.json_response(200, {})
            return
        try:
            notice = review_save_bug.save_failed(page, "", reason, attempt)
        except (OSError, ValueError, RuntimeError) as error:
            self.browser_failure(503, "The fault report was not recorded.", error)
            return
        self.json_response(200, dict(notice) if notice is not None else {})

    @staticmethod
    def clear_review_save_fault(page: review_save_bug.SavePage) -> None:
        try:
            review_save_bug.save_succeeded(page)
        except (OSError, ValueError, RuntimeError):
            print("review-links could not clear the save fault.", file=sys.stderr)

    def review_attempt_fields(self, query: str, extra: frozenset[str], *,
                              allow_list_form: bool = False) -> dict[str, list[str]]:
        lengths = self.headers.get_all('Content-Length', [])
        if (query or self.headers.get_content_type() != 'application/x-www-form-urlencoded'
                or self.headers.get('Transfer-Encoding') or len(lengths) != 1
                or not re.fullmatch(r'[0-9]{1,10}', lengths[0]) or not int(lengths[0])):
            raise ValueError('Invalid Review attempt form.')
        size = int(lengths[0])
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError('Incomplete Review attempt form.')
        fields = parse_qs(body.decode('utf-8'), keep_blank_values=True, strict_parsing=True)
        list_form: set[str] = {'keeper', 'id', 'request'} if allow_list_form and 'keeper' in fields else set()
        if (fields.keys() != {'row', 'token', 'failure_attempt'} | extra | list_form
                or any(len(values) != 1 for values in fields.values())
                or not re.fullmatch(r'[0-9a-f]{32}', fields['failure_attempt'][0])):
            raise ValueError('Invalid Review attempt form.')
        return fields

    def review_failure_post(self, query: str) -> None:
        """Receive a failed save or a delivery failure from the console."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Report the save from Review."})
            return
        try:
            fields = self.review_attempt_fields(query, frozenset(('feedback', 'reason')), allow_list_form=True)
            if not fields['reason'][0].strip():
                raise ValueError('Invalid Review save report.')
        except ValueError:
            self.json_response(400, {"reason": "Use the Review save report."})
            return
        server = cast(ReviewLinksServer, self.server)
        attempt = fields['failure_attempt'][0]
        key, words = (fields[field][0] for field in ('row', 'feedback'))
        try:
            source: str | list_page.ListActionRequest = key
            if 'keeper' in fields:
                source = list_page.ListActionRequest.read(server.root, fields)
                if key != f"{source.keeper}/{source.identity}":
                    raise ValueError("The report names a different List item.")
            elif not self.signed_review_save(fields):
                raise ValueError("The Review token does not match the card.")
        except ValueError:
            page = "Studio" if 'keeper' in fields else "Review"
            self.json_response(403, {"reason": f"Report the save from {page}."})
            return
        except OSError as error:
            self.browser_failure(503, "The save outcome is unavailable.", error)
            return
        try:
            outcome = server.review_attempts.outcome(attempt, server.delivery_status)
            if isinstance(source, list_page.ListActionRequest):
                if outcome is ReviewSaveAttemptState.REPLAY_INTERRUPTED:
                    outcome = (SavedReviewAttempt(True) if self.list_mark_read_saved(server, source, words)
                               else ReviewSaveAttemptState.MISSING)
                    server.review_attempts.finish(attempt, outcome)
                elif outcome in (ReviewSaveAttemptState.PENDING, ReviewSaveAttemptState.UNKNOWN,
                                 ReviewSaveAttemptState.MISSING) and self.list_mark_read_saved(server, source, words):
                    outcome = SavedReviewAttempt(True)
            elif (outcome is ReviewSaveAttemptState.PENDING
                  and isinstance(interrupted := server.review_attempts.interrupted(attempt), InterruptedReviewSave)
                  and isinstance(saved := self.recover_review(server, key, words, interrupted, attempt), SavedReviewAttempt)):
                outcome = saved
                server.review_attempts.finish(attempt, outcome)
        except (OSError, ValueError) as error:
            print(f"review-links Review save outcome: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The save outcome is unavailable."})
            return
        match outcome:
            case SavedReviewAttempt():
                result = {"outcome": "saved", **outcome.reply_fields()}
                if (isinstance(target := outcome.response_delivery, ResponseFeedbackDeliveryTarget)
                        and target.card_key != key):
                    self.json_response(404, {"reason": "The saved Response delivery is unavailable."})
                    return
                if not outcome.pending_response() and isinstance(failure := outcome.delivery_outcome, ReviewDeliveryFailure):
                    result.update(self.review_failure_fields(failure.message, source, failure.failure_attempt))
                self.json_response(200, result)
            case RefusedReviewSave(reason=reason, attempt=refused_attempt):
                self.json_response(200, {"outcome": "refused", "reason": reason, **self.review_failure_fields(
                    reason, source, refused_attempt)})
            case ReviewSaveAttemptState.MISSING:
                self.json_response(200, {"outcome": outcome, "reason": fields['reason'][0], **self.review_failure_fields(
                    fields['reason'][0], source, attempt)})
            case ReviewSaveAttemptState.PENDING:
                self.json_response(202, {"outcome": outcome})
            case ReviewSaveAttemptState.REPLAY_INTERRUPTED:
                self.json_response(202, {"outcome": ReviewSaveAttemptState.UNKNOWN})
            case ReviewSaveAttemptState():
                self.json_response(202 if outcome is ReviewSaveAttemptState.UNKNOWN else 200, {"outcome": outcome})

    def recover_review(self, server: ReviewLinksServer, key: str, words: str,
                       interrupted: InterruptedReviewSave, attempt: str
                       ) -> SavedReviewAttempt | Literal[ReviewSaveAttemptState.PENDING]:
        if not review_items.moved_change(key):
            if self.review_save_logged(server, key, words, interrupted.since):
                return SavedReviewAttempt(bool(words.strip()), interrupted.hold_id)
            return ReviewSaveAttemptState.PENDING
        request = (interrupted.hold_id if isinstance(interrupted.hold_id, str)
                   else server.review_attempts.original_request(attempt))
        decide = cast(Callable[[Path, str, dict[str, str], str, str, str, float], moved_saves.Decision],
                      import_module("scripts.review_links.save_receipts").decide)
        result = decide(server.review_cache.root, review_page.PAGE_PATH, {"feedback": words}, key, request, attempt, 0)
        if isinstance(result.receipt, send_hold.Done):
            return SavedReviewAttempt(bool(words.strip()), interrupted.hold_id,
                                      studio_url=str(result.receipt.response.get("studio_url", "")))
        return ReviewSaveAttemptState.PENDING

    @staticmethod
    def review_save_logged(server: ReviewLinksServer, key: str, words: str, since: datetime) -> bool:
        """Recover confirmation from the item's log if the attempt has no result."""
        wanted = ' '.join(words.split())
        if not wanted:
            # Words are the only sign of this save in the log. An action with no words stays pending.
            return False
        members = staff.snapshot()
        records = review_items.records_by_key(server.root, key, members)
        item = review_page.pick_list_review(records, members)
        return item is not None and any(event.who == 'nate' and event.time >= since and wanted in ' '.join(event.words.split())
                                        for event in item.log)

    @staticmethod
    def list_mark_read_saved(server: ReviewLinksServer, address: list_page.ListActionRequest, words: str) -> bool:
        """Recover confirmation from the List item if the attempt has no result."""
        with server.list_store_access():
            if not record_store.saved_path_exists(list_records.folder(address.keeper) / f"{address.identity}.md"):
                return False
            item = list_records.load(address.keeper, address.identity)
            return the_list.has_mark_read_receipt(item, address.request, new_item_dialog.optional_feedback(words))

    def retry_review_delivery(self, server: ReviewLinksServer, attempt: str, receipt: SavedReviewAttempt,
                              target: ResponseFeedbackDeliveryTarget, delivery_id: str) -> ReviewSaveOutcome:
        if receipt.delivery_outcome is ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE:
            return receipt
        running = ReviewDeliveryInProgress(receipt.delivery_outcome.failure_attempt, receipt.last_failure())
        try:
            server.review_attempts.prepare_delivery(attempt, replace(receipt, delivery_outcome=running))
            claimed = target.claim(server.delivery_status, delivery_id)
        except (OSError, ValueError) as error:
            print(f"review-links Review delivery retry: {error}", file=sys.stderr)
            reason = str(error) if isinstance(error, ValueError) else "The saved delivery could not retry."
            failed = replace(receipt, delivery_outcome=ReviewDeliveryFailure(reason, running.failure_attempt))
            server.review_attempts.record_delivery(attempt, failed)
            return failed
        if claimed is ReviewSaveAttemptState.PENDING:
            server.review_attempts.record_delivery(attempt, receipt)
            return ReviewSaveAttemptState.PENDING
        result = (self.deliver_review(server, claimed, report_outcome=True)
                  if isinstance(claimed, change_page.MessageDelivery) else claimed)
        return self.record_review_delivery(server, attempt, receipt, result, running.failure_attempt)

    def repeat_response_delivery(self, server: ReviewLinksServer, attempt: str, fields: dict[str, list[str]]) -> bool:
        """Repeat only the message of a Response that the server already saved."""
        with server.review_attempts.retrying(attempt) as receipt:
            if (not isinstance(receipt, SavedReviewAttempt) or not receipt.pending_response()
                    or not isinstance(target := receipt.response_delivery, ResponseFeedbackDeliveryTarget)
                    or target.card_key != fields["row"][0] or not isinstance(receipt.delivery_id, str)):
                return False
            retried = self.retry_review_delivery(server, attempt, receipt, target, receipt.delivery_id)
        if isinstance(retried, SavedReviewAttempt) and not retried.pending_response():
            self.clear_review_save_fault(self.review_save_page())
            answer = "follow-up sent" if fields["outcome"] == ["question"] else "feedback sent"
            self.json_response(200, {"answer": answer, "detail_closed": True,
                                     "delivery_pending": False, **retried.reply_fields()})
        else:
            self.json_response(202, {"pending": True, **receipt.reply_fields()})
        return True

    def review_save_attempt(self) -> str:
        attempt = self.headers.get(review_page.SAVE_ATTEMPT_HEADER, '')
        return attempt if re.fullmatch(r'[0-9a-f]{32}', attempt) else ''

    def review_attempt_reply(self, outcome: ReviewSaveOutcome, *, hold_admission: bool = False) -> None:
        if isinstance(outcome, SavedReviewAttempt):
            self.json_response(200, {"outcome": "saved", **outcome.reply_fields()})
        elif isinstance(outcome, RefusedReviewSave):
            marker = send_hold.HoldHeader.REFUSED if hold_admission else None
            reply = {"reason": outcome.reason, "failure_attempt": outcome.attempt}
            if outcome.reason == "The server could not record the hold.":
                reply["code"] = send_hold.StoreError.code
            self.json_response(outcome.status, reply, hold=marker, hold_outcome="result" if self.command == "GET" else None)
        elif outcome is ReviewSaveAttemptState.UNDONE:
            self.json_response(404, {"reason": "This send was undone.", "hold_state": send_hold.HoldState.UNDONE.value})
        elif outcome is ReviewSaveAttemptState.MISSING:
            self.json_response(404, {"reason": "The server has no record of this save.",
                                     "hold_state": send_hold.HoldState.MISSING.value})
        else:
            self.json_response(202, {"outcome": "pending" if outcome is ReviewSaveAttemptState.PENDING else "unknown"})

    def review_refusal(self, status: int, reason: str, error: Exception, fields: dict[str, list[str]],
                       attempt: str, hold_id: str | ReviewHoldAbsent = ReviewHoldAbsent.DIRECT_SAVE, *,
                       hold_admission: bool = False) -> None:
        server = cast(ReviewLinksServer, self.server)
        attempt = attempt or secrets.token_hex(16)
        refused = RefusedReviewSave(status, reason, attempt)
        try:
            if hold_admission:
                server.review_attempts.refuse_hold(attempt, self.hold_request_id(), refused, server.send_holds.has_hold)
            else:
                server.review_attempts.finish(attempt, refused)
        except (OSError, ValueError) as receipt_error:
            print(f"review-links Review save refusal receipt: {receipt_error}", file=sys.stderr)
        try:
            if isinstance(hold_id, str):
                self.json_response(status, {'review_save_record': True})
            else:
                self.review_attempt_reply(refused, hold_admission=hold_admission)
        finally:
            print(f"review-links browser answer: {type(error).__name__}", file=sys.stderr)
            self.report_review_failure(reason, fields, attempt)

    def report_review_failure(self, reason: str, fields: dict[str, list[str]], attempt: str) -> None:
        try:
            if self.signed_review_save(fields):
                _ = self.review_failure_fields(reason, fields['row'][0], attempt or secrets.token_hex(16),
                                               action=fields['outcome'][0])
        except (OSError, ValueError) as error:
            print(f"review-links Review save report: {error}", file=sys.stderr)

    def answer_request(self) -> str:
        """Name the send that a Changes page answer belongs to. A repeat of the send has the same name."""
        return self.review_save_attempt() or send_hold.action_id(self.save_request_id())

    def name_older_form(self, body: bytes) -> str:
        """Name a form that has no request ID. An identical form is the same send until nate sends other words."""
        request = self.hold_request_id()
        path = urlsplit(self.path).path
        changes = re.fullmatch(change_browser.FOLDER + r"/changes\.html", path) is not None
        if send_hold.valid_hold_id(request) or not (changes or path in (*CARD_SAVE_PATHS, for_you_page.CLEAR_PATH)):
            return request
        form = parse_qs(body.decode(errors="replace"))
        key, card = form.get("row", [""])[0], form.get("card", [""])[0]
        if card.startswith("close-refusal/"):
            key = "question/" + card.split("/", 1)[1].rsplit("/", 1)[0]
        moved = moved_card(key)
        name = self.review_save_attempt()
        if not name and (moved or changes):
            items = moved_saves.item_names(key) if moved else frozenset[str]()
            name = cast(ReviewLinksServer, self.server).send_holds.last_other_send(self.path, body, items)
            if changes and key.startswith(("question/", "submission/question/")):
                del self.headers[review_page.SAVE_ATTEMPT_HEADER]
                self.headers[review_page.SAVE_ATTEMPT_HEADER] = hashlib.sha256(name.encode() + body).hexdigest()[:32]
        return hashlib.sha256(name.encode() + body).hexdigest()[:24] if moved else ""

    def moved_request(self, body: str) -> str:
        if self.direct_save is not None:
            return self.direct_save.hold
        return self.hold_request_id() or self.review_save_attempt() or hashlib.sha256(body.encode()).hexdigest()

    @moved_saves.shared_change_targets()
    def moved_action(self, key: str, fields: dict[str, list[str]], request: str, attempt: str = "", *,
                     message_only: bool = False) -> bool:
        """Keep an accepted form in the hold log until the save and delivery have a receipt."""
        holds = cast(ReviewLinksServer, self.server).send_holds
        try:
            decision = (moved_saves.Decision(moved_saves.Action.MESSAGE, send_hold.NotDone()) if message_only
                        else self.moved_decision(key, fields, request, attempt))
            if decision.action is moved_saves.Action.ORDINARY:
                return False
            # The reply leaves before the clear. The result of a held send waits for both.
            with holds.replay_handler(self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")):
                self.apply_moved_decision(decision, key, fields, request, attempt)
                self.clear_review_save_fault(self.review_save_page())
            return True
        except (OSError, ValueError, RuntimeError, conf.Unusable, update_registration.RegistrationFailure,
                update_registration.InputError, change_page.Refusal, change_review.ChangeReviewError) as error:
            print(f"review-links moved form {request}: retry after {type(error).__name__}", file=sys.stderr)
            _ = self.review_failure_fields("The answer could not be saved.", key, attempt or send_hold.action_id(request))
            if self.direct_save is not None:
                # The browser can read the result of this direct save with the same hold ID.
                self.json_response(202, {"hold": self.direct_save.hold, "seconds": 0}, hold=send_hold.HoldHeader.HELD)
            else:
                self.json_response(202, {"outcome": "pending"})
            return True

    def moved_decision(self, key: str, fields: dict[str, list[str]], request: str, attempt: str) -> moved_saves.Decision:
        """Read the records to choose the action. It is ORDINARY only when the ordinary handler must run."""
        server = cast(ReviewLinksServer, self.server)
        decide = cast(Callable[[Path, str, dict[str, str], str, str, str, float], moved_saves.Decision],
                      import_module("scripts.review_links.save_receipts").decide)
        try:
            since = server.send_holds.received(request)
        except KeyError:
            since = 0.0
        return decide(server.review_attempts.folder.parent, urlsplit(self.path).path,
                      {name: values[0] for name, values in fields.items()},
                      key, request, attempt or self.answer_request(), since)

    def apply_moved_decision(self, decision: moved_saves.Decision, key: str, fields: dict[str, list[str]],
                             request: str, attempt: str) -> None:
        server = cast(ReviewLinksServer, self.server)
        receipt = decision.receipt
        if isinstance(receipt, send_hold.Done):
            response = receipt.response
            server.review_attempts.recover_kept(attempt, response.get("words_saved") is True,
                                                str(response.get("studio_url", "")))
            self.json_response(receipt.status, response)
        elif decision.action is moved_saves.Action.ORIGINAL:
            if fields.get("outcome") == ["later"] and "studio_item" in fields and "request" in fields:
                keeper, identity = fields["studio_item"][0].split("/")
                _ = server.deliver_list_notice(review_actions.StudioNoticeDelivery(
                    staff.StaffId(keeper), identity, fields["request"][0], server.delivery_status))
            else:
                moved_saves.resume_original(server.delivery_status, key, attempt, server.deliver_list_notice, request=request)
            server.review_attempts.recover_kept(attempt, True)
            self.json_response(200, {"outcome": "saved", "words_saved": True})
        else:
            self.save_moved(key, fields, request, attempt)

    def save_moved(self, key: str, fields: dict[str, list[str]], request: str, attempt: str = "") -> None:
        server = cast(ReviewLinksServer, self.server)
        words = fields.get("feedback", [""])[0]
        button = "Close item" if "card" in fields else review_page.submitted_button(fields)
        with server.list_store_access():
            url = moved_saves.save(server.review_cache, server.delivery_status, key, request, button, words,
                                   deliver=server.deliver_list_notice)
        if "card" in fields:
            self.json_response(200, {"outcome": "saved", "studio_url": url})
            return
        server.review_attempts.recover_kept(attempt, bool(words.strip()), url)
        hold = request if self.headers.get(send_hold.HOLD_HEADER) == "1" else ReviewHoldAbsent.DIRECT_SAVE
        self.review_attempt_reply(SavedReviewAttempt(bool(words.strip()), hold, studio_url=url))

    def review_post(self) -> None:
        server = cast(ReviewLinksServer, self.server)
        replay = self.headers.get(send_hold.REPLAY_HEADER) == '1'
        attempt = self.review_save_attempt()
        try:
            size = int(self.headers.get("Content-Length", "0"))
            body = self.take_answer_read(self.rfile.read(size)).decode("utf-8")
            fields = review_page.review_fields(body)
        except ValueError as error:
            self.browser_failure(400, str(error), error)
            return
        if replay and not attempt:
            held_attempt = fields.get('failure_attempt', [self.replay_action_id()])[0]
            if re.fullmatch(r'[0-9a-f]{32}', held_attempt):
                attempt = held_attempt
        attempts = server.review_attempts
        # The moved handler resolves the original request after admission.
        moved = moved_card(fields["row"][0])
        if replay and attempt and not moved:
            if self.repeat_response_delivery(server, attempt, fields):
                return
            interrupted = attempts.interrupted(attempt)
            if isinstance(interrupted, InterruptedReviewSave) and self.review_save_logged(
                    server, fields['row'][0], fields['feedback'][0], interrupted.since):
                attempts.finish(attempt, SavedReviewAttempt(True, interrupted.hold_id))
        stored = replay or self.direct_save is not None and (
            bool(self.hold_request_id()) or moved)
        with attempts.processing(attempt, from_hold=stored) as admission:
            if admission is not ReviewSaveAdmission.ACCEPTED:
                if (replay and isinstance(admission, SavedReviewAttempt) and moved
                        and self.signed_review_save(fields)
                        and self.moved_action(fields["row"][0], fields, self.moved_request(body), attempt)):
                    return
                self.review_attempt_reply(admission)
                return
            self.save_review(body, fields, attempt)

    def save_review(self, body: str, fields: dict[str, list[str]], attempt: str) -> None:
        """Save the review answer before its shared message delivery."""
        server = cast(ReviewLinksServer, self.server)
        replay = self.headers.get(send_hold.REPLAY_HEADER) == "1"
        key = fields['row'][0]
        self.recover_question_close(key, fields)
        try:
            reserved = server.review_attempts.reservation(attempt) if attempt and replay else ReviewSaveAdmission.UNRECORDED
            # A moved record keeps the reservation until moved_action reads it.
            if isinstance(reserved, ReservedResponseSave) and moved_saves.is_moved(key):
                hold_id = reserved.hold_id
            elif isinstance(reserved, ReservedResponseSave):
                hold_id = reserved.hold_id
                try:
                    if not reserved.resume(server.delivery_status, fields):
                        self.review_attempt_reply(ReviewSaveAttemptState.PENDING)
                        return
                except (review_actions.ReviewActionChanged, FileNotFoundError) as error:
                    self.keep_action(fields, str(error), attempt, hold_id)
                    return
                except (OSError, RuntimeError, ValueError) as error:
                    print(f"review-links Response recovery: {error}", file=sys.stderr)
                    self.json_response(503, {"pending": True})
                    return
                server.review_cache.invalidate()
                resumed = self.retry_review_delivery(server, attempt, reserved.confirmed_save(),
                                                     reserved.response_delivery, reserved.delivery_id)
                if isinstance(resumed, SavedReviewAttempt) and resumed.pending_response():
                    self.json_response(202, {"pending": True, **resumed.reply_fields()})
                else:
                    self.review_attempt_reply(resumed)
                return
            else:
                hold_id = server.review_attempts.start_save(attempt)
        except OSError as error:
            self.review_refusal(503, "The server could not record the save attempt.", error, fields, attempt)
            return
        words = fields['feedback'][0]

        def reserve_response_delivery(source: Path, delivery_id: str) -> None:
            target = ResponseFeedbackDeliveryTarget(key, source, words)
            server.review_attempts.reserve_response(attempt, ReservedResponseSave(hold_id, delivery_id, target, attempt))

        moved = False
        change_request = ""
        try:
            moved = moved_card(key)
            if moved:
                if not self.signed_review_save(fields):
                    raise ValueError("Use the answer form on this page.")
                request = hold_id if isinstance(hold_id, str) else self.moved_request(body)
                if self.moved_action(key, fields, request, attempt):
                    return
                if review_items.moved_change(key):
                    change_request = request
                    moved = False
            with server.list_store_access() if {'studio_item', 'list_copy'} & fields.keys() else nullcontext():
                if attempt and fields['outcome'][0] == 'read' and words.strip():
                    saved = server.review_cache.save(body, server.delivery_status, request=attempt,
                                                    reserve_response_delivery=reserve_response_delivery)
                else:
                    request = change_request or attempt
                    if not request and not (fields["outcome"][0] == "question" and key.startswith(
                            ("proposal/", "investigation/", "efficiency/"))):
                        request = hashlib.sha256(body.encode()).hexdigest()
                    saved = server.review_cache.save(body, server.delivery_status, request=request)
                if fields["outcome"] == ["answer"]:
                    unapplied_saves.clear_review(server.store_folder, key)
        except (the_list.ActionChanged, review_items.ReviewRecordChanged, question_record.AnswerRefused) as error:
            if moved:
                _ = self.moved_action(key, fields, self.moved_request(body), attempt, message_only=True)
            elif isinstance(error, (the_list.ActionChanged, review_items.ReviewRecordMissing)):
                self.keep_action(fields, str(error), attempt, hold_id)
            else:
                self.review_refusal(409 if isinstance(error, review_items.ReviewRecordChanged) else 400,
                                    str(error), error, fields, attempt, hold_id)
            return
        except conf.Unusable:
            self.json_response(503, {"pending": True})
            return
        except change_review.VerdictDurabilityUnconfirmed as error:
            server.review_cache.invalidate()
            try:
                self.review_refusal(503, "The verdict was written. Durability is unconfirmed. Refresh Review.",
                                    error, fields, attempt, hold_id)
            finally:
                change_page.recover_pending(server.delivery_status, only=error.cleanup)
                server.review_cache.invalidate()
            return
        except the_list.ParkingDeadlinePassed as error:
            if fields["feedback"][0].strip():
                self.keep_action(fields, str(error), attempt, hold_id)
                return
            self.json_response(400, {"reason": str(error), "refusal": "parking-deadline-passed"})
            return
        except ValueError as error:
            if (replay or self.direct_save is not None) and isinstance(error, review_page.SnapshotNotReady):
                # The page build after a List stop can take longer than one send. The stored save sends the form again.
                self.json_response(503, {"pending": True})
                return
            self.review_refusal(400, str(error), error, fields, attempt, hold_id)
            return
        except (OSError, RuntimeError, change_page.Refusal, change_review.ChangeReviewError) as error:
            self.review_refusal(503, "The answer could not be saved.", error, fields, attempt, hold_id)
            return
        action_delivery = saved.delivery
        pending = not isinstance(action_delivery, change_page.NoMessageDelivery)
        response_send = (pending and saved.submitted_type == review_items.ReviewType.RESPONSE
                         and self.headers.get(send_hold.HOLD_HEADER) == "1")
        action_feedback = (fields.get('feedback_retry') == ['1'] or (
            isinstance(saved.delivery, change_page.MessageDelivery)
            and isinstance(saved.delivery.page, change_page.ReviewMessagePage)
            and 'action_feedback' in saved.delivery.page.saved))
        studio_delivery = (isinstance(action_delivery, review_actions.StudioNoticeDelivery) or
                           (isinstance(action_delivery, change_page.MessageDelivery)
                            and change_page.studio_review_delivery(action_delivery.page)))
        result_header = self.headers.get(review_page.DELIVERY_RESULT_HEADER)
        studio_answer_receipt = (studio_delivery and fields['outcome'][0] == 'answer'
                                 and result_header == review_page.STUDIO_ANSWER_RECEIPT)
        receipt = SavedReviewAttempt(saved.words_saved, hold_id)
        failure_attempt = attempt or secrets.token_hex(16)
        if studio_answer_receipt or not isinstance(delivery := saved.delivery, change_page.MessageDelivery):
            server.review_attempts.finish(attempt, receipt)
        else:
            receipt = replace(receipt, delivery_id=delivery.attempt)
            if (saved.submitted_type is review_items.ReviewType.RESPONSE
                    and isinstance(delivery.page, change_page.UserQuestionPage)
                    and delivery.page.saved.get('kind') in ('feedback', 'question')):
                receipt = replace(receipt, response_delivery=ResponseFeedbackDeliveryTarget(
                    key, delivery.page.review_list, fields['feedback'][0], saved.answer))
            elif not studio_delivery:
                receipt = replace(receipt, response_delivery=SavedReviewDelivery(delivery.page.review_list, delivery.row))
            try:
                server.review_attempts.prepare_delivery(attempt, replace(
                    receipt, delivery_outcome=ReviewDeliveryInProgress(failure_attempt)))
            except OSError as error:
                print(f"review-links Review delivery preparation: {error}", file=sys.stderr)
        result: dict[str, object] = {'answer':saved.answer, 'version':saved.version, 'delivery_pending':pending}
        if ('studio_item' in fields and fields['outcome'][0] in ('not works', 'feedback')
                and isinstance(action_delivery, change_page.MessageDelivery)):
            try:
                names = change_browser.receiver_field(change_browser.receiver_names(staff.snapshot(), action_delivery.recipients))
            except staff.StaffUnreadable:
                # The verdict is saved. The delivery must continue without the message.
                names = ''
            if names and (fields['outcome'] == ['feedback'] or fields.get('receiver') != [names]):
                result['sent_to'] = names
        if isinstance(saved.detail, review_page.ConfirmedReviewDetail):
            result.update(detail_html=saved.detail.body, detail_revision=saved.detail.revision)
        elif isinstance(saved.detail, review_page.ClosedReviewDetail):
            result['detail_closed'] = True
        else:
            result['detail_unavailable'] = True
        if isinstance(saved.item, review_items.ReviewItem):
            later = saved.item.times.later
            state = review_items.ReviewState.DONE if review_items.on_list(saved.item) else saved.item.state
            result.update(state=state, type=saved.item.type,
                          later=0 if isinstance(later, review_items.NoLaterTime) else later.timestamp()*1000)

        def deliver_saved(*, report_outcome: bool = False) -> change_page.DeliveryOutcome:
            if isinstance(action_delivery, review_actions.ListFeedbackDelivery):
                return server.deliver_list_notice(action_delivery)
            delivery = change_page.finish_verdict_cleanup(action_delivery, server.delivery_status)
            return self.deliver_review(server, delivery, report_outcome=report_outcome)

        def finish_delivery(saved_attempt: SavedReviewAttempt, outcome: change_page.DeliveryOutcome) -> None:
            if saved_attempt.pending_response() and self.direct_save is not None:
                self.direct_save.result = send_hold.HoldState.PENDING
            if isinstance(failure := saved_attempt.delivery_outcome, ReviewDeliveryFailure):
                self.report_review_failure(failure.message, fields, failure.failure_attempt)
            elif not pending or isinstance(outcome, change_page.DeliveryConfirmed):
                self.clear_review_save_fault(self.review_save_page())

        report_delivery = (not studio_delivery and (replay or response_send or action_feedback)
                           or not replay and result_header == '1')
        if report_delivery:
            outcome = deliver_saved(report_outcome=True) if pending else change_page.DeliveryConfirmed()
            if pending and not studio_delivery:
                receipt = self.record_review_delivery(server, attempt, receipt, outcome, failure_attempt)
            if action_feedback:
                result.update(words_delivery_result(outcome), action_feedback=True)
            elif not studio_delivery and not attempt:
                result.update(held_delivery_result(outcome, not pending))
            result['delivery_pending'] = False
            # A closed Review row shows no delivery. Its reply does not wait for the lock of the Review writes.
            publish_after_reply = pending and result.get('detail_closed') is True
            if not pending:
                result['no_message'] = True
            elif not publish_after_reply:
                self.publish_review_delivery(server, key)
            if isinstance(hold_id, str) and replay and not receipt.pending_response():
                result = {'review_save_record': True, **result}
            else:
                result.update(receipt.reply_fields())
            try:
                if replay and receipt.pending_response():
                    self.json_response(202, {"pending": True, **result})
                else:
                    self.json_response(200, result)
            finally:
                finish_delivery(receipt, outcome)
                if publish_after_reply:
                    self.publish_review_delivery(server, key)
            return
        result.update(receipt.reply_fields())
        if studio_answer_receipt:
            result.update(words_receipt=True, words_delivery='pending')
        with server.item_delivery(pending) as check:
            if check:
                result['delivery'] = check
            try:
                self.json_response(200, result)
            finally:
                outcome = deliver_saved(report_outcome=bool(attempt))
                if pending and attempt and not studio_delivery:
                    receipt = self.record_review_delivery(server, attempt, receipt, outcome, failure_attempt)
                finish_delivery(receipt, outcome)
                if pending:
                    self.publish_review_delivery(server, key)

    def record_review_delivery(self, server: ReviewLinksServer, attempt: str, receipt: SavedReviewAttempt,
                               outcome: change_page.DeliveryOutcome, failure_attempt: str) -> SavedReviewAttempt:
        finished = receipt.with_delivery_result(outcome, failure_attempt)
        server.review_attempts.record_delivery(attempt, finished)
        return finished

    def publish_review_delivery(self, server: ReviewLinksServer, key: str) -> None:
        try:
            server.review_cache.publish_delivery_result(key)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"review-links Review delivery refresh {key}: {error}", file=sys.stderr)

    def deliver_new_item(self, server: ReviewLinksServer, deliveries: review_actions.SubmissionDeliveries) -> None:
        try:
            _ = self.deliver_review(server, deliveries.primary, report_outcome=True)
        finally:
            with ExitStack() as claims:
                assignee = review_actions.claim_saved_assignee_copy(
                    deliveries.assignee, server.delivery_status, claims=claims)
                _ = self.deliver_review(server, assignee, report_outcome=True)

    def deliver_review(self, server: ReviewLinksServer,
                       delivery: change_page.MessageDelivery | change_page.NoMessageDelivery, *,
                       report_outcome: bool = False) -> change_page.DeliveryOutcome:
        """Retry a failure before sending and leave the saved intent available to recovery."""
        status = server.delivery_status
        send = change_page.deliver_with_outcome if report_outcome else change_page.deliver
        try:
            try:
                return send(delivery, status) or change_page.DeliveryUnconfirmed()
            except Exception as error:
                print(f"review-links review delivery: {error}", file=sys.stderr)
                if isinstance(delivery, change_page.MessageDelivery):
                    ownership = status.request_attempts.get(delivery.attempt)
                    if ownership is not None and ownership.state == "claimed":
                        return send(delivery, status) or change_page.DeliveryUnconfirmed()
        except Exception as error:
            print(f"review-links review delivery retry: {error}", file=sys.stderr)
        finally:
            if isinstance(delivery, change_page.MessageDelivery):
                status.release_owned_claims((delivery.attempt,))
                server.review_cache.invalidate()
        if isinstance(delivery, change_page.MessageDelivery) and change_page.studio_review_delivery(delivery.page):
            status.defer_studio_notice(status.path(delivery.page, delivery.row), delivery)
        return change_page.DeliveryUnconfirmed()

    def queue_move_allowed(self, *, origin_required: bool) -> bool:
        if self.tailscale_refusal() or not self.same_origin(required=origin_required):
            return False
        server = cast(ReviewLinksServer, self.server)
        return server.mode is ServerMode.LIVE and builds_operator(self.client_address)

    def queue_move_token(self, query: str) -> None:
        if self.command != "GET" or query:
            self.send_error(400)
            return
        settings = conf.read_or_repository("build_queue")
        try:
            allowed = self.queue_move_allowed(origin_required=False)
            highlight = settings.number("move_highlight_seconds") if allowed else 0
        except ValueError:
            allowed = False
            highlight = 0
        if not allowed:
            self.json_response(403, {"reason": "Queue moves require the operator's Tailscale account."})
            return
        server = cast(ReviewLinksServer, self.server)
        seconds = settings_page.undo_seconds(server.store_folder, conf.read("review_links"))
        limits = conf.read_or_repository("review_links", missing_keys_from_repository=True)
        self.json_response(200, {"token": server.new_item_token, "highlight_seconds": highlight, "undo_seconds": seconds,
                                 "reply_seconds": limits.whole("page_request_timeout_seconds"),
                                 "repeat_seconds": limits.number("frame_retry_seconds")})

    def queue_move_post(self, query: str) -> None:
        settings = conf.read_or_repository("build_queue")
        try:
            if not self.queue_move_allowed(origin_required=True):
                self.json_response(403, {"reason": "Queue moves require the operator's Tailscale account."})
                return
            if query or self.headers.get_content_type() != "application/json":
                raise ValueError("Send a queue move as JSON.")
            lengths = self.headers.get_all("Content-Length", [])
            limit = settings.whole("move_request_bytes")
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
                raise ValueError("Invalid queue move request size.")
            length = int(lengths[0])
            if not 0 < length <= limit or self.headers.get_all("Transfer-Encoding"):
                raise ValueError("Invalid queue move request size.")
            timeout = settings.number("move_timeout_seconds")
            connection = cast(socket.socket, self.connection)
            previous_timeout = connection.gettimeout()
            connection.settimeout(timeout)
            try:
                payload = cast(object, json.loads(self.rfile.read(length)))
            finally:
                connection.settimeout(previous_timeout)
            if not isinstance(payload, dict):
                raise ValueError("Send one queue move.")
            fields = cast(dict[str, object], payload)
            if not self.valid_request_token(fields.pop("token", None)):
                self.json_response(403, {"reason": "The queue move token expired. Refresh Builds."})
                return
            kind = fields.get("kind")
            if "code_version" in fields or kind not in ("QueueMoveRequest", "QueueUndoRequest"):
                raise ValueError("Send one queue move or Undo request.")
            if kind == "QueueUndoRequest":
                request = admission.parse_record(json.dumps(fields), admission.QueueUndoRequest)
                other_ids = (request.move_request_id,)
            else:
                request = admission.parse_record(json.dumps(fields), admission.QueueMoveRequest)
                other_ids = (request.destination.neighbor,) if isinstance(request.destination, admission.QueueDrop) else ()
            identities = (request.request_id, request.row_id, request.revision, *other_ids)
            if any(not re.fullmatch(r"[0-9a-f]{32}", key) for key in identities):
                raise ValueError("Invalid queue move identity.")
        except (ValueError, TypeError, TimeoutError, RecursionError) as error:
            self.json_response(400, {"reason": str(error)})
            return
        try:
            result = admission_client.move_queue(request, timeout)
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The queue could not confirm the move. Refresh Builds.", error)
            return
        if isinstance(result, admission.Refused):
            self.json_response(400, {"reason": result.reason})
        else:
            content = cast(dict[str, object], json.loads(admission.encode_record(result)))
            if isinstance(result, admission.QueueMoved):
                # A Builds reading written after this time holds the move; the page keeps it until then (List 944).
                content["answered_at"] = time.time()
            self.json_response(409 if isinstance(result, admission.QueueMoveConflict) else 200, content)

    def tune_token(self, query: str) -> None:
        """Return the console request token for a Go confirmation."""
        if self.command != "GET" or query:
            self.json_response(400, {"reason": "Use the Go button on the console page."})
            return
        refusal = self.tailscale_refusal()
        if refusal or not self.same_origin():
            self.json_response(403, {"reason": refusal or "Open the Go button on this console."})
            return
        server = cast(ReviewLinksServer, self.server)
        self.json_response(200, {"token": server.new_item_token})

    def tune_post(self, query: str) -> None:
        """Apply one setting from the shared Go button."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open the Go button on this console."})
            return
        server = cast(ReviewLinksServer, self.server)
        replay = self.headers.get(send_hold.REPLAY_HEADER) == "1"
        proof = self.headers.get(send_hold.REPLAY_PROOF_HEADER, "")
        token_checked = replay and server.send_holds.has_checked_token(proof)
        try:
            with server.send_holds.replay_handler(proof) if replay else nullcontext(True) as accepted:
                if not accepted:
                    self.json_response(409, {"reason": "The hold is no longer active."})
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if query or len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                    raise ValueError("Use the Go button on the console page.")
                length = int(lengths[0])
                if not 0 < length <= 4096:
                    raise ValueError("Invalid tune request size.")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("The tune request is incomplete.")
                self.tune_save(self.tune_form(body, token_checked=token_checked))
        except PermissionError as error:
            self.json_response(403, {"reason": str(error)})
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})

    def tune_form(self, body: bytes, *, token_checked: bool = False) -> dict[str, str]:
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise ValueError("Use the Go button on the console page.")
        if not 0 < len(body) <= 4096:
            raise ValueError("Invalid tune request size.")
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=5)
        tokens = fields.pop("token", [])
        if len(tokens) != 1 or (not token_checked and not self.valid_request_token(tokens[0])):
            raise PermissionError("The Go token expired. Confirm again.")
        expected = {"page", "key", "value"}
        lane = (fields.get("page") == [machines_page.PAGE]
                and any(key.startswith(("lanes.", "switch.")) for key in fields.get("key", ())))
        if lane:
            expected.add("shown_value")
        if set(fields) != expected or any(len(values) != 1 for values in fields.values()):
            reason = "Send one page, key, value and displayed limit." if lane else "Send one page, key and value."
            raise ValueError(reason)
        return {name: values[0] for name, values in fields.items()}

    def tune_save(self, fields: dict[str, str]) -> None:
        arguments = (fields["page"], fields["key"], fields["value"])
        if fields["page"] == machines_page.PAGE and fields["key"].startswith("switch."):
            outcome = machines_page.switch_save(fields["key"][7:], fields["value"], fields["shown_value"])
        elif "shown_value" in fields:
            outcome = console_tune.save(*arguments, shown_value=fields["shown_value"])
        elif fields["page"] == machines_page.PAGE:
            try:
                result = machines_page.save(fields["key"], fields["value"], machines_page.state_directory())
            except (OSError, ValueError) as error:
                result = console_tune.SaveFailed(str(error))
            outcome = console_tune.TuneOutcome(result, conf.UnavailableValue("Refresh Machines for the current value."))
        else:
            outcome = console_tune.save(*arguments)
        result = outcome.result
        response: dict[str, object] = {
            "live_value": outcome.live.value if isinstance(outcome.live, conf.UsableLiveValue) else None,
        }
        if outcome.live_read_at is not None:
            response["live_read_at"] = outcome.live_read_at
        if isinstance(result, console_tune.Refused):
            self.json_response(400, {**response, "reason": result.reason})
        elif isinstance(result, console_tune.SaveConflict):
            self.json_response(409, {**response, "reason": result.reason})
        elif isinstance(result, console_tune.SaveFailed):
            self.json_response(503, {**response, "reason": result.reason})
        else:
            self.json_response(200, {**response, "state": "saved"})

    def quota_amounts_post(self, query: str) -> None:
        """Save the quota request amounts from the AWS page, then publish the page again."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open Save on the AWS page of this console."})
            return
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use Save on the AWS page.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Invalid amounts request size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=2)
            if set(fields) != {"token", "amounts"} or any(len(values) != 1 for values in fields.values()):
                raise ValueError("Send one token and one amounts document.")
            if not self.valid_request_token(fields["token"][0]):
                self.json_response(403, {"reason": "The Save token expired. Save again."})
                return
            document: object = json.loads(fields["amounts"][0])  # pyright: ignore[reportAny]
            saved = quota_amounts.save(quota_amounts.configured_directory(), document)
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
            return
        except OSError as error:
            self.browser_failure(503, "The amounts could not be saved.", error)
            return
        try:
            _ = aws_page.publish_configured(notice_sender=aws_reads.send_notice)
        except (OSError, ValueError) as error:
            print(f"review-links AWS page publish after a save: {error}", file=sys.stderr)
        self.json_response(200, {"amounts": saved})

    def aws_image_read_post(self, query: str) -> None:
        """Start or join the image read without waiting for publication."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open Read now on this console."})
            return
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use Read now on the AWS page.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid image read request size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True, max_num_fields=1)
            if fields != {"read_images": ["now"]}:
                raise ValueError("Use Read now on the AWS page.")
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
            return
        server = cast(ReviewLinksServer, self.server)
        result = server.start_image_read()
        self.json_response(202 if result.state is ImageReadState.READING else 503, asdict(result))

    def settings_post(self, query: str) -> None:
        """Save a choice from the Settings form."""
        started = time.monotonic()
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open Settings on this console."})
            return
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use the Settings form.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid Settings request size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            tokens = fields.pop("token", [])
            if len(tokens) != 1 or not self.valid_request_token(tokens[0]):
                self.json_response(403, {"reason": "The Settings token expired. Reload Settings."})
                return
            server = cast(ReviewLinksServer, self.server)
            if set(fields) == {"theme"} and len(fields["theme"]) == 1:
                try:
                    chosen = settings_page.save_theme(server.store_folder, fields["theme"][0])
                except OSError as error:
                    self.browser_failure(503, "The theme could not be saved.", error)
                else:
                    self.json_response(200, {"theme": chosen.value})
                return
            if set(fields) == {"studio-closed"} and len(fields["studio-closed"]) == 1:
                try:
                    shown = settings_page.save_studio_closed(server.store_folder, fields["studio-closed"][0])
                except OSError as error:
                    self.browser_failure(503, "The switch could not be saved.", error)
                else:
                    self.json_response(200, {"show_closed": shown})
                return
            if set(fields) == {"zone"} and len(fields["zone"]) == 1:
                with server.zone_delivery_after_reply() as defer:
                    try:
                        seconds = settings_page.undo_seconds(server.store_folder, conf.read("review_links"))
                        choice = settings_page.save_zone(server.store_folder, fields["zone"][0], seconds,
                                                         report=journal_line, defer=defer)
                    except zone.Refusal as error:
                        self.json_response(400, {"reason": str(error)})
                    except OSError as error:
                        self.browser_failure(503, "The time zone could not be saved.", error)
                    else:
                        instant = datetime.now(UTC)
                        self.json_response(200, {
                            **choice, "label": settings_zone.clock_label(choice["zone"], instant),
                            "previous_label": settings_zone.clock_label(choice["previous"], instant),
                            "processing_seconds": time.monotonic() - started})
                return
            if set(fields) != {"seconds"} or len(fields["seconds"]) != 1:
                raise ValueError("Choose one Undo time.")
            saved = settings_page.save(server.store_folder, conf.read("review_links"), fields["seconds"][0])
        except settings_page.SaveSyncUnconfirmed as error:
            print(f"review-links settings sync: {error.__cause__}", file=sys.stderr)
            self.json_response(503, {**error.visible, "reason": str(error),
                                     "processing_seconds": time.monotonic() - started})
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
        except OSError as error:
            self.browser_failure(503, "The Undo time could not be saved.", error)
        else:
            self.json_response(200, {**saved, "processing_seconds": time.monotonic() - started})

    def alerts_post(self, query: str) -> None:
        """Save an alert switch or move an alert receiver."""
        if not self.same_origin(required=True):
            self.json_response(403, {"reason": "Open Alerts on this console."})
            return
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use the Alerts page controls.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 512:
                raise ValueError("Invalid Alerts request size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
            if any(len(values) != 1 for values in fields.values()):
                raise ValueError("Use the Alerts page controls.")
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
            return
        if fields.keys() == {"alert", "duty", "recipient"}:
            try:
                moved = alerts_page.move_receiver(fields["alert"][0], fields["duty"][0], fields["recipient"][0])
            except (KeyError, ValueError, staff.StaffRefused) as error:
                self.json_response(400, {"reason": str(error)})
            except OSError as error:
                self.json_response(503, {"reason": str(error)})
            else:
                cast(ReviewLinksServer, self.server).clear_staff_snapshot()
                self.json_response(200, {"receiver": moved.destination})
            return
        if fields.keys() != {"alert", "switch"}:
            self.json_response(400, {"reason": "Use the Alerts page controls."})
            return
        result = alerts_page.save_switch(fields["alert"][0], fields["switch"][0])
        if isinstance(result, console_tune.Refused):
            self.json_response(400, {"reason": result.reason})
        elif isinstance(result, console_tune.SaveFailed):
            self.json_response(503, {"reason": result.reason})
        else:
            self.json_response(200, {"switch": fields["switch"][0]})

    def accounts_post_failure(self, status: int, reason: str, response: Mapping[str, object]) -> None:
        print(f"review-links accounts POST: {reason}", file=sys.stderr)
        self.json_response(status, response)

    def accounts_move_data(self) -> None:
        server = cast(ReviewLinksServer, self.server)
        # Read the runs first. A move that ends during this read shows its result at the next read.
        runs = server.profile_moves.entries()
        try:
            with server.staff_read_scope():
                payload = console.accounts_move_data()
                payload["moves"] = server.profile_moves.current(
                    runs, cast(list[dict[str, object]], payload["members"]), cast(list[dict[str, object]], payload["roles"]),
                    cast(list[dict[str, object]], payload["receipts"]))
                registry = models_registry.registry_path()
                try:
                    host = next_moves.profile_registry_host()
                    queued = next_moves.profile_next_move_status()
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    print(f"review-links Accounts profile queue: {error}", file=sys.stderr)
                else:
                    payload["queued_profiles"] = [
                        {**{key: value for key, value in next_moves.encode_profile_next_move(entry).items()
                            if key not in ("registry", "registry_host", "scoped_receipt")},
                         "cancel_id": entry.controller_request}
                        for entry in queued
                        if (entry.registry_host, entry.registry) == (host, registry.resolve())
                        and entry.outcome in ("", "refused")]
        except (OSError, ValueError, staff.StaffRefused, subprocess.TimeoutExpired) as error:
            print(f"review-links Accounts move data: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The Accounts move data could not be read."})
        else:
            self.json_response(200, payload)

    def accounts_profile_post(self, query: str) -> None:
        if not self.same_origin(required=True):
            reason = "Open the Accounts move form on this console."
            self.accounts_post_failure(403, reason, {"state": "refused", "reason": reason})
            return

        def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
            fields = dict(pairs)
            if len(fields) != len(pairs):
                raise ValueError("Send each Accounts move field once.")
            return fields

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if query or not 0 < length <= 4096:
                raise ValueError("Use the Accounts move form without a query.")
            fields = cast(object, json.loads(self.rfile.read(length).decode("utf-8"), object_pairs_hook=unique_fields))
            trigger: next_moves.ProfilePercent | next_moves.TargetReset | None = None
            if isinstance(fields, dict):
                fields = cast(dict[str, object], fields)
                if fields.get("action") == "cancel-profile-next":
                    identity = fields.get("request_id")
                    if fields.keys() != {"action", "request_id"} or not isinstance(identity, str):
                        raise ValueError("Select one queued profile move.")
                    next_moves.cancel_profile_next_move(models_registry.registry_path().resolve(), identity,
                                                        registry_host=next_moves.profile_registry_host())
                    self.json_response(200, {"state": "saved"})
                    return
                if "when" in fields:
                    trigger = next_moves.parse_profile_trigger(fields.pop("when"))
                if fields.get("scope") == {"role": "worker"}:
                    request = console.accounts_move_request({**fields, "scope": {"role": "impl"}})
                    if not request.target.model or not request.target.account:
                        raise ValueError("Select a worker profile and an account.")
                    request = replace(request, scope=moves.ProfileMoveScope("worker"))
                else:
                    request = console.accounts_move_request(fields)
            else:
                request = console.accounts_move_request(fields)
        except (ValueError, RecursionError) as error:
            self.accounts_post_failure(400, str(error), _accounts_failure("refused", str(error)))
            return
        except OSError as error:
            self.accounts_post_failure(503, str(error), _accounts_failure("unknown", str(error)))
            return

        server = cast(ReviewLinksServer, self.server)
        timed = (request.request_id.startswith("timed-") and bool(request.target.model and request.target.account)
                 and not request.profile_key)
        try:
            if trigger is not None:
                if not timed or not isinstance(request, console.AccountsMoveSubmission):
                    raise ValueError("Submit the preview before you schedule the move.")
                _queue_accounts_profile(request, trigger)
                self.json_response(200, {"state": "scheduled"})
                return
            if timed:
                if isinstance(request, console.AccountsMoveSubmission):
                    raise ValueError("This request ID requires the scheduled timing.")
                report = _scheduled_accounts_profile_preview(request)
                self.json_response(200, console.accounts_move_reply(report, scope=request.scope))
                return
            if not isinstance(request, console.AccountsMoveSubmission):
                self.json_response(200, console.accounts_move(request))
                return
        except Exception as error:
            status, refused = _accounts_error_reply(request, error)
            self.json_response(status, refused)
            return
        posted = cast(dict[str, object], fields)
        run = server.profile_moves.start(posted["scope"], posted["target"], request.request_id,
                                         partial(server.run_profile_move, request), server.start_capture_worker,
                                         self.headers.get(send_hold.REQUEST_HEADER, ""))
        if run is None:
            # The browser repeats the request after a 503, and the next server starts the move.
            self.json_response(503, {"state": "unknown", "reason": "The server stops now."})
            return
        # The browser also repeats a request after a 202, so this reply is a 200.
        self.json_response(200, run.entry())

    def accounts_post(self, query: str) -> None:
        """Apply one Accounts page action."""
        if self.headers.get_content_type() == "application/json":
            self.accounts_profile_post(query)
            return
        color_fields = {"key", "value"}
        quota_fields = {"quota_account", "quota_level", "quota_reset"}
        retry_fields = {"retry_move", "member"}
        save_fields = {"group", "to", "percent", "measure"}
        reset_fields = {"group", "to", "reset"}
        clear_fields = {"group", "clear"}
        move_fields = {"group", "move_now"}
        credit_fields = {"credit_account", "credit_use"}
        context_fields = {"context_role", "context_tokens"}
        login_fields = {"read_logins"}
        clear_moves_fields = {"clear_moves"}
        try:
            if query or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Use the Accounts form without a query.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid accounts request size.")
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        except ValueError as error:
            self.accounts_post_failure(400, str(error), {"reason": str(error)})
            return
        action = set(fields)
        if (action not in (color_fields, quota_fields, retry_fields, save_fields, reset_fields, clear_fields, move_fields,
                           credit_fields, context_fields, login_fields, clear_moves_fields)
                or any(len(values) != 1 for values in fields.values())
                or (action == clear_fields and fields["clear"] != ["first"])
                or (action == login_fields and fields["read_logins"] != ["now"])):
            reason = "Send one Accounts action with its required fields."
            if retry_fields & action:
                self.json_response(400, {"reason": _retry_failure_text(reason)})
            else:
                self.accounts_post_failure(400, reason, {"reason": reason})
            return
        if not self.same_origin(required=action in (retry_fields, move_fields, login_fields, clear_moves_fields, context_fields)):
            if action == retry_fields:
                self.json_response(403, {"reason": _retry_failure_text("Open the retry button on this console.")})
            else:
                self.accounts_post_failure(403, "Invalid Accounts form origin.", {})
            return
        server = cast(ReviewLinksServer, self.server)
        if action == retry_fields:
            result = retry_account_move(fields["retry_move"][0], fields["member"][0])
        elif action == quota_fields:
            result = accounts_page.clear_quota(server.root, fields["quota_account"][0], fields["quota_level"][0],
                                               fields["quota_reset"][0])
        elif action == color_fields:
            result = accounts_page.save_color(fields["key"][0], fields["value"][0])
        elif action == credit_fields:
            result = accounts_page.save_credit_use(fields["credit_account"][0], fields["credit_use"][0])
        elif action == context_fields:
            result = server.accounts_cache.save_context(fields["context_role"][0], fields["context_tokens"][0])
        elif action == login_fields:
            result = accounts_page.read_logins_now()
        elif action == clear_moves_fields:
            result = accounts_page.clear_moves(fields["clear_moves"][0])
        elif action == move_fields:
            result = accounts_page.move_group_now(fields["group"][0], fields["move_now"][0])
        elif action == clear_fields:
            result = accounts_page.clear_next_move(fields["group"][0])
        elif action == reset_fields:
            result = accounts_page.save_reset_move(fields["group"][0], fields["to"][0], fields["reset"][0])
        else:
            result = accounts_page.save_next_move_settings(fields["group"][0], fields["to"][0],
                                                           fields["percent"][0], fields["measure"][0])
        if isinstance(result, accounts_page.MoveInProgress):
            self.accounts_post_failure(409, "An account move is in progress.",
                                       {"state": "move-in-progress", "reason": moves.GROUP_MOVE_BUSY_REASON})
        elif isinstance(result, accounts_page.CreditUseSaveFailed):
            reply: dict[str, object] = {"reason": result.reason}
            if not isinstance(result.live, conf.UnavailableValue):
                reply["credit_use"] = isinstance(result.live, agent_accounts.CreditsOn)
                server.reset_accounts_cache()
            self.json_response(503, reply)
        elif isinstance(result, accounts_page.ContextWindowSaved):
            window = 0 if result.window is models_registry.AutomaticWindow.AUTO else result.window
            self.json_response(200, {"state": "saved", "window": window, "notice": result.notice})
        elif isinstance(result, accounts_page.MoveCapacityRefused):
            self.accounts_post_failure(400, result.reason, {"state": "capacity-refused", "reason": result.reason})
        elif isinstance(result, (accounts_page.Refused, accounts_page.SaveFailed)):
            # The server repeats a kept action after a 503. An action that runs one time keeps its failure as the reply.
            fault = isinstance(result, accounts_page.SaveFailed) and accounts_page.runs_once(fields)
            status = 400 if isinstance(result, accounts_page.Refused) else 409 if fault else 503
            failure: dict[str, object] = {
                "reason": accounts_page.MOVE_NOT_STARTED if action == move_fields else result.reason,
                **({"fault": True} if fault else {})}
            if action in (move_fields, save_fields, reset_fields, clear_fields, clear_moves_fields, context_fields):
                self.accounts_post_failure(status, result.reason, failure)
            else:
                self.json_response(status, failure)
        else:
            server.reset_accounts_cache()
            self.json_response(200, {"state": "saved"})

    def list_counts(self, query: str, request_started: float) -> None:
        """Serve the counts and any pending links after the List rows."""
        server = cast(ReviewLinksServer, self.server)
        if server.mode is not ServerMode.LIVE and query == list_page.COUNTS_QUERY:
            self.send_error(404)
            return
        # Only a browser that sends the header can continue a 202.
        continuation = self.headers.get("X-Studio-Refresh")
        deadline = math.inf if continuation is None else self.refresh_deadline(request_started)
        try:
            answer = server.linked_review_reads.read(query, request_started, deadline, continuation or "")
        except studio_cache.StudioClosed as error:
            print(f"review-links List links: {error}", file=sys.stderr)
            self.send_detail(self.path, b"", request_started, status=503)
            return
        if isinstance(answer, studio_cache.PendingRefresh):
            self.pending_refresh(answer)
        else:
            self.send_detail(self.path, answer.body, request_started, status=answer.status)

    def list_closed_rows(self) -> None:
        """Serve the Closed rows that the List reads after its first paint."""
        server = cast(ReviewLinksServer, self.server)
        started = time.monotonic()
        try:
            with (server.list_store_access(), server.staff_read_scope(),
                  item_details.screenshot_view(server.page_captures.failures())):
                content = list_page.render_closed_rows(server.root, held_unlinks=server.send_holds.sequence_unlinks())
        except (OSError, ValueError) as error:
            print(f"review-links List closed rows: {error}", file=sys.stderr)
            self.send_detail(self.path, b"", started, status=503)
            return
        self.send_detail(self.path, content, started)

    def list_tag_fields(self, fields: dict[str, list[str]]) -> None:
        """Sign the tag request for an open List item."""
        server = cast(ReviewLinksServer, self.server)
        try:
            (identity,) = fields["tag-fields"]
            (keeper,) = fields.get("keeper", [])
            with server.list_store_access():
                signed = list_page.signed_tag_request(server.root, staff.StaffId(keeper), identity)
        except ValueError as error:
            self.browser_failure(400, "The List item is unavailable.", error)
        except OSError as error:
            self.browser_failure(503, "The List item cannot be read. Try again.", error)
        else:
            self.json_response(200, signed)

    def list_action_state(self, fields: dict[str, list[str]]) -> None:
        """Read the current item after an action response is lost."""
        server = cast(ReviewLinksServer, self.server)
        try:
            if fields.get("words-status") == ["1"]:
                self.list_words_result(server, fields, retry=False)
                return
            if fields.get("words-retries") == ["1"]:
                with server.list_store_access(), server.staff_read_scope():
                    retries = list_page.saved_words_retries(server.root, server.store_folder, fields, server.item_sends(fields))
                self.json_response(200, {"words_retries": retries.retries, "complete": retries.complete,
                                         "missing": retries.missing, "lost": retries.lost})
                return
            (identity,) = fields["item-state"]
            (keeper,) = fields.get("keeper", [])
            (park_request,) = fields.get("park-request", [""])
            (not_fixed_request,) = fields.get("not-fixed-request", [""])
            tag_removal: list_page.TagRemoval | list_page.NoTagRemoval = list_page.NoTagRemoval.CHECK_CURRENT_TAGS
            if "tag-removal-request" in fields:
                (request,) = fields["tag-removal-request"]
                (tag,) = fields.get("tag-removal", [])
                tag_removal = list_page.TagRemoval(request, list_records.Tag(tag))
            staff_scope = nullcontext() if park_request else server.staff_read_scope()
            with server.list_store_access(), staff_scope, item_details.screenshot_view(server.page_captures.failures()):
                current = list_page.saved_action_state(keeper, identity, status=server.delivery_status,
                                                       park_request=park_request, include_detail=True,
                                                       not_fixed_request=not_fixed_request,
                                                       review_records=server.list_review_records(),
                                                       top_priority=list_page.TopPriority.SHOWN, tag_removal=tag_removal)
        except ValueError as error:
            self.browser_failure(400, "The List item is unavailable.", error)
        except OSError as error:
            self.browser_failure(503, "The List item cannot be read. Try again.", error)
        else:
            if park_request and current["item_state"] == list_records.ItemState.CLOSED:
                server.clear_staff_snapshot()
            self.json_response(200, current)

    def list_post(self, received: bytes | None = None) -> None:
        """Save a List item action before the shared sender starts."""
        server = cast(ReviewLinksServer, self.server)
        replay = self.headers.get(send_hold.REPLAY_HEADER) == "1"
        commit = self.headers.get(send_hold.LIST_COMMIT_HEADER)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= self.save_limit(capture=False):
                raise ValueError("invalid List request size")
            body = self.take_answer_read(self.rfile.read(length) if received is None else received).decode("utf-8")
        except ValueError as error:
            self.browser_failure(400, str(error), error)
            return
        if commit is None:
            self._list_action(server, body, replay=replay, repair_hold="")
            return
        if replay:
            with server.send_holds.list_commit_handler(body, self.path, commit) as accepted:
                if accepted is not None:
                    try:
                        original = accepted.decode("utf-8")
                    except ValueError as error:
                        self.browser_failure(400, str(error), error)
                    else:
                        self._list_action(server, original, replay=True, repair_hold=body)
                    return
        error = ValueError("The List send does not match an accepted hold.")
        self.browser_failure(400, str(error), error)

    def _list_action(self, server: ReviewLinksServer, body: str, *, replay: bool, repair_hold: str) -> None:
        attempt = self.review_save_attempt()
        if replay:
            original, separator, held_attempt = body.rpartition("&failure_attempt=")
            if separator and re.fullmatch(r"[0-9a-f]{32}", held_attempt):
                body, attempt = original, held_attempt
        if (replay or self.direct_save is not None) and "request" not in parse_qs(body, keep_blank_values=True) and self.replay_action_id():
            body += "&request=" + self.replay_action_id()
        fields = parse_qs(body)
        if (not replay and server.mode is ServerMode.LIVE
                and fields.get("action") == [list_records.ReportVerdict.NOT_FIXED]
                and self.headers.get(send_hold.REQUEST_HEADER)):
            self.release_repair_hold(server, body)
            return
        if fields.get("action") != ["read"] or server.mode is ServerMode.LIST_FIXTURE:
            attempt = ""
        stored = replay or self.direct_save is not None and self.direct_save.follow_hold
        with server.review_attempts.processing(attempt, from_hold=stored) as admission:
            if admission is not ReviewSaveAdmission.ACCEPTED:
                self.review_attempt_reply(admission)
                return
            self.save_list_action(server, body, fields, attempt, stored=stored, accepted_hold=bool(repair_hold),
                                  repair_hold=repair_hold)

    def end_replaced_press(self, server: ReviewLinksServer, body: str, fields: dict[str, list[str]]) -> bool:
        """Answer an older press that a newer press replaced. Return False when the older press must apply."""
        answer = server.send_holds.late_press(self.save_request_id(), self.path, body.encode())
        if answer is press_order.Answer.APPLIES:
            return False
        # These two actions put the tag or the next item of the queue in the words field.
        names_target = fields["action"][0] in (*list_page.ListTagAction, "queue-move")
        words = [] if names_target else fields.get("words", [])
        typed = any(text.strip() for text in (*words, *fields.get("schedule_words", [])))
        if typed or answer is press_order.Answer.REPLACED_WITH_NOTE:
            self.keep_action(fields, "A newer press already changed this.")
            return True
        self.json_response(200, {"state": "saved", "kept": True, "applied": False, "words_saved": False,
                                 "delivery_pending": False, "detail_unavailable": True})
        return True

    def release_repair_hold(self, server: ReviewLinksServer, body: str) -> None:
        """Record a Not fixed send that needs no Undo time."""
        route = urlsplit(self.path)
        request_ids = self.headers.get_all(send_hold.REQUEST_HEADER, [])
        if not self.same_origin(required=True) or route.query:
            self.hold_admission_refusal(route.path, 403, "Send from the console page.")
            return
        if len(request_ids) != 1 or not send_hold.valid_hold_id(request_ids[0]):
            self.hold_admission_refusal(route.path, 400, "The send has no valid request ID.")
            return
        try:
            signature = ListSignature.check(server.root, parse_qs(body, keep_blank_values=True), all_fields=True)
            with (server.send_holds.answering(), server.list_store_access(wait=True),
                  server.send_holds.admission_lock):
                original = body.encode()
                key = server.send_holds.request_key(request_ids[0], route.path, original)
                data = original if key == request_ids[0] else self.distinct_action(route.path, original, key)
                held = server.send_holds.hold(
                    route.path, dict(self.headers.items()), data, 0, request_id=key,
                    accepted_list=signature is ListSignature.CHECKED, identity=original)
                self.json_response(202, held, hold=send_hold.HoldHeader.HELD)
        except ValueError as error:
            self.hold_admission_refusal(route.path, 400, str(error))
        except OSError:
            self.hold_admission_refusal(route.path, 503, "The server could not record the hold.")

    def save_list_action(self, server: ReviewLinksServer, body: str, fields: dict[str, list[str]],
                         attempt: str, *, stored: bool, accepted_hold: bool, repair_hold: str) -> None:
        fixture = server.mode is ServerMode.LIST_FIXTURE
        action = fields.get("action", [""])[0]
        token_checked = accepted_hold or self.stored_token_checked()
        hold_id: str | ReviewHoldAbsent = ReviewHoldAbsent.DIRECT_SAVE
        if action in org_chart.QUEUE_ACTIONS:
            if not self.end_replaced_press(server, body, fields):
                self.save_queue_action(server, body, token_checked=token_checked)
            return
        try:
            if not fixture and fields.get("action") == ["retry-words"]:
                self.list_words_result(server, fields, retry=True, token_checked=token_checked)
                return
            if fixture and fields.get("action") != ["remove"]:
                raise ValueError("Only Remove is available in this demo.")
            if attempt and stored:
                hold_id = server.review_attempts.start_save(attempt)
            if accepted_hold and action != "delete-picture":
                list_page.validate_held_action(body)
            if self.end_replaced_press(server, body, fields):
                return
            with server.list_store_access(), item_details.screenshot_view(server.page_captures.failures()):
                submission, current = list_page.save_action(
                    server.root, body, server.delivery_status,
                    review_records=server.list_review_records(), include_detail=True,
                    accepted_hold=accepted_hold, token_checked=token_checked, top_priority=list_page.TopPriority.SHOWN)
        except the_list.ActionChanged as error:
            self.keep_action(fields, str(error), attempt, hold_id)
            return
        except conf.Unusable:
            self.json_response(503, {"pending": True})
            return
        except the_list.ParkingDeadlinePassed as error:
            if fields.get("words", [""])[0].strip():
                self.keep_action(fields, str(error), attempt, hold_id)
            else:
                server.review_attempts.finish(attempt, RefusedReviewSave(400, str(error), attempt))
                self.browser_failure(400, str(error), error)
            return
        except the_list.RepairCheckRefused as error:
            if fields.get("action") == [list_records.ReportVerdict.NOT_FIXED]:
                receipt = list_page.NotFixedReceipt(request=error.request, state=list_page.NotFixedReceiptState.REFUSED)
                self.json_response(400, {"reason": str(error), "not_fixed_receipt": receipt})
            else:
                self.browser_failure(400, str(error), error)
            return
        except ValueError as error:
            if self.keep_unproved(error):
                return
            if action in ("top", "clear-top", "remove"):
                server.clear_staff_snapshot()
            server.review_attempts.finish(attempt, RefusedReviewSave(400, str(error), attempt))
            if isinstance(error, list_page.LinkedAnswerChanged):
                self.json_response(400, {"reason": str(error), "linked_answer_changed": True})
            else:
                self.browser_failure(400, str(error), error)
            return
        except the_list.SequenceRestoreFailed as error:
            print(f"review-links Sequence unlink: {error}", file=sys.stderr)
            self.json_response(503, {"reason": str(error), "sequence_restore_failed": True})
            return
        except (OSError, change_review.ChangeReviewError) as error:
            if action in ("top", "clear-top", "remove"):
                server.clear_staff_snapshot()
            if fields.get("action") == ["top"] and any(words.strip() for words in fields.get("words", ())):
                print(f"review-links priority words save: {error}", file=sys.stderr)
                self.json_response(503, {"priority_outcome": "unknown",
                                         "reason": "The server has not confirmed the priority save."})
            else:
                reason = "The List request could not be saved. Try again."
                if not stored:
                    server.review_attempts.finish(attempt, RefusedReviewSave(503, reason, attempt))
                self.browser_failure(503, reason, error)
            return
        if isinstance(submission, list_page.PlanApprovalDelivery) and submission.pending:
            # The pass that completes the press delivers each notice.
            self.json_response(202, {"outcome": "pending"})
            return
        server.review_attempts.finish(attempt, SavedReviewAttempt(True, hold_id))
        saved_fields: dict[str, object] = {"detail_unavailable": True} if current is None else dict(current)
        if fixture:
            self.json_response(200, {"state": "saved", "delivery_pending": False, **saved_fields})
            return
        if isinstance(submission, list_page.RefusedPriorityWords):
            self.json_response(409, {"priority_outcome": submission.value, "priority_request": fields["request"][0],
                                     "reason": "The priority request did not save."})
            return
        if action in ("top", "clear-top", "remove"):
            server.clear_staff_snapshot()
        if isinstance(submission, list_page.PriorityWordsDelivery):
            with server.item_delivery(submission.send_pending) as check:
                try:
                    self.json_response(200, {"state": "saved", "delivery_pending": False, **saved_fields,
                                             "priority_outcome": submission.outcome, "priority_request": fields["request"][0],
                                             "words_receipt": True, "delivery": check})
                finally:
                    try:
                        if submission.send_pending:
                            list_page.deliver(submission)
                    except OSError as error:
                        print(f"review-links priority words delivery: {error}", file=sys.stderr)
                    else:
                        self.clear_review_save_fault(review_save_bug.SavePage.STUDIO)
            return
        original = submission.action if isinstance(submission, list_page.ListActionWithWords) else submission
        delivery = original.delivery if isinstance(original, list_page.ListUnparkSubmission) else original
        pending = not isinstance(delivery, change_page.NoMessageDelivery)
        repair_feedback = action == list_records.ReportVerdict.NOT_FIXED
        has_words = action == "tell" or isinstance(submission, list_page.ListActionWithWords)
        state = "saved" if repair_feedback else {"read": "read", "question": "saved", "top": "saved", "clear-top": "saved",
                 "delete-picture": "saved",
                 list_page.ListTagAction.ADD: "saved", list_page.ListTagAction.REMOVE: "saved"}.get(action, "sent")
        reply = {"state": state, "delivery_pending": pending, **saved_fields}
        if action == "read":
            reply["words_saved"] = True
        if has_words:
            reply["words_receipt"] = True
        if current is not None and isinstance(original, list_page.ListUnparkSubmission):
            reply["unpark_outcome"] = original.response_outcome(current).value
        if repair_feedback and isinstance(delivery, list_page.RepairFeedbackDelivery):
            receipt = current.get("not_fixed_receipt") if current is not None else None
            receipt_state = list_page.NotFixedReceiptState.DELIVERED
            if receipt is None or receipt["state"] != receipt_state:
                reply["not_fixed_receipt"] = list_page.NotFixedReceipt(
                    request=delivery.request, state=list_page.NotFixedReceiptState.ACCEPTED)
                with server.show_saved_repair(repair_hold, reply):
                    outcome = server.deliver_repair(delivery)
                if not isinstance(outcome, change_page.DeliveryConfirmed):
                    receipt_state = list_page.NotFixedReceiptState.ACCEPTED
                if isinstance(outcome, change_page.FailedDelivery):
                    reply.update(held_delivery_result(outcome))
            reply["not_fixed_receipt"] = list_page.NotFixedReceipt(request=delivery.request, state=receipt_state)
            reply["delivery_pending"] = False
            self.json_response(200, reply)
            if receipt_state == list_page.NotFixedReceiptState.DELIVERED:
                self.clear_review_save_fault(review_save_bug.SavePage.STUDIO)
            return
        def deliver_notice() -> change_page.DeliveryOutcome:
            if isinstance(delivery, review_actions.StudioNoticeDelivery):
                return server.deliver_list_notice(delivery)
            return list_page.deliver_with_outcome(original)

        extra_words = (submission.words if isinstance(submission, list_page.ListActionWithWords)
                       and submission.words != delivery else None)

        studio_words = extra_words is not None and action in ("read", "park", "unpause")

        def deliver_extra_words() -> change_page.DeliveryOutcome | None:
            if extra_words is None:
                return None
            if studio_words:
                return server.deliver_list_notice(review_actions.StudioNoticeDelivery(
                    extra_words.keeper, extra_words.identity, extra_words.request, server.delivery_status))
            list_page.deliver(extra_words)
            return None

        if self.headers.get(send_hold.REPLAY_HEADER) == "1" and action != "tell":
            try:
                outcome = deliver_notice()
            except OSError as error:
                print(f"review-links delivery status: {error}", file=sys.stderr)
                outcome = change_page.DeliveryUnconfirmed()
            if action not in ("read", "question"):
                reply.update(held_delivery_result(outcome, not pending))
            reply["delivery_pending"] = False
            with server.item_delivery(extra_words is not None) as check:
                if check:
                    reply["delivery"] = check
                try:
                    self.json_response(200, reply)
                finally:
                    try:
                        words_outcome = deliver_extra_words()
                    except OSError as error:
                        print(f"review-links List words delivery: {error}", file=sys.stderr)
                        words_outcome = change_page.DeliveryUnconfirmed()
                if ((not pending or isinstance(outcome, change_page.DeliveryConfirmed))
                        and (not studio_words or isinstance(words_outcome, change_page.DeliveryConfirmed))):
                    self.clear_review_save_fault(review_save_bug.SavePage.STUDIO)
            return
        with server.item_delivery(pending or has_words, SendSubject.of(fields, "request") if has_words else None) as check:
            try:
                if check:
                    reply["delivery"] = check
                self.json_response(200, reply)
            finally:
                try:
                    try:
                        outcome = deliver_notice()
                    finally:
                        words_outcome = deliver_extra_words()
                    if ((not isinstance(delivery, review_actions.StudioNoticeDelivery)
                         or isinstance(outcome, change_page.DeliveryConfirmed))
                            and (not studio_words or isinstance(words_outcome, change_page.DeliveryConfirmed))):
                        self.clear_review_save_fault(review_save_bug.SavePage.STUDIO)
                except OSError as error:
                    print(f"review-links delivery status: {error}", file=sys.stderr)

    def reply_then_send(self, reply: dict[str, object], send: Callable[[], change_page.DeliveryOutcome | None], name: str,
                        fault: str = "", *, subject: SendSubject | None = None) -> None:
        """Answer a saved action before its send. The page reads the result of the send with the delivery key of the answer.

        Without a result from `send`, the page reads the saved record. `fault` names the action in the text of a server error.
        """
        server = cast(ReviewLinksServer, self.server)
        with server.item_delivery(True, subject) as check:
            try:
                self.json_response(200, {**reply, "delivery": check})
            finally:
                try:
                    outcome = send()
                except (OSError, ValueError) as error:
                    print(f"review-links {name} delivery: {error}", file=sys.stderr)
                    outcome = SendFault(label=fault) if fault else None
                if outcome is not None:
                    server.keep_send_result(check, outcome)

    def send_continues(self, fields: dict[str, list[str]]) -> bool:
        """Tell the page to ask again when the send of its action still runs."""
        server = cast(ReviewLinksServer, self.server)
        if not server.await_item_delivery(fields.get("delivery", [""])[0]):
            return False
        self.json_response(200, SEND_CONTINUES)
        return True

    def list_words_result(self, server: ReviewLinksServer, fields: dict[str, list[str]], *, retry: bool,
                          token_checked: bool = False) -> None:
        if not retry and self.send_continues(fields):
            return
        with server.list_store_access():
            address = list_page.ListActionRequest.read(server.root, fields, token_checked=token_checked)
            unprepared: the_list.UnpreparedPriorityWords | the_list.RefuseUnpreparedPriorityWords = (
                the_list.UnpreparedPriorityWords.KEEP_UNKNOWN)
            if retry and fields.get("priority-words") == ["1"]:
                words = new_item_dialog.optional_feedback(fields.get("words", [""])[0])
                if words:
                    unprepared = the_list.RefuseUnpreparedPriorityWords(words)
            notice = address.words_notice(unprepared=unprepared)
            if not isinstance(notice, list_records.PageFeedback):
                self.json_response(200, {"words_receipt": False, "words_delivery": "absent", "priority_outcome": "unknown"})
                return
            priority = notice.priority
            if isinstance(priority, list_records.PriorityWordsRequest) and not notice.can_deliver():
                outcome = "not_saved" if priority.save is list_records.PriorityWordsSave.NOT_SAVED else "unknown"
                self.json_response(200, {"words_receipt": False, "words_delivery": "absent",
                                         "priority_outcome": outcome, "priority_request": fields["request"][0]})
                return
            delivery = list_page.ListFeedbackDelivery(address.keeper, address.identity, notice.request)
            if not retry:
                outcome = server.take_send_result(fields) or list_page.words_delivery_status(delivery)
                result = words_delivery_result(outcome)
                if isinstance(priority, list_records.PriorityWordsRequest):
                    result["priority_outcome"] = "saved"
                    result["priority_request"] = fields["request"][0]
                    server.clear_staff_snapshot()
                if not isinstance(outcome, change_page.DeliveryConfirmed):
                    item = list_records.load(delivery.keeper, delivery.identity)
                    notice = the_list.feedback_requests(item).get(delivery.request)
                    if notice is not None:
                        members = list_page.words_preview_members()
                        result["words_retry_preview"] = list_page.list_words_preview(delivery.keeper, notice, members, item)
                self.json_response(200, result)
                return

        def send() -> change_page.DeliveryOutcome:
            with change_page.retry_saved_words():
                return list_page.deliver_with_outcome(delivery, retry_words=True)

        self.reply_then_send(SEND_CONTINUES, send, "List words", subject=SendSubject.of(fields, "request"))

    def go_post(self) -> None:
        """Write the ledger record, close the ask and send the Go. A Go from any device counts, natedev included."""
        with go_ledger.GoSend(cast(ReviewLinksServer, self.server).store_folder) as sending:
            self.save_and_send_go(sending)

    def save_and_send_go(self, sending: go_ledger.GoSend) -> None:
        server = cast(ReviewLinksServer, self.server)
        client = self.client_address[0]
        label = "Go"
        token_checked = self.stored_token_checked()
        fields: dict[str, list[str]] = {}
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= self.save_limit(capture=False):
                raise ValueError("invalid List Go size")
            body = self.take_answer_read(self.rfile.read(length)).decode("utf-8")
            fields = parse_qs(body, keep_blank_values=True)
            mode = fields.get("delivery-mode", [""])[0]
            if mode in ("lost", "unsent"):
                held = server.send_holds.active_bodies(go_ledger.GO_PATH)
                with server.list_store_access():
                    note = (list_page.keep_lost_go_words(server.root, server.store_folder, body, token_checked=token_checked)
                            if mode == "lost" else
                            list_page.keep_unsent_go_words(server.root, server.store_folder, body, held, token_checked=token_checked))
                    server.send_unapplied(note)
                self.json_response(200, note.reply())
                return
            if mode != "status":
                keeper, identity, ask_id = (fields.get(name, [""])[0] for name in ("keeper", "id", "ask"))
                sending.start(f"{keeper}/{identity}", ask_id)
            if mode == "retry":
                with server.list_store_access():
                    if list_page.lost_go_words(server.root, server.store_folder, body, token_checked=token_checked):
                        sending.end()
                        self.json_response(200, LOST_GO_WORDS)
                        return
                    saved_go = list_page.saved_go(server.root, server.store_folder, body, token_checked=token_checked)
                sending.draw_again()

                def send_again() -> change_page.DeliveryOutcome:
                    with sending, change_page.retry_saved_words():
                        return list_page.deliver_go(server.store_folder, saved_go, retry_words=True)

                self.reply_then_send(SEND_CONTINUES, send_again, "List Go", subject=SendSubject.of(fields, "ask"))
                return
            if mode == "status":
                if self.send_continues(fields):
                    return
                with server.list_store_access():
                    if list_page.lost_go_words(server.root, server.store_folder, body, token_checked=token_checked):
                        self.json_response(200, LOST_GO_WORDS)
                        return
                    go_id = list_page.saved_go(server.root, server.store_folder, body, token_checked=token_checked)
                    outcome = server.take_send_result(fields) or list_page.go_words_status(server.store_folder, go_id)
                    result = words_delivery_result(outcome)
                    entry = go_ledger.read(server.store_folder, go_id)
                    if entry.get("feedback") and not isinstance(outcome, change_page.DeliveryConfirmed):
                        result["words_retry_preview"] = list_page.go_words_preview(entry, list_page.words_preview_members())
                self.json_response(200, result)
                return
            carries_words = bool(new_item_dialog.optional_feedback(fields.get("words", [""])[0]))
            label = "answer" if "answer" in fields else "Go"
            with (server.list_store_access(), server.staff_save_scope(),
                  item_details.screenshot_view(server.page_captures.failures())):
                go_id, current = list_page.save_go(server.root, server.store_folder, body, client, go_id=self.replay_action_id(),
                                                   token_checked=token_checked, review_records=server.list_review_records())
        except (OSError, ValueError) as error:
            # The page can load again at the reply, so it must not find a send.
            sending.end()
            self.refuse_go(error, fields, label)
            return
        reply: dict[str, object] = {"state": "sent", **({"detail_unavailable": True} if current is None else current)}
        if "answer" in fields:
            reply["saved_answer"] = fields["answer"][0]
        if carries_words:
            reply["words_receipt"] = True

        def send() -> change_page.DeliveryOutcome | None:
            with sending:
                outcome = list_page.deliver_go(server.store_folder, go_id)
            return None if carries_words else outcome

        self.reply_then_send(reply, send, "List Go", "" if carries_words else f"the {label}",
                             subject=SendSubject.of(fields, "ask"))

    def refuse_go(self, error: OSError | ValueError, fields: dict[str, list[str]], label: str) -> None:
        """Answer a press that sends nothing now."""
        match error:
            case the_list.ActionChanged():
                self.keep_action(fields, str(error))
            case conf.Unusable():
                self.json_response(503, {"pending": True})
            case ValueError():
                if not self.keep_unproved(error):
                    self.browser_failure(400, str(error), error)
            case list_page.GoSavedUnsent():
                # The List has the answer, so this is no failed save. The server repeats the request until the read succeeds.
                print(f"review-links List Go: {error}", file=sys.stderr)
                self.json_response(202, {"pending": True})
            case _:
                self.browser_failure(503, f"The {label} could not be saved. Try again.", error)

    def go_words_post(self) -> None:
        """Say which of the Go words that a browser keeps are on the server."""
        server = cast(ReviewLinksServer, self.server)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            # One request holds the Go words of all items that a browser keeps.
            if not 0 < length <= server.largest_save_bytes:
                raise ValueError("invalid List Go words size")
            goes = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True).get("go-words", [])
            held = server.send_holds.active_bodies(go_ledger.GO_PATH)
            with server.list_store_access():
                states = list_page.go_words_states(server.root, server.store_folder, goes, held)
                closed = list_page.closed_go_items(server.root, goes)
                words_field = list_page.go_words_fields(server.root, goes)
        except ValueError as error:
            self.browser_failure(400, str(error), error)
        except OSError as error:
            self.browser_failure(503, "The saved Go words cannot be read. Try again.", error)
        else:
            self.json_response(200, {"go_words": states, "closed": closed, "words_field": words_field})

    def go_no_post(self) -> None:
        """Close an open Go request when nate presses No, then tell its team to drop the step."""
        server = cast(ReviewLinksServer, self.server)
        body = ""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= self.save_limit(capture=False):
                raise ValueError("invalid List No size")
            body = self.take_answer_read(self.rfile.read(length)).decode("utf-8")
            fields = parse_qs(body, keep_blank_values=True)
            if fields.get("delivery-mode") == ["status"]:
                if self.send_continues(fields):
                    return
                with server.list_store_access():
                    outcome = server.take_send_result(fields) or list_page.go_no_status(
                        server.root, body, token_checked=self.stored_token_checked())
                result = words_delivery_result(outcome)
                if isinstance(outcome, change_page.FailedDelivery):
                    result["send_failure"] = list_page.NO_NOT_RECEIVED
                self.json_response(200, result)
                return
            with server.list_store_access(), server.staff_save_scope():
                replay = self.headers.get(send_hold.REPLAY_HEADER) == "1" and bool(self.replay_action_id())
                closed = list_page.save_go_no(server.root, body, replay=replay, token_checked=self.stored_token_checked())
        except the_list.ActionChanged as error:
            self.keep_action(parse_qs(body, keep_blank_values=True), str(error))
            return
        except conf.Unusable:
            self.json_response(503, {"pending": True})
            return
        except ValueError as error:
            if not self.keep_unproved(error):
                self.browser_failure(400, str(error), error)
            return
        except OSError as error:
            self.browser_failure(503, "The No could not be saved. Try again.", error)
            return

        def send() -> None:
            _ = list_page.deliver_go_no(closed)

        self.reply_then_send({"state": "closed"}, send, "List No", "No")

    def go_check(self, query: str) -> None:
        """Answer go_check.py: accept one use of a Go by its target session."""
        server = cast(ReviewLinksServer, self.server)
        fields = parse_qs(query, keep_blank_values=True)
        if set(fields) != {"id", "caller"} or any(len(values) != 1 for values in fields.values()):
            self.json_response(400, {"ok": False, "text": "give one go id and one caller."})
            return
        try:
            answer = go_ledger.check(server.store_folder, fields["id"][0], fields["caller"][0])
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The go ledger is not available.", error)
            return
        self.json_response(200 if answer["ok"] else 403, answer)

    def go_return(self, query: str) -> None:
        """Answer go-result not-started: free a Go whose action did not start."""
        server = cast(ReviewLinksServer, self.server)
        fields = parse_qs(query, keep_blank_values=True)
        if set(fields) != {"item", "ask", "result", "caller"} or any(len(values) != 1 for values in fields.values()):
            self.json_response(400, {"ok": False, "text": "give one item, one ask, one result and one caller."})
            return
        identity, ask_id, reason, person = (fields[name][0] for name in ("item", "ask", "result", "caller"))
        try:
            members = staff.snapshot()
            caller = members.by_id(staff.StaffId(person))
            if caller is None:
                self.json_response(403, {"ok": False, "text": "the current session has no staff row"})
                return
            keeper = record_store.list_keeper_row(conf.read_or_repository("console"), members, list_records.ListError)
            answer = go_ledger.give_back(server.store_folder, keeper.id, identity, ask_id, reason=reason, caller=caller)
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The go ledger is not available. Run the same command again.", error)
            return
        self.json_response(200 if answer["ok"] else 403, answer)

    def image_post(self) -> images.SavedImageAnswer | None:
        """Reply with the saved answer before starting delivery."""
        server = cast(ReviewLinksServer, self.server)
        root = server.root
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ValueError("empty image request")
            delivery = images.submit(root, self.rfile.read(length).decode("utf-8"), server.delivery_status,
                                     save_only=True)
        except question_record.AnswerRefused as error:
            self.browser_failure(400, str(error), error)
            return
        except images.SavedAnswerAwaitingDelivery as error:
            print(f"review-links browser answer: {error}", file=sys.stderr)
            self.json_response(503, {"reason": str(error), "saved": True})
            return
        except images.AnswerNotSent as error:
            self.browser_failure(503, str(error), error)
            return
        except ValueError as error:
            self.browser_failure(400, "Use the form on this page.", error)
            return
        except OSError as error:
            self.browser_failure(503, "Could not save the picture change. Try again.", error)
            return
        if isinstance(delivery, images.SavedImageAnswer):
            result: dict[str, object] = {"state": "done"}
            if self.headers.get(send_hold.PICTURES_HEADER):
                result["picture_answer"] = delivery.key
            if delivery.keep_picture:
                result["keep_picture"] = True
            try:
                self.json_response(200, result)
            except BaseException:
                delivery.release()
                raise
            return delivery
        if isinstance(delivery, images.ImageAnswerSent):
            result = {"state": "pending" if delivery.pending else "done"}
            if delivery.pending:
                result["reason"] = images.ANSWER_PENDING
            if delivery.draft_confirmed:
                result["draft_confirmed"] = True
            if delivery.keep_picture:
                result["keep_picture"] = True
            if delivery.accepted or delivery.waits:
                members = staff.snapshot()
                if delivery.accepted:
                    result["accepted"] = [members.page_name(identity) for identity in delivery.accepted]
                if delivery.waits:
                    result["waits"] = [{"recipient": members.page_name(identity), "wait": wait}
                                       for identity, wait in delivery.waits]
            self.json_response(202 if delivery.pending else 200, result)
            return
        result = {"state": "done"}
        if self.headers.get(send_hold.PICTURES_HEADER) and isinstance(delivery, change_page.PageQuestionSend):
            result["picture_question"] = delivery.row.rsplit("/", 1)[-1]
        if self.headers.get(send_hold.REPLAY_HEADER) == "1" and isinstance(delivery, change_page.MessageDelivery):
            outcome = self.deliver_review(server, delivery, report_outcome=True)
            self.json_response(200, {**result, **held_delivery_result(outcome)})
            return
        try:
            self.json_response(200, result)
        finally:
            change_page.deliver(delivery, server.delivery_status)

    def deliver_image_answer(self, saved: images.SavedImageAnswer) -> None:
        try:
            images.deliver_saved_answer(saved)
        except (images.SavedAnswerAwaitingDelivery, OSError, ValueError, RuntimeError) as error:
            print(f"review-links image {saved.identity}: {error}", file=sys.stderr)

    def news_post(self) -> None:
        """Record the page the console shows, and name the other pages that hold new items."""
        server = cast(ReviewLinksServer, self.server)

        def waiting_review(request: console.NewsRequest) -> frozenset[str] | console.PageNotRead:
            snapshot = server.review_cache.published()
            if isinstance(snapshot, review_page.SnapshotUnavailable):
                return console.PageNotRead.NO_RESULT
            return review_page.waiting_items(request, snapshot=snapshot)

        def read_items(pages: tuple[console.ConsolePage, ...]) -> console.NewsItemSets:
            if server.mode is ServerMode.LIST_FIXTURE:
                return {}
            item_pages: list[console.ConsolePage] = []
            for page in pages:
                if page.items is review_page.waiting_items:
                    page = replace(page, items=waiting_review)
                elif page.items is images.waiting_images:
                    page = replace(page, items=partial(images.waiting_images, status=server.delivery_status))
                item_pages.append(page)
            return console.read_news_items(server.root, tuple(item_pages))

        try:
            length = int(self.headers.get("Content-Length", "0"))
            opened = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True).get("open", [])
            server.review_cache.read_news()
            with server.list_store_access(), server.staff_read_scope():
                pages = server.console_pages()
                if len(opened) != 1:
                    raise ValueError("name one console page or none")
                identities = {page.identity for page in pages}
                identity = opened[0]
                if identity == "list" and "list" not in identities and "studio" in identities:
                    identity = "studio"
                # An open console can still show the removed Review entry. The reply gives it the new menu.
                if identity == "review" and identity not in identities:
                    identity = ""
                # Rebuilds has no navigation entry, so its request uses an empty name.
                if identity and identity != "settings" and identity not in identities:
                    raise ValueError("name one console page or none")
                answer = server.news_items.report(pages, identity, read_items=read_items)
                menu = console.menu_version(pages, server.console_rebuilds())
        except ValueError as error:
            self.browser_failure(400, "Name one console page.", error)
            return
        except (OSError, ImportError) as error:
            self.browser_failure(503, "The console is not available.", error)
            return
        payload: dict[str, object] = {"new": list(answer.new), "menu": menu}
        if answer.not_read:
            payload["not_read"] = list(answer.not_read)
        self.json_response(200, payload)

    def is_disks_endpoint(self, name: str) -> bool:
        """Match an endpoint beside the Disks page."""
        path = unquote(urlsplit(self.path).path)
        if not path.endswith("/" + name):
            return False
        try:
            return path == disks_page.data_path(cast(ReviewLinksServer, self.server).root, name)
        except (OSError, ValueError) as error:
            print(f"review-links disks: {error}", file=sys.stderr)
            return False

    def disks_measure_post(self) -> None:
        """Request a new walk of each reported root."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            fields = parse_qs(self.rfile.read(length).decode("utf-8"))
            settings = conf.read("disks")
            report = cast(ReviewLinksServer, self.server).disks_report.read(settings)
            if isinstance(report, report_health.UnavailableSizeReport):
                self.json_response(503, {"reason": "The measure could not start."})
                return
            request: measure.RewalkRequest
            if fields.get("force") == ["1"] or time.time() - report["updated_at"] >= settings.whole("cache_seconds"):
                request = measure.rewalk(report, settings.whole("measure.timeout_seconds"))
            else:
                request = {"updated_at": report["updated_at"], "roots": [], "failures": []}
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The measure could not start.", error)
            return
        self.json_response(200, request)

    def disks_capacity(self) -> BinaryIO | None:
        """Serve the current drive capacity."""
        try:
            body = capacity.publish(conf.read("disks"))
        except (OSError, ValueError) as error:
            self.browser_failure(503, "Drive capacity is not available.", error)
            return None
        return self.attachment_response(body, "application/json; charset=utf-8")

    def disks_sizes(self) -> None:
        """Return one size report and the session rows that use its samples."""
        started = time.perf_counter()
        server = cast(ReviewLinksServer, self.server)
        try:
            settings = conf.read("disks")
            report = server.disks_report.read(settings)
            if isinstance(report, report_health.UnavailableSizeReport):
                saved = None if report.state == "no_setting" else server.disks_samples.last_complete(settings)
                self.json_response(report.status, {"reason": report.reason, "size_report_state": report.state,
                                                   "last_report": saved if isinstance(saved, dict) else None})
                return
        except (OSError, ValueError) as error:
            self.browser_failure(503, "The size report could not be read.", error)
            return
        found: list[session_folder.SessionFolder] = []
        folders: sessions.SessionReport | None = None
        try:
            root = session_folder.session_root()
            if root is not None:
                found = session_folder.session_folders(root)
                folders = sessions.session_report(root, found, report)
        except (OSError, ValueError) as error:
            print(f"review-links disks sessions: {error}", file=sys.stderr)
        try:
            names = disks_page.session_name_registry(found)
        except (OSError, ValueError) as error:
            print(f"review-links disks staff names: {error}", file=sys.stderr)
            names = None
        self.json_response(200, {**report, "sessions": folders, "staff_names": names,
                                 "render_seconds": time.perf_counter() - started})

    def browser_failure(self, status: int, reason: str, error: Exception) -> None:
        print(f"review-links browser answer: {error}", file=sys.stderr)
        self.json_response(status, {"reason": reason})

    def held_send_path(self, path: str) -> bool:
        """Say whether a send to this path can wait for Undo: a console send page or a change browser."""
        server = cast(ReviewLinksServer, self.server)
        if path in HELD_SEND_PATHS:
            return True
        try:
            _ = change_browser.page_at(server.root, path)
        except (OSError, ValueError):
            return False
        return True

    def undo_post(self, route: SplitResult) -> None:
        """Undo a held send, or send it at once because its page closed."""
        server = cast(ReviewLinksServer, self.server)
        if not self.same_origin(required=True) or route.query:
            self.json_response(403, {"reason": "Send from the console page."})
            return
        hold_id, _, action = route.path.removeprefix(send_hold.HOLD_PATH + "/").partition("/")
        if action not in ("undo", "send", "confirm") or not send_hold.valid_hold_id(hold_id):
            self.json_response(404, {"reason": "No such send."})
            return
        expected = self.headers.get(send_hold.REQUEST_HEADER) == hold_id
        try:
            hold_id = server.send_holds.canonical_hold_id(hold_id)
        except send_hold.StoreError as error:
            self.browser_failure(503, "The server could not read the hold.", error)
            return
        if action == "confirm":
            try:
                with server.list_store_access(wait=True):
                    # A direct reply can reach the browser before the handler writes its result.
                    if server.send_holds.result(hold_id, wait=0.25) is send_hold.HoldState.PENDING:
                        self.json_response(202, {"pending": True}, hold=send_hold.HoldHeader.PENDING)
                        return
                    delay = save_log.BrowserDelay.read(self.headers.get("X-Save-Pressed-Ms", ""),
                                                       self.headers.get("X-Save-Delay-Ms", ""))
                    server.send_holds.confirm(hold_id, delay)
            except OSError as error:
                self.browser_failure(503, "The server could not confirm the result.", error)
                return
            # The page sends its pictures after this reply. It stops the tries after this time.
            self.json_response(200, {"keep_seconds": send_hold.result_keep_seconds()})
            return
        if action == "send":
            try:
                with server.list_store_access(wait=True):
                    sent = server.send_holds.send_now(hold_id, expect_post=expected)
            except OSError as error:
                print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
                self.json_response(503, {"reason": "The send could not release early."})
                return
            self.json_response(200 if sent else 409, {})
            return
        restored: dict[str, int] = {}
        try:
            holds = server.send_holds
            outcome = holds.undo(hold_id)
            if not isinstance(holds, FixtureSendHolds):
                if outcome is send_hold.UndoResult.MISSING:
                    outcome = settings_page.undo(server.store_folder, hold_id)
                    if outcome is send_hold.UndoResult.UNDONE:
                        restored = self.active_undo_time()
                if outcome is send_hold.UndoResult.MISSING and self.zone_undo_post(server, hold_id):
                    return
                if outcome is send_hold.UndoResult.UNDONE:
                    server.review_attempts.undo(hold_id)
        except settings_page.SettingsSyncUnconfirmed as error:
            print(f"review-links settings sync: {error}", file=sys.stderr)
            self.json_response(503, {"outcome": "undone", **self.active_undo_time(),
                                     "reason": "The previous time is active. The server could not confirm the save. "
                                     + "Select this time again to retry."})
            return
        except OSError as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            self.json_response(503, {"reason": "The undo failed. The send can still leave."})
            return
        status = {send_hold.UndoResult.UNDONE: 200, send_hold.UndoResult.ALREADY_SENT: 409}.get(outcome, 404)
        self.json_response(status, {"outcome": outcome.value, **restored})

    def active_undo_time(self) -> dict[str, int]:
        """The Undo time after a restore. The Mac copies it for its own pages."""
        server = cast(ReviewLinksServer, self.server)
        return {"seconds": settings_page.undo_seconds(server.store_folder, conf.read_or_repository("review_links"))}

    def zone_undo_post(self, server: ReviewLinksServer, hold_id: str) -> bool:
        """Reply to time zone Undo after the local write."""
        with server.zone_delivery_after_reply() as defer:
            try:
                outcome = settings_page.undo_zone(server.store_folder, hold_id, report=journal_line, defer=defer)
            except (zone.Refusal, OSError, ValueError) as error:
                self.browser_failure(503, "The previous time zone could not be restored.", error)
                return True
            if outcome is send_hold.UndoResult.MISSING:
                return False
            if outcome is send_hold.UndoResult.ALREADY_SENT:
                self.json_response(409, {"reason": "The time zone change can no longer be undone."})
            else:
                server.review_attempts.undo(hold_id)
                self.json_response(200, {"outcome": outcome.value})
            return True

    def replay_action_id(self) -> str:
        if self.direct_save is not None:
            return send_hold.action_id(self.direct_save.hold)
        request = self.hold_request_id()
        if self.headers.get(send_hold.REPLAY_HEADER) == "1" and send_hold.valid_hold_id(request):
            return send_hold.action_id(request)
        return ""

    def save_request_id(self) -> str:
        """Return the hold ID of this save, direct or replayed."""
        return self.direct_save.hold if self.direct_save is not None else self.hold_request_id()

    def hold_request_id(self) -> str:
        """Return the request ID. A repeated header names no hold."""
        request_ids = self.headers.get_all(send_hold.REQUEST_HEADER, [])
        return request_ids[0] if len(request_ids) == 1 else ''

    def hold_admission_refusal(self, path: str, status: int, reason: str) -> None:
        """Keep the attempt ID so the page can report an Undo refusal."""
        fields = {"reason": reason}
        if reason == "The server could not record the hold.":
            fields["code"] = send_hold.StoreError.code
        if (path in CARD_SAVE_PATHS or path in LIST_ACTION_PATHS) and (attempt := self.review_save_attempt()):
            server = cast(ReviewLinksServer, self.server)
            try:
                with server.list_store_access():
                    server.review_attempts.refuse_hold(attempt, self.hold_request_id(),
                                                       RefusedReviewSave(status, reason, attempt),
                                                       server.send_holds.has_hold)
            except OSError as error:
                print(f"review-links hold refusal {attempt}: {error}", file=sys.stderr)
            fields['failure_attempt'] = attempt
        marker = (send_hold.HoldHeader.REFUSED
                  if path in LIST_ACTION_PATHS or path in (for_you_page.CLEAR_PATH, console_tune.PAGE_PATH) else None)
        self.json_response(status, fields, hold=marker)

    def save_limit(self, *, capture: bool) -> int:
        server = cast(ReviewLinksServer, self.server)
        try:
            limits = new_item_dialog.read_new_item_limits()
        except (OSError, conf.Unusable):
            try:
                settings = conf.read(conf.repository_root() / "config" / "review_links.conf")
                limits = new_item_dialog.read_saved_item_limits(settings)
            except (OSError, conf.Unusable):
                return server.largest_save_bytes
        server.largest_save_bytes = max(server.largest_save_bytes, limits.body_read_bytes + limits.capture_read_chars)
        return limits.body_read_bytes + (limits.capture_read_chars if capture else 0)

    @staticmethod
    def is_preview_request(path: str, body: bytes) -> bool:
        """Find a New item request that takes or removes a page picture. It saves no item, so the server does not repeat it."""
        if path not in NEW_ITEM_PATHS or not (b'"page_capture"' in body or b'"discard_capture"' in body):
            return False
        try:
            fields = cast(object, json.loads(body))
        except (ValueError, RecursionError):
            return False
        return isinstance(fields, dict) and ("page_capture" in fields or "discard_capture" in fields)

    @staticmethod
    def is_go_status(path: str, body: bytes) -> bool:
        """Find a request that only reads the delivery of a Go, a No or an answer. It saves nothing, so it needs no hold."""
        return (path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH)
                and parse_qs(body.decode(errors="replace")).get("delivery-mode") == ["status"])

    def store_direct(self, route: SplitResult, apply: Callable[[], None], received: bytes | None = None) -> None:
        """Keep the original HTTP response and delivery timing for saves without Undo."""
        server = cast(ReviewLinksServer, self.server)
        lengths = self.headers.get_all("Content-Length", [])
        if (not self.same_origin() or len(lengths) != 1 or self.headers.get("Transfer-Encoding")
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            apply()
            return
        size = int(lengths[0])
        if route.path in SETTING_PATHS:
            limit = 512 if route.path == alerts_page.PAGE_PATH else 4096
        else:
            limit = self.save_limit(capture=route.path in NEW_ITEM_PATHS)
        if not 0 < size <= limit:
            apply()
            return
        body = self.rfile.read(size) if received is None else received
        original = self.rfile
        try:
            self.rfile = BytesIO(body)
            if len(body) != size or self.is_preview_request(route.path, body) or self.is_go_status(route.path, body):
                apply()
                return
            token = self.console_token(route.path, body)
            if route.path in SETTING_PATHS:
                fields = parse_qs(body.decode(errors="replace"), keep_blank_values=True)
                if (route.query or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                        or not self.same_origin(required=True)
                        or route.path == accounts_page.PAGE_PATH and not accounts_page.is_setting(fields)):
                    apply()
                    return
                if route.path == settings_page.PAGE_PATH:
                    tokens = fields.get("token", [])
                    if len(tokens) != 1:
                        apply()
                        return
                    token = tokens[0]
            if token is not None and not self.valid_request_token(token):
                apply()
                return
            list_read = False
            if route.path in LIST_ACTION_PATHS and not route.query:
                fields = parse_qs(body.decode(errors="replace"), keep_blank_values=True)
                list_read = fields.get("action") == ["read"] and server.mode is ServerMode.LIVE
                if (fields.get("action") == [list_records.ReportVerdict.NOT_FIXED]
                        and self.headers.get(send_hold.REQUEST_HEADER)):
                    apply()
                    return
            try:
                signature = self.list_signature(route, body)
            except ValueError:
                apply()
                return
            token_checked = token is not None or signature is ListSignature.CHECKED
            holds = server.send_holds
            follow = route.path in FOLLOW_HOLD_PATHS
            with ExitStack() as work:
                try:
                    with server.list_store_access(wait=True), holds.admission_lock:
                        original_body = self.save_identity(route.path, body, token)
                        # The name of an older form stays the same across a restart.
                        request = self.name_older_form(body)
                        if not send_hold.valid_hold_id(request):
                            request = ""
                        key = holds.request_key(request, self.path, body, identity=original_body)
                        if request and request != key:
                            body = self.distinct_action(route.path, body, key)
                            self.rfile = BytesIO(body)
                            self.headers.replace_header("Content-Length", str(len(body)))
                        headers = dict(self.headers.items())
                        if signature is ListSignature.DEFERRED:
                            direct = holds.hold(self.path, headers, body, 0, request_id=key, immediate=True,
                                                token_checked=token_checked, identity=original_body)
                        else:
                            direct = work.enter_context(holds.direct(self.path, headers, body, key,
                                                                   token_checked=token_checked, identity=original_body))
                        self.named_hold = direct.hold if isinstance(direct, send_hold.DirectSave) else direct["hold"]
                        if isinstance(direct, send_hold.DirectSave):
                            direct.follow_hold = follow and (server.mode is ServerMode.LIVE or bool(request))
                            direct.repeats_failure = direct.follow_hold or bool(request)
                        if request and (list_read or route.path in CARD_SAVE_PATHS) and (attempt := self.review_save_attempt()):
                            try:
                                server.review_attempts.link_direct(
                                    attempt, key, first=isinstance(direct, send_hold.DirectSave), list_read=list_read,
                                    digest=send_hold.form_digest(self.path, original_body or body))
                            except OSError as error:
                                print(f"review-links direct save {key}: {error}", file=sys.stderr)
                except OSError:
                    self.json_response(503, {"code": send_hold.StoreError.code, "reason": "The server could not record the hold."})
                    return
                if isinstance(direct, send_hold.DirectSave):
                    self.direct_save = direct
                    try:
                        apply()
                    except Exception as error:
                        if not (direct.follow_hold or follow and direct.reply_started):
                            raise
                        print(f"review-links direct save {direct.hold}: {error}", file=sys.stderr)
                        if direct.reply_started:
                            self.close_connection = True
                            return
                    finally:
                        self.direct_save = None
                    if not direct.follow_hold or direct.reply_started:
                        return
                    held: send_hold.HeldFields = {"hold": direct.hold, "seconds": 0}
                else:
                    held = direct
            if isinstance(direct, send_hold.DirectSave) and server.mode is ServerMode.LIVE:
                self.json_response(202, held, hold=send_hold.HoldHeader.HELD)
            else:
                self.saved_reply(held)
        finally:
            self.named_hold = ""
            self.rfile = original

    def list_signature(self, route: SplitResult, body: bytes) -> ListSignature:
        """Check the List token of a form before the store. A request without a List token needs no check."""
        server = cast(ReviewLinksServer, self.server)
        if route.query:
            return ListSignature.NOT_REQUIRED
        if route.path in LIST_ACTION_PATHS:
            fields = parse_qs(body.decode(errors="replace"), keep_blank_values=True)
            return ListSignature.check(server.root, fields) if "request" in fields else ListSignature.NOT_REQUIRED
        if route.path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
            return ListSignature.of(lambda: list_page.check_go(server.root, list_page.split_answer_read(body)[0].decode()))
        return ListSignature.NOT_REQUIRED

    @staticmethod
    def save_identity(path: str, body: bytes, token: object) -> bytes:
        """Name the action. A new token of a New item draft or a new read of the shown answers keeps its original hold."""
        if path in CARD_SAVE_PATHS or path in LIST_ACTION_PATHS or path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
            return list_page.split_answer_read(body)[0]
        if path not in NEW_ITEM_PATHS or token is None:
            return body
        return send_hold.draft_identity(body)

    def distinct_action(self, path: str, body: bytes, key: str) -> bytes:
        """Keep the signed prefix of a List request. Give different words their own action receipt."""
        identity = send_hold.action_id(key)
        if path in NEW_ITEM_PATHS:
            try:
                payload = cast(object, json.loads(body))
            except (ValueError, RecursionError):
                return body
            if isinstance(payload, dict):
                draft = cast(dict[str, object], payload)
                previous = str(draft.get("request_id", ""))
                draft["request_id"] = (
                    re.sub(r"(?<=-)[0-9a-f]{32}(?=-|$)", identity, previous, count=1)
                    if re.match(r"(?:s1|r[126])-[0-9a-f]{32}(?:-|$)", previous) else "r6-" + identity)
                capture = draft.get("capture_key")
                if (isinstance(capture, str)
                        and new_item_dialog.capture_key_matches_draft(capture, previous)):
                    destination = str(draft["request_id"]) + capture[len(previous):]
                    cast(ReviewLinksServer, self.server).page_captures.copy_draft(capture, destination)
                    draft["capture_key"] = destination
                return json.dumps(draft, ensure_ascii=False).encode()
        if path in CARD_SAVE_PATHS or path in LIST_ACTION_PATHS:
            if review_page.SAVE_ATTEMPT_HEADER in self.headers:
                self.headers.replace_header(review_page.SAVE_ATTEMPT_HEADER, identity)
            pairs = parse_qsl(body.decode(errors="replace"), keep_blank_values=True)
            updated: list[tuple[str, str]] = []
            for name, value in pairs:
                if name == "request" and path in LIST_ACTION_PATHS:
                    prefix, _ = list_page.ListFormRequestPrefix.parse(value)
                    value = prefix.format() + "." + identity
                elif name == "request" and path in CARD_SAVE_PATHS and send_hold.valid_hold_id(value):
                    value = key
                elif name == "failure_attempt":
                    value = identity
                updated.append((name, value))
            return urlencode(updated).encode()
        return body

    def save_for_list_release(self, route: SplitResult) -> None:
        """Save a send that has no hold. Answer with its result, or say that it waits for the end of the List stop."""
        server = cast(ReviewLinksServer, self.server)
        if not self.same_origin():
            self.json_response(403, {"reason": "Send from the console page."})
            return
        lengths = self.headers.get_all("Content-Length", [])
        try:
            size = int(lengths[0]) if len(lengths) == 1 and re.fullmatch(r"[0-9]{1,10}", lengths[0]) else 0
            if self.headers.get("Transfer-Encoding") or not 0 < size <= self.save_limit(capture=True):
                raise ValueError("The send has no valid size.")
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("The send is incomplete.")
            if self.is_preview_request(route.path, body):
                self.apply_capture(body)
                return
            if route.path == for_you_page.CLEAR_PATH:
                _ = self.for_you_clear_form(body)
            token = self.console_token(route.path, body)
            if token is not None and not self.valid_request_token(token):
                if route.path in NEW_ITEM_PATHS:
                    self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
                    return
                raise PermissionError("The console token expired. Refresh the page.")
            token_checked = token is not None or self.list_signature(route, body) is ListSignature.CHECKED
            with (server.send_holds.answering(), server.list_store_access(wait=True),
                  server.send_holds.admission_lock):
                request = self.name_older_form(body)
                if request and not send_hold.valid_hold_id(request):
                    request = ""
                original = self.save_identity(route.path, body, token)
                key = server.send_holds.request_key(request, self.path, body, identity=original)
                if request and key != request:
                    body = self.distinct_action(route.path, body, key)
                held = server.send_holds.hold(self.path, dict(self.headers.items()), body, 0,
                                              request_id=key, token_checked=token_checked, identity=original)
        except PermissionError as error:
            self.json_response(403, {"reason": str(error)})
            return
        except ValueError as error:
            self.json_response(400, {"reason": str(error)})
            return
        except send_hold.StoreError as error:
            self.json_response(503, {"code": error.code, "reason": "The server could not record the hold."})
            return
        except OSError as error:
            self.browser_failure(503, "The server could not record the hold.", error)
            return
        self.saved_reply(held, stopped=True)

    def saved_reply(self, held: send_hold.HeldFields, *, stopped: bool = False) -> None:
        server = cast(ReviewLinksServer, self.server)
        result = server.send_holds.result(held["hold"], wait=send_hold.result_wait())
        if isinstance(result, send_hold.HeldResponse):
            if result.location:
                self.redirect(result.location)
            else:
                self.held_response(held["hold"], result)
        elif result is send_hold.HoldState.CONFIRMED:
            self.confirmed_reply(held["hold"])
        elif not stopped:
            self.json_response(202, held, hold=send_hold.HoldHeader.HELD)
        elif self.accepts_html_without_metadata():
            self.html_response(202, change_page.document(f"<p>{LIST_STOP_WAIT}</p>"))
        else:
            self.json_response(202, {**held, "reason": LIST_STOP_WAIT}, hold=send_hold.HoldHeader.HELD)

    def apply_capture(self, body: bytes) -> None:
        original = self.rfile
        try:
            self.rfile = BytesIO(body)
            self._write_post(self.new_item_post)
        finally:
            self.rfile = original

    def console_token(self, path: str, body: bytes) -> object:
        """Read the console token of a send. A form whose records carry their own signature has none."""
        if path in CONSOLE_TOKEN_FORMS:
            return parse_qs(body.decode(errors="replace"), keep_blank_values=True).get("token", [""])[0]
        if self.headers.get_content_type() != "application/json":
            return None
        try:
            payload = cast(object, json.loads(body))
        except (ValueError, RecursionError):
            return None
        if isinstance(payload, dict) and "token" in payload:
            return cast(dict[str, object], payload)["token"] or ""
        return None

    def hold_post(self, route: SplitResult, seconds: int, request_id: str, review_attempt: str, *,
                  picture_delete: bool = False, allow_direct: bool = False) -> None:
        """Hold a marked send for Undo."""
        server = cast(ReviewLinksServer, self.server)
        if not self.same_origin(required=not allow_direct) or route.query:
            self.hold_admission_refusal(route.path, 403, "Send from the console page.")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            self.hold_admission_refusal(route.path, 400, "The send has no valid size.")
            return
        size = int(lengths[0])
        if not 0 < size <= self.save_limit(capture=route.path in NEW_ITEM_PATHS):
            self.hold_admission_refusal(route.path, 400, "The send is empty or too large.")
            return
        body = self.rfile.read(size)
        if len(body) != size:
            self.hold_admission_refusal(route.path, 400, "The send is incomplete.")
            return
        if route.path == for_you_page.CLEAR_PATH:
            try:
                _ = self.for_you_clear_form(body)
            except PermissionError as error:
                self.hold_admission_refusal(route.path, 403, str(error))
                return
            except ValueError as error:
                self.hold_admission_refusal(route.path, 400, str(error))
                return
        if route.path == console_tune.PAGE_PATH:
            self.hold_admission_refusal(route.path, 400, "This setting has no Undo.")
            return
        if self.is_preview_request(route.path, body):
            self.apply_capture(body)
            return
        token = self.console_token(route.path, body)
        if token is not None and not self.valid_request_token(token):
            if route.path in NEW_ITEM_PATHS:
                self.json_response(403, {"code": "stale_token", "error": STALE_NEW_ITEM_TOKEN})
            elif route.path == kill_action.PATH:
                self.json_response(403, {"reason": "The Kill request is not authorized. Confirm again."})
            else:
                self.hold_admission_refusal(route.path, 403, "The console token expired. Refresh the page.")
            return

        original = self.save_identity(route.path, body, token)

        def list_body() -> str:
            return original.decode("utf-8")

        signature = ListSignature.NOT_REQUIRED
        try:
            if (route.path in LIST_ACTION_PATHS and not allow_direct and request_id and not review_attempt
                    and server.send_holds.has_hold(request_id)
                    and server.send_holds.request_key(request_id, route.path, body) == request_id):
                self.json_response(202, server.send_holds.hold(route.path, dict(self.headers.items()), body, seconds,
                                                               request_id=request_id, accepted_list=True),
                                   hold=send_hold.HoldHeader.HELD)
                return
            unlink = (route.path in LIST_ACTION_PATHS and not picture_delete
                      and parse_qs(list_body()).get("action") == ["sequence-unlink"])
            if route.path in LIST_ACTION_PATHS and (not allow_direct or unlink):
                signed = parse_qs(list_body(), keep_blank_values=True)
                if "request" not in signed and request_id and not allow_direct:
                    signed["request"] = [send_hold.action_id(request_id)]
                try:
                    with server.list_store_access(wait=True):
                        signature = ListSignature.check(server.root, signed)
                except OSError as error:
                    raise send_hold.StoreError(str(error)) from error
                if not picture_delete and signed.get("action") == ["delete-picture"]:
                    raise ValueError("Use the picture delete button in the Links box.")
            if picture_delete or unlink:
                if not self.same_origin(required=True):
                    self.hold_admission_refusal(route.path, 403, "Send from the console page.")
                    return
                seconds = conf.read_or_repository("review_links").whole("undo_seconds.remove")
                review_attempt = ""
            elif allow_direct:
                if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    self.html_response(400, change_page.document("<p>Use the answer form on the review page.</p>"))
                    return
                self.store_direct(route, lambda: self._write_post(self.list_post), body)
                return
        except ValueError as error:
            self.hold_admission_refusal(route.path, 400, str(error))
            return
        except send_hold.StoreError as error:
            print(f"review-links List form: {error}", file=sys.stderr)
            self.hold_admission_refusal(route.path, 503, "The server could not record the hold.")
            return

        if review_attempt and self.headers.get_content_type() == 'application/x-www-form-urlencoded':
            # Keep the attempt in the replay body. The browser uses the same hold for the same form.
            body += b'&failure_attempt=' + review_attempt.encode('ascii')

        def submit(hold_id: str) -> send_hold.HeldFields:
            # Only a matching active removal needs a join. Replay handles invalid words.
            accepted = signature is ListSignature.CHECKED
            if accepted and picture_delete and server.send_holds.picture_deletes():
                try:
                    delete = list_page.validate_held_picture_delete(server.root, list_body())
                except OSError:
                    accepted = False
                    delete = None
                except ValueError:
                    delete = None
                if delete is not None:
                    return server.send_holds.hold_picture_delete(delete, route.path, headers, body, seconds, hold_id)
            if accepted and unlink and server.send_holds.sequence_unlinks():
                try:
                    target = list_page.sequence_unlink_target(list_body())
                except ValueError:
                    target = None
                if target is not None:
                    return server.send_holds.hold_sequence(target, route.path, headers, body, seconds, hold_id)
            return server.send_holds.hold(route.path, headers, body, seconds, request_id=hold_id,
                accepted_list=accepted,
                token_checked=token is not None, identity=original)

        with ExitStack() as answer:
            try:
                with server.list_store_access(wait=True):
                    # Keep the hold active until the reply and any refusal writes are complete.
                    _ = answer.enter_context(server.send_holds.answering())
                    with server.send_holds.admission_lock:
                        _ = self.name_older_form(original)
                        key = server.send_holds.request_key(request_id, route.path, body, identity=original)
                        if request_id and request_id != key:
                            body = self.distinct_action(route.path, body, key)
                            if review_attempt:
                                review_attempt = send_hold.action_id(key)
                        if request_id and server.send_holds.result(key, wait=0) is send_hold.HoldState.CONFIRMED:
                            self.confirmed_reply(key)
                            return
                        headers = dict(self.headers.items())
                        digest = (send_hold.form_digest(route.path, original or body) if review_attempt
                                  else FormDigestAbsent.UNRECORDED)
                        if isinstance(digest, str) and server.send_holds.reported_damage(key):
                            server.send_holds.recover_damaged_hold(route.path, headers, body, key, review_attempt, digest)
                        with server.review_attempts.processing(review_attempt, admitting_hold=True) as admission:
                            if admission is not ReviewSaveAdmission.ACCEPTED:
                                self.review_attempt_reply(admission, hold_admission=True)
                                return
                            held = server.review_attempts.hold(review_attempt, key, submit, digest=digest)
                    if isinstance(held, (ReviewSaveAttemptState, SavedReviewAttempt, RefusedReviewSave)):
                        self.review_attempt_reply(held, hold_admission=True)
                    else:
                        self.json_response(202, held, hold=send_hold.HoldHeader.HELD)
            except ReviewHoldReceiptFailed as error:
                reason = "The server could not record the hold."
                if route.path in CARD_SAVE_PATHS:
                    try:
                        fields = review_page.review_fields(list_page.split_answer_read(body)[0].decode('utf-8'))
                    except ValueError:
                        pass
                    else:
                        self._write_post(lambda: self.review_refusal(503, reason, error, fields, review_attempt,
                                                                      hold_admission=True))
                        return
                self.hold_admission_refusal(route.path, 503, reason)
            except ValueError as error:
                self.hold_admission_refusal(route.path, 400, str(error))
            except OSError:
                self.hold_admission_refusal(route.path, 503, "The server could not record the hold.")

    def need_recovery(self, server: ReviewLinksServer) -> None:
        if self.command == "GET" and server.delivery_status.startup_recovery_pending.is_set():
            server.studio_cache.readers.start_order.need(StartJob.REVIEW, StartJob.STUDIO)

    def held_review_outcome(self, server: ReviewLinksServer, hold_id: str) -> ReviewSaveOutcome:
        outcome = server.review_attempts.outcome(hold_id, server.delivery_status)
        if outcome is ReviewSaveAttemptState.PENDING:
            self.need_recovery(server)
        return outcome

    def confirmed_reply(self, hold_id: str) -> None:
        """Say that a page read the result. Add `reply` only if the facts of that result prove the save."""
        server = cast(ReviewLinksServer, self.server)
        fields: dict[str, object] = {"hold_state": "confirmed"}
        facts = server.send_holds.confirmed_facts(hold_id)
        if facts is not None and facts.get("review_save_record") is True:
            try:
                receipt = self.held_review_outcome(server, hold_id)
            except (OSError, ValueError) as error:
                print(f"review-links Review hold result {hold_id}: {error}", file=sys.stderr)
                receipt = ReviewSaveAttemptState.UNKNOWN
            facts = ({**{name: value for name, value in facts.items() if name != "review_save_record"}, **receipt.reply_fields()}
                     if isinstance(receipt, SavedReviewAttempt) else None)
        if facts is not None:
            # A page that needs more than these facts reads the item again.
            details: dict[str, object] = {} if "words_saved" in facts else {"detail_unavailable": True}
            fields["reply"] = {"answer": "", "delivery_pending": False, **details, **facts}
        self.json_response(404 if self.command == "GET" else 200, fields, hold_outcome="confirmed")

    def hold_result(self, hold_id: str) -> None:
        """Answer with the response of a released send, or say that it is still held."""
        server = cast(ReviewLinksServer, self.server)
        refusal = self.tailscale_refusal()
        if refusal or not self.same_origin():
            self.json_response(403, {"reason": refusal or "Read the send from the console page."})
            return
        preview = self.headers.get(send_hold.REQUEST_HEADER) == hold_id
        wait = 0.25 if preview else send_hold.result_wait()
        result: send_hold.HeldResponse | send_hold.HoldState = send_hold.HoldState.MISSING
        if send_hold.valid_hold_id(hold_id):
            deadline = time.monotonic() + wait
            try:
                hold_id = server.send_holds.canonical_hold_id(hold_id, wait=wait)
                result = server.send_holds.result(hold_id, wait=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                result = send_hold.HoldState.PENDING
        if result is send_hold.HoldState.PENDING:
            self.need_recovery(server)
            saved = server.saved_repair(hold_id) if preview else {}
            if preview and server.send_holds.plan_pending(hold_id):
                saved = {"plan_pending": True}
            if preview and not saved:
                try:
                    saved = server.review_attempts.pending_response_fields(hold_id)
                except (OSError, ValueError) as error:
                    print(f"review-links Review hold {hold_id}: {error}", file=sys.stderr)
            if preview and (progress := server.pause_actions.status(hold_id)):
                saved = dict(progress)
            fault = server.send_holds.fault(hold_id)
            if fault is not None:
                saved = {**saved, "save_failed": True}
            if server.send_holds.save_applied(hold_id):
                saved = {**saved, "save_applied": True}
            self.json_response(202, {"pending": True, **saved}, hold=send_hold.HoldHeader.PENDING, fault=fault)
        elif result is send_hold.HoldState.CONFIRMED:
            self.confirmed_reply(hold_id)
        elif result is send_hold.HoldState.UNDONE:
            self.json_response(404, {"reason": "This send was undone.", "hold_state": result.value},
                               hold_outcome="undone")
        elif result is send_hold.HoldState.MISSING:
            self.json_response(404, {"reason": "This send was undone or its result expired.", "hold_state": result.value,
                                     "keep_seconds": send_hold.result_keep_seconds()}, hold_outcome="missing")
        else:
            if server.pause_actions.status(hold_id):
                server.reset_accounts_cache()
                server.clear_staff_snapshot()
            self.held_response(hold_id, result)

    def held_response(self, hold_id: str, result: send_hold.HeldResponse) -> None:
        """Give the page the response of a released send."""
        server = cast(ReviewLinksServer, self.server)
        if result.body == send_hold.CONFIRMED_BODY:
            self.json_response(result.status, {"hold_state": "confirmed"}, hold_outcome="confirmed")
            return
        if result.body.startswith(b'{"review_save_record": true'):
            fields = cast(dict[str, object], json.loads(result.body))
            if fields.pop('review_save_record', False) is True:
                try:
                    receipt = self.held_review_outcome(server, hold_id)
                except (OSError, ValueError) as error:
                    print(f"review-links Review hold result {hold_id}: {error}", file=sys.stderr)
                    self.json_response(202, {"pending": True}, hold=send_hold.HoldHeader.PENDING)
                    return
                if isinstance(receipt, SavedReviewAttempt):
                    self.json_response(result.status, {**fields, **receipt.reply_fields()}, hold_outcome="result")
                elif isinstance(receipt, RefusedReviewSave):
                    self.review_attempt_reply(receipt)
                else:
                    self.json_response(202, {"pending": True}, hold=send_hold.HoldHeader.PENDING)
                return
        if result.content_type.startswith("text/html"):
            self.encoded_response(result.status, result.body, result.content_type,
                                  {"X-Send-Hold-Outcome": "result"}, apply_theme=False)
            return
        self.send_response(result.status)
        self.send_header("X-Send-Hold-Outcome", "result")
        self.send_header("Content-Type", result.content_type)
        self.send_header("Content-Length", str(len(result.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        _ = self.wfile.write(result.body)

    def json_response(self, status: int, fields: Mapping[str, object], *,
                      hold: send_hold.HoldHeader | None = None,
                      hold_outcome: Literal["undone", "missing", "confirmed", "result"] | None = None,
                      fault: save_fault.SaveFault | None = None) -> None:
        """Send this reply. A reply about a failed save names its cause in a header."""
        if fault is None and status >= 500:
            # The handler sends this reply while it handles the error of the save.
            fault = save_fault.of(sys.exception())
        if hold is send_hold.HoldHeader.HELD and isinstance(key := fields.get("hold"), str):
            if cast(ReviewLinksServer, self.server).send_holds.result(key, wait=0) is send_hold.HoldState.CONFIRMED:
                self.confirmed_reply(key)
                return
        if hold is None:
            fields = self.save_answer_read(status, fields)
        content = json.dumps(fields).encode("utf-8")
        if self.direct_save is not None and hold is not send_hold.HoldHeader.HELD:
            response = send_hold.HeldResponse(status, "application/json; charset=utf-8", content,
                                              kept=fields.get("kept") is True, fault=fault or save_fault.SaveFault.OTHER)
            if self.direct_save.defer_reply(response):
                return
        self.send_response(status)
        if fields.get("kept") is True:
            self.send_header("X-Save-Kept", "1")
        if fault is not None:
            self.send_header(save_fault.HEADER, fault)
        if hold is not None:
            self.send_header("X-Send-Hold", hold.value)
        if hold_outcome is not None:
            self.send_header("X-Send-Hold-Outcome", hold_outcome)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            _ = self.wfile.write(content)
            self.wfile.flush()

    @override
    def guess_type(self, path: str | os.PathLike[str]) -> str:
        if Path(path).suffix.lower() in (".html", ".htm"):
            return "text/html; charset=utf-8"
        guessed = super().guess_type(path)
        if guessed.startswith("image/"):
            return guessed
        return "text/plain; charset=utf-8"


class ConsoleReviewSnapshotCache(review_page.ReviewSnapshotCache):
    def linked_records(self, *, fresh_for: staff.StaffSnapshot | None = None) -> list_page.ImmediateReviewRecords:
        """Return the published records without waiting for a build."""
        with self._condition:
            snapshot = self.published()
            if self._checked_saves < self.readers.saves or self._check_failed:
                # Defer links until Review checks the sources that the save can change.
                return list_page.LinkedReviewRead.FROM_DISK
        if isinstance(snapshot, review_page.SnapshotUnavailable):
            return list_page.LinkedReviewRead.FROM_DISK
        if fresh_for is not None and (
                snapshot.partial or snapshot.notices
                or snapshot.members != fresh_for or snapshot.zone != user_zone()
                or not list_page.review_sources_current(snapshot.source_stamps)):
            if snapshot.saved_list_records and snapshot.members == fresh_for and snapshot.zone == user_zone():
                return review_page.ReviewCardRecords({}, snapshot.saved_list_records, snapshot.item_targets)
            return list_page.LinkedReviewRead.FROM_DISK
        return snapshot.records


@dataclass(frozen=True)
class StaffSnapshotUnloaded:
    """The next reader must load staff from its authority."""


@dataclass(frozen=True)
class StaffSnapshotAttempt:
    """Keep the result and completion time of the last cache read."""

    finished_at: float
    result: staff.StaffSnapshot | staff.ReadStaffAuthority


class StudioSendHolds(send_hold.Holds):
    """Share active holds for picture deletes and Sequence unlinks."""

    new_item_paths: frozenset[str] = NEW_ITEM_PATHS

    def __init__(self, folder: Path, replay: send_hold.Replay, *,
                 attempts: ReviewSaveAttempts | None = None,
                 tracked_paths: frozenset[str] = send_hold.NO_TRACKED_PATHS) -> None:
        records = attempts or ReviewSaveAttempts(folder.parent / REVIEW_SAVE_ATTEMPTS_FOLDER)
        # The receipt reader uses the server's Review attempt types.
        read = cast(send_hold.Check, import_module("scripts.review_links.save_receipts").check)

        def check(path: str, headers: Mapping[str, str], body: bytes, request_id: str,
                  admission_attempt: str = "") -> send_hold.Receipt:
            receipt = read(path, headers, list_page.split_answer_read(body)[0], request_id)
            if not admission_attempt and isinstance(receipt, send_hold.Partly) and receipt.missing == "not-applied":
                note = unapplied_saves.find(folder.parent, request_id)
                if not isinstance(note, unapplied_saves.Note):
                    raise OSError("The stored note is unavailable.")
                try:
                    if not unapplied_saves.finish(note, list_page.deliver):
                        raise send_hold.MessagePending("The producer message is pending.")
                except ValueError as error:
                    raise send_hold.MessagePending("The producer message is pending.") from error
                receipt = send_hold.Done(note.reply(), kept=True)
            if not isinstance(receipt, send_hold.Done) or admission_attempt and receipt.status >= 400:
                return receipt
            route = urlsplit(path).path
            saved_read = route in LIST_ACTION_PATHS and receipt.response.get("state") == "read"
            if receipt.kept or saved_read or route in CARD_SAVE_PATHS:
                header = review_page.SAVE_ATTEMPT_HEADER.lower()
                attempt = next((value for key, value in headers.items() if key.lower() == header), "")
                fields = parse_qs(body.decode("utf-8", errors="replace"))
                attempt = fields.get("failure_attempt", [attempt])[0]
                if (re.fullmatch(r"[0-9a-f]{32}", attempt)
                        and (not admission_attempt or attempt == admission_attempt)
                        and (receipt.kept or saved_read or moved_card(fields.get("row", [""])[0]))):
                    records.recover_kept(attempt, receipt.response.get("words_saved") is True,
                                         str(receipt.response.get("studio_url", "")))
            if admission_attempt:
                return receipt
            if route in CARD_SAVE_PATHS or route in LIST_ACTION_PATHS or route in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
                try:
                    answer_read = list_page.recover_answer_read(folder.parent, route, body, receipt.status, receipt.response)
                except Exception as error:
                    # The action is saved, so an error in the read must not send its form again.
                    answer_read = list_page.StoppedAnswerRead.failed(error).save()
                if answer_read:
                    return replace(receipt, response={**receipt.response, **answer_read})
            return receipt

        super().__init__(folder, replay, record_replay=records.record_hold_replay, tracked_paths=tracked_paths | CARD_SAVE_PATHS,
                         other_paths=OUTSIDE_LIST, check=check, picture_receipt=self.picture_batch)
        self._held_unlinks: dict[str, HeldSequenceUnlink] = {}
        self.admission_lock: threading.Lock = threading.Lock()
        self._attempts: ReviewSaveAttempts = records
        self._check_receipt: Callable[[str, Mapping[str, str], bytes, str, str], send_hold.Receipt] = check

    def recover_damaged_hold(self, path: str, headers: Mapping[str, str], body: bytes, hold: str, attempt: str,
                             digest: str) -> None:
        """Confirm a saved press without sending a message or starting an action."""
        try:
            interrupted = self._attempts.interrupted(attempt)
            if (isinstance(interrupted, InterruptedReviewSave) and interrupted.hold_id == hold
                    and interrupted.digest == digest and self.damaged_hold(hold)):
                _ = self._check_receipt(path, headers, body, hold, attempt)
        except Exception as error:
            # A read or form error leaves the started receipt pending.
            print(f"review-links damaged hold {hold}: {error}", file=sys.stderr)

    def picture_batch(self, count: str, saved: send_hold.PendingFile, response: send_hold.HeldResponse) -> send_hold.PictureBatch:
        return picture_saves.batch(self._folder.parent, count, saved, response)

    @override
    def shared_values(self, saved: send_hold.PendingFile) -> frozenset[str]:
        path = urlsplit(saved["path"]).path
        if path in SETTING_PATHS or path == pause_actions.PATH:
            body = base64.b64decode(saved["body"])
            if path == pause_actions.PATH:
                # A command changes the whole tree of its target, so the last press must apply last.
                return frozenset((path,))
            text = body.decode(errors="replace")
            if path == accounts_page.PAGE_PATH and accounts_page.changes_sessions(parse_qs(text, keep_blank_values=True)):
                # These actions can be long, so a different save does not wait for them.
                return frozenset()
            fields = dict(parse_qsl(text, keep_blank_values=True))
            for field in ("theme", "studio-closed", "seconds", "zone", "duty", "alert", "key",
                          "credit_account", "quota_account", "context_role", "group"):
                if field in fields:
                    # The alert switches share one config value.
                    target = "" if path == settings_page.PAGE_PATH or field == "alert" else fields[field]
                    return frozenset((f"{path}/{field}/{target}",))
            return frozenset()
        if path in CARD_SAVE_PATHS:
            fields = dict(parse_qsl(base64.b64decode(saved["body"]).decode(errors="replace")))
            # Go and List use the item number. Review also keeps its full address in the log.
            identity = fields.get("studio_item", "").rpartition("/")[2]
            return frozenset((identity,)) if identity else frozenset()
        if path not in LIST_ACTION_PATHS and path != console_tune.PAGE_PATH:
            return frozenset()
        fields = dict(parse_qsl(base64.b64decode(saved["body"]).decode(errors="replace")))
        if path == console_tune.PAGE_PATH:
            # Different Machines keys can change the same machine, so an old choice must apply before a newer one.
            page = fields.get("page", "")
            return frozenset((f"setting/{page if page == machines_page.PAGE else fields.get('key', '')}",))
        action = fields.get("action", "")
        if action not in org_chart.QUEUE_ACTIONS and action not in PRIORITY_ACTIONS:
            return frozenset()
        try:
            item = list_records.load(staff.StaffId(fields["keeper"]), fields["id"])
        except (KeyError, OSError, ValueError):
            return frozenset(("queue/*" if action in org_chart.QUEUE_ACTIONS else "priority/*",))
        if action in org_chart.QUEUE_ACTIONS:
            return frozenset((f"queue/{item.owner}",))
        return frozenset((f"priority/{item.producer}",))

    @override
    def list_press(self, path: str, body: bytes) -> press_order.ListPress | None:
        """Describe the press for the rule of a late older press."""
        if urlsplit(path).path not in LIST_ACTION_PATHS:
            return None
        fields = dict(parse_qsl(body.decode(errors="replace")))
        try:
            action, keeper, identity = fields["action"], staff.StaffId(fields["keeper"]), fields["id"]
            if action not in press_order.SETS:
                return None
            press = press_order.ListPress(action=action, item=f"{keeper}/{identity}", scope=fields.get("scope", ""),
                                          producer="", tag="", starts_work=False)
            if action in list_page.ListTagAction:
                press["tag"] = list_records.Tag(fields.get("words", "")).text
            if action in PRIORITY_ACTIONS:
                item = list_records.load(keeper, identity)
                press["producer"] = item.producer
                # The same press gives this answer before and after it starts the work.
                press["starts_work"] = action == "top" and (
                    list_page.top_starts_work(keeper, item) or the_list.has_priority_start(item, fields["request"]))
        except (KeyError, OSError, ValueError):
            return None
        return press

    def plan_pending(self, hold_id: str) -> bool:
        with self._lock:
            return hold_id in self._yielding

    @override
    def pending_retry(self, hold_id: str) -> None:
        super().pending_retry(hold_id)
        saved = self._active[hold_id]
        if urlsplit(saved["path"]).path in LIST_ACTION_PATHS:
            fields = parse_qs(base64.b64decode(saved["body"]).decode(errors="replace"))
            if fields.get("action") == ["approve-plan"]:
                self._yielding.add(hold_id)

    @override
    def order_values(self, hold_id: str, saved: send_hold.PendingFile) -> frozenset[str]:
        """A request that only sends saved words again changes no record, so it has no place in the order."""
        path = urlsplit(saved["path"]).path
        if path in LIST_ACTION_PATHS or path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
            fields = dict(parse_qsl(base64.b64decode(saved["body"]).decode(errors="replace")))
            # A priority retry can refuse a priority that is not saved yet, so it keeps its place.
            repeats = fields.get("action") == "retry-words" and "priority-words" not in fields
            if repeats or fields.get("delivery-mode") in ("status", "retry"):
                return frozenset()
        return super().order_values(hold_id, saved)

    @override
    def _ready(self, hold_id: str) -> bool:
        """Resolve missing owners before a later request can change the same queue or priority."""
        if any(self._outside_list(key) == self._outside_list(hold_id) for key in self._recovering if key in self._active):
            return super()._ready(hold_id)
        for prefix in ("queue/", "priority/"):
            if not any(value.startswith(prefix) for value in self._order[hold_id]):
                continue
            unknown = prefix + "*"
            group = [key for key, keys in self._order.items() if any(value.startswith(prefix) for value in keys)]
            for key in group:
                if unknown in self._order[key]:
                    self._order[key] = (self._order[key] - {unknown}) | self.shared_values(self._active[key])
            if unknown in self._order[hold_id]:
                group_before = group
            else:
                group_before = [key for key in group if key == hold_id or unknown in self._order[key]]
            if min(group_before, key=lambda key: self._active[key]["due"]) != hold_id:
                return False
        return super()._ready(hold_id)

    @override
    def recover(self) -> None:
        """Preserve the Review report for an interrupted send from an older server."""
        for path in self._folder.glob("*.json"):
            if not send_hold.valid_hold_id(path.stem):
                continue
            saved = self._saved(path)
            if (not isinstance(saved, send_hold.NoHold) and saved["state"] == "released"
                    and saved["status"] == LEGACY_INTERRUPTED_RESULT.status
                    and self.result(path.stem, wait=0) == LEGACY_INTERRUPTED_RESULT):
                _ = self._record_outcome(path.stem, LEGACY_INTERRUPTED_RESULT)
        super().recover()

    def picture_deletes(self) -> dict[str, send_hold.HeldFields]:
        """Read the active picture deletes and their remaining Undo time."""
        with self._lock:
            deletes: dict[str, send_hold.HeldFields] = {}
            for hold_id, saved in self._active.items():
                if saved["path"] not in LIST_ACTION_PATHS or not saved.get("accepted_list"):
                    continue
                try:
                    fields = parse_qs(base64.b64decode(saved["body"]).decode("utf-8"))
                except ValueError:
                    continue
                if fields.get("action") != ["delete-picture"] or not (words := fields.get("words")):
                    continue
                deletes[words[0]] = self._held_fields(hold_id)
            return deletes

    def hold_picture_delete(self, delete: list_page.SignedPictureDelete, path: str, headers: Mapping[str, str], body: bytes,
                            seconds: int, hold_id: str) -> send_hold.HeldFields:
        """Join an active delete of this picture. The caller holds `admission_lock`, so no first write runs unseen."""
        while pending := self.picture_deletes().get(delete.picture):
            pending_id = pending["hold"]
            with self._turn(pending_id):
                with self._lock:
                    saved = self._active.get(pending_id)
                if saved is None:
                    # The delete ended before this turn.
                    continue
                original = base64.b64decode(saved["body"])
                fields = list_page.list_action_fields(original.decode(), accepted_hold=True)
                first_key = f'{fields["keeper"][0]}/{fields["id"][0]}'
                sources = fields.get(list_page.PICTURE_DELETE_SOURCE, ())
                if delete.item_key != first_key and delete.item_key not in sources:
                    if pending_id not in self._timers:
                        raise ValueError("The picture delete is finishing. Try again.")
                    joined = urlencode({list_page.PICTURE_DELETE_SOURCE: delete.item_key}).encode()
                    updated = saved.copy()
                    updated["body"] = base64.b64encode(original + b"&" + joined).decode("ascii")
                    try:
                        self._write(pending_id, updated)
                    except atomic_file.AtomicDurabilityUnconfirmed as error:
                        print(f"review-links send hold {pending_id}: warning: {error}", file=sys.stderr)
                    with self._lock:
                        self._active[pending_id] = updated
                return pending
        # Admission already checked the signed form. Replay it as an accepted List action.
        return self.hold(path, headers, body, seconds, request_id=hold_id, accepted_list=True)

    @override
    def _schedule(self, hold_id: str, saved: send_hold.PendingFile) -> None:
        if saved.get("accepted_list") and saved["path"] in LIST_ACTION_PATHS:
            try:
                target = list_page.sequence_unlink_target(base64.b64decode(saved["body"], validate=True).decode())
            except (OSError, ValueError):
                target = None
            if target is not None:
                unlink = HeldSequenceUnlink(hold_id, target, saved["due"] - send_hold.RELEASE_GRACE_SECONDS)
                # A page read drops an unlink without an active hold, so add both together.
                with self._lock:
                    self._held_unlinks[hold_id] = unlink
                    super()._schedule(hold_id, saved)
                return
        super()._schedule(hold_id, saved)

    def sequence_unlinks(self) -> dict[Path, tuple[HeldSequenceUnlink, ...]]:
        """Return only active unlinks, including ones the server is writing."""
        with self._lock:
            self._held_unlinks = {hold: unlink for hold, unlink in self._held_unlinks.items() if hold in self._active}
            unlinks = tuple(self._held_unlinks.values())
        folders: dict[Path, list[HeldSequenceUnlink]] = {}
        for unlink in unlinks:
            folders.setdefault(unlink.target.folder, []).append(unlink)
        return {folder: tuple(unlinks) for folder, unlinks in folders.items()}

    def hold_sequence(self, target: SequenceUnlinkTarget, path: str, headers: Mapping[str, str],
                      body: bytes, seconds: int, request_id: str) -> send_hold.HeldFields:
        """Join an active unlink after checking this tab's signed request.

        The caller holds `admission_lock`, so no first write runs unseen.
        """
        with self._turn(request_id):
            while not request_id or not self.has_hold(request_id):
                held = next((held for held in self.sequence_unlinks().get(target.folder, ())
                             if held.target.number == target.number and held.target.removed_links == target.removed_links), None)
                if held is None:
                    break
                if held.target.replacement_links() != target.replacement_links():
                    raise ValueError("An unlink of this item already holds these links with different replacement links.")
                with self._turn(held.hold):
                    with self._lock:
                        ended = held.hold not in self._active
                    if not ended:
                        return self._join(request_id, held.hold)
            return self.hold(path, headers, body, seconds, request_id=request_id, accepted_list=True)

    @override
    def undo(self, hold_id: str) -> send_hold.UndoResult:
        outcome = super().undo(hold_id)
        if outcome is send_hold.UndoResult.UNDONE:
            with self._lock:
                self._lock.notify_all()
        return outcome


class MacSendHolds(StudioSendHolds):
    """Send the original press with its saved ID. Only the owner can check record receipts."""

    def __init__(self, forward: RecordForwarder, replay: send_hold.Replay, attempts: ReviewSaveAttempts,
                 tracked_paths: frozenset[str]) -> None:
        self.forward: RecordForwarder = forward
        self._reported: set[str] = set()
        super().__init__(forward.root / send_hold.HOLD_FOLDER, replay, attempts=attempts, tracked_paths=tracked_paths)

    @override
    def picture_batch(self, count: str, saved: send_hold.PendingFile, response: send_hold.HeldResponse) -> send_hold.PictureBatch:
        """natedev saves the pictures of a record press. Keep the address of its hold as their destination."""
        if not record_address(urlsplit(saved["path"])):
            return super().picture_batch(count, saved, response)
        target = send_hold.UnknownDestination(kind="unknown", path=f'{send_hold.HOLD_PATH}/{saved.get("request_id", "")}')
        return send_hold.PictureBatch(count=int(count) if count.isdecimal() else 0, target=target, results={})

    def picture_owner(self, hold_id: str) -> str:
        """Return the natedev hold that has the words of this press, or "" when the Mac keeps the pictures."""
        try:
            target = self.pictures(hold_id)["target"]
        except send_hold.StoreError:
            return ""
        prefix = send_hold.HOLD_PATH + "/"
        return target["path"].removeprefix(prefix) if target["kind"] == "unknown" and target["path"].startswith(prefix) else ""

    @override
    def _send(self, hold_id: str) -> bool:
        saved = self._active[hold_id]
        route = urlsplit(saved["path"])
        if not record_address(route):
            return super()._send(hold_id)
        if saved["state"] == "pending":
            # natedev can save the press before its answer is lost. Undo must not succeed then.
            try:
                self._write(hold_id, {**saved, "state": "applying", "request_id": hold_id})
            except OSError as error:
                return self._keep(hold_id, f"The press file cannot be written: {error}.", save_fault.of(error))
        headers = [*saved["headers"].items(), (send_hold.REQUEST_HEADER, hold_id)]
        form = base64.b64decode(saved["body"])
        if route.path in LIST_ACTION_PATHS:
            # The store added these fields after the check of the form. The headers have the attempt.
            # One signed delete removes the picture, so its other items need no field.
            form = b"&".join(part for part in form.split(b"&") if part.partition(b"=")[0] not in STORED_LIST_FIELDS)
        try:
            result, hold, held = self._ask("POST", route, headers, form)
            if hold:
                # natedev has the press now. The hold that it names has the result.
                held = str(cast(dict[str, object], json.loads(result.body)).get("hold", hold_id))
                result, hold, _ = self._ask("GET", urlsplit(f"{send_hold.HOLD_PATH}/{held}"), [], b"")
                if hold and cast(dict[str, object], json.loads(result.body)).get("save_applied") is True:
                    with self._lock:
                        self._applied.add(hold_id)
        except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException, conf.Unusable):
            return self._keep(hold_id, f"No answer from {staff.OWNER_MACHINE}.", save_fault.SaveFault.NO_ANSWER)
        if hold or result.needs_retry():
            return self._keep(hold_id, f"{staff.OWNER_MACHINE} returned HTTP {result.status}.",
                              send_hold.HoldState.PENDING if hold else result.fault)
        self._reported.discard(hold_id)
        if result.status >= 400:
            print(f"review-links: {staff.OWNER_MACHINE} refused a stored press with HTTP {result.status}. "
                  + "The Mac kept its words.", file=sys.stderr)
        # The picture receipt reads the ID that natedev uses. Keep the state "applying": Undo must not succeed now.
        with self._turn(hold_id), self._lock:
            self._active[hold_id] = {**self._active[hold_id], "request_id": held or hold_id}
        self._record_replay(hold_id, result)
        return True

    def _ask(self, method: str, route: SplitResult, headers: Headers, form: bytes) -> tuple[send_hold.HeldResponse, bool, str]:
        """Return the answer of natedev, whether natedev still works on the press, and the hold that it names."""
        status, received, body = self.forward.send(method, route, headers, form)
        fields = {name.lower(): value for name, value in received}
        try:
            answer = cast(object, json.loads(body))
        except ValueError:
            answer = None
        if fields.get("x-send-hold-outcome") == "confirmed":
            # A page of natedev already read this result, so this is no refusal. Only its facts prove the save.
            status = 200
            answer = cast(dict[str, object], answer).get("reply") if isinstance(answer, dict) else None
            body = json.dumps(answer).encode() if isinstance(answer, dict) else send_hold.CONFIRMED_BODY
        # The hold address answers without the X-Save-Kept header.
        kept = isinstance(answer, dict) and cast(dict[str, object], answer).get("kept") is True
        result = send_hold.HeldResponse(status, fields.get("content-type", ""), body, fields.get("location", ""), kept,
                                        save_fault.read(fields.get(save_fault.HEADER.lower())))
        named = fields.get(HOLD_ID_HEADER.lower(), "")
        return (result, status == 202 and fields.get("x-send-hold") in ("held", "pending"),
                named if send_hold.valid_hold_id(named) else "")

    @override
    def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
        """A refusal goes beside the press file, so that the file keeps the words and no start sends them again."""
        if saved["state"] != "released" or saved["status"] < 400:
            super()._write(hold_id, saved)
            return
        with self._turn(hold_id):
            self._refusals.mkdir(mode=0o700, exist_ok=True)
            atomic_file.sync_folder(self._refusals.parent)
            atomic_file.write_text_atomic(self._refusals / f"{hold_id}.json", json.dumps(saved), new_file_mode=0o600)

    def _keep(self, hold_id: str, reason: str,
              fault: save_fault.SaveFault | Literal[send_hold.HoldState.PENDING]) -> bool:
        """Send the press again after the usual interval. Report its first failure only."""
        if hold_id not in self._reported:
            self._reported.add(hold_id)
            print(f"review-links: The Mac kept a stored press. {reason}", file=sys.stderr)
        self._retry_later(hold_id, None if fault is send_hold.HoldState.PENDING else fault)
        return False


class FixtureSendHolds(StudioSendHolds):
    """Protect hold writes from fixture removal."""

    def __init__(self, server: ReviewLinksServer, replay: send_hold.Replay) -> None:
        self._server: ReviewLinksServer = server
        self._undo_writes: dict[str, Future[send_hold.UndoResult]] = {}
        super().__init__(server.root / send_hold.HOLD_FOLDER, replay,
                         attempts=server.review_attempts,
                         tracked_paths=frozenset((for_you_page.CLEAR_PATH,)))

    @override
    @contextmanager
    def _turn(self, hold_id: str) -> Generator[None]:
        # A request with the store locks can wait for a turn, so take those locks first here also.
        with self._server.list_store_access(wait=True), super()._turn(hold_id):
            yield

    @override
    def undo(self, hold_id: str) -> send_hold.UndoResult:
        """Reserve the cancellation before waiting for the fixture store."""
        with self._lock:
            other = self._undo_writes.get(hold_id)
            write: Future[send_hold.UndoResult] | None = None
            saved = self._active.get(hold_id)
            if (other is None and saved is not None and saved["state"] == "pending"
                    and (timer := self._timers.pop(hold_id, None)) is not None):
                if timer.finished.is_set():
                    # An early release already canceled the timer. Preserve its time if Undo fails.
                    saved["due"] = time.time()
                timer.cancel()
                write = Future()
                self._undo_writes[hold_id] = write
        if other is not None:
            return other.result()
        if write is None:
            return self._write_undo(hold_id, reserved=False)
        try:
            outcome = self._write_undo(hold_id, reserved=True)
        except BaseException as error:
            write.set_exception(error)
            raise
        else:
            write.set_result(outcome)
            return outcome
        finally:
            with self._lock:
                del self._undo_writes[hold_id]
                if (saved := self._active.get(hold_id)) is not None:
                    self._schedule(hold_id, saved)

    def _write_undo(self, hold_id: str, *, reserved: bool) -> send_hold.UndoResult:
        with self._server.list_store_access(wait=True):
            if reserved:
                with self._turn(hold_id):
                    self._write(hold_id, {"state": "undone", "undone_at": time.time()})
                    with self._lock:
                        del self._active[hold_id]
                        self._lock.notify_all()
                outcome = send_hold.UndoResult.UNDONE
            else:
                outcome = super().undo(hold_id)
            if outcome is send_hold.UndoResult.UNDONE:
                self._server.review_attempts.undo(hold_id)
            return outcome

    @override
    def send_now(self, hold_id: str, *, expect_post: bool = False) -> bool:
        if super().send_now(hold_id, expect_post=expect_post):
            return True
        with self._lock:
            if hold_id in self._undo_writes and (saved := self._active.get(hold_id)) is not None:
                # A failed Undo uses this deadline. A successful Undo removes the hold.
                saved["due"] = time.time()
                return True
            return False

    @override
    def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
        # Admission and Undo already hold the store locks. A replay can wait for a reader.
        with self._server.list_store_access(wait=saved["state"] in ("applying", "released")):
            try:
                super()._write(hold_id, saved)
            except atomic_file.AtomicDurabilityUnconfirmed as error:
                if saved["state"] != "undone":
                    raise
                print(f"review-links send hold {hold_id}: warning: {error}", file=sys.stderr)

    @override
    def _record_replay(self, hold_id: str, outcome: send_hold.HeldResponse) -> None:
        with self._server.list_store_access(wait=True):
            super()._record_replay(hold_id, outcome)


@dataclass(frozen=True)
class DeliveredDraftKeys:
    """Keep the last complete set of keys that can protect drafts."""

    keys: frozenset[str] = frozenset()
    ready: bool = False


class ImageReadState(StrEnum):
    IDLE = "idle"
    READING = "reading"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True)
class ImageReadResult:
    state: ImageReadState
    last_read_at: str = ""
    failed_regions: tuple[str, ...] = ()


class ReviewLinksServer(ThreadingHTTPServer):
    accounts_program: ReadyProgram | accounts_page.RenderMode = accounts_page.RenderMode.ON_DEMAND

    def __init__(self, address: tuple[str, int], root: Path, *, mode: ServerMode = ServerMode.LIVE,
                 initialize_review: bool = False) -> None:
        settings = conf.read("review_links")
        self.mode: ServerMode = mode
        local = mode is not ServerMode.LIVE or not initialize_review or staff.is_owner()
        self.forward: RecordForwarder | None = None
        self.store_folder: Path = root.resolve()
        # Use relative paths in the fixture process so a request cannot recreate the store after removal.
        self.root: Path = Path(".") if mode is ServerMode.LIST_FIXTURE else self.store_folder
        self._image_read_lock: threading.Lock = threading.Lock()
        self.image_read: Future[ImageReadResult] = Future()
        self.image_read.set_result(ImageReadResult(ImageReadState.IDLE))
        self._list_store_lock: threading.RLock = threading.RLock()
        from scripts.message.waiting_notice import ReceiptReader

        self.receipt_reader: ReceiptReader = ReceiptReader()
        self._list_projection_lock: threading.Lock = threading.Lock()
        self.list_projection_repair: threading.Thread | None = None
        self._list_projection_check: RepairCheck = RepairCheck(the_list.list_index_version)
        self._stopping: threading.Event = threading.Event()
        self._shutdown_timeout: float = settings.whole("page_request_timeout_seconds")
        self._startup_workers: list[threading.Thread] = []
        self._capture_workers: set[threading.Thread] = set()
        self.profile_moves: profile_move_runs.ProfileMoveRuns = profile_move_runs.ProfileMoveRuns()
        self._capture_workers_lock: threading.Lock = threading.Lock()
        self.delivered_draft_keys: DeliveredDraftKeys = DeliveredDraftKeys()
        self.bound_address: str = address[0]
        self.verified_tailscale_address: str = ""
        self._tailscale_address_lock: threading.Lock = threading.Lock()
        self.news_items: console.NewsItemCache = console.NewsItemCache(self.root)
        self.delivery_status: change_page.DeliveryStatus = change_page.DeliveryStatus(self.root)
        self.refusal_index: refusal_answer_index.RefusalAnswerIndexMaintenance = (
            refusal_answer_index.RefusalAnswerIndexMaintenance(self.root))
        self.refusal_index_check: RepairCheck = RepairCheck(self.refusal_index.folder_stamps)
        self._item_deliveries: dict[str, threading.Event] = {}
        self._item_sends: dict[SendSubject, str] = {}
        self._send_results: dict[str, tuple[float, change_page.DeliveryOutcome]] = {}
        self._repair_deliveries: dict[list_page.RepairFeedbackDelivery, Future[change_page.DeliveryOutcome]] = {}
        self._saved_repairs: dict[str, dict[str, object]] = {}
        self._item_delivery_lock: threading.Lock = threading.Lock()
        self._pending_action_words: set[Path] = set()
        self._unapplied_retries: set[unapplied_saves.Note] = set()
        self.review_words_recovery: threading.Thread | None = None
        self.branch_deletions: set[Path] = set()
        self.branch_deletions_lock: threading.Lock = threading.Lock()
        self._staff_snapshot_lock: threading.Lock = threading.Lock()
        self._staff_snapshot: StaffSnapshotAttempt | StaffSnapshotUnloaded = StaffSnapshotUnloaded()
        defer_moves = False
        START_STEPS.end("server setup")
        if mode is ServerMode.LIVE:
            list_admission.prepare()
        START_STEPS.end("List locks")
        self._remove_view: Callable[[], None] = finalize(self, record_store.show_lists_from(stop_view.current))
        if mode is ServerMode.LIVE:
            try:
                console.remove_delivered_state(self.root)
            except Exception as error:
                detail = " ".join(str(error).splitlines())
                print(f"review-links Delivered cleanup: {detail}", file=sys.stderr)
        START_STEPS.end("Delivered cleanup")
        if mode is ServerMode.LIVE and local:
            try:
                _ = self.start_background_thread("List links", self.prepare_list_links)
            except (OSError, RuntimeError) as error:
                journal_line(f"List links worker: {error}")
            try:
                with list_admission.operation(wait=False) as entered:
                    defer_moves = entered is list_admission.Admission.STOPPED
                    if not defer_moves:
                        tidy_wrapped.recover_review_moves(self.root)
            except (OSError, ValueError) as error:
                print(f"review-links move recovery: {error}", file=sys.stderr)
            START_STEPS.end("review moves")
            try:
                self.refusal_index.upgrade()
            except (OSError, ValueError) as error:
                print(f"review-links refusal answer index: {error}", file=sys.stderr)
            START_STEPS.end("refusal index")
        self.accounts_cache: AccountsPageCache = AccountsPageCache()
        self.disks_samples: measure.ReportSamples = measure.ReportSamples(self.root / measure.COMPLETE_SAMPLES_FILE)
        self.disks_report: report_health.SizeReportWatch = report_health.SizeReportWatch(self.disks_samples)
        self.watch_disks: bool = initialize_review and mode is ServerMode.LIVE
        self.next_disks_check: float = time.monotonic()
        self.pause_actions: pause_actions.PauseActions = pause_actions.PauseActions()
        self.source_watcher: studio_cache.SourceWatcher | studio_cache.StampPolling = studio_cache.StampPolling.ACTIVE
        self.review_cache: review_page.ReviewSnapshotCache = ConsoleReviewSnapshotCache(
            self.root, start_worker=False, initialize_on_start=initialize_review and mode is ServerMode.LIVE,
            staff_scope=self.staff_read_scope, report=journal_line if initialize_review and mode is ServerMode.LIVE
            else None)
        self.list_review_cache: list_page.LinkedReviewCache = list_page.LinkedReviewCache(self.review_cache.question_queue)
        # The Closed rows link other Review records, so their reads have their own copy.
        self.closed_review_cache: list_page.LinkedReviewCache = list_page.LinkedReviewCache(self.review_cache.question_queue)
        self.studio_cache: studio_cache.StudioPageCache = studio_cache.StudioPageCache(
            self.studio_build, self.studio_inputs, warm_start=local and initialize_review and mode is ServerMode.LIVE,
            normalize_query=list_page.studio_cache_query,
            defer_comparison=self.review_cache.defer_studio_comparison,
            report=journal_line if initialize_review and mode is ServerMode.LIVE else None)
        self.linked_review_reads: linked_review_reads.LinkedReviewReads[linked_review_reads.LinkedReviewAnswer] = (
            linked_review_reads.LinkedReviewReads(self.linked_review_build,
                                                  saved_at=lambda: self.studio_cache.readers.saved_at))
        self.item_details: linked_review_reads.LinkedReviewReads[item_details.ItemDetail | item_details.MissingItem] = (
            linked_review_reads.LinkedReviewReads(self.item_detail_build,
                                                  saved_at=lambda: self.studio_cache.readers.saved_at))
        self.review_cache.readers.studio = self.studio_cache.readers.studio
        self.studio_cache.readers = self.review_cache.readers
        self.review_cache.on_review_publication = self.studio_cache.wake_worker
        self.new_item_token: str = page_token(self.store_folder) if mode is ServerMode.LIVE else secrets.token_urlsafe()
        self.zone_delivery: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zone-delivery")
        self.last_zone_delivery: Future[None] | None = None
        self.kill_actions: kill_action.KillActions = kill_action.KillActions(
            self.store_folder, memory_feed.live_outside_kill_targets)
        self.capture_slot: threading.BoundedSemaphore = threading.BoundedSemaphore()
        self.capture_documents: dict[str, bytes] = {}
        self.page_captures: PageCaptures = PageCaptures(self.root / PAGE_CAPTURE_FOLDER)
        self.next_attachment_retry: float = time.monotonic() + PAGE_ATTACHMENT_RETRY_SECONDS
        self.next_tailscale_check: float = time.monotonic() + settings.number("tailscale_check_seconds")
        self.next_sweep: float = time.monotonic() + settings.number("snapshot_sweep_seconds")
        self.snapshot_sweep: threading.Thread | None = None
        self.reply_proof_check: threading.Thread | None = None
        self.studio_review_recovery: threading.Thread | None = None
        self.image_answer_recovery: threading.Thread | None = None
        self.image_answer_retries: dict[tuple[str, str], images.FeedbackRetry] = {}
        self.image_answer_maintenance: image_store.AnswerMaintenance = image_store.AnswerMaintenance()
        self.image_answer_check: RepairCheck = RepairCheck(
            partial(record_store.file_stamp, images.images_root(self.root)))
        self.verdict_recovery: threading.Thread | None = None
        self.alert_recovery: threading.Thread | None = None
        self.next_fault_retry: float = 0.0
        self.question_resend: threading.Thread | None = None
        self.next_question_resend: float = 0.0
        self.list_words_resend: threading.Thread | None = None
        self.next_list_words_resend: float = time.monotonic() + review_save_bug.retry_seconds()
        self.refusal_index_recovery: threading.Thread | None = None
        self.next_code_check: float = time.monotonic() + settings.number("code_check_seconds")
        START_STEPS.end("page caches")
        self.module_stamps: dict[Path, ModuleStamp] = loaded_module_stamps()
        START_STEPS.end("module stamps")
        super().__init__(address, ReviewLinksHandler)
        START_STEPS.end("socket")
        self.largest_save_bytes: int = FALLBACK_SAVE_BYTES
        try:
            limits = new_item_dialog.read_saved_item_limits()
            self.largest_save_bytes = max(self.largest_save_bytes, limits.body_read_bytes + limits.capture_read_chars)
        except (OSError, conf.Unusable):
            pass
        self.review_attempts: ReviewSaveAttempts = ReviewSaveAttempts(self.store_folder / REVIEW_SAVE_ATTEMPTS_FOLDER)
        replay = send_hold.replay_to(self.bound_address, self.server_port)
        self.send_holds: StudioSendHolds
        if mode is ServerMode.LIST_FIXTURE:
            self.send_holds = FixtureSendHolds(self, replay)
        else:
            replay = self.pause_actions.replay_with_progress(replay)
            tracked = frozenset((images.PAGE_PATH, kill_action.PATH, for_you_page.CLEAR_PATH, console_tune.PAGE_PATH))
            if local:
                self.send_holds = StudioSendHolds(self.root / send_hold.HOLD_FOLDER, replay,
                                                  attempts=self.review_attempts, tracked_paths=tracked)
            else:
                self.forward = RecordForwarder(self.root, self.new_item_token, self._shutdown_timeout)
                self.send_holds = MacSendHolds(self.forward, replay, self.review_attempts, tracked)
        self.send_holds.missing_copy = lambda key, submission: self.page_captures.missing_copy(key, submission)
        self._image_request_lock: threading.Lock = threading.Lock()
        self._image_request_receipts: deque[tuple[str, int]] = deque(maxlen=256)
        self._image_requests_started: deque[str] = deque(maxlen=256)
        with self.list_store_access(wait=True):
            self.send_holds.recover()
            START_STEPS.end("send holds")
            if mode is ServerMode.LIST_FIXTURE:
                with list_admission.operation(wait=False) as entered:
                    if entered is list_admission.Admission.ADMITTED:
                        _ = self.publish_list_projections()
            try:
                _ = self.image_answer_maintenance.refresh(images.images_root(self.root))
            except (OSError, ValueError) as error:
                print(f"review-links Mockups feedback: {error}", file=sys.stderr)
        START_STEPS.end("Mockups answers")
        self.next_list_projection_check: float = time.monotonic() + 5
        if mode is ServerMode.LIST_FIXTURE:
            return
        self.expire_review_attempts(settings)
        START_STEPS.end("Review receipt expiry")
        self.kill_actions.resume()
        START_STEPS.end("Kill actions")
        recover_changes = change_page.recover_pending
        recover_list = list_page.recover_pending
        recover_goes = list_page.recover_goes
        self.delivery_status.startup_recovery_pending.set()
        stopping = self._stopping.is_set

        if not local:
            # The Mac writes no record file. Only natedev recovers records.
            self.delivery_status.startup_recovery_pending.clear()
            self.start_snapshot_sweep()
            return

        def recover_pending() -> None:
            def recover(name: str, operation: Callable[[], None]) -> None:
                try:
                    with self.list_operation(wait=True) as entered:
                        if entered is list_admission.Admission.ADMITTED and not stopping():
                            operation()
                except Exception as error:
                    print(f"review-links {name} recovery: {error}", file=sys.stderr)

            try:
                if not self.studio_cache.readers.start_order.wait_quiet():
                    return
                self.send_holds.wait_for_recovery()
                if defer_moves:
                    recover("move", partial(tidy_wrapped.recover_review_moves, self.root))
                recover("List report", partial(review_actions.recover_interrupted_list_reports, stopping=stopping))
                recover("delivery", partial(recover_changes, self.delivery_status, stopping=stopping))
                recover("held receipt", partial(receipt_alert.check_messages, self.delivery_status))
                recover("producer message", self.restore_action_words)

                recover("stored question", partial(review_submissions.recover_stored_question_messages,
                                                   self.delivery_status.root, stopping=stopping))
                recover("first message", partial(review_actions.recover_submission_deliveries,
                                                 self.delivery_status, review_page.PAGE_PATH, stopping=stopping))
            finally:
                self.delivery_status.startup_recovery_pending.clear()
            # Recover Go first because its message includes the producer's next-step notice.
            recover("List Go", partial(recover_goes, self.store_folder, stopping=stopping))
            recover("List feedback", partial(
                recover_list, self.store_folder, send_notice=self.deliver_list_notice, stopping=stopping,
                held=self.list_request_held))
            recover("Scheduled notice", partial(new_item.recover_scheduled_notices, self.root, stopping=stopping))

        if initialize_review:
            self.source_watcher = studio_cache.SourceWatcher.open()
            if isinstance(self.source_watcher, studio_cache.SourceWatcher):
                self.review_cache.watch = self.source_watcher.subscribe()
        START_STEPS.end("source watcher")
        inherit_studio_page(self.studio_cache)
        START_STEPS.end("kept Studio page")
        self._startup_workers.append(self.start_background_thread("Review startup recovery", recover_pending))
        START_STEPS.end("recovery thread")
        self.review_cache.start()
        START_STEPS.end("Review cache")
        self.studio_cache.start()
        START_STEPS.end("Studio cache")
        try:
            self._startup_workers.append(self.start_recovery_thread("Capture recovery", self.recover_page_captures))
        except (OSError, RuntimeError) as error:
            print(f"review-links capture recovery worker: {error}", file=sys.stderr)

        self.refresh_list_projections()
        START_STEPS.end("List index thread")
        self.start_snapshot_sweep()
        START_STEPS.end("Snapshot sweep thread")
        if self.review_cache.reply_proof_check_due:
            self.reply_proof_check = self.start_background_thread("Reply proof check", self.check_reply_proofs)
        START_STEPS.end("Reply proof thread")

    def list_request_held(self, request: str) -> bool:
        """Tell if a stored send still repeats this List request."""
        return any(parse_qs(body.decode(errors="replace")).get("request") == [request]
                   for path in LIST_ACTION_PATHS for body in self.send_holds.active_bodies(path))

    def start_image_request(self, request_id: str) -> None:
        with self._image_request_lock:
            self._image_requests_started.append(request_id)

    def finish_image_request(self, request_id: str) -> None:
        with self._image_request_lock:
            self._image_request_receipts.append((request_id, page_frame.next_snapshot_sequence()))

    def handled_image_requests(self, requested: list[str], sequence: int) -> tuple[str, ...]:
        """Name the sends that the snapshot at `sequence` already shows.

        Each value is `<request id>@<generation>`, the generation of the server that served the page.
        A send to an earlier server that this server never saw has ended, so the snapshot shows its result.
        """
        if not requested:
            return ()
        generation = page_frame.snapshot_generation()
        # A request can finish between the start of a snapshot and its read of the holds.
        with self._image_request_lock:
            handled = {request_id for request_id, receipt in self._image_request_receipts if receipt < sequence}
            started = set(self._image_requests_started)
        answer: list[str] = []
        for value in requested:
            request_id, _, sent_to = value.partition("@")
            if request_id in handled or (sent_to and sent_to != generation and request_id not in started):
                answer.append(request_id)
        return tuple(answer)

    def start_new_item_delivery(self, deliver: Callable[[], object], *,
                                claim: change_page.MessageDelivery | None) -> threading.Thread | None:
        """Start delivery after the saved reply leaves the handler."""
        status = self.delivery_status

        def send() -> None:
            try:
                with list_admission.operation():
                    _ = deliver()
            except (OSError, ValueError, RuntimeError) as error:
                print(f"review-links New item notices: {error}", file=sys.stderr)
            finally:
                if claim is not None:
                    status.release_owned_claims((claim.attempt,))

        try:
            thread = threading.Thread(target=send, daemon=True)
            if claim is None:
                thread.start()
                return thread
            # The thread takes the same attempt lock to release the claim after this transfer.
            with status.locked():
                owner = status.request_attempts.get(claim.attempt)
                if owner is None or owner.request_thread is not threading.current_thread():
                    return None
                thread.start()
                status.request_attempts[claim.attempt] = replace(owner, request_thread=thread)
            return thread
        except (OSError, RuntimeError) as error:
            print(f"review-links New item notices could not start: {error}", file=sys.stderr)
            return None

    @contextmanager
    def zone_delivery_after_reply(self) -> Generator[zone.DeferDelivery]:
        """Queue delivery in save order. Start it after the reply leaves the handler."""
        replied = threading.Event()

        def schedule(deliver: Callable[[], bool]) -> None:
            def send() -> None:
                _ = replied.wait()
                try:
                    _ = deliver()
                except Exception as error:
                    journal_line(f"zone delivery: {error}")

            self.last_zone_delivery = self.zone_delivery.submit(send)

        try:
            yield schedule
        finally:
            replied.set()

    def recover_page_captures(self) -> None:
        """Recover capture work from committed native submissions."""
        try:
            for target, intent, attached in review_submissions.committed_page_captures(stopping=self._stopping.is_set):
                if self._stopping.is_set():
                    return
                self.process_committed_capture(target, intent, attached=attached)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"review-links capture recovery: {error}", file=sys.stderr)
        self.retry_page_attachments()

    def retry_page_attachments(self) -> None:
        """Schedule unfinished captures and attachments."""
        if self._stopping.is_set():
            return
        for key in self.page_captures.pending_page_copies():
            self.resume_page_capture(key)
        for key, capture, target in self.page_captures.bound_work():
            if self._stopping.is_set():
                return
            if isinstance(capture, PageCaptureToResume):
                self.resume_page_capture(key)
            else:
                self.launch_bound_attachment(key, target, capture)

    def staff_read_scope(self) -> AbstractContextManager[None]:
        """Supply one remote staff snapshot for a request or a Review build."""
        if staff.is_owner():
            return nullcontext()
        seconds = conf.read("review_links").number("staff_snapshot_seconds")
        with self._staff_snapshot_lock:
            attempt = self._staff_snapshot
            if isinstance(attempt, StaffSnapshotUnloaded) or time.monotonic() - attempt.finished_at >= seconds:
                result: staff.StaffSnapshot | staff.ReadStaffAuthority
                try:
                    result = staff.authority_snapshot()
                except staff.StaffUnreadable:
                    result = staff.ReadStaffAuthority()
                attempt = self._staff_snapshot = StaffSnapshotAttempt(time.monotonic(), result)
            if isinstance(attempt.result, staff.StaffSnapshot):
                return staff.supplied_snapshot(attempt.result)
            return nullcontext()

    def staff_save_scope(self) -> AbstractContextManager[None]:
        """Read staff from its authority once for a save, so its steps share one fresh read."""
        if staff.is_owner():
            return nullcontext()
        return staff.supplied_snapshot(staff.authority_snapshot())

    @contextmanager
    def list_operation(self, *, wait: bool) -> Generator[list_admission.Admission]:
        """Hold List admission for work of the server. A wait ends when the List is released or the server stops."""
        while True:
            with list_admission.operation(wait=False) as entered:
                if entered is list_admission.Admission.ADMITTED or not wait or self._stopping.is_set():
                    yield entered
                    return
            _ = self._stopping.wait(list_admission.poll_seconds())

    def recovery_thread(self, name: str, operation: Callable[[], object]) -> threading.Thread:
        """Start work that changes the List. A List stop leaves the work to a later check."""
        def run() -> None:
            with self.list_operation(wait=False) as entered:
                if entered is list_admission.Admission.ADMITTED:
                    _ = operation()

        return self.start_recovery_thread(name, run)

    def start_recovery_thread(self, name: str, operation: Callable[[], object]) -> threading.Thread:
        def run() -> None:
            if self.studio_cache.readers.start_order.wait_quiet():
                _ = operation()

        return self.start_background_thread(name, run)

    @staticmethod
    def start_background_thread(name: str, operation: Callable[[], object]) -> threading.Thread:
        thread = threading.Thread(target=operation, name=name, daemon=True)
        thread.start()
        return thread

    def clear_staff_snapshot(self) -> None:
        with self._staff_snapshot_lock:
            self._staff_snapshot = StaffSnapshotUnloaded()

    @contextmanager
    def item_delivery(self, pending: bool, subject: SendSubject | None = None) -> Generator[str]:
        """Return a temporary key for this delivery's status.

        A page that loads during the send finds the key by `subject`. None means that such a page cannot find this send.
        """
        if not pending:
            yield ''
            return
        check = secrets.token_urlsafe()
        done = threading.Event()
        with self._item_delivery_lock:
            self._item_deliveries[check] = done
            if subject is not None:
                self._item_sends[subject] = check
        try:
            yield check
        finally:
            with self._item_delivery_lock:
                done.set()
                del self._item_deliveries[check]
                if subject is not None and self._item_sends.get(subject) == check:
                    del self._item_sends[subject]

    def item_sends(self, fields: dict[str, list[str]]) -> dict[str, str]:
        """Return the delivery key of each send of this item that runs now, by its request."""
        item = SendSubject.of(fields, "request")
        with self._item_delivery_lock:
            return {subject.request: check for subject, check in self._item_sends.items()
                    if (subject.keeper, subject.identity) == (item.keeper, item.identity)}

    @contextmanager
    def show_saved_repair(self, hold_id: str, reply: dict[str, object]) -> Generator[None]:
        """Publish the saved row only while the hold can report it as pending."""
        if not hold_id:
            yield
            return
        with self._item_delivery_lock:
            self._saved_repairs[hold_id] = dict(reply)
        try:
            yield
        finally:
            with self._item_delivery_lock:
                del self._saved_repairs[hold_id]

    def saved_repair(self, hold_id: str) -> dict[str, object]:
        with self._item_delivery_lock:
            return self._saved_repairs.get(hold_id, {})

    def deliver_repair(self, delivery: list_page.RepairFeedbackDelivery) -> change_page.DeliveryOutcome:
        """Join an active send for the same saved verdict."""
        result: Future[change_page.DeliveryOutcome] = Future()
        with self._item_delivery_lock:
            active = self._repair_deliveries.setdefault(delivery, result)
        if active is not result:
            return active.result()
        try:
            with self.send_holds.answering():
                outcome = self._deliver_list_notice(delivery)
            result.set_result(outcome)
            return outcome
        except BaseException as error:
            result.set_exception(error)
            raise
        finally:
            with self._item_delivery_lock:
                del self._repair_deliveries[delivery]

    def keep_send_result(self, check: str, outcome: change_page.DeliveryOutcome) -> None:
        """Keep a result for its page. A page that closed never asks, so remove each result older than the time limit of a page."""
        now = time.monotonic()
        oldest = now - conf.read("review_links").whole("page_request_timeout_seconds")
        with self._item_delivery_lock:
            self._send_results = {key: kept for key, kept in self._send_results.items() if kept[0] >= oldest}
            self._send_results[check] = (now, outcome)

    def take_send_result(self, fields: dict[str, list[str]]) -> change_page.DeliveryOutcome | None:
        """Give the page the result of its send one time. After that, the page reads the saved record."""
        with self._item_delivery_lock:
            kept = self._send_results.pop(fields.get("delivery", [""])[0], None)
        return None if kept is None else kept[1]

    def item_delivery_pending(self, check: str) -> bool:
        with self._item_delivery_lock:
            return check in self._item_deliveries

    def deliver_list_notice(self, delivery: review_actions.ListFeedbackDelivery) -> change_page.DeliveryOutcome:
        if isinstance(delivery, list_page.RepairFeedbackDelivery):
            return self.deliver_repair(delivery)
        return self._deliver_list_notice(delivery)

    def _deliver_list_notice(self, delivery: review_actions.ListFeedbackDelivery) -> change_page.DeliveryOutcome:
        if isinstance(delivery, review_actions.StudioNoticeDelivery) and delivery.alert_status is not self.delivery_status:
            delivery = replace(delivery, alert_status=self.delivery_status)
        try:
            return list_page.deliver_with_outcome(delivery)
        except FileNotFoundError:
            return change_page.DeliveryUnconfirmed()
        except OSError as error:
            print(f"review-links List delivery {delivery.identity}: {error}", file=sys.stderr)
            return change_page.DeliveryUnconfirmed()

    def send_unapplied(self, note: unapplied_saves.Note) -> None:
        """Save the words. The List timer repeats the message of a List item. This server repeats the message of a Review row."""
        if not unapplied_saves.finish(note, list_page.deliver):
            with self._item_delivery_lock:
                self._unapplied_retries.add(note)

    def restore_action_words(self) -> None:
        """Give the retry worker the words of each Review action that are still pending after the start."""
        pending = change_page.pending_action_words(self.delivery_status)
        with self._item_delivery_lock:
            self._pending_action_words |= pending

    def retry_action_words(self) -> None:
        with self._item_delivery_lock:
            paths, self._pending_action_words = self._pending_action_words, set()
        for path in paths:
            pending = True
            try:
                if not self._stopping.is_set():
                    change_page.recover_review_messages(self.delivery_status, paths=(path,))
                    pending = change_page.action_words_pending(self.delivery_status, path)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
                self.delivery_status.report_delivery_error(path, error)
            if pending:
                with self._item_delivery_lock:
                    self._pending_action_words.add(path)

    def check_review_words(self) -> None:
        """A List stop starts the time limit of each open save, missing picture and damaged file again."""
        with self.list_operation(wait=False) as entered:
            if entered is list_admission.Admission.STOPPED:
                receipt_alert.check_saves(self.send_holds, stopped=True)
            else:
                self.retry_review_words()

    def retry_review_words(self) -> None:
        """Repeat only messages that no List item holds. Check the open saves and the receipts of those messages."""
        receipt_alert.check_saves(self.send_holds, stopped=False)
        receipt_alert.check_messages(self.delivery_status)
        self.retry_action_words()
        review_actions.retry_submission_deliveries(self.delivery_status, review_page.PAGE_PATH,
                                                   stopping=self._stopping.is_set)
        with self._item_delivery_lock:
            notes, self._unapplied_retries = self._unapplied_retries, set()
        for note in notes:
            try:
                self.send_unapplied(note)
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                print(f"review-links pending feedback {note.hold}: {error}", file=sys.stderr)
                with self._item_delivery_lock:
                    self._unapplied_retries.add(note)

    def await_item_delivery(self, check: str) -> bool:
        """Wait for the end of a send. Return True when it still runs, before the time limit of the page ends."""
        with self._item_delivery_lock:
            done = self._item_deliveries.get(check)
        return done is not None and not done.wait(
            send_hold.result_wait(conf.read("review_links").whole("page_request_timeout_seconds")))

    def studio_document(self, query: str) -> bytes:
        """Render the Studio page with its owner control."""
        live = self.mode is ServerMode.LIVE
        sources = studio_cache.source_stamps()
        reviews: list_page.ImmediateReviewRecords
        if sources is not None and sources.inputs is not None:
            screenshots = sources.inputs.screenshots
            held_unlinks = sources.inputs.held_unlinks
            publication = sources.inputs.publication
            reviews = list_page.LinkedReviewRead.FROM_DISK if publication is None else publication
        else:
            screenshots = self.page_captures.failures()
            reviews = self.list_review_records()
            held_unlinks = self.send_holds.sequence_unlinks()
        if sources is not None and isinstance(reviews, review_page.ReviewCardRecords):
            reads = review_page.StudioReviewReads(ref(reviews))
            sources.reviews = reads.current
            reviews = replace(reviews, studio_reads=reads)
        with item_details.screenshot_view(screenshots):
            content = list_page.render(self.root, include_counts=live, defer_links=True,
                                       status=self.delivery_status, query=query, request_token=self.new_item_token,
                                       rows_from=list_page.StudioRows.PUBLISHED,
                                       source_stamps=sources,
                                       held_unlinks=held_unlinks,
                                       review_records=(list_page.LinkedReviewRead.AFTER_RENDER
                                                       if reviews is list_page.LinkedReviewRead.FROM_DISK
                                                       else reviews))
        return owned_document(content, "studio")

    def studio_build(self, query: str) -> bytes:
        with self.list_store_access(), self.staff_read_scope():
            return self.studio_document(query)

    def linked_review_build(self, query: str) -> linked_review_reads.LinkedReviewAnswer:
        """Read the counts and the linked Review status that this query names."""
        with self.staff_read_scope():
            try:
                members = staff.snapshot()
                live_counts = self.mode is ServerMode.LIVE and query in (list_page.COUNTS_QUERY,
                                                                        list_page.COUNTS_AND_LINKS_QUERY)
                content = list_page.counts_strip() if live_counts else ""
            except (OSError, ValueError) as error:
                print(f"review-links List counts: {error}", file=sys.stderr)
                return linked_review_reads.LinkedReviewAnswer(b"", 503)
            if query != list_page.COUNTS_QUERY:
                try:
                    with self.list_store_access(), item_details.screenshot_view(self.page_captures.failures()):
                        if query == list_page.CLOSED_REVIEWS_QUERY:
                            content = list_page.render_closed_review_updates(
                                self.root, members, disk_cache=self.closed_review_cache)
                        else:
                            content += list_page.render_review_updates(
                                self.root, members, self.list_review_records(fresh_for=members),
                                disk_cache=self.list_review_cache)
                except (OSError, ValueError, change_review.ChangeReviewError) as error:
                    print(f"review-links List links: {error}", file=sys.stderr)
                    content += '<template data-list-review-read-error></template>'
        return linked_review_reads.LinkedReviewAnswer(content.encode())

    def prepare_list_links(self) -> None:
        """Prepare the first item detail without delaying the server start or stop."""
        try:
            with self.list_store_access(), self.staff_read_scope(), record_store.shared_record_folders():
                folders = studio_cache.ListFolders.read(record_store.list_root())
                for owner, _, _ in sorted(folders.owners):
                    if self._stopping.is_set():
                        return
                    try:
                        _ = list_page.ListLinks.loaded(staff.StaffId(owner))
                    except Exception as error:
                        journal_line(f"List links for {owner}: {' '.join(str(error).splitlines())}")
        except Exception as error:
            journal_line(f"List links: {' '.join(str(error).splitlines())}")

    def item_detail_build(self, key: str) -> item_details.ItemDetail | item_details.MissingItem:
        """Render the detail of one List item from its current file."""
        keeper_id, _, identity = key.partition("/")
        keeper = staff.StaffId(keeper_id)
        with (item_details.measured_read() as steps, self.studio_cache.readers.start_order.item_read(),
              self.list_store_access(), self.staff_read_scope()):
            item_details.end_step("access")
            try:
                stamp = item_details.item_stamp(key)
                item = list_records.load(keeper, identity)
            except (FileNotFoundError, list_records.ListError):
                return item_details.MissingItem()
            item_details.end_step("item file")
            records = self.list_review_records()
            held_unlinks = self.send_holds.sequence_unlinks()
            item_details.end_step("kept records")
            with (form_nonce.recording() as forms,
                  item_details.screenshot_view(self.page_captures.failures()) as screenshots):
                body = list_page.render_item_detail(self.root, list_page.ListRecord(keeper, item),
                                                    status=self.delivery_status, review_records=records,
                                                    held_unlinks=held_unlinks)
            item_details.end_step("page")
        return item_details.ItemDetail(
            body, forms,
            item_details.DetailSource.DISK if records is list_page.LinkedReviewRead.FROM_DISK
            else item_details.DetailSource.KEPT_RECORDS,
            stamp, bool(review_page.review_detail_keys(item)), held_unlinks, steps, screenshots.used)

    def kept_item_detail(self, key: str) -> item_details.ItemDetail | None:
        """Return the last detail of this item if it shows each save of the user."""
        kept = self.item_details.kept(key)
        if kept is None or isinstance(kept.answer, item_details.MissingItem):
            return None
        with self.staff_read_scope():
            shows_saves = kept.answer.shows_saves(key, kept.started, self.studio_cache.readers.saved_at,
                                                  self.send_holds.sequence_unlinks())
        return kept.answer if shows_saves and self.page_captures.shows_failures(kept.answer) else None

    def studio_inputs(self) -> studio_cache.StudioInputs:
        with self.staff_read_scope():
            unlinks = self.send_holds.sequence_unlinks()
            held_ids = tuple(sorted(hold.hold for holds in unlinks.values() for hold in holds))
            records = self.list_review_records()
            publication = records if isinstance(records, review_page.ReviewCardRecords) else None
            return studio_cache.StudioInputs(staff.snapshot(), user_zone(), repr((held_ids, record_store.list_view())),
                                             settings_page.theme(self.store_folder), publication is not None, publication,
                                             held_unlinks=unlinks, screenshots=self.page_captures.failures())

    def list_review_records(self, *, fresh_for: staff.StaffSnapshot | None = None) -> list_page.ImmediateReviewRecords:
        cache = self.review_cache
        if isinstance(cache, ConsoleReviewSnapshotCache) and cache.root == self.root:
            return cache.linked_records(fresh_for=fresh_for)
        return list_page.LinkedReviewRead.FROM_DISK

    def ensure_page_capture(self, key: str, capture: new_item_dialog.LivePageCapture,
                            submissions: tuple[str, ...], *, limit: int) -> bool:
        """Start the capture once, even if Send arrives first."""
        items = tuple(new_item_dialog.read_submission_key(submission) for submission in submissions)
        self.page_captures.picture_arrived(key)
        firefox = shutil.which("firefox")
        if not firefox and not items:
            return False
        match self.page_captures.reserve(key, PageCapturePending(capture), limit=limit, failure_items=items):
            case CaptureReservation.STARTED:
                if not firefox:
                    _ = self.page_captures.complete(key, UnavailableScreenshot(ScreenshotFailure.START))
                    return False
                return self.launch_page_capture(key, firefox, capture, queued=not self.capture_slot.acquire(blocking=False))
            case CaptureReservation.PRESENT:
                self.resume_page_capture(key)
            case CaptureReservation.FULL:
                return False
        return True

    def stage_page_capture(self, key: str, page: str, value: object, *, limits: new_item_dialog.NewItemLimits
                           ) -> tuple[new_item_dialog.PageCaptureRequest | new_item_dialog.UnavailableCapture, ScreenshotFailure]:
        """Keep a pending document outside the native item before Send files it."""
        if value is None:
            return new_item_dialog.UnavailableCapture.UNAVAILABLE, ScreenshotFailure.BROWSER_SENT_NO_COPY
        try:
            if isinstance(value, dict) and "document_gzip" not in value and "document" not in value:
                legacy = new_item_dialog.read_page_capture(cast(object, value), limits=limits.capture)
                if capture_matches_page(self.root, legacy.place, page):
                    return legacy, ScreenshotFailure.UNKNOWN
            else:
                capture = new_item_dialog.read_live_page_capture(cast(object, value), limits=limits.capture)
                if capture_matches_page(self.root, capture.request.place, page):
                    reservation = self.page_captures.reserve(key, PageCaptureToResume(capture), limit=limits.active_captures)
                    if reservation is CaptureReservation.FULL:
                        return capture.request, ScreenshotFailure.FULL
                    return capture.request, ScreenshotFailure.UNKNOWN
        except ValueError:
            pass
        return new_item_dialog.UnavailableCapture.UNAVAILABLE, ScreenshotFailure.UNKNOWN

    def process_committed_capture(self, target: new_item_dialog.ScopedSubmissionKey,
                                  intent: new_item_dialog.DeferredCaptureIntent, *, attached: bool,
                                  stage_failure: ScreenshotFailure = ScreenshotFailure.UNKNOWN) -> None:
        """Process capture work after Send publishes and responds."""
        key, draft, request = intent.capture_key, intent.submitted_draft_id, intent.request
        try:
            if not new_item_dialog.capture_key_matches_draft(key, draft):
                raise record_store.SubmissionConflict("The screenshot belongs to another draft.")
            if not isinstance(request, new_item_dialog.PageCaptureRequest):
                self.page_captures.unavailable(key, target, stage_failure)
                return
            if attached and self.page_captures.target(key) is new_item_dialog.NoBoundCaptureTarget.UNBOUND:
                image = review_submissions.read_attached_page_screenshot(target, request)
                self.page_captures.restore_ready(key, target, image)
            match self.page_captures.bind(key, draft, target):
                case new_item_dialog.PageScreenshot() as image:
                    self.launch_bound_attachment(key, target, image)
                case UnavailableBoundCapture.UNAVAILABLE:
                    self.page_captures.unavailable(key, target, stage_failure)
                case _:
                    self.resume_page_capture(key)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"review-links screenshot for {target.item_id}: {error}", file=sys.stderr)

    def resume_page_capture(self, key: str) -> None:
        """Restart an unfinished capture when the dialog requests its key."""
        if self._stopping.is_set():
            return
        capture = self.page_captures.resume(key)
        if isinstance(capture, PageCaptureToResume):
            firefox = shutil.which("firefox")
            if firefox and capture_page_key(self.root, capture.capture.request.place):
                _ = self.launch_page_capture(key, firefox, capture.capture, queued=True)
            else:
                _ = self.page_captures.complete(key, UnavailableScreenshot(ScreenshotFailure.START))

    def image_read_status(self) -> ImageReadResult:
        with self._image_read_lock:
            return self.image_read.result() if self.image_read.done() else ImageReadResult(ImageReadState.READING)

    def start_image_read(self) -> ImageReadResult:
        pending = ImageReadResult(ImageReadState.READING)
        with self._image_read_lock:
            if not self.image_read.done():
                return pending
            self.image_read = Future()
            try:
                if self.start_capture_worker("AWS image read", self._read_images):
                    return pending
            except (OSError, RuntimeError) as error:
                print(f"AWS image read: {error}", file=sys.stderr)
            self.image_read.set_result(ImageReadResult(ImageReadState.FAILED))
            return self.image_read.result()

    def _read_images(self) -> None:
        try:
            storage = aws_page.read_images_now()
            regions = tuple(error["region"] for error in storage["errors"])
            state = ImageReadState.FAILED if regions else ImageReadState.DONE
            result = ImageReadResult(state, storage["last_read_at"], regions)
        except Exception as error:
            print(f"AWS image read: {error}", file=sys.stderr)
            result = ImageReadResult(ImageReadState.FAILED)
        self.image_read.set_result(result)

    def run_profile_move(self, request: console.AccountsMoveSubmission) -> profile_move_runs.MoveReply:
        """Do one submitted move and report a fault that is not a refusal."""
        try:
            reply = profile_move_runs.MoveReply(200, console.accounts_move(request))
        except Exception as error:
            reply = _accounts_move_error(request, error)
            if not isinstance(error, (ValueError, staff.StaffRefused)):
                try:
                    _ = review_save_bug.save_failed(review_save_bug.SavePage.ACCOUNTS, "", str(reply.payload["reason"]), uuid4().hex)
                except (OSError, ValueError, RuntimeError) as report_error:
                    print(f"review-links Accounts move report: {report_error}", file=sys.stderr)
        else:
            if not reply.failure():
                try:
                    review_save_bug.save_succeeded(review_save_bug.SavePage.ACCOUNTS)
                except (OSError, ValueError, RuntimeError) as report_error:
                    print(f"review-links Accounts move report: {report_error}", file=sys.stderr)
        self.reset_accounts_cache()
        self.clear_staff_snapshot()
        return reply

    def start_capture_worker(self, name: str, operation: Callable[[], None]) -> bool:
        def run() -> None:
            try:
                operation()
            finally:
                with self._capture_workers_lock:
                    self._capture_workers.remove(threading.current_thread())

        with self._capture_workers_lock:
            if self._stopping.is_set():
                return False
            worker = threading.Thread(target=run, name=name, daemon=True)
            worker.start()
            self._capture_workers.add(worker)
        return True

    def launch_page_capture(self, key: str, firefox: str, capture: new_item_dialog.LivePageCapture, *,
                            queued: bool = False) -> bool:
        """Start the capture worker with a reserved slot or wait for a slot."""
        path = urlsplit(capture.request.place).path
        base = f"http://{self.bound_address}:{self.server_port}{path}"
        worker = self.capture_queued_page if queued else self.capture_page
        try:
            started = self.start_capture_worker("Page capture", partial(worker, key, firefox, base, capture))
        except (OSError, RuntimeError) as error:
            print(f"review-links capture worker: {error}", file=sys.stderr)
            started = False
        if not started:
            if not queued:
                self.capture_slot.release()
            if not self._stopping.is_set():
                _ = self.page_captures.complete(key, UnavailableScreenshot(ScreenshotFailure.START))
        return started

    def capture_queued_page(self, key: str, firefox: str, base: str,
                            capture: new_item_dialog.LivePageCapture) -> None:
        """Use the capture slot when Firefox becomes free."""
        if self._stopping.is_set():
            return
        if not self.capture_slot.acquire(timeout=PAGE_CAPTURE_TTL_SECONDS):
            if not self._stopping.is_set():
                _ = self.page_captures.complete(key, UnavailableScreenshot(ScreenshotFailure.QUEUE))
            return
        if self._stopping.is_set() or not self.page_captures.queued(key):
            self.capture_slot.release()
            return
        self.capture_page(key, firefox, base, capture)

    def capture_page(self, key: str, firefox: str, base: str, capture: new_item_dialog.LivePageCapture) -> None:
        image: new_item_dialog.PageScreenshot | UnavailableScreenshot = UnavailableScreenshot()
        render_query = f"token={secrets.token_urlsafe(24)}"
        started = time.monotonic()
        try:
            if self._stopping.is_set():
                return
            request = capture.request
            # Render from the console origin so Firefox can load same-origin images.
            self.capture_documents[render_query] = _capture_markup(base, capture.document, request.dark).encode()
            render_url = urljoin(base, f"{PAGE_CAPTURE_RENDER_PATH}?{render_query}")
            png = page_screenshot(firefox, render_url, capture)
            image = new_item_dialog.PageScreenshot(png, new_item_dialog.PageViewport(request.width, request.height, request.dark))
        except (OSError, subprocess.SubprocessError) as error:
            if isinstance(error, subprocess.TimeoutExpired):
                image = UnavailableScreenshot(ScreenshotFailure.TIMEOUT, int(error.timeout))
            elif isinstance(error, UnusableScreenshot):
                image = UnavailableScreenshot(ScreenshotFailure.OUTPUT)
            else:
                image = UnavailableScreenshot(ScreenshotFailure.FIREFOX)
            print(f"review-links page capture: no picture after {time.monotonic() - started:.1f} s: "
                  + page_capture_failure(error), file=sys.stderr)
        except conf.Unusable as error:
            print(f"review-links page capture: {error}", file=sys.stderr)
        finally:
            _ = self.capture_documents.pop(render_query, None)
            self.capture_slot.release()
            if not self._stopping.is_set():
                saved = self.page_captures.complete(key, image)
            else:
                saved = None
        if self._stopping.is_set() or not isinstance(image, new_item_dialog.PageScreenshot):
            return
        if isinstance(saved, new_item_dialog.ScopedSubmissionKey):
            self.finish_bound_capture(key, saved, image)
        elif isinstance(saved, review_submissions.SavedSubmission):
            self.attach_page_screenshot(saved, image.png)

    def launch_bound_attachment(self, key: str, target: new_item_dialog.ScopedSubmissionKey,
                                image: new_item_dialog.PageScreenshot) -> None:
        """Attach a ready screenshot outside the Send request."""
        try:
            _ = self.start_capture_worker("Page attachment", partial(self.finish_bound_capture, key, target, image))
        except (OSError, RuntimeError) as error:
            print(f"review-links attachment worker: {error}", file=sys.stderr)

    def finish_bound_capture(self, key: str, target: new_item_dialog.ScopedSubmissionKey,
                             image: new_item_dialog.PageScreenshot) -> None:
        """Attach the screenshot to the item that Send bound to its key."""
        if self._stopping.is_set():
            return
        with self.list_operation(wait=True) as entered, self.page_captures.for_attachment(key, image) as claimed:
            if not claimed or entered is list_admission.Admission.STOPPED:
                return
            try:
                attached = self.review_cache.attach_deferred_page_screenshot(target, image)
                if attached is review_submissions.ScreenshotAttachment.UNAVAILABLE:
                    self.page_captures.unavailable(key, target)
                    return
                review_submissions.record_deferred_bug_screenshot(target, image.viewport)
                self.page_captures.mark_filed(key, image)
            except review_submissions.SavedSubmissionMissing:
                self.page_captures.unavailable(key, target)
            except (OSError, ValueError, RuntimeError) as error:
                print(f"review-links screenshot for {target.item_id}: {error}", file=sys.stderr)

    def finish_bug_evidence(self, created: review_page.PublishedSubmission, request: new_item_dialog.NewItemRequest | None,
                            screenshot: new_item_dialog.SubmissionScreenshot) -> None:
        """Save evidence before delivery and after the response when Send replies first."""
        saved = created.saved
        if (request is not None and request.page_state is not None
                and isinstance(screenshot, new_item_dialog.PageScreenshot)):
            request = replace(request, page_state=replace(
                request.page_state, viewport=screenshot.viewport, include_screenshot=True))

        def capture() -> bool:
            if isinstance(screenshot, new_item_dialog.PageScreenshot):
                return self.review_cache.attach_page_screenshot(saved, screenshot.png)
            return False

        try:
            if review_submissions.save_bug_page_state(saved, created.key, request, capture):
                self.review_cache.publish_submission_evidence(saved.request_id)
        except Exception as error:
            self.review_cache.invalidate()
            print(f"review-links Bug evidence for {saved.id}: {' '.join(str(error).splitlines())}", file=sys.stderr)

    def attach_page_screenshot(self, saved: review_submissions.SavedSubmission, image: bytes) -> None:
        try:
            with self.list_operation(wait=True) as entered:
                if entered is list_admission.Admission.ADMITTED:
                    _ = self.review_cache.attach_page_screenshot(saved, image)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"review-links screenshot for {saved.id}: {error}", file=sys.stderr)

    def request_tailscale_address(self) -> str:
        """Reuse the startup address for the request guard."""
        with self._tailscale_address_lock:
            if self.verified_tailscale_address:
                return self.verified_tailscale_address
            address = tailscale_ip()
            if address == self.bound_address:
                self.verified_tailscale_address = address
            return address

    def reset_accounts_cache(self) -> None:
        self.accounts_cache = AccountsPageCache(render_page=self.accounts_cache.render_page)

    @override
    def server_close(self) -> None:
        if isinstance(self.accounts_program, ReadyProgram):
            self.accounts_program.close()
        self._stopping.set()
        self.studio_cache.readers.start_order.stop()
        deadline = time.monotonic() + self._shutdown_timeout
        with self._capture_workers_lock:
            captures = tuple(self._capture_workers)
        # Delivery recovery also writes receipts and closeout files.
        for worker in (self.refusal_index_recovery, self.list_projection_repair, *self._startup_workers,
                       self.image_answer_recovery, self.studio_review_recovery, self.alert_recovery, self.verdict_recovery,
                       self.question_resend, self.list_words_resend, self.review_words_recovery, self.snapshot_sweep,
                       self.reply_proof_check, *captures):
            if worker is not None:
                worker.join(max(0, deadline - time.monotonic()))
                if worker.is_alive():
                    print(f"review-links shutdown timeout: {worker.name}", file=sys.stderr)
        self.linked_review_reads.close(max(0, deadline - time.monotonic()))
        self.item_details.close(max(0, deadline - time.monotonic()))
        self.review_cache.close()
        self.studio_cache.close()
        if isinstance(self.source_watcher, studio_cache.SourceWatcher):
            self.source_watcher.close()
        self.zone_delivery.shutdown(wait=False)
        _ = self._remove_view()
        super().server_close()

    @contextmanager
    def list_store_access(self, *, wait: bool = False) -> Generator[None]:
        """Wait for other fixture requests when asked. Refuse when removal holds the directory lock."""
        if self.mode is ServerMode.LIVE:
            yield
            return
        # Acquire the server lock, then the directory lock, then the turn of a hold, then the send hold lock.
        if not self._list_store_lock.acquire(blocking=wait):
            raise OSError("The List fixture folder is unavailable.")
        try:
            with scratch.directory_record_lock(self.store_folder, wait=False) as locked:
                if not locked or not self.root.samefile(self.store_folder):
                    raise OSError("The List fixture folder is unavailable.")
                yield
        except scratch.ScratchError as error:
            raise OSError(str(error)) from error
        finally:
            self._list_store_lock.release()

    def console_pages(self) -> tuple[console.ConsolePage, ...]:
        if self.mode is ServerMode.LIST_FIXTURE:
            return console.read_pages(fixture_paths=FIXTURE_CONSOLE_PAGES)
        return console.read_pages()

    def console_rebuilds(self) -> console.AvailablePage | console.UnavailablePage:
        return console.UnavailablePage() if self.mode is ServerMode.LIST_FIXTURE else console.read_rebuilds()

    @override
    def server_bind(self) -> None:
        host, port = cast(tuple[str, int], self.server_address)
        listener = inherited_listener((host, port))
        if listener is None:
            super().server_bind()
            return
        # Point the server's own socket object at the inherited listening socket.
        _ = os.dup2(listener.fileno(), self.socket.fileno(), inheritable=False)
        listener.close()
        self.server_name: str = socket.getfqdn(host)
        self.server_port: int = port

    def start_snapshot_sweep(self) -> None:
        """Start a sweep in the background. A sweep that still runs takes the place of this one."""
        def sweep() -> None:
            if not self.studio_cache.readers.start_order.wait_turn(StartJob.SWEEP):
                return
            try:
                _ = sweep_snapshots(self.root, time.time(), stopping=self._stopping.is_set)
            except Exception as error:
                print(f"review-links sweep: {' '.join(str(error).splitlines())}", file=sys.stderr)
            finally:
                self.studio_cache.readers.start_order.finish(StartJob.SWEEP)

        if not self._stopping.is_set() and (self.snapshot_sweep is None or not self.snapshot_sweep.is_alive()):
            self.snapshot_sweep = self.start_background_thread("Snapshot sweep", sweep)

    def check_reply_proofs(self) -> None:
        """Move a legacy proof that came back in a note after the last complete move."""
        if not self.studio_cache.readers.start_order.wait_turn(StartJob.REPLY_PROOFS):
            return
        failed = "the look at the notes failed."
        try:
            if review_submissions.legacy_reply_proof_returned(stopping=self._stopping.is_set):
                failed = "the reply proof move failed."
                # In a List stop, the next start does the move, because the saved fact is gone.
                with self.list_operation(wait=False) as entered:
                    if entered is list_admission.Admission.ADMITTED and not self._stopping.is_set():
                        _ = review_submissions.move_reply_proofs(
                            review_submissions.LocalProofMove(self.root), dry_run=False)
        except Exception as error:
            print(f"review-links reply proof check: {failed}{review_submissions.proof_failure_detail(error)}", file=sys.stderr)

    def expire_review_attempts(self, settings: conf.ConfigRead) -> None:
        try:
            self.review_attempts.expire(time.time() - settings.number("snapshot_retention_seconds"),
                                        self.store_folder / send_hold.HOLD_FOLDER)
        except OSError as error:
            print(f"review-links Review receipt expiry: {error}", file=sys.stderr)

    def publish_list_projections(self) -> bool:
        """Repair the index and publish draft keys only after a complete read. Return True for a complete read."""
        scan = the_list.refresh_list_projections(stopping=self._stopping.is_set)
        if self._stopping.is_set():
            return False
        ready = not scan.unindexed and not scan.unreadable
        if ready or not self.delivered_draft_keys.ready:
            self.delivered_draft_keys = DeliveredDraftKeys(frozenset(row.summary.key for row in scan.rows), ready)
        return ready

    def refresh_list_projections(self) -> None:
        """Start one background index repair when a List folder changed or work is left."""
        def rebuild() -> bool:
            if not self.studio_cache.readers.start_order.wait_turn(StartJob.INDEX):
                return False
            try:
                with self.list_operation(wait=True) as entered:
                    if entered is list_admission.Admission.ADMITTED:
                        with self.list_store_access(wait=True):
                            return self.publish_list_projections()
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links List projection repair: {error}", file=sys.stderr)
            finally:
                self.studio_cache.readers.start_order.finish(StartJob.INDEX)
            return False

        with self._list_projection_lock:
            previous = self.list_projection_repair
            if (previous is not None and previous.is_alive()) or not self._list_projection_check.due():
                return
            self.list_projection_repair = threading.Thread(
                target=self._list_projection_check.run, args=(rebuild,), name="List projection repair", daemon=True)
            self.list_projection_repair.start()

    def resend_list_words(self) -> None:
        """Release List admission between items so a stop waits for at most one item."""
        @contextmanager
        def admit() -> Generator[None]:
            with self.list_operation(wait=False) as entered:
                if entered is list_admission.Admission.STOPPED:
                    raise list_page.ListRecoveryStopped
                yield

        list_page.clear_closed_alerts(self.store_folder)
        evidence = self.receipt_reader.prepare(self._stopping.is_set)
        with suppress(list_page.ListRecoveryStopped), unrouted_alert.list_timer_sends(evidence):
            stopping = self._stopping.is_set
            list_page.recover_goes(self.store_folder, stopping=stopping, admit=admit)
            if not stopping():
                list_page.recover_notices(self.store_folder, send_notice=self.deliver_list_notice,
                                          stopping=stopping, admit=admit)

    def resend_questions(self) -> None:
        change_page.resend_questions(self.delivery_status, stopping=self._stopping.is_set)

    def recover_alerts(self, retry_faults: bool) -> None:
        self.delivery_status.recover_deferred_alerts(stopping=self._stopping.is_set)
        if retry_faults and not self._stopping.is_set():
            try:
                review_save_bug.recover_pending_alerts()
            except (OSError, ValueError, RuntimeError) as error:
                print(f"Review alert recovery failed ({type(error).__name__}).", file=sys.stderr)

    @override
    def service_actions(self) -> None:
        if isinstance(self.accounts_program, ReadyProgram):
            self.accounts_program.reap()
        cleaned = full_cleanup.PAGE_SERVER.run_if_due()
        for line in full_cleanup.PAGE_SERVER.journal_lines(cleaned) if cleaned is not None else ():
            journal_line(line)
        now = time.monotonic()
        if self.mode is ServerMode.LIST_FIXTURE:
            try:
                present = self.root.samefile(self.store_folder)
            except FileNotFoundError:
                present = False
            if not present:
                raise FixtureStoreRemoved()
            return
        if self.watch_disks and now >= self.next_disks_check:
            self.next_disks_check = now + PAGE_ATTACHMENT_RETRY_SECONDS
            try:
                disks_settings = conf.read("disks")
                self.next_disks_check = now + disks_settings.whole("page.poll_seconds")
                _ = self.disks_report.read(disks_settings)
            except (OSError, ValueError) as error:
                print(f"review-links Disks check: {error}", file=sys.stderr)
        if self.forward is None and now >= self.next_list_projection_check:
            self.next_list_projection_check = now + 5
            self.refresh_list_projections()
        if now >= self.next_attachment_retry:
            self.next_attachment_retry = now + PAGE_ATTACHMENT_RETRY_SECONDS
            if self.forward is None:
                self.retry_page_attachments()
            self.kill_actions.retry_pending()
        if now >= self.next_tailscale_check:
            settings = conf.read("review_links")
            self.next_tailscale_check = now + settings.number("tailscale_check_seconds")
            try:
                address = tailscale_ip()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise TailscaleAddressLost(f"tailscale address gone (was {self.bound_address})") from error
            if address != self.bound_address:
                raise TailscaleAddressLost(f"tailscale address changed (was {self.bound_address}, now {address})")
        if time.monotonic() >= self.next_sweep:
            settings = conf.read("review_links")
            self.next_sweep = time.monotonic() + settings.number("snapshot_sweep_seconds")
            self.expire_review_attempts(settings)
            self.start_snapshot_sweep()
            try:
                self.page_captures.expire()
                self.send_holds.expire()
            except OSError as error:
                print(f"review-links sweep: {error}", file=sys.stderr)
        if now >= self.next_code_check:
            settings = conf.read("review_links")
            self.next_code_check = now + settings.number("code_check_seconds")
            if (self.forward is None and (self.refusal_index_recovery is None or not self.refusal_index_recovery.is_alive())
                    and self.refusal_index_check.due()):
                self.refusal_index_recovery = self.start_recovery_thread("Refusal answer index repair", partial(
                    self.refusal_index_check.run, partial(self.refusal_index.maintain, stopping=self._stopping.is_set)))
            if (self.forward is None and (self.image_answer_recovery is None or not self.image_answer_recovery.is_alive())
                    and self.image_answer_check.due()):
                self.image_answer_recovery = self.recovery_thread("Image answer recovery", partial(
                    self.image_answer_check.run, partial(
                        images.recover_answers, self.root, self.image_answer_retries, self.image_answer_maintenance,
                        stopping=self._stopping.is_set)))
            stamps = loaded_module_stamps()
            path = first_changed_module(stamps, self.module_stamps)
            if path is not None:
                with self.delivery_status.locked():
                    if self.delivery_status.request_attempts or self.delivery_status.question_jobs:
                        return
                with self.branch_deletions_lock:
                    if self.branch_deletions:
                        return
                delivery = self.last_zone_delivery
                if delivery is not None and not delivery.done():
                    return
                if self.profile_moves.running():
                    return
                # A restart waits for each replay, and no replay starts after this stop.
                if not self.send_holds.stop_if_idle():
                    return
                raise CodeChanged(f"code changed: {path}")
            self.module_stamps.update(stamps)
            if self.forward is not None:
                return
            if (self.delivery_status.has_deferred_studio_notices()
                    and (self.studio_review_recovery is None or not self.studio_review_recovery.is_alive())):
                def recover_studio_notices() -> None:
                    change_page.recover_deferred_studio_notices(self.delivery_status, stopping=self._stopping.is_set)

                self.studio_review_recovery = self.recovery_thread("Studio review notice recovery", recover_studio_notices)
            if (change_review.deferred_verdict_commits(self.delivery_status.root)
                    and (self.verdict_recovery is None or not self.verdict_recovery.is_alive())):
                self.verdict_recovery = self.recovery_thread("Review verdict commit", partial(
                    change_review.retry_verdict_commits, self.delivery_status.root, stopping=self._stopping.is_set))
            if (now >= self.next_question_resend and change_page.has_unsent_questions(self.delivery_status)
                    and (self.question_resend is None or not self.question_resend.is_alive())):
                self.next_question_resend = now + settings.number("unrouted_alert_retry_seconds")
                self.question_resend = self.recovery_thread("Question resend", self.resend_questions)
            if (now >= self.next_list_words_resend
                    and (self.list_words_resend is None or not self.list_words_resend.is_alive())):
                self.next_list_words_resend = now + review_save_bug.retry_seconds()
                self.list_words_resend = self.start_recovery_thread("List words resend", self.resend_list_words)
            retry_faults = now >= self.next_fault_retry and review_save_bug.has_saved_faults()
            if ((retry_faults or self.delivery_status.has_deferred_alerts())
                    and (self.alert_recovery is None or not self.alert_recovery.is_alive())):
                if retry_faults:
                    self.next_fault_retry = now + settings.number("unrouted_alert_retry_seconds")
                self.alert_recovery = self.recovery_thread("Alert recovery", partial(self.recover_alerts, retry_faults))
            with self._item_delivery_lock:
                review_words_pending = bool(self._unapplied_retries or self._pending_action_words)
            if ((review_words_pending or self.delivery_status.has_first_messages()
                 or receipt_alert.has_pending(self.delivery_status) or self.send_holds.open_saves()
                 or self.send_holds.picture_waits() or self.send_holds.damaged_files())
                    and (self.review_words_recovery is None or not self.review_words_recovery.is_alive())):
                self.review_words_recovery = self.start_recovery_thread("Review words recovery", self.check_review_words)


def main(arguments: list[str]) -> int:
    START_STEPS.end("imports")
    reap_children_from_previous_image()
    full_cleanup.PAGE_SERVER.start()
    sys.setswitchinterval(conf.read_or_repository("review_links", missing_keys_from_repository=True).number(
        "thread_switch_seconds"))
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--port", type=int, default=conf.read("review_links").whole("server_port"), help="override the configured server port")
    _ = parser.add_argument("--list-fixture", type=Path, help="serve a private List store and exit when its folder is removed")
    args = parser.parse_args(arguments)
    fixture = cast(Path | None, args.list_fixture)
    try:
        if fixture is not None:
            fixture = fixture.expanduser().absolute()
            if not fixture.is_dir():
                raise ValueError(f"List fixture folder is missing or is not a directory: {fixture}")
            fixture = fixture.resolve(strict=True)
        START_STEPS.end("main setup")
        address = tailscale_ip(), cast(int, args.port)
        START_STEPS.end("Tailscale address")
        change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
        if fixture is None:
            root = change_routing.review_root()
            root.mkdir(parents=True, exist_ok=True)
            service = ReviewLinksServer(address, root, initialize_review=True)
        else:
            root = fixture
            os.chdir(root)
            os.environ.update(REVIEW_LINKS_ROOT=".", SHOWRUNNER_STATE_DIR="records", STAFF_FILE="staff.json",
                              CHANGE_REVIEW_DIR="reviews", REBUILD_NEEDS_DIR="rebuild-needs")
            service = ReviewLinksServer(address, root, mode=ServerMode.LIST_FIXTURE)
        with service as server:
            if fixture is None:
                server.accounts_program = ReadyProgram(accounts_page.CHILD)
                server.accounts_program.prepare()
                server.accounts_cache.render_page = lambda: accounts_page.render_with_facts(server.accounts_program)
            server.verified_tailscale_address = address[0]
            START_STEPS.end("Accounts program")
            print(f"review-links: serving {root} on {address[0]}:{server.server_port}", flush=True)
            if fixture is None:
                print(f"review-links {START_STEPS.line()}", flush=True)
            try:
                server.serve_forever()
            except CodeChanged as error:
                print(f"review-links: {error}", file=sys.stderr)
                restart(server)
    except (KeyboardInterrupt, FixtureStoreRemoved):
        return 0
    except (OSError, ValueError, subprocess.SubprocessError, TailscaleAddressLost) as error:
        print(f"review-links: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

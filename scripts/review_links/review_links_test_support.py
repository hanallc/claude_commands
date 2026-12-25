"""Shared fixtures for the review page and HTTP server."""
from __future__ import annotations
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, list_exchange, change_review, change_routing, delivery_state, investigation,
    issues, log_backup, record_store, staff, the_list, tidy_wrapped, unrouted_alert, update_registration,
)
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import write_config_fixture
import builtins
import contextlib
import base64
import html
import io
import json
import gzip
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
import selectors
import signal
from scripts.production.staff_test_support import legacy_producer_fixture, fixture_member
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, AbstractContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.client import HTTPConnection, RemoteDisconnected
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from scripts.review_links.test_page_question import question_outcome
from unittest.mock import ANY, Mock, ThreadingMock, patch
from typing import IO, BinaryIO, ClassVar, Literal, NamedTuple, TextIO, TypedDict, cast, override
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from scripts.aws_target import admin_secrets, aws_page, aws_target, config as aws_config, ledger_test_support, test_aws_page
from scripts.aws_target.aws_cli import AwsCli
from scripts.accounts import moves
from scripts.alerts import aws_reads
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.build_queue import admission_wire, kill_action, memory_files
from scripts.message import review_hold, send, send_result, session_send
from scripts.review_links.browser_test_support import (
    Chrome, firefox_probe_results, shared_chrome, FIREFOX_TEST_PREFS, UNDO_ACTION_SCRIPT, firefox_start_failure,
    firefox_test_environment, shared_firefox, marionette_command, marionette_limit,
    USE_SESSION_TIMEOUT, wait_for_firefox_load,
)
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server
from scripts.review_links.setting_controls_test_support import (
    MODEL_CONFIG_FIXTURE, write_accounts_console_config, write_model_config_fixture,
)
from scripts.production.issues import Issue
from scripts.review_links import (
    test_change_page, for_you_page, go_ledger, new_item_dialog, page_frame, record_table, reply_proofs,
    reply_tokens, review_link, review_submissions, unapplied_saves, studio_cache, accounts_page, alerts_page, answer_sources,
    change_browser, change_page, console, for_you, image_store, images, list_page, new_item, refusal_answer_index,
    decision_store, efficiency_reviews, review_actions, review_events, review_later, review_page, review_items, review_save_bug, send_hold, serve,
    pasted_image, settings_page, studio_page, staff_names,
)
from scripts.lib import atomic_file, conf, file_lock, models_registry, conf_reads
from scripts.lib.showrunner_state import state_root
from scripts.lib.user_zone import user_zone
from scripts.list_stop import admission
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.feature_log import feature_log
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.socket_test_support import checkout_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.statusline import rebuild_row, counts_row
from scripts.whoami import github_unlock, run_out, usage_store
from scripts.production.change_review_test_support import pictured_changes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from scripts.lib.process_group import STOP_WAIT_SECONDS
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.production.production_doc import read_production
from scripts.production.investigation import InvestigationKind


ROLE_COLOR_CONFIG = (
    "role.showrunner=#a379fd\n"
    "role.unit-director=#ffaf02\n"
    "role.producer=#90fe42\n"
    "role.worker=#ff0404\n"
)


def old_review_place(key: str) -> str:
    """Return the address that older messages used for one Review record."""
    return review_page.PAGE_PATH + "?" + urlencode({"type": "for-you", "show": "open", "item": key})


def console_probe(actions: bytes) -> bytes:
    return br"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) throw new Error(message);};
 const step=async message=>{
  const response=await fetch('/console-step',{method:'POST',body:message});
  check(response.ok,'The fixture could not record the probe step.');
 };
 const until=async(test,message,ms=7500)=>{
  await step(message);
  const deadline=performance.now()+ms;
  while(!test() && performance.now()<deadline) await new Promise(resolve=>requestAnimationFrame(resolve));
  check(test(),message);
 };
 try{
""" + actions + br"""
 }catch(error){failures.push(String(error));}
 finally{await fetch('/console-results',{method:'POST',body:JSON.stringify(failures)});}
})();
</script>"""


def retired_delivered_page() -> bytes:
    """Serve the refresh and draft checks from the retired Delivered script."""
    return ('''<!doctype html><meta name="referrer" content="no-referrer">
<meta data-page-status data-script-version="delivered-test">
<form data-delivered data-request-timeout-seconds="10">
<iframe class="delivered-item" src="/console-browser-old-item"></iframe>
</form><script>''' + page_frame.REFRESH_SCRIPT + r'''
const content=document.querySelector('[data-delivered]'),saving=false;
const listDrafts=new Map(),reviewDraftsByItem=new Map();
function deliveredHoldsReload(keys){
 return saving || keys.some(key=>{
  const draft=listDrafts.get(key);
  return draft?.words || draft?.schedule || draft?.unconfirmed?.size || reviewDraftsByItem.get(key)?.size;
 }) || [...content.querySelectorAll('.delivered-item')].some(card=>
  card.hasAttribute('data-repair-delivery-pending') ||
  keys.includes(card.dataset.itemKey) && card.contentDocument?.listItemHasWork?.());
}
async function refresh(_supersede,current){
 const response=await fetch(location.pathname,{cache:'no-store',
  signal:AbortSignal.timeout(Number(content.dataset.requestTimeoutSeconds)*1000)});
 if(!response.ok) throw new Error('The delivered items are unavailable.');
 const page=new DOMParser().parseFromString(await response.text(),'text/html');
 if(!current() || saving || window.frameElement?.hidden) return;
 const form=page.querySelector('[data-delivered]');
 if(!form) throw new Error('The delivered items are unavailable.');
 const keys=[...form.querySelectorAll('[data-delivered-key]')].map(row=>row.dataset.deliveredKey);
 const newer=reloadForNewScript(page,()=>deliveredHoldsReload(keys));
 if(newer) return newer;
 throw new Error('The refresh did not offer a new script version.');
}
</script>''').encode()


def png_chunk(kind: bytes, data: bytes) -> bytes:
    chunk = kind + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk))


@dataclass(frozen=True)
class HttpReply:
    status: int
    content_type: str
    body: bytes
    headers: dict[str, str] = field(default_factory=dict[str, str], compare=False)


def fake_firefox(tool: str) -> str | None:
    """Allow the capture tests to run without Firefox."""
    return "/test/firefox" if tool == "firefox" else find_executable(tool)


find_executable = shutil.which


FIXTURE_CAPTURE = new_item_dialog.PageCaptureRequest("/console/review.html", 876, 640, True)


FIXTURE_CAPTURE_LIMIT = 8


FIXTURE_DOCUMENT = "<!doctype html><title>Review</title><p>A loaded Review item.</p>"


def live_capture(request: new_item_dialog.PageCaptureRequest = FIXTURE_CAPTURE,
                 document: str = FIXTURE_DOCUMENT) -> new_item_dialog.LivePageCapture:
    return new_item_dialog.LivePageCapture(request, document)


def capture_fields(request: new_item_dialog.PageCaptureRequest = FIXTURE_CAPTURE,
                   document: str = FIXTURE_DOCUMENT) -> dict[str, object]:
    compressed = gzip.compress(document.encode("utf-8"))
    return {**asdict(request), "document_gzip": base64.b64encode(compressed).decode("ascii")}


def write_server_config(configuration: Path) -> dict[str, str]:
    """Write the configuration fixtures that the server tests read; return the environment that selects them."""
    _ = write_config_fixture(configuration / "change_review.conf")
    _ = write_config_fixture(configuration / "review_links.conf",
        "code_check_seconds=5\ntailscale_check_seconds=60\nsnapshot_sweep_seconds=3600\n"
        + "# whole: 1..4\nnew_item.max_images=4\n"
        + "# whole: 1..5242880\nnew_item.max_image_bytes=5242880\n"
        + "# whole: 1..12582912\nnew_item.max_total_image_bytes=12582912\n"
        + "# whole: 1..65536\nnew_item.max_page_data_bytes=65536\n"
        + "# whole: 1..48\nnew_item.max_page_rows=48\n"
        + "# whole: 1..16\nnew_item.max_page_sections=16\n"
        + "# whole: 1..128\nnew_item.max_page_section_rows=128\n"
        + "# whole: 1..524288\nnew_item.max_bug_page_state_bytes=524288\n"
        + "# whole: 1..8192\nnew_item.max_page_url_chars=8192\n"
        + f"# whole: 1..{FIXTURE_CAPTURE_LIMIT}\npage_capture.max_active={FIXTURE_CAPTURE_LIMIT}\n"
        + "undo_seconds_slider_min=1\nundo_seconds_slider_max=10\n"
        + "undo_seconds.remove=5\n"
        + f"studio_avatar_root={configuration / 'studio-avatars'}\n")
    _ = write_config_fixture(configuration / "console.conf",
        "page.studio.items=python:scripts.review_links.list_page:waiting_updates\n"
        + "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
    _ = write_config_fixture(configuration / "scratch.conf", "record_lock_attempts=3\n")
    _ = write_config_fixture(configuration / "the_list.conf", "# whole: 1..\nmax_tags=3\n")
    _ = write_config_fixture(configuration / "staff.conf",
                             f"producer_folder_root={configuration.parent / 'vault'}\n")
    _ = (configuration / "statusline.conf").write_text(ROLE_COLOR_CONFIG, encoding="utf-8")
    write_model_config_fixture(configuration)
    return {"CONF_DIR": str(configuration), "MODELS_CONFIG_FILE": str(configuration / "models.conf"),
            "USER_ZONE": "America/New_York"}


def setUpModule() -> None:
    unittest.enterModuleContext(accepting_console_text())
    _ = unittest.enterModuleContext(fsync_skipped())
    configuration = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = cast(object, unittest.enterModuleContext(patch.dict(os.environ, write_accounts_console_config(configuration))))
    # The Settings page reads GitHub unlock state from the home folder; the server tests use none.
    _ = unittest.enterModuleContext(patch.object(github_unlock, "read_all", return_value=()))


@contextmanager
def capture_sender(name: str) -> Generator[ThreadingMock]:
    """Capture the recipient, sender, and message of a keyed send."""
    send = ThreadingMock(timeout=TEST_HANG_GUARD_SECS)

    def capture(recipient: str, sender: str, message: str, **_options: str) -> None:
        _ = cast(object, send(recipient, sender, message))

    with patch.object(change_page, name, new=capture):
        yield send


class NewItemNotice(TypedDict):
    address: str
    words: str
    rows: list[str]
    urgent: bool


_SEND_REVIEW_MESSAGE = change_page.send_message


@contextmanager
def new_item_notice_log(folder: Path, keeper: staff.StaffId, *, recorded: threading.Event | None = None
                        ) -> Generator[Path]:
    """Run a local sender that records the notice and the List rows it can see."""
    log = folder / "new-item-notices.jsonl"
    sender = folder / "record-new-item-notice.py"
    _ = log.write_text("")
    _ = sender.write_text(f"""
import json
import sys
from pathlib import Path

options = sys.argv[1:]
rows = sorted(path.stem for path in Path({str(list_records.folder(keeper))!r}).glob("L*.md"))
notice = dict(address=options[options.index("--to") + 1], words=sys.stdin.read(), rows=rows,
              urgent="--urgent" in options)
with Path({str(log)!r}).open("a") as stream:
    print(json.dumps(notice), file=stream)
print("SENT: recorded by the fixture")
""")

    def send_notice(recipient: str, sender: str, message: str, *, key: str = "",
                    recipient_key: str = "", purpose: Literal["console words", "alert"] = "console words"
                    ) -> change_page.DeliveryUnconfirmed | Literal["skipped", "pending", "kept"] | None:
        try:
            return _SEND_REVIEW_MESSAGE(recipient, sender, message, key=key, recipient_key=recipient_key, purpose=purpose)
        finally:
            if recorded is not None:
                recorded.set()

    with (patch.object(session_send, "SEND_SCRIPT", sender),
          patch.object(change_page, "send_message", send_notice)):
        yield log


def read_new_item_notices(log: Path) -> list[NewItemNotice]:
    return [cast(NewItemNotice, json.loads(line)) for line in log.read_text().splitlines()]


CONSOLE_EXIT_POLL_SECS = 0.2


class HandlerCalls:
    """Count the handler calls in progress, so a test can wait until each one ends."""

    def __init__(self) -> None:
        self._running: int = 0
        self._changed: threading.Condition = threading.Condition()

    @contextmanager
    def running(self) -> Generator[None]:
        with self._changed:
            self._running += 1
        try:
            yield
        finally:
            with self._changed:
                self._running -= 1
                self._changed.notify_all()

    def wait_until_none_run(self) -> bool:
        """A late end of an earlier call cannot release this wait, as an Event set could."""
        with self._changed:
            return self._changed.wait_for(lambda: self._running == 0, TEST_HANG_GUARD_SECS)


def set_at_end[**P, R](call: Callable[P, R], ended: threading.Event) -> Callable[P, R]:
    """Set the event when the real call ends, so a wrong call fails at once and no test waits for it."""
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return call(*args, **kwargs)
        finally:
            ended.set()
    return run


class FailedHoldDelivery(NamedTuple):
    """Keep one failed delivery that two attempts on one Undo hold share."""

    morty: staff.StaffRow
    owner: staff.StaffRow
    form: str
    words: str
    attempts: list[str]
    hold_id: str
    original_key: str


class ReviewLinksServerFixture(unittest.TestCase):
    root: Path = Path()

    outside: Path = Path()

    port: int = 0

    _server: serve.ReviewLinksServer | None = None

    configuration_seed: ClassVar[Path | None] = None

    @classmethod
    @override
    def setUpClass(cls) -> None:
        seed = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="review-server-config-"))) / "config"
        _ = cls.enterClassContext(patch.object(cls, "configuration_seed", seed))

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.save_alerts: list[str] = []
        self.review_posts: HandlerCalls = HandlerCalls()
        self.change_posts: HandlerCalls = HandlerCalls()
        self.list_posts: HandlerCalls = HandlerCalls()
        self.new_item_posts: HandlerCalls = HandlerCalls()
        self.go_posts: HandlerCalls = HandlerCalls()
        self.held_replies: HandlerCalls = HandlerCalls()
        self.test_ended: threading.Event = threading.Event()
        self.new_item_deliveries: list[threading.Thread] = []
        self.held_new_items: dict[bytes, str] = {}

    @property
    def server(self) -> serve.ReviewLinksServer:
        assert self._server is not None
        return self._server

    def finish_background_writes(self) -> None:
        """Finish each write that can reach the state folders, so none reaches the live folders after the test."""
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS), "A held send did not finish.")
        self.assertTrue(self.review_posts.wait_until_none_run(), "A Review POST did not finish.")
        self.assertTrue(self.change_posts.wait_until_none_run(), "A POST of a change or question page did not finish.")
        self.assertTrue(self.list_posts.wait_until_none_run(), "A List POST did not finish.")
        self.assertTrue(self.new_item_posts.wait_until_none_run(), "A New item POST did not finish.")
        self.assertTrue(self.go_posts.wait_until_none_run(), "A Go POST did not finish.")
        for delivery in self.new_item_deliveries:
            delivery.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(delivery.is_alive(), "A New item delivery did not finish.")

    @override
    def setUp(self) -> None:
        self.addCleanup(change_routing.set_unrouted_alert_policy, change_routing.unrouted_alert_policy)
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-server-test-")))
        self.root = temporary / "root"
        self.root.mkdir()
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults",
                                           return_value=(temporary / "vault",)))
        _ = self.enterContext(patch.object(reply_tokens, "platform", "linux"))
        _ = self.enterContext(patch.object(usage_store, "store_file", return_value=temporary / "usage.json"))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=temporary / "moves.jsonl"))
        staff_file = temporary / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")
        # The class owns its configuration folder, so a subclass in another module writes no live configuration.
        configuration = temporary / "config"
        seed = self.configuration_seed
        worker_move = self._testMethodName in (
            "test_accounts_http_retries_one_account_move_and_reloads_native_proof",
            "test_accounts_http_waits_for_combined_worker_move_authority",
        )
        concurrent_profile_switch = self._testMethodName == "test_accounts_http_serves_another_page_during_a_family_switch"
        profile_form = concurrent_profile_switch or self._testMethodName in (
            "test_served_accounts_form_submits_a_named_profile",
            "test_served_accounts_form_retries_named_removal_after_failed_receipt_write",
            "test_served_accounts_form_retries_pending_removal_after_reload",
            "test_accounts_http_shows_the_test_pin_cleanup_failure",
            "test_accounts_http_saves_and_cancels_a_queued_profile",
            "test_accounts_http_queues_a_role_move_outside_the_pilot_registry",
            "test_accounts_http_preserves_pilot_data_when_the_queue_host_lacks_profile_read",
        )
        if worker_move or profile_form or self._testMethodName in (
            "test_accounts_post_saves_and_clears_a_producers_next_move",
            "test_accounts_http_profile_actions_use_current_registry_after_reload",
            "test_accounts_http_recovers_the_published_family_switch_on_a_second_listener",
            "test_accounts_http_recovers_the_published_profile_on_a_second_listener",
            "test_accounts_role_defaults_are_editable_on_both_registries",
            "test_accounts_capacity_preselects_the_picker_fallback",
            "test_accounts_retries_a_published_switch_before_fencing",
        ):
            _ = write_accounts_console_config(configuration)
            _ = cast(object, self.enterContext(patch.dict(os.environ, {
                "HOME": str(temporary / "home"),
                "XDG_CONFIG_HOME": str(temporary / "home" / ".config"),
            })))
            if worker_move or profile_form:
                self.accounts_form_config(configuration)
            if concurrent_profile_switch:
                with (configuration / "console.conf").open("a", encoding="utf-8") as settings:
                    _ = settings.write(
                        "page.accounts.label=Accounts\npage.accounts.title=Accounts\npage.accounts.icon=users\n"
                        + "page.accounts.url=python:scripts.review_links.accounts_page:page_url\n"
                        + "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
                with (configuration / "review_links.conf").open("a", encoding="utf-8") as settings:
                    _ = settings.write("# range: 0..\nframe_retry_seconds=2\n"
                                       + "# whole: 1..\nconsole_down.after_seconds=10\n"
                                       + "# whole: 1..\nconsole_down.no_answer_seconds=60\n"
                                       + "# whole: 1..\nconsole_down.ask_minutes=15\n")
            if worker_move:
                with (configuration / "accounts.conf").open("a", encoding="utf-8") as settings:
                    _ = settings.write("# whole: 1..\nremote_group_registration_expiry_seconds=600\n"
                                       + "# range: 0..\nrole_map_busy_retry_seconds=0\n"
                                       + "# whole: 1..\ntranscript_chunk_bytes=65536\n")
        elif seed is None:
            configuration.mkdir()
            _ = write_server_config(configuration)
        else:
            if not seed.exists():
                seed.mkdir()
                _ = write_server_config(seed)
            _ = shutil.copytree(seed, configuration, copy_function=shutil.copyfile)
            for name, old_root, new_root in (("review_links.conf", seed / "studio-avatars", configuration / "studio-avatars"),
                                             ("staff.conf", seed.parent / "vault", temporary / "vault")):
                path = configuration / name
                text = path.read_text(encoding="utf-8").replace(str(old_root), str(new_root))
                _ = path.write_text(text, encoding="utf-8")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(configuration), "USER_ZONE": "America/New_York",
            "REVIEW_LINKS_ROOT": str(self.root),
            "MODELS_CONFIG_FILE": str(configuration / "models.conf"),
            "SHOWRUNNER_STATE_DIR": str(temporary / "investigations-state"),
            "CHANGE_REVIEW_DIR": str(temporary / "change-reviews"),
            "NEXT_STATE_DIR": str(temporary / "next"),
            "FOR_YOU_ACTIONS_DIR": str(temporary / "for-you-actions"),
            "REBUILD_NEEDS_DIR": str(temporary / "rebuild-needs"),
            "XDG_STATE_HOME": str(temporary / "key-state"),
            "STAFF_FILE": str(staff_file)})))
        _ = self.enterContext(patch.object(send, "STATE", review_hold.message_state_directory()))
        self.outside = temporary / "outside.txt"
        _ = self.outside.write_text("outside the served root", encoding="utf-8")
        # A browser can post after the test end, also while the server closes. The holds have stopped, so no send comes.
        # Such a post gets its answer at once, not after half the page limit.
        result_wait = send_hold.result_wait

        def wait_during_the_test(page_limit_seconds: float | None = None) -> float:
            return 0 if self.test_ended.is_set() else result_wait(page_limit_seconds)

        _ = self.enterContext(patch.object(send_hold, "result_wait", wait_during_the_test))
        # The startup tests exercise code scans and recovery separately.
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending")):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root))
        server.review_cache.synchronize()
        self._server = server
        # Handler threads and held sends can outlive the test body. They finish before the state folders are restored.
        self.addCleanup(self.finish_background_writes)
        review_posts = self.review_posts
        change_posts = self.change_posts
        list_posts = self.list_posts
        new_item_posts = self.new_item_posts
        go_posts = self.go_posts
        held_replies = self.held_replies
        self.new_item_deliveries.clear()
        self.held_new_items.clear()
        start_delivery = server.start_new_item_delivery

        def track_delivery(deliver: Callable[[], object], *,
                           claim: change_page.MessageDelivery | None) -> threading.Thread | None:
            thread = start_delivery(deliver, claim=claim)
            if thread is not None:
                self.new_item_deliveries.append(thread)
            return thread

        _ = self.enterContext(patch.object(server, "start_new_item_delivery", track_delivery))

        class ReviewFixtureHandler(serve.ReviewLinksHandler):
            @override
            def store_direct(self, route: SplitResult, apply: Callable[[], None], received: bytes | None = None) -> None:
                # The next save of an item runs in its own request only after this call ends.
                posts = (review_posts if route.path in serve.CARD_SAVE_PATHS else
                         list_posts if route.path in serve.LIST_ACTION_PATHS else
                         go_posts if route.path == go_ledger.GO_PATH else HandlerCalls())
                with posts.running():
                    super().store_direct(route, apply, received)

            @override
            def review_post(self) -> None:
                with review_posts.running():
                    super().review_post()

            @override
            def review_refusal(self, status: int, reason: str, error: Exception, fields: dict[str, list[str]],
                               attempt: str, hold_id: str | serve.ReviewHoldAbsent = serve.ReviewHoldAbsent.DIRECT_SAVE, *,
                               hold_admission: bool = False) -> None:
                with review_posts.running():
                    super().review_refusal(status, reason, error, fields, attempt, hold_id, hold_admission=hold_admission)

            @override
            def browser_answer(self, browser: change_browser.ReviewBrowser) -> None:
                # The handler sends the message after its reply.
                with change_posts.running():
                    super().browser_answer(browser)

            @override
            def list_post(self, received: bytes | None = None) -> None:
                with list_posts.running():
                    super().list_post(received)

            @override
            def new_item_post(self) -> None:
                with new_item_posts.running():
                    super().new_item_post()

            @override
            def go_post(self) -> None:
                with go_posts.running():
                    super().go_post()

            @override
            def saved_reply(self, held: send_hold.HeldFields, *, stopped: bool = False) -> None:
                with held_replies.running():
                    super().saved_reply(held, stopped=stopped)

            @override
            def hold_result(self, hold_id: str) -> None:
                with held_replies.running():
                    super().hold_result(hold_id)

        server.RequestHandlerClass = ReviewFixtureHandler
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

    @override
    def tearDown(self) -> None:
        # A held send goes through this server, so each one finishes before the server stops, as in the live server.
        self.test_ended.set()
        # A reply that began before the test end waits for its send. A stop first would keep that send unsent.
        self.assertTrue(self.held_replies.wait_until_none_run(), "A reply to a held send did not finish.")
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS), "A held send did not finish.")
        # Finish writes before test cleanups restore the state folders.
        self.server.shutdown()
        self.finish_background_writes()

    def review_fixture(self, *, changes: int = 0, feature_project: bool = False,
                       list_keeper: bool = True, use_git: bool = False) -> ReviewPageFixture:
        case = ReviewPageFixture('runTest')
        case.fixture = test_change_page.ChangePageTests("runTest")
        self.addCleanup(case.doCleanups)
        case.addCleanup(case.fixture.doCleanups)
        if not use_git:
            _ = case.enterContext(patch("scripts.production.change_review._commit"))
        project = 'claude' if feature_project else None
        _ = case.enterContext(patch.object(feature_log, "project_of", return_value=project))
        case.fixture.set_up_review(changes=changes, list_keeper=list_keeper)
        if use_git:
            root = case.fixture.review_list.parent
            for args in (('init', '-q', '-b', 'main'), ('config', 'user.name', 'Review'),
                         ('config', 'user.email', 'review@example.org')):
                _ = subprocess.run(['git', '-C', str(root), *args], check=True)
        case.configure_review()
        _ = write_config_fixture(conf.path("review_links"), "review_attachments_root=review-attachments\n")
        return case

    @contextmanager
    def isolated_tidy(self) -> Generator[None]:
        """Keep tidy off the live backup folder, whose lock the hourly backup holds."""
        backup_root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-backups-")))
        with (patch.object(tidy_wrapped, "STATE_DIR", record_store.state_root()),
              patch.object(log_backup, "production_backup_root", return_value=backup_root),
              patch("scripts.copies.copies.remove_trees")):
            yield

    def configure_list_keeper(self) -> staff.StaffRow:
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        return keeper

    def list_keeper_item(self, title: str) -> tuple[staff.StaffRow, list_records.ListItem]:
        """Add an item through a morty row that only a patched staff snapshot names."""
        morty = staff.StaffRow(staff.StaffId("01a00000-0000-7000-8000-0000000000f1"), "producer", "morty", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-morty-session"))
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))):
            item = the_list.add(morty.id, title, owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        return morty, item

    def propose_feature(self, key: str) -> None:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            result = feature_log.main(['propose', '--review', key, '--project', 'claude',
                '--title', 'Numbered moves', '--kind', 'feature', '--summary', 'Numbered moves',
                '--behavior', 'Each group starts at 1', '--see', 'Numbers start at 1',
                '--link', '1'*40, '--evidence', 'The page test passes', '--completed', '2026-11-01'])
        self.assertEqual((result, errors.getvalue()), (0, ''))

    @staticmethod
    def submission_draft_folder(draft_id: str) -> Path:
        return review_submissions._request_folder(draft_id)  # pyright: ignore[reportPrivateUsage]

    def new_item_http(self, body: bytes | None = None, *, query: str = '',
                      headers: dict[str, str] | None = None, finished: bool = False) -> HttpReply:
        connection = HTTPConnection('127.0.0.1', self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request('GET' if body is None else 'POST', review_page.NEW_ITEM_PATH + query,
                               body, {'Content-Type': 'application/json', **(headers or {})})
            response = connection.getresponse()
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            return HttpReply(response.status, response.getheader('Content-Type', ''), response.read())
        finally:
            connection.close()
            if finished:
                self.finish_new_item_posts()

    def failed_new_item(self, body: bytes) -> HttpReply:
        """Send an item that the server cannot save now. Return the failure that the server keeps from the page.

        The page gets "held". The save waits for repeat_new_item, so a test can read the state between the two.
        """
        holds = self.server.send_holds
        failures: list[send_hold.HeldResponse] = []
        defer = send_hold.DirectSave.defer_reply

        def record(save: send_hold.DirectSave, response: send_hold.HeldResponse) -> bool:
            failures.append(response)
            return defer(save, response)

        with patch.object(send_hold.DirectSave, "defer_reply", record), self.new_item_repeats_wait():
            status, header, held = self.held_http("POST", review_page.NEW_ITEM_PATH, body)
        self.assertEqual((status, header, set(held)), (202, "held", {"hold", "seconds"}))
        hold = str(held["hold"])
        self.assertIn(hold, holds.open_saves())
        self.held_new_items[body] = hold
        failure, = failures
        return HttpReply(failure.status, failure.content_type, failure.body)

    def repeat_new_item(self, body: bytes) -> HttpReply:
        """Let the server repeat the kept save of failed_new_item one time, and return the answer of that repeat."""
        holds = self.server.send_holds
        hold = self.held_new_items[body]
        answers: list[send_hold.HoldReplayOutcome] = []
        repeated = threading.Event()
        replay = holds._replay  # pyright: ignore[reportPrivateUsage]
        finish = holds._finish_release  # pyright: ignore[reportPrivateUsage]

        def record(path: str, headers: Mapping[str, str], data: bytes) -> send_hold.HoldReplayOutcome:
            answers.append(replay(path, headers, data))
            return answers[-1]

        def finish_and_report(key: str) -> None:
            finish(key)
            if key == hold:
                repeated.set()

        with (patch.object(holds, "_replay", record), patch.object(holds, "_finish_release", finish_and_report),
              self.new_item_repeats_wait()):
            self.assertTrue(holds.send_now(hold))
            self.assertTrue(repeated.wait(TEST_HANG_GUARD_SECS), "The server did not repeat the save.")
        self.finish_new_item_posts()
        answer = answers[-1] if hold in holds.open_saves() else holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        assert isinstance(answer, send_hold.HeldResponse)
        return HttpReply(answer.status, answer.content_type, answer.body)

    @contextmanager
    def new_item_repeats_wait(self) -> Generator[None]:
        """Give each new timer of a held save a time that a test does not reach."""
        holds = self.server.send_holds
        start = holds._start_timer  # pyright: ignore[reportPrivateUsage]

        def start_late(hold: str, _seconds: float) -> None:
            start(hold, 3600)

        with patch.object(holds, "_start_timer", start_late):
            yield

    def finish_new_item_posts(self) -> None:
        self.assertTrue(self.new_item_posts.wait_until_none_run())
        for thread in self.new_item_deliveries:
            thread.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(thread.is_alive())
        self.new_item_deliveries.clear()

    def new_item_body(self, request: new_item_dialog.NewItemRequest) -> bytes:
        fields = {**asdict(request), "token": self.server.new_item_token,
                  "assignee_id": new_item_dialog.assignment_id(request.assignment)}
        _ = fields.pop("assignment")
        return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()

    def assert_no_saved_submission_page(self, path: Path) -> None:
        note = Issue(path, record_store.read_header(path, strict=True))
        if update_registration.list_question_path(path):
            fields = update_registration.read_review_question(path).item.get("review_submission")
        elif note.value("record_type") == "question":
            registration = cast(dict[str, object], json.loads(note.value("registration")))
            fields = registration["review_submission"]
        elif note.value("kind") in ("bug", "investigation"):
            with path.open(encoding="utf-8", newline="\n") as stream:
                header = issues.numbered_header_fields(issues.read_numbered_header(stream))
            fields = cast(object, json.loads(header["review_submission"].text))
        else:
            fields = cast(object, json.loads(note.value("review_submission")))
        assert isinstance(fields, dict)
        self.assertNotIn("page", cast(dict[str, object], fields))

    def map_list_recipient(self, *owners: staff.StaffId) -> staff.StaffRow:
        keeper = fixture_member("producer", name="morty")
        _ = conf.path("producer_map").write_text(
            "".join(f"{owner} = {keeper.id}\n" for owner in owners), encoding="utf-8")
        return keeper

    def lose_reply(self, active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
        """Record the result as the server does, then close the connection before the page gets it."""
        active.close_connection = True
        if active.direct_save is not None:
            active.direct_save.result = send_hold.HeldResponse(
                status, "application/json; charset=utf-8", json.dumps(fields).encode())
            active.direct_save.reply_started = True

    @contextmanager
    def lose_list_send_response(self) -> Generator[list[Mapping[str, object]]]:
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        saved: list[Mapping[str, object]] = []

        def lose_first(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                       hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not saved:
                saved.append(fields)
                self.lose_reply(active, status, fields)
            else:
                respond(active, status, fields, hold=hold)

        with patch.object(handler, "json_response", lose_first):
            yield saved

    def held_http(self, method: str, path: str, body: bytes | None = None, *,
                  headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, object]]:
        """Send one request from the console origin and return its status, hold header, and JSON fields."""
        host = f"127.0.0.1:{self.port}"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request(method, path, body, {"Host": host, "Origin": f"http://{host}",
                                                    "Content-Type": "application/json", **(headers or {})})
            response = connection.getresponse()
            body = response.read()
            json_answer = (response.getheader("Content-Type") or "").startswith("application/json")
            return (response.status, response.getheader("X-Send-Hold", ""),
                    cast(dict[str, object], json.loads(body)) if json_answer and body else {})
        finally:
            connection.close()
            self.finish_new_item_posts()

    def held_result(self, path: str) -> tuple[int, str, dict[str, object]]:
        """Read the result of a held send again until the server has finished the send."""
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while (reply := self.held_http("GET", path))[0] == 202:
            self.assertLess(time.monotonic(), deadline, "The server did not finish the held send.")
        return reply

    @contextmanager
    def list_stop(self) -> Generator[None]:
        """Keep the List stopped until the block ends. As in a real stop, each operation in flight ends first."""
        folder = state_root()
        admission.prepare()
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        # The server is in this process. If this process took the admission lock, each server operation would be part of it.
        with file_lock.exclusive_within(folder / admission.GATE_LOCK, TEST_HANG_GUARD_SECS) as gate:
            self.assertIs(gate, file_lock.LockResult.ACQUIRED)
            while admission.holders(folder):
                self.assertLess(time.monotonic(), deadline, "An operation in flight did not end.")
                time.sleep(0.01)
            admission.write(admission.StopRecord("test", admission.StopState.STOPPED, folder / "backup"))
        try:
            yield
        finally:
            admission.write(admission.StopRecord("test", admission.StopState.RELEASED, folder / "backup"))

    def press_during_undo_write(self, hold_id: str, press: Callable[[], tuple[int, str, dict[str, object]]]
                                ) -> tuple[int, str, dict[str, object]]:
        """Press while the disk still writes the Undo of this hold. Return the reply to that press."""
        holds = self.server.send_holds
        write = holds._write  # pyright: ignore[reportPrivateUsage]
        turn = holds._turn  # pyright: ignore[reportPrivateUsage]
        undoing, waits, finish = threading.Event(), threading.Event(), threading.Event()

        def slow(key: str, saved: send_hold.HoldFile) -> None:
            if saved["state"] == "undone":
                undoing.set()
                self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS))
            write(key, saved)

        @contextmanager
        def observed(key: str) -> Generator[None]:
            if key == hold_id and undoing.is_set():
                waits.set()
            with turn(key):
                yield

        with (patch.object(holds, "_write", slow), patch.object(holds, "_turn", observed),
              ThreadPoolExecutor(2) as threads):
            undo = threads.submit(self.held_http, "POST", f"{send_hold.HOLD_PATH}/{hold_id}/undo")
            try:
                self.assertTrue(undoing.wait(TEST_HANG_GUARD_SECS))
                second = threads.submit(press)
                second.add_done_callback(lambda _: waits.set())
                self.assertTrue(waits.wait(TEST_HANG_GUARD_SECS))
            finally:
                finish.set()
            self.assertEqual(undo.result(TEST_HANG_GUARD_SECS)[::2], (200, {"outcome": "undone"}))
            return second.result(TEST_HANG_GUARD_SECS)

    def hold_states(self) -> list[str]:
        """Return the state of each saved hold file."""
        return [cast(send_hold.HoldFile, json.loads(path.read_text(encoding="utf-8")))["state"]
                for path in sorted((self.root / send_hold.HOLD_FOLDER).glob("*.json"))]

    def post_undo_time(self, seconds: str, *, token: str) -> tuple[int, str, dict[str, object]]:
        body = urlencode({"seconds": seconds, "token": token}).encode()
        return self.held_http("POST", settings_page.PAGE_PATH, body,
                              headers={"Content-Type": "application/x-www-form-urlencoded"})

    def assert_undo_time_mark_is_hidden(self, body: bytes, seconds: int) -> None:
        self.assertIn(
            b'<span class="setting-slider-tick" aria-hidden="true" hidden></span>'
            + b'<span class="setting-slider-now" id="undo-seconds-now" hidden>Now %d s</span>' % seconds,
            body,
        )

    @contextmanager
    def zone_fixture(self, before: str) -> Generator[None]:
        checkout = self.root.parent
        git_env = fixture_git_environment(checkout)
        _ = subprocess.run(["git", "-C", str(checkout), "init", "-q"], check=True, env=git_env,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = write_config_fixture(conf.path("user_zone"), f"zone={before}\n")
        _ = commit_repository(checkout, "Set the fixture zone", "config/user_zone.conf", env=git_env)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        with (patch.dict(os.environ, {"USER_ZONE": "", "GIT_CONFIG_GLOBAL": git_env["GIT_CONFIG_GLOBAL"],
                                     "GIT_CONFIG_NOSYSTEM": "1"}),
              patch("platform.system", return_value="Linux"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            yield

    def post_zone(self, name: str, token: str) -> tuple[int, dict[str, object]]:
        body = urlencode({"zone": name, "token": token}).encode()
        status, _, saved = self.held_http("POST", settings_page.PAGE_PATH, body,
                                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        return status, saved

    def finish_zone_delivery(self) -> None:
        delivery = self.server.last_zone_delivery
        if delivery is not None:
            delivery.result(timeout=TEST_HANG_GUARD_SECS)

    def held_new_item(self) -> tuple[ReviewPageFixture, staff.StaffRow, bytes]:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        other = fixture_member("producer", name="another-recipient")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        return case, other, self.new_item_body(request)

    def raw_held_post(self, headers: list[str], body: bytes) -> bytes:
        """Send one marked Review POST with these extra header lines, end the send side, and return the answer."""
        host = f"127.0.0.1:{self.port}"
        lines = [f"POST {review_page.PAGE_PATH} HTTP/1.1", f"Host: {host}", f"Origin: http://{host}",
                 f"{send_hold.HOLD_HEADER}: 1", "Content-Type: application/x-www-form-urlencoded", *headers]
        answer = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=TEST_HANG_GUARD_SECS) as connection:
            connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            connection.shutdown(socket.SHUT_WR)
            while chunk := connection.recv(65536):
                answer += chunk
        return answer

    def check_new_item_command(
        self, *, fail_retry: bool = False, change_mapping: bool = False, kind: new_item.ItemType = new_item.ItemType.BUG,
        review_type: review_items.ReviewType = review_items.ReviewType.BUG,
        words: str = "The frame time graph has a gap.", prefix: str = "",
        legacy_notice: bool = False,
    ) -> list_records.ListItem:
        case = self.review_fixture()
        filed_words = prefix + words
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        morty = fixture_member("producer", name="morty")
        producer = fixture_member("producer", name="bob")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text(f"{owner.id} = {producer.id}\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        output, errors = StringIO(), StringIO()
        exchange = new_item.exchange
        posts: list[object] = []
        authority_snapshot = staff.authority_snapshot
        locked = case.status.locked
        list_locked = record_store.NumberedRecords.locked
        locks = threading.local()
        in_lock_reads: list[tuple[bool, bool]] = []

        @contextmanager
        def track_delivery_lock() -> Generator[None]:
            with locked():
                locks.delivery = True
                try:
                    yield
                finally:
                    locks.delivery = False

        @contextmanager
        def track_list_lock(store: record_store.NumberedRecords, *,
                            check: Callable[[], object] | None = None) -> Generator[None]:
            with list_locked(store, check=check):
                if store.collection != "list":
                    yield
                    return
                locks.list = True
                try:
                    yield
                finally:
                    locks.list = False

        def read_staff() -> staff.StaffSnapshot:
            list_held = bool(getattr(locks, "list", False))
            delivery_held = bool(getattr(locks, "delivery", False))
            if list_held or delivery_held:
                in_lock_reads.append((list_held, delivery_held))
            return authority_snapshot()

        def post(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                 body: bytes = b"") -> new_item.ServerReply:
            if method == "POST":
                fields = cast(dict[str, object], json.loads(body))
                posts.append(fields["request_id"])
                if fail_retry and len(posts) == 2:
                    raise new_item.ServerUnavailable("The automatic retry could not connect.")
                if not fail_retry and len(posts) == 1:
                    fields["recipient_id"] = owner.id
                    body = json.dumps(fields).encode()
                if legacy_notice and len(posts) == 1:
                    _ = fields.pop("notice")
                    body = json.dumps(fields).encode()
                    session = "another-session"
                    scope = new_item.draft_scope(address, session, kind, words)
                    path, = scope.glob("*.draft")
                    legacy = new_item.draft_path(address, session, unit.id, kind, words, legacy=True)
                    _ = legacy.write_text("\n".join(path.read_text().splitlines()[:3]) + "\n", encoding="utf-8")
                    path.unlink()
            return exchange(address, method, target, body)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(for_you, "console_address", return_value=for_you.ConsoleAddress("127.0.0.1", self.port)),
              patch("platform.system", return_value="Linux"),
              patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}),
              patch.object(new_item, "exchange", post),
              patch.object(case.status, "locked", track_delivery_lock),
              patch.object(record_store.NumberedRecords, "locked", track_list_lock),
              patch.object(staff, "authority_snapshot", read_staff),
              new_item_notice_log(self.root, morty.id) as log, redirect_stdout(output), redirect_stderr(errors)):
            arguments = [kind, unit.name, words, "--session", "another-session"]
            # A manual retry needs both a lost reply and an unreadable receipt.
            saves = self.server.studio_cache.readers.saves
            with patch.object(review_submissions, "filed_list_submission", side_effect=OSError("Receipt unavailable.")):
                code = new_item.main(arguments)
            self.assertEqual(self.server.studio_cache.readers.saves, saves, "The command must name itself as an agent.")
            self.finish_new_item_posts()
            if fail_retry:
                self.assertEqual(code, new_item.Outcome.FAILED, errors.getvalue())
                self.assertEqual(output.getvalue(), "")
                self.assertIn("The automatic retry could not connect.", errors.getvalue())
                self.assertEqual(len(the_list.records(morty.id)), 1)
                self.assertEqual(len(read_new_item_notices(log)), 2)
                if change_mapping:
                    _ = conf.path("producer_map").write_text("", encoding="utf-8")
            else:
                self.assertEqual(code, new_item.Outcome.FAILED, errors.getvalue())
                self.assertEqual(output.getvalue(), "")
                self.assertIn("Pick a producer.", errors.getvalue())
                self.assertEqual(investigation.records(owner.id), [])
                self.assertEqual(investigation.records(producer.id), [])
                self.assertEqual(the_list.records(morty.id), [])
                self.assertEqual(read_new_item_notices(log), [])
            with redirect_stderr(StringIO()) as filed_errors:
                code = new_item.main(arguments)
                self.finish_new_item_posts()
            if fail_retry:
                self.assertEqual(posts, [posts[0]] * 3)
            else:
                refused, retried = posts
                self.assertNotEqual(refused, retried)
        self.assertEqual(code, new_item.Outcome.FILED, filed_errors.getvalue())
        self.assertNotIn("new_item:", filed_errors.getvalue())
        key, = [key for key, record in cache.get().records.items() if record.type == review_type]
        title = filed_words.splitlines()[0]
        self.assertEqual((cache.get().records[key].title, cache.get().records[key].owner), (title, producer.id))
        item, = the_list.records(morty.id, include_closed=True)
        notice, copy = read_new_item_notices(log)
        self.assertEqual(copy["rows"], [item.id])
        self.assertEqual(copy["address"], f"staff:{unit.id}")
        self.assertIn(words, copy["words"])
        self.assertNotIn("answer-question --item", copy["words"])
        self.assertEqual(notice["rows"], [item.id])
        self.assertEqual(notice["address"], f"staff:{producer.id}")
        self.assertIn(title, notice["words"])
        self.assertIn(f"{unit.name} is the assignee.", notice["words"])
        reference = f"List item {item.number}"
        label = kind.capitalize() if kind in (new_item.ItemType.ENHANCEMENT, new_item.ItemType.FEATURE) else kind.value
        expected = f"New {kind.value} {reference} from Review." if legacy_notice else f"New {label} {reference}."
        self.assertEqual(notice["words"].splitlines()[0], expected)
        # The notice of a filed item passes the producer's review hold at once.
        self.assertTrue(notice["urgent"])
        self.assertEqual(in_lock_reads, [(True, False)])
        producer_line = "" if fail_retry else f" Producer: bob (from {owner.name})."
        self.assertEqual(output.getvalue(),
                         f"{kind.capitalize()} → {unit.name}, a unit of {owner.name}.{producer_line} "
                         + f"List item {item.number}.\n")
        self.assertEqual((item.title, item.owner, item.producer, item.unit), (title, unit.id, producer.id, unit.name))
        if kind is new_item.ItemType.PROPOSAL:
            assert isinstance(item.report, list_records.ListReport)
            self.assertEqual(item.report.kind, list_records.ReportKind.PROPOSAL)
            self.assertEqual((item.reviews, item.report.words), ((key,), words))
        else:
            assert isinstance(item.report, list_records.ListReport)
            mockup = (f"\n\n{new_item_dialog.MOCKUP_FIRST}"
                      if kind in new_item.DESCRIPTION_KINDS else "")
            self.assertEqual((item.report.evidence_key, item.report.words), (key, words + mockup))
        return item

    def staged_legacy_question(self, request: new_item_dialog.NewItemRequest) -> review_submissions.SavedSubmission:
        with legacy_question_store():
            return review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())

    def check_studio_question_fallback_with_an_ordinary_report(
            self, route_state: Literal["valid", "unavailable", "skipped"]) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        if route_state != "valid":
            _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        if route_state == "skipped":
            with (redirect_stderr(StringIO()),
                  patch.object(case.status, "write_slots", side_effect=OSError("The notice claim stopped.")) as claim):
                review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                claim.assert_called_once()
        match route_state:
            case "valid":
                self.assertIsInstance(review_submissions.list_filing_route(saved), dict)
            case "unavailable":
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.ListFilingUnavailable)
            case "skipped":
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)

        # Hide the route to reproduce a move from before the Studio filing guard.
        _ = legacy_producer_fixture(keeper.id, "")
        backup = route.rename(route.with_suffix(".bak"))
        destination, = the_list.move_review_waits(case.root, staff.snapshot())
        _ = backup.rename(route)
        row, = the_list.records(destination.keeper, include_closed=True)
        self.assertEqual(row.number, destination.number)
        self.assertIsInstance(row.report, list_records.ListReport)
        self.assertIs(row.native_question, list_records.NoQuestionItem.ORDINARY)

        _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
        self.assertIsNone(record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot()))
        before = route.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
        self.assertIn(f"Cannot confirm the question source for L{destination.number}.", errors.getvalue())
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
        self.assertEqual(route.read_bytes(), before)
        self.assertEqual(the_list.records(destination.keeper, include_closed=True), [row])
        self.assertEqual(read_new_item_notices(log), [])
        self.assertFalse(reservation.exists())

    def check_studio_legacy_row_read_failure(self, failure: Literal["invalid row", "read error"]) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        review_key = review_items.submission_review_key(saved)
        number = the_list.add_review_item(keeper.id, "Choose a layout", item_type=list_records.ItemType.QUESTION, owner=owner.id, producer=owner.id, unit="",
            words=saved.words, evidence=review_page.PAGE_PATH + "#" + urlencode({"jump": review_key}),
            review_key=review_key, source="nate via New item", reservation=self.root / "legacy-number")
        identity = f"L{number}"
        folder = list_records.folder(keeper.id)
        row = folder / f"{identity}.md"
        before = row.read_bytes()
        counter = (folder / ".next-number").read_bytes()
        original_route = route.read_bytes()
        original_question = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        if failure == "invalid row":
            _ = row.write_bytes(b"Invalid List row.\n")
        failing_read = (patch.object(list_records, "load", side_effect=PermissionError("The row read failed."))
                        if failure == "read error" else nullcontext())
        with (new_item_notice_log(self.root, keeper.id) as log,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with failing_read, redirect_stderr(StringIO()) as errors:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("Incomplete List destination check", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), original_route)
            self.assertEqual(saved.path.read_bytes(), original_question)
            self.assertEqual((folder / ".next-number").read_bytes(), counter)
            self.assertEqual(list(folder.glob("L*.md")), [row])
            self.assertFalse(reservation.exists())
            self.assertEqual(read_new_item_notices(log), [])
            self.assertEqual(row.read_bytes(), b"Invalid List row.\n" if failure == "invalid row" else before)
            _ = row.write_bytes(before)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        item, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(item.id, identity)
        self.assertEqual(item.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [identity])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def check_studio_reserved_row_recovery(self, failure: Literal["broken symlink", "absent row"]) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        before = route.read_bytes()
        original = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with patch.object(the_list, "_save", side_effect=OSError("The row write stopped.")):
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            destination = the_list.review_reservation(reservation)
            assert isinstance(destination, list_destination.ListDestination)
            number = destination.number
            folder = list_records.folder(keeper.id)
            counter = (folder / ".next-number").read_bytes()
            row = folder / f"L{number}.md"
            self.assertEqual(list(folder.glob("L*.md")), [])
            if failure == "broken symlink":
                target = self.root / "missing-list-row.md"
                row.symlink_to(target)
                _ = errors.truncate(0)
                _ = errors.seek(0)
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                claim.assert_not_called()
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn("Incomplete List destination check", errors.getvalue())
                self.assertEqual(row.readlink(), target)
                self.assertFalse(target.exists())
                row.unlink()
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), before)
            self.assertEqual(saved.path.read_bytes(), original)
            self.assertEqual((folder / ".next-number").read_bytes(), counter)
            self.assertEqual(the_list.review_reservation(reservation), destination)
            self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        item, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(item.number, number)
        self.assertEqual(item.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [item.id])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def check_studio_question_route_recovery(self, *, save_fallback: bool) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.ListFilingUnavailable)
        pending, = review_submissions.pending_initial_deliveries(case.root)
        before = saved.path.read_bytes()
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()),
              patch.object(restarted, "write_slots", side_effect=OSError("The notice claim stopped.")) as claim):
            if save_fallback:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                claim.assert_called_once()
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)
                self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
                self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
                claim.reset_mock()
            _ = legacy_producer_fixture(keeper.id, "")
            members = staff.snapshot()
            self.assertTrue(review_items.can_move_wait(review_items.submission_item(saved, members)))
            self.assertEqual(the_list.move_review_waits(case.root, members), [])
            self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
            self.assertEqual(saved.path.read_bytes(), before)
            self.assertFalse(reservation.exists())
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_called_once()
            self.assertEqual(read_new_item_notices(log), [])
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])

        row, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(the_list.review_reservation(reservation), list_destination.ListDestination(keeper.id, row.number))
        self.assertEqual(row.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertIs(row.state, list_records.ItemState.WORKING)
        self.assertEqual(saved.path.read_bytes(), before)
        with new_item_notice_log(self.root, keeper.id) as log:
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [row.id])
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [row])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def check_list_notice_recovery(self, *, stop_before_row: bool, retire_producer: bool = False,
                                   authority_unavailable: bool = False, answered_marker: bool = False) -> None:
        case = self.review_fixture()
        morty = fixture_member("producer", name="morty")
        owner = fixture_member("producer", name="list-producer") if retire_producer else morty
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        body = self.new_item_body(request)
        stop = (patch.object(the_list, "_save", side_effect=OSError("The List write stopped.")) if stop_before_row
                else patch.object(case.status, "write_slots", side_effect=OSError("The notice claim stopped.")))
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, morty.id) as log, redirect_stderr(StringIO()) as errors):
            if retire_producer:
                # Keep coverage for a filing staged before investigations moved to List reports.
                _ = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
            with stop:
                response = self.failed_new_item(body) if stop_before_row else self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 503 if stop_before_row else 200, response.body)
            before = the_list.records(morty.id, include_closed=True)
            if not stop_before_row:
                self.assertEqual(json.loads(response.body)["list_number"], before[0].number)
            self.assertEqual(len(before), 0 if stop_before_row else 1)
            self.assertEqual(read_new_item_notices(log), [])
            original, = investigation.records(owner.id)
            expected_records = [original]
            assert isinstance(original.submission, new_item_dialog.ReviewSubmission)
            pending_request_id = original.submission.request_id
            if retire_producer:
                _ = legacy_producer_fixture(owner.id, "claude:sonnet:high")

            restarted = change_page.DeliveryStatus(case.root)
            change_page.recover_pending(restarted)
            answered_rows: list[list_records.ListItem] = []
            if answered_marker:
                waiting = case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id)
                answered = review_submissions.submit(waiting, initial_delivery=review_submissions.InitialDelivery())
                self.assertTrue(review_submissions.answer(answered.key, "The check passed.", answered.owner))
                answered_rows = the_list.records(morty.id, include_closed=True)
                answered_row, = answered_rows
                self.assertEqual(answered_row.number, 2)
                exchange, = answered_row.filed_exchanges
                assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
                self.assertEqual(exchange.answer.text, "The check passed.")
                expected_records = investigation.records(owner.id)
                self.assertEqual(len(expected_records), 2)
                pending = {item.address.request_id for item in review_submissions.pending_initial_deliveries(case.root)}
                self.assertEqual(pending, {answered.request_id, pending_request_id})
            if authority_unavailable or answered_marker:
                failure = staff.StaffUnreadable("The staff authority is unavailable.")
                snapshot = staff.supplied_snapshot(staff.snapshot()) if authority_unavailable else nullcontext()
                with (snapshot, patch.object(staff, "authority_snapshot", side_effect=failure) as read_staff,
                      patch.object(restarted, "locked", wraps=restarted.locked) as delivery_lock):
                    review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                read_staff.assert_called_once_with()
                # The failed marker takes no claim. The check of its alert reads the state one time.
                self.assertEqual(delivery_lock.call_count, int(answered_marker) + 1)
                self.assertIn(str(failure), errors.getvalue())
                self.assertEqual([item.address.request_id for item in
                                  review_submissions.pending_initial_deliveries(case.root)], [pending_request_id])
                self.assertEqual(the_list.records(morty.id, include_closed=True), answered_rows)
                self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            rows = the_list.records(morty.id, include_closed=True)
            report_rows = rows
            if answered_marker:
                self.assertEqual(rows[1:], answered_rows)
                report_rows = rows[:1]
            notice, = read_new_item_notices(log)
            self.assertEqual(notice["rows"], [row.id for row in rows])
            self.assertIn(request.words, notice["words"])
            if stop_before_row:
                self.assertIn(self.repeat_new_item(body).status, (200, 409))
                self.assertEqual(the_list.records(morty.id, include_closed=True), rows)
                self.assertEqual(read_new_item_notices(log), [notice])

            if retire_producer:
                _ = legacy_producer_fixture(owner.id, "")
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
        self.assertEqual(the_list.records(morty.id, include_closed=True), rows)
        self.assertEqual(read_new_item_notices(log), [notice])
        receipt = cast(dict[str, object], json.loads(retry.body))
        if retire_producer:
            self.assertEqual(rows, [])
            self.assertEqual(investigation.records(owner.id), expected_records)
            self.assertEqual(receipt["id"], original.id)
            self.assertNotIn("list_number", receipt)
            self.assertEqual(errors.getvalue().count(f"{owner.name}: retired producer."), 1)
            return
        row, = report_rows
        if before:
            self.assertEqual(row, before[0])
        else:
            self.assertEqual(row.number, 1)
        destination = list_destination.ListDestination(morty.id, row.number)
        self.assertEqual(investigation.records(owner.id), [
            replace(record, list_destination=destination) if record.id == original.id else record
            for record in expected_records
        ])
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual((receipt["list_number"], receipt["key"]), (row.number, row.report.evidence_key))

    def check_reply_from_another_machine(self, kind: new_item_dialog.SubmissionKind) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        mac = "Nates-MacBook-Pro-2023"
        natedev = case.fixture.temporary / "natedev"
        remote_path = natedev / "production.md"
        remote_owner = replace(owner, doc=staff.LiveDoc("natedev", remote_path))
        members = staff.local_snapshot()
        _ = staff.record_path().write_text(replace(members, rows=(remote_owner,)).encode())
        keeper = self.map_list_recipient(owner.id)
        config = conf.path("console")
        _ = write_config_fixture(conf.path("machines"))
        _ = write_config_fixture(config, f"page.review.owner={owner.id}\npage.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(kind, owner.id), page="review", request_id="r2-" + uuid4().hex)
        body = json.dumps({**asdict(request), "token": self.server.new_item_token}).encode()
        delivered = threading.Event()

        def note_delivery(_recipient: staff.StaffId, _sender: str, _words: str, **_options: str) -> None:
            delivered.set()

        self.assertFalse(remote_path.exists())
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(review_submissions, "local_machine", return_value=mac),
              patch.object(record_store, "local_machine", return_value=mac),
              patch.object(remote, "local_machine", return_value=mac),
              # With no List item the message has the full key command, as each old message does.
              patch.object(review_submissions, "list_reply", return_value=None),
              patch.object(change_page, "send_to_staff", side_effect=note_delivery) as deliver):
            options = self.new_item_http(query="?page=review")
            self.assertEqual(options.status, 200, options.body)
            self.assertEqual(json.loads(options.body)["recipients"],
                             [{"id": owner.id, "name": owner.name, "proposal": False},
                              {"id": keeper.id, "name": keeper.name, "proposal": True}])
            _ = cache.create_submission(request)
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            item = cache.get().records[saved["key"]]
            self.assertEqual((item.owner, item.state), (owner.id, review_items.ReviewState.WAITING))
            if kind != new_item_dialog.SubmissionKind.QUESTION:
                self.assertNotIn(saved["key"], {entry["key"] for entry in cache.get().entries})
            path = review_items.source_path(item)
            self.assertTrue(path.is_relative_to(record_store.state_root()))
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            deliver.assert_called_once()
            message = cast(str, deliver.call_args.args[2])
        command = next(line for line in message.splitlines() if " answer-question " in line)
        arguments = shlex.split(command)[2:]
        self.assertEqual(arguments[arguments.index("--machine") + 1], mac)
        words = "The owner's reply includes 'quotes'.\nThe second line reached Review."
        arguments[-1] = words
        # An old message still has a reply code.
        arguments[1:1] = ["--question", "old-reply-code"]
        sender_environment = {key: os.environ[key] for key in ("REVIEW_LINKS_ROOT", "SHOWRUNNER_STATE_DIR")}

        def on_mac(ssh: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(ssh[:4], ["ssh", "-o", "BatchMode=yes", "mac"])
            command = shlex.split(ssh[4])
            start = command.index("answer-question")
            forwarded = command[start:command.index(")")]
            self.assertNotIn("--machine", forwarded)
            self.assertNotIn("old-reply-code", forwarded)
            caller = dict(word.split("=", 1) for word in command[1:start - 2])
            output = StringIO()
            with (patch.dict(os.environ, sender_environment | caller), patch.object(remote, "local_machine", return_value=mac),
                  patch.object(reply_tokens, "path", return_value=case.root / "absent-reply-token.key"),
                  patch.object(record_store, "local_machine", return_value=mac), redirect_stdout(output)):
                status = change_page.main(forwarded)
            # SSH to the Mac ends with 0 for each command.
            return subprocess.CompletedProcess(ssh, 0, output.getvalue() + f"\nrc={status}\n", "")

        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(natedev / "review"),
                                    "SHOWRUNNER_STATE_DIR": str(natedev / "state"),
                                    "CODEX_THREAD_ID": owner.current_session}),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "this_machine", return_value="natedev"),
              patch.object(subprocess, "run", side_effect=on_mac) as transport, redirect_stdout(StringIO())):
            self.assertEqual(change_page.main(arguments), 0)
            transport.assert_called_once()
            self.assertEqual(update_registration.question_records_for_owner(owner.id, strict=True), [])
            self.assertEqual(investigation.records(owner.id), [])

        with (patch.object(record_store, "local_machine", return_value=mac),
              patch.object(self.server, "review_cache", cache)):
            rebuilt = review_page.build_snapshot(case.root)
            answered = rebuilt.records[saved["key"]]
            self.assertEqual(review_items.source_path(answered), path)
            self.assertEqual(answered.state, review_items.ReviewState.OPEN)
            if kind != new_item_dialog.SubmissionKind.QUESTION:
                self.assertNotIn(saved["key"], {entry["key"] for entry in rebuilt.entries})
            self.assertIn("Answer: " + words, [event.words for event in answered.log])
            with patch.object(cache, "get", return_value=rebuilt):
                card = self.request(review_page.PAGE_PATH + "?" + urlencode({"body": saved["key"]}))
            if kind in (new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.INVESTIGATION):
                self.assertNotIn(answered.key, {entry["key"] for entry in rebuilt.entries})
                handoff = answered.exchange_handoff
                assert isinstance(handoff, review_items.FiledReviewExchange)
                self.assertEqual((card.status, card.headers.get("location")),
                                 (303, review_page.report_url(handoff.destination)))
                row = list_records.load(handoff.destination.keeper, f"L{handoff.destination.number}")
                if kind == new_item_dialog.SubmissionKind.QUESTION:
                    assert row.conversation is not None
                    self.assertEqual([reply.words for reply in row.conversation.replies().values()], [words])
                else:
                    self.assertEqual([exchange.answer.text for exchange in row.filed_exchanges
                                      if isinstance(exchange.answer, list_exchange.ExchangeAnswer)], [words])
            else:
                self.assertEqual(card.status, 200)
                self.assertIn(b"The second line reached Review.", card.body)

    def page_bug_fixture(self, *, screenshot: bool = False, legacy_owner: bool = False
                         ) -> tuple[Path, review_page.ReviewSnapshotCache, new_item_dialog.NewItemRequest]:
        case = self.review_fixture()
        owner = case.ready_submission_recipient() if legacy_owner else fixture_member("producer", name="capture-producer")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        _ = self.enterContext(patch.object(review_submissions, "this_machine", return_value="natedev"))
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id),
                          page="review", request_id="r2-" + uuid4().hex,
                          evidence=new_item_dialog.PageDataEvidence("Review", (("Item", "State"),)),
                          page_state=new_item_dialog.BugPageState(
                              f"http://127.0.0.1:{self.port}/console/review.html#owner=builds",
                              new_item_dialog.PageViewport(1280, 800, True), 1.5, (), (), "Owner builds", screenshot))
        return case.root / "page-states", cache, request

    def assert_studio_receipt_opens_item(self, browser: Chrome, url: str, key: str) -> None:
        browser.navigate("about:blank")
        browser.navigate(f"http://127.0.0.1:{self.port}{url}")
        result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const key=__ITEM__;
 const open=()=>{
  const studio=document.querySelector('iframe[data-console-page="studio"]')?.contentWindow || window;
  const row=studio.document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  return row && studio.recordIsOpen?.(row) && !row.hidden && studio.recordDetails(row).querySelector('.list-panel');
 };
 for (let count=0; count<300 && !open(); count++)
  await new Promise(resolve=>requestAnimationFrame(resolve));
 if (!open()) throw new Error('The receipt did not open '+key);
})();
""".replace("__ITEM__", json.dumps(key))}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)

    def start_page_capture(self, place: str = review_page.PAGE_PATH, width: int = 876, height: int = 640,
                           *, document: str = FIXTURE_DOCUMENT) -> str:
        request = new_item_dialog.PageCaptureRequest(place, width, height, True)
        body = json.dumps({"token": self.server.new_item_token, "page_capture": capture_fields(request, document)}).encode()
        reply = self.new_item_http(body)
        self.assertEqual(reply.status, 202, reply.body)
        return new_item_dialog.read_capture_key(cast(dict[str, object], json.loads(reply.body))["capture_key"])

    def page_capture_preview(self, key: str, *, token: str | None = None) -> HttpReply:
        headers = {"X-Review-Token": self.server.new_item_token if token is None else token}
        return self.new_item_http(query="?" + urlencode({"capture_key": key}), headers=headers)

    def check_legacy_browser_delivery_resume(self, *, local_staff_unreadable: bool = False,
                                             pending: bool = False) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True, legacy_owner=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        screenshot = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        filed = cache.create_submission(request, screenshot=screenshot)
        receipt = review_submissions.image_folder(filed.saved).parent / "receipt.json"
        receipt_fields = cast(dict[str, object], json.loads(receipt.read_bytes()))
        self.assertNotIn("browser_token_digest", receipt_fields)
        pending_file = receipt.with_name("pending.json")
        if pending:
            _ = receipt.rename(pending_file)
        server = self.server
        capture_key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
        fields = {**asdict(request), "token": server.new_item_token, "capture_key": capture_key}
        restarted_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
        members = staff.snapshot()
        with (patch.object(server, "new_item_token", secrets.token_urlsafe()),
              patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")),
              patch.object(server, "review_cache", restarted_cache),
              patch.object(change_page, "send_to_staff") as deliver, ExitStack() as faults):
            if local_staff_unreadable:
                _ = faults.enter_context(patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable(
                    "The local staff record is unreadable.")))
                _ = faults.enter_context(patch.object(staff, "authority_snapshot", return_value=members))
            reply = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(reply.status, 409, reply.body)
            saved = cast(dict[str, str], json.loads(reply.body))
            self.assertEqual((saved["code"], saved["id"], saved["key"]), ("already_filed", filed.saved.id, filed.key))
            deliver.assert_called_once()
        self.assertEqual(json.loads(receipt.read_bytes()), receipt_fields)
        self.assertFalse(pending_file.exists())
        self.assertEqual(list(restarted_cache.get().records), [filed.key])
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def scheduled_notice_fixture(self) -> tuple[bytes, staff.StaffId, staff.StaffId, Path]:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, case.fixture.showrunner_id)
        _ = write_config_fixture(conf.path("review_links"),
                                 "unrouted_alert_recipient=unrouted-alerts\n")
        draft = "s1-" + uuid4().hex
        body = json.dumps({"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                           "page_recipient": "producer", "request_id": draft, "recipient_id": producer.id,
                           "assignee_id": case.fixture.unit.id,
                           "words": "Check the Scheduled item. Start 2099-11-30T09:00Z."}).encode()
        return body, producer.id, case.fixture.showrunner_id, self.submission_draft_folder(draft) / "receipt.json"

    def request(self, path: str, *, method: str = "GET", headers: Mapping[str, str] | None = None) -> HttpReply:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.putrequest(method, path, skip_accept_encoding=True)
            for name, value in (headers or {}).items():
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            received = {name.lower(): value for name, value in response.getheaders()}
            return HttpReply(response.status, received.get("content-type", ""), response.read(), received)
        finally:
            connection.close()

    def studio_detail(self, keeper: staff.StaffId, item: list_records.ListItem) -> HttpReply:
        query = urlencode({"item": f"{keeper}/{item.id}", "detail": "1"})
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            detail = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(detail.status, 200, detail.body)
        self.assertTrue(detail.body.endswith(list_page.STUDIO_DETAIL_END.encode()), detail.body[-100:])
        return detail

    def studio_mark_read_fields(self, keeper: staff.StaffId, item: list_records.ListItem) -> dict[str, str]:
        detail = self.studio_detail(keeper, item)
        panel = re.search(r'<form method="post" data-feedback-form\b[^>]*>(.*?)</form>', detail.body.decode(), re.S)
        assert panel is not None
        self.assertIn('value="read">Mark read</button>', panel[1])
        fields = {field[1]: html.unescape(field[2]) for field in re.finditer(
            r'<input type="hidden" name="(keeper|id|request|token|change_read)" value="([^"]+)">', panel[1])}
        self.assertIn("change_read", fields)
        return fields

    def put_legacy_reply_proof_in_note(self, saved: review_submissions.SavedSubmission
                                      ) -> tuple[reply_tokens.ReplyTokenProof, str, bytes]:
        proof = review_submissions.current_reply_proof(saved.key)
        token = saved.reply_token
        reply_proofs.path_for(saved.details.proof_identity(saved.id)).unlink()
        clean = saved.path.read_bytes()
        marker = '"images": []'
        legacy = ', ' + json.dumps({"reply_token_sha256": proof.sha256, "reply_token_nonce": proof.nonce})[1:-1]
        if saved.kind in (new_item_dialog.SubmissionKind.INVESTIGATION, new_item_dialog.SubmissionKind.BUG):
            marker = json.dumps(marker)[1:-1]
            legacy = json.dumps(legacy)[1:-1]
        self.assertTrue(marker.encode() in clean)
        _ = saved.path.write_bytes(clean.replace(marker.encode(), (marker + legacy).encode(), 1))
        return proof, token, clean

    def check_vanished_proof_source(self, source: Path, stage: str) -> None:
        scanned = record_store._review_scan_entries  # pyright: ignore[reportPrivateUsage]
        header = review_submissions._proof_move_header  # pyright: ignore[reportPrivateUsage]
        read_note = record_store.read_note_for_proof_move

        def scan(folder: Path) -> tuple[os.DirEntry[str], ...]:
            entries = scanned(folder)
            if stage == "enumeration" and folder == source.parent:
                self.assertTrue(any(entry.name == source.name for entry in entries))
                source.unlink()
                vanished = Mock(is_file=Mock(side_effect=FileNotFoundError()))
                vanished.name = source.name
                return tuple(cast(os.DirEntry[str], vanished) if entry.name == source.name else entry for entry in entries)
            return entries

        def read_header(path: Path) -> Issue:
            if stage == "header" and path == source:
                source.unlink()
            return header(path)

        def read_under_lock(path: Path) -> str | record_store.VanishedReviewNote:
            if stage == "locked reread" and path == source:
                source.unlink()
            return read_note(path)

        # Without the fact, the server moves the proofs before it binds its socket.
        review_submissions.proof_move_fact_path().unlink(missing_ok=True)
        with (patch.object(record_store, "_review_scan_entries", side_effect=scan),
              patch.object(review_submissions, "_proof_move_header", side_effect=read_header),
              patch.object(record_store, "read_note_for_proof_move", side_effect=read_under_lock),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
            self.assertGreater(server.server_port, 0)

    def approve_proposal_with_source_failure(self, case: ReviewPageFixture, condition: str) -> None:
        proposal, _ = case.decisions()
        path = case.fixture.temporary/'unrelated.md'
        if condition == 'prerequisite':
            selected = Path(proposal.removeprefix('proposal/'))
            path = selected.with_name('P2.md')
            original = selected.read_text()
            _ = path.write_text(original.replace('proposal_id: P1', 'proposal_id: P2'))
            _ = selected.write_text(original.replace('proposal_id: P1', 'proposal_id: P1\ndepends_on: [P2]'))
        else:
            _ = fixture_member('showrunner', name='unrelated', doc=staff.LiveDoc(local_machine(), path))
            if condition == 'unreadable':
                _ = path.write_text('# Unrelated production')
        open_text = cast(Callable[..., TextIO], Path.open)

        def read(source: Path, *args: str, **kwargs: str) -> TextIO:
            if source == path and condition != 'missing':
                raise PermissionError('The fixture source is unreadable.')
            return open_text(source, *args, **kwargs)

        with patch.object(Path, 'open', read):
            cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
            with patch.object(self.server, 'review_cache', cache), patch.object(
                    self.server, 'delivery_status', case.status), patch.object(change_page, 'deliver'):
                status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), proposal, 'approve'))
                self.assertEqual(status, 200, body)
                self.assertNotIn(proposal, cache.get().records)

    def review_save_fault_fixture(self) -> tuple[staff.StaffRow, ReviewPageFixture, review_page.ReviewSnapshotCache]:
        case = self.review_fixture(changes=2)
        holder = fixture_member('producer', name='save-holder')
        _ = staff.move_duty(staff.Duty.SAVE_FAULTS, holder.id)
        _ = write_config_fixture(conf.path('accounts'))
        self.save_alerts.clear()

        def capture_alert(message: str, _key: str) -> str:
            self.save_alerts.append(message)
            return "sent to save-holder"

        _ = self.enterContext(patch.object(review_save_bug, "_time", return_value="7:30 AM"))

        _ = self.enterContext(patch.object(review_save_bug, '_send', side_effect=capture_alert))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = self.enterContext(patch.object(self.server, 'review_cache', cache))
        _ = self.enterContext(patch.object(self.server, 'delivery_status', case.status))
        return holder, case, cache

    def review_save_report(self, form: str, attempt: str, reason: str, *, retry_alert: bool = True,
                           referral: str = "") -> tuple[int, dict[str, object]]:
        """Repeat the browser report while the alert sender finishes. Return pending saves immediately."""
        fields = review_page.review_fields(form)
        report = urlencode({**{field: fields[field][0] for field in ('row', 'token', 'feedback')},
                            'reason': reason, 'failure_attempt': attempt})
        origin = f'http://127.0.0.1:{self.port}'
        headers = {'Referer': origin + referral} if referral else None
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while True:
            status, body = self.post(review_page.SAVE_FAILURE_PATH, report, origin=origin, headers=headers)
            result = cast(dict[str, object], json.loads(body))
            if not retry_alert or status != 200 or result.get('alert_pending') is not True:
                return status, result
            self.assertLess(time.monotonic(), deadline, f'Alert for save {attempt} stayed pending.')

    def assert_save_fault(self, report: Mapping[str, object]) -> None:
        self.assertEqual(report['save_fault'], 'Save failed at 7:30 AM; sent to save-holder')
        self.assertIs(report['alert_pending'], False)
        self.assertNotIn('bug', report)

    def check_review_save_with_lost_completion(self, *, held: bool) -> None:
        _, case, cache = self.review_save_fault_fixture()
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'Keep these saved words.')
        respaced = case.card_body(cache.get(), key, 'works', ' Keep  these\nsaved words. ')
        wordless = case.card_body(cache.get(), key, 'works', '')
        attempt, unsaved, silent = secrets.token_hex(16), secrets.token_hex(16), secrets.token_hex(16)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        attempts = self.server.review_attempts
        write_atomic = atomic_file.write_text_atomic

        def fail_completion(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if attempts.folder in path.parents and '"outcome"' in text:
                raise OSError('The completed receipt cannot be written.')
            write_atomic(path, text, new_file_mode=new_file_mode)

        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        saved: dict[str, object] = {'outcome': 'saved', 'words_saved': True}
        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_completion),
              patch.object(change_page, 'send_to_staff')):
            if held:
                saved['hold'] = hold_id = cast(str, self.held_http(
                    'POST', review_page.PAGE_PATH, form.encode(), headers=headers)[2]['hold'])
                self.assertTrue(self.server.send_holds.send_now(hold_id))
                self.assertEqual(self.held_result(f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
            else:
                self.assertEqual(self.post(review_page.PAGE_PATH, form,
                                           headers={review_page.SAVE_ATTEMPT_HEADER: attempt})[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertNotIn(key, cache.get().records)
        reopened = serve.ReviewSaveAttempts(attempts.folder)
        _ = reopened.start_save(unsaved)
        _ = reopened.start_save(silent)
        # The save of the words is in the log after this start.
        earlier = time.time() - 60
        os.utime(attempts.folder / silent[:2] / f'{silent}.json', (earlier, earlier))
        with patch.object(self.server, 'review_attempts', reopened):
            self.assertEqual(self.review_save_report(respaced, attempt, 'The connection dropped.'), (200, saved))
            self.assertEqual(self.review_save_report(wordless, silent, 'The connection dropped.'),
                             (202, {'outcome': 'pending'}))
            unsent = case.card_body(cache.get(), 'page-owner/C2', 'works', 'These words are not saved.')
            self.assertEqual(self.review_save_report(unsent, unsaved, 'The connection dropped.'),
                             (202, {'outcome': 'pending'}))
        restarted = serve.ReviewSaveAttempts(attempts.folder)
        with patch.object(self.server, 'review_attempts', restarted):
            self.assertIsInstance(restarted.outcome(attempt, self.server.delivery_status), serve.SavedReviewAttempt)
        self.assertEqual(self.save_alerts, [])

    def answered_review_submission(self, case: ReviewPageFixture, cache: review_page.ReviewSnapshotCache,
                                   *, recipient: staff.StaffRow | None = None
                                   ) -> tuple[str, staff.StaffRow, review_page.ReviewSnapshot]:
        owner = recipient or fixture_member('producer', name='item-producer')
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        with capture_sender('send_to_staff'):
            with legacy_question_store():
                created = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent['key']
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply_key = new_item_dialog.submission_key(kind, owner.id, sent['id'], request.request_id)
        # Exercise the Review response before a List migration.
        with patch.object(answer_sources, 'file_saved_submission'):
            self.assertTrue(review_submissions.answer(reply_key, 'Use the wide layout.', owner.id))
        snapshot, _ = cache.publish_record(cache.get(), key)
        return key, owner, snapshot

    @contextmanager
    def lose_first_staff_delivery_reply(self, identity: staff.StaffId) -> Generator[list[str]]:
        """Keep transport acceptance in the private staff record and lose its first reply."""
        _ = write_config_fixture(conf.path("staff"))
        _ = write_config_fixture(conf.path("machines"))
        calls: list[str] = []
        accepted: list[str] = []

        def wire(recipient: str, _sender: str, _message: str, *options: str) -> tuple[change_page.ConsoleWordsOutcome, str]:
            self.assertEqual(recipient, f"staff:{identity}")
            delivery = options[options.index("--delivery-id") + 1]
            self.assertEqual(delivery, options[options.index("--key") + 1])
            calls.append(delivery)
            if staff.delivery_recorded(identity, delivery):
                return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(
                    "skipped", "the earlier copy has durable acceptance", "")), ""
            owner = staff.resolve_owner(staff.authority_snapshot(), identity)
            assert isinstance(owner, staff.StaffOwner)
            reservation = staff.reserve_delivery(owner, delivery)
            assert isinstance(reservation, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(reservation))
            self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
            self.assertTrue(staff.confirm_delivery(reservation))
            accepted.append(delivery)
            return send_result.UnconfirmedSendOutcome(), "Fixture lost the reply."

        with patch.object(unrouted_alert, "message_outcome", side_effect=wire), capture_sender("send_message"):
            yield calls
        self.assertEqual(accepted, calls[:1])

    @contextmanager
    def lost_completed_receipts(self) -> Generator[None]:
        """Refuse each write of a completed delivery receipt, and require one such write."""
        folder, write_atomic = self.server.review_attempts.folder, atomic_file.write_text_atomic
        refused: list[str] = []

        def write(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
            if folder in path.parents and '"saved"' in words and 'delivery_running' not in words:
                refused.append(words)
                raise OSError('The completed receipt cannot be written.')
            write_atomic(path, words, new_file_mode=new_file_mode)

        with patch.object(atomic_file, 'write_text_atomic', side_effect=write):
            yield
        self.assertTrue(refused)

    def check_saved_delivery_with_lost_completion(self, outcome: str, *, delivered: bool) -> None:
        _, case, cache = self.review_save_fault_fixture()
        key, snapshot = 'page-owner/C1', cache.get()
        if outcome == 'question':
            key, _, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, outcome, 'Keep these sent words.')
        attempt = secrets.token_hex(16)
        folder = self.server.review_attempts.folder
        send = Mock(return_value='sent') if delivered else Mock(side_effect=OSError('The owner is offline.'))
        result = question_outcome() if delivered else question_outcome("refused", "The owner is offline.")
        with (self.lost_completed_receipts(), patch.object(change_page, 'send_to_staff', send),
              patch.object(change_page, 'send_question', return_value=result)):
            self.assertEqual(self.post(review_page.PAGE_PATH, form,
                                       headers={review_page.SAVE_ATTEMPT_HEADER: attempt})[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(len(self.save_alerts), 0 if delivered else 1)
        for _ in range(2):
            reopened = serve.ReviewSaveAttempts(folder)
            with patch.object(self.server, 'review_attempts', reopened):
                status, report = self.review_save_report(form, attempt, 'The save reply was lost.')
            self.assertEqual(status, 200)
            self.assertEqual((report['outcome'], report['words_saved'], 'retry_delivery' in report), ('saved', True, False))
            self.assertEqual(report.get('send_failure'), None if delivered else 'Delivery failed: The owner is offline.')
        self.assertEqual(len(self.save_alerts), 0 if delivered else 1)

    def check_response_delivery_with_lost_receipt(self, *, preparation_fails: bool) -> None:
        _, case, cache = self.review_save_fault_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        attempt = secrets.token_hex(16)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        headers = {send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt}
        folder = self.server.review_attempts.folder
        write_atomic = atomic_file.write_text_atomic
        failed_writes: list[str] = []

        def fail_after_native_save(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
            if folder in path.parents:
                raw = cast(object, json.loads(words))
                if (isinstance(raw, dict) and cast(dict[str, object], raw).get('outcome') == 'saved'
                        and (preparation_fails or 'delivery_running' not in raw)):
                    failed_writes.append(words)
                    raise OSError('The Review outcome cannot be written.')
            write_atomic(path, words, new_file_mode=new_file_mode)

        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response

        def lose_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                       hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.PAGE_PATH and status == 200:
                active.close_connection = True
            else:
                respond(active, status, fields, hold=hold)

        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_after_native_save),
              patch.object(change_page, 'send_to_staff', return_value='sent') as send,
              patch.object(handler, 'json_response', lose_reply)):
            with self.assertRaises(RemoteDisconnected):
                _ = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(len(failed_writes), 2 if preparation_fails else 1)
        send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=ANY)
        self.assertNotIn(key, cache.get().records)
        for _ in range(2):
            reopened = serve.ReviewSaveAttempts(folder)
            with patch.object(self.server, 'review_attempts', reopened):
                self.assertEqual(self.review_save_report(form, attempt, 'The save reply was lost.'),
                                 (200, {'outcome': 'saved', 'words_saved': True}))
        self.assertEqual(self.save_alerts, [])

    def assert_pending_response(self, reply: dict[str, object]) -> None:
        self.assertIs(reply.get("words_saved"), True, reply)
        self.assertIs(reply.get("delivery_pending"), True)
        self.assertIs(reply.get("detail_closed"), True)
        self.assertTrue({"send_failure", "retry_delivery", "save_fault"}.isdisjoint(reply))

    def release_pending_response(self, hold_id: str) -> None:
        holds = self.server.send_holds
        scheduled = threading.Event()
        start = holds._start_timer  # pyright: ignore[reportPrivateUsage]

        def schedule(key: str, seconds: float) -> None:
            start(key, seconds)
            if key == hold_id:
                scheduled.set()

        with patch.object(holds, "_start_timer", side_effect=schedule):
            self.assertTrue(holds.send_now(hold_id))
            self.assertTrue(scheduled.wait(TEST_HANG_GUARD_SECS))
        status, _, reply = self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold_id}",
                                          headers={send_hold.REQUEST_HEADER: hold_id})
        self.assertEqual(status, 202, reply)
        self.assert_pending_response(reply)

    def restart_response(self, hold_id: str) -> None:
        """Recover a Response from disk and let the hold timer send the message."""
        server = self.server
        self.assertTrue(server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=server.store_folder))
        server.review_attempts = serve.ReviewSaveAttempts(server.review_attempts.folder)
        server.send_holds = serve.StudioSendHolds(server.root / send_hold.HOLD_FOLDER,
            send_hold.replay_to(server.bound_address, self.port), attempts=server.review_attempts)
        server.send_holds.recover()
        self.assertIsInstance(server.send_holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
        self.assert_response_saved(hold_id)

    def finish_response(self, hold_id: str) -> None:
        holds = self.server.send_holds
        with holds._lock:  # pyright: ignore[reportPrivateUsage]
            self.assertTrue(holds._lock.wait_for(  # pyright: ignore[reportPrivateUsage]
                lambda: hold_id not in holds._releasing, TEST_HANG_GUARD_SECS))  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(holds.send_now(hold_id), holds.result(hold_id, wait=0))
        self.assert_response_saved(hold_id)

    def assert_response_saved(self, hold_id: str) -> None:
        status, _, reply = self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold_id}")
        self.assertEqual(status, 200, reply)
        self.assertIs(reply.get("words_saved"), True)
        self.assertFalse(reply.get("delivery_pending"))
        self.assertNotIn("send_failure", reply)
        self.assertTrue(self.review_posts.wait_until_none_run())

    def failed_delivery_on_one_hold(self) -> FailedHoldDelivery:
        morty, case, cache = self.review_save_fault_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        words = 'Thank you for the answer.\nKeep this line.'
        form = case.card_body(snapshot, key, 'read', words)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        attempts = [secrets.token_hex(16), secrets.token_hex(16)]
        hold_id = send_hold.new_hold_id()
        for attempt in attempts:
            headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                       send_hold.REQUEST_HEADER: hold_id, review_page.SAVE_ATTEMPT_HEADER: attempt}
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)[:2],
                             (202, 'held'))
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')) as send:
            self.release_pending_response(hold_id)
            self.assertTrue(self.review_posts.wait_until_none_run())
            original_key = next(cast(str, call.kwargs['key']) for call in send.call_args_list if call.args[0] == owner.id)
        return FailedHoldDelivery(morty, owner, form, words, attempts, hold_id, original_key)

    def filed_studio_team_question(self, *, changes: int = 0) -> tuple[ReviewPageFixture, str, list_page.ListRecord]:
        case = self.review_fixture(changes=changes)
        key = case.question()
        members = staff.snapshot()
        source = review_page.build_snapshot(case.root).records[key].source
        assert isinstance(source, review_items.QuestionSource)
        parts = update_registration.QuestionParts(
            ask="Which layout should the Review page use?",
            context="Both layouts fit the list. The wide layout gives each card more space.",
            items=[], choices=["Use the compact layout.", "Use the wide layout."],
            recommend="Use the wide layout so readers can see the controls.",
        )
        record = replace(source.record, item={**source.record.item, "parts": parts})
        update_registration.write_question_record(record)
        answer_sources.file_saved_question(record, members)
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item, = the_list.records(keeper.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        return case, key, list_page.ListRecord(keeper.id, item)

    def assert_studio_question_message(self, send: Mock, row: list_page.ListRecord, words: str) -> None:
        send.assert_called_once()
        recipient, sender, message = cast(tuple[str, str, str], send.call_args.args)
        self.assertEqual((recipient, sender), (row.item.owner, change_page.SENDER))
        self.assertIn(words, message)

    def assert_closed_studio_question(self, arguments: tuple[object, ...], row: list_page.ListRecord, words: str) -> None:
        """The owner gets the words of a question that closed before its delivery."""
        recipient, sender, message = cast(tuple[str, str, str], arguments)
        self.assertEqual((recipient, sender), (row.item.owner, change_page.SENDER))
        self.assertIn(words, message)
        self.assertIn("This question no longer accepts a reply.", message)
        self.assertNotIn("answer-question", message)

    def save_studio_question_for_recovery(self, case: ReviewPageFixture, key: str,
                                          row: list_page.ListRecord, action: Literal["question", "answer"],
                                          words: str) -> change_page.MessageDelivery:
        cache = self.server.review_cache
        data = cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        body = case.body(key, action, words) + "&" + urlencode({"revision": shown[1].decode()})
        delivery = cache.save(body, case.status).delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        return delivery

    def check_studio_ask_recovery(self, mode: Literal["open", "new-alert", "pending-alert"]) -> None:
        case, key, row = self.filed_studio_team_question()
        first_words = "Does the wide layout fit on a laptop?"
        current_words = "Does the compact layout fit on a phone?"

        first = self.save_studio_question_for_recovery(case, key, row, "question", first_words)
        assert isinstance(first.page, change_page.UserQuestionPage)
        first_id = first.page.saved.get("question_id", "")
        self.assertTrue(first_id)
        def send_first(_recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> change_page.DeliveryOutcome:
            self.assertIn(first_words, message)
            if mode == "open":
                return change_page.DeliveryUnconfirmed(held=True)
            if mode == "new-alert":
                record = update_registration.read_question_record(first.page.review_list)
                update_registration.write_question_record(replace(record, status="closed"))
            raise change_page.FinalSendFailure("The owner is offline.")

        with (patch.object(change_page, "send_to_staff", side_effect=send_first) as pending,
              patch.object(change_page, "studio_alert_targets", return_value=())):
            result = change_page.deliver_with_outcome(first, case.status)
            self.assertIsInstance(result, change_page.DeliveryUnconfirmed if mode == "open" else change_page.FailedDelivery)
        pending.assert_called_once()
        self.assertIn(first_id, cast(str, pending.call_args.args[2]).splitlines()[-1])
        with patch.object(change_page, "send_to_staff", return_value=None) as sent:
            current = first
            if mode != "new-alert":
                current = self.save_studio_question_for_recovery(case, key, row, "question", current_words)
                self.assertIsInstance(change_page.deliver_with_outcome(current, case.status), change_page.DeliveryConfirmed)
            if mode == "pending-alert":
                final = self.save_studio_question_for_recovery(case, key, row, "answer", "Use the wide layout.")
                self.assertIsInstance(change_page.deliver_with_outcome(final, case.status), change_page.DeliveryConfirmed)
                self.assertEqual(update_registration.read_question_record(first.page.review_list).status, "closed")
                self.assertEqual(case.status.slots(final.page, final.page.review_list.stem).earlier_questions[first_id],
                                 first_words)
            sent.reset_mock()
            restarted = change_page.DeliveryStatus(case.status.root)
            if mode == "new-alert":
                change_page.recover_question_answers(restarted)
                sent.assert_called_once()
                self.assert_closed_studio_question(sent.call_args.args, row, first_words)
                alert, = restarted.closeout_fields(first.page, first.row).get("pending_alerts", [])
                self.assertIn(first_words, alert["message"])
                self.assertIn("This question no longer accepts a reply.", alert["message"])
                self.assertNotIn("answer-question", alert["message"])
                return
            if mode == "pending-alert":
                team = fixture_member("showrunner", name="alert-team")
                with patch.object(change_page, "studio_alert_targets", return_value=(team.id,)):
                    change_page.recover_pending(restarted)
                alert_call, question_call = sent.call_args_list
                self.assert_closed_studio_question(question_call.args, row, first_words)
                self.assertEqual(alert_call.args[:2], (team.id, change_page.SENDER))
                self.assertEqual(alert_call.kwargs["purpose"], "alert")
                message = cast(str, alert_call.args[2])
                self.assertIn(first_words, message)
                self.assertIn("This question no longer accepts a reply.", message)
                self.assertNotIn("answer-question", message)
                return
            change_page.recover_question_answers(restarted)
            change_page.recover_question_answers(restarted)
        # The first Ask had no receipt, so recovery sends it again one time with the same key.
        sent.assert_called_once()
        self.assertEqual((sent.call_args.args[0], sent.call_args.kwargs), (pending.call_args.args[0], pending.call_args.kwargs))
        self.assertIn(first_words, cast(str, sent.call_args.args[2]))
        self.assertIn("A newer question superseded this question.", cast(str, sent.call_args.args[2]))
        self.assertEqual(cast(str, sent.call_args.args[2]).splitlines()[-1], cast(str, pending.call_args.args[2]).splitlines()[-1])
        command = cast(str, pending.call_args.args[2]).splitlines()[-1]
        arguments = shlex.split(command)[2:]
        answer = "Yes, it fits."
        arguments[arguments.index("--text") + 1] = answer
        source_row = current.page.review_list.stem
        latest = restarted.slots(current.page, source_row).question
        assert isinstance(latest, change_page.OpenQuestion)
        self.assertEqual(latest.text, current_words)
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(restarted.root)}):
            self.assertEqual(change_page.main(arguments), 0)

        self.assertEqual(restarted.slots(current.page, source_row).question, latest)
        self.assertEqual(command, cast(str, pending.call_args.args[2]).splitlines()[-1])
        first_id = arguments[arguments.index("--question") + 1]
        record = update_registration.read_question_record(first.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(first_id, first_words, answer)])
        stored = list_records.load(row.keeper, row.item.id)
        self.assertEqual([(exchange.question, exchange.answer.text) for exchange in stored.filed_exchanges
                          if isinstance(exchange.answer, list_exchange.ExchangeAnswer)], [(first_words, answer)])

    def check_studio_mark_read_restart(self, *, list_saved: bool) -> None:
        morty, _, _ = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        key = "submission/question/interrupted"
        now = the_list.now()
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", now, list_exchange.Nate.USER, morty.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", now, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            destination = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE,
                                                  owner=morty.id, members=staff.snapshot())
        keeper = destination.keeper
        item = list_records.load(keeper, f"L{destination.number}")
        address = self.studio_mark_read_fields(keeper, item)
        words = "I will use the wide layout."
        body = urlencode({**address, "action": "read", "words": words, "until": ""})
        attempt = uuid4().hex
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        original_holds = self.server.send_holds
        answering = original_holds.answering
        # The client can read the reply before the handler finishes.
        reply_lock = threading.Lock()

        @contextmanager
        def answering_hold() -> Generator[None]:
            with reply_lock, answering():
                yield

        with patch.object(original_holds, "answering", answering_hold):
            status, mark, held = self.held_http("POST", studio_page.PAGE_PATH, body.encode(), headers={
                **headers, send_hold.HOLD_HEADER: "1", review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertEqual((status, mark), (202, "held"))
            with reply_lock:
                self.assertTrue(original_holds.stop_if_idle())
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        legacy = send_hold.failed("The send may have left. Check before you send again.")
        atomic_file.write_text_atomic(folder / f'{held["hold"]}.json', json.dumps(send_hold.released_file(legacy)))
        if list_saved:
            with capture_sender("send_to_staff") as send:
                status, result = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            self.assertEqual(status, 200, result)
            self.assertIs(cast(dict[str, object], json.loads(result))["words_saved"], True)
            send.assert_called_once()
        attempts_folder = self.server.review_attempts.folder
        reopened = serve.ReviewSaveAttempts(attempts_folder)
        replay = Mock()
        holds = serve.StudioSendHolds(folder, replay, attempts=reopened)
        self.addCleanup(holds.stop_if_idle)
        holds.recover()
        replay.assert_not_called()
        report = urlencode({**{key: value for key, value in address.items() if key != "change_read"},
                            "row": f"{keeper}/{item.id}", "feedback": words,
                            "failure_attempt": attempt, "reason": "The held reply was lost."})
        with (patch.object(self.server, "review_attempts", serve.ReviewSaveAttempts(attempts_folder)),
              patch.object(self.server, "send_holds", holds)):
            first = self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(), headers=headers)
            self.assertEqual(self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(),
                                            headers=headers), first)
        if list_saved:
            self.assertEqual((first[0], first[2]), (200, {"outcome": "saved", "words_saved": True}))
            self.assertEqual(investigation.records(morty.id), [])
            self.assertIs(list_records.load(keeper, item.id).state, list_records.ItemState.CLOSED)
            return
        self.assertEqual((first[0], first[2]["outcome"]), (200, "missing"))
        self.assert_save_fault(first[2])
        alert, = self.save_alerts
        self.assertIn('Page: Studio.', alert)
        self.assertNotIn(words, alert)
        self.assertEqual(list_records.load(keeper, item.id), item)

    def working_studio_question(self, keeper: staff.StaffId, owner: staff.StaffId) -> list_records.ListItem:
        key = "submission/question/studio-workflow"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout?", datetime.now(timezone.utc),
            list_exchange.Nate.USER, owner, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=owner, members=staff.snapshot())
        self.assertEqual(row.keeper, keeper)
        return list_records.load(keeper, f"L{row.number}")

    def assert_stale_review_actions(self, case: ReviewPageFixture,
                                    scenarios: tuple[tuple[str, str], ...]) -> None:
        for key in dict.fromkeys(key for key, _ in scenarios):
            review_actions.record_action(review_items.read_reply_target(case.root, key, staff.snapshot()), 'Earlier words.')
        for key, outcome in scenarios:
            with self.subTest(key=key, outcome=outcome):
                cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                try:
                    self.assert_kept_after_a_new_later_time(case, cache, key, outcome)
                finally:
                    cache.close()
                    review_later.path().unlink(missing_ok=True)

    def source_without_log(self, item: review_items.ReviewItem) -> tuple[object, tuple[review_events.ReviewLog, ...]]:
        """Return all other saved data of the source, and its log."""
        path = review_items.source_path(item)
        text = path.read_text()
        if isinstance(item.source, review_items.EfficiencySource):
            reviews = efficiency_reviews.stored_reviews(efficiency_reviews.path(path))
            review = cast(dict[str, object], reviews[decision_store.efficiency_identity(item)])
            return (text, reviews), review_events.from_rows(cast(list[review_events.StoredReviewLog], review.pop('log')))
        saved, = cast(list[str], re.findall(r'"\[\{\\"time\\": (?:[^"\\]|\\.)*"|\[\{"time": .*\}\]', text))
        log = cast(str, json.loads(saved)) if saved.startswith('"') else saved
        return text.replace(saved, ''), review_events.decode(log)

    def assert_only_the_words_are_new(self, item: review_items.ReviewItem, note: unapplied_saves.Note,
                                      source: tuple[object, tuple[review_events.ReviewLog, ...]],
                                      listed: list_records.ListItem | investigation.NoListDestination) -> None:
        fields, log = self.source_without_log(item)
        self.assertEqual(fields, source[0])
        if not note.keeper:
            self.assertEqual(log[:-1], source[1])
            self.assertTrue(note.reason)
            message = (f'nate pressed {note.action} on {note.identity}. The action was not applied.\n'
                       + f'Reason: {note.reason}\n{note.words}')
            self.assertEqual((log[-1].who, log[-1].words, log[-1].feedback_request_id), ('nate', message, ''))
            return
        self.assertEqual(log, source[1])
        current = list_records.load(note.keeper, note.identity)
        sent = note.feedback()
        self.assertEqual(current.log[-1].what, replace(
            sent, state='sent', confirmed_recipients=(sent.recipient_id(note.keeper),)))
        if isinstance(listed, list_records.ListItem):
            self.assertEqual(replace(current, updated=listed.updated, log=current.log[:-1]), listed)

    def assert_kept_after_a_new_later_time(self, case: ReviewPageFixture,
                                           cache: review_page.ReviewSnapshotCache, key: str, outcome: str) -> None:
        read = review_items.read_current
        until = datetime.fromisoformat('2031-12-01T18:30:00-05:00')
        snapshot = cache.get()
        words = 'These words stay on the item.'
        request = case.card_body(snapshot, key, outcome, words)
        if outcome == 'later':
            request += '&later=2099-01-01T12%3A00'
        source = self.source_without_log(snapshot.records[key])
        listed = review_actions.review_destination(snapshot.records[key])
        if isinstance(listed, list_destination.ListDestination):
            listed = list_records.load(listed.keeper, f'L{listed.number}')
        changed = False

        def insert_later_after_read(root: Path, item: review_items.ReviewItem,
                                    members: staff.StaffSnapshot, *, include_filed: bool = False,
                                    sources: list[Path] | None = None) -> review_items.ReviewItem:
            nonlocal changed
            current = read(root, item, members, include_filed=include_filed, sources=sources)
            if not changed:
                changed = True
                review_later.save(key, until)
            return current

        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                review_items, 'read_current', side_effect=insert_later_after_read):
            label = unapplied_saves.button_name(review_page.PAGE_PATH, parse_qs(request))
            note = self.post_kept(review_page.PAGE_PATH, request, label, words)
        self.assertTrue(changed)
        self.assert_only_the_words_are_new(snapshot.records[key], note, source, listed)
        self.assertEqual(review_later.times().get(key), until)
        self.assertEqual(cache.get().records[key].state, snapshot.records[key].state)

    def head(self, path: str) -> tuple[int, dict[str, str], bytes]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    def post_kept(self, path: str, form: str, label: str, words: str, *, attempt: str = "") -> unapplied_saves.Note:
        """Check the reply, the saved words and the one message to the producer."""
        hold = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: hold}
        if attempt:
            headers[review_page.SAVE_ATTEMPT_HEADER] = attempt
        server = self.server
        root = server.review_cache.root if path in serve.CARD_SAVE_PATHS else server.store_folder
        with (patch.object(server, "store_folder", root), patch.object(review_link, "review_root", return_value=root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            status, body = self.post(path, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
            if status == 202:
                # The page reads the result of a Not fixed save from its hold.
                saved = server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(saved, send_hold.HeldResponse), saved
                status, body = saved.status, saved.body
            self.assertEqual(status, 200, body[:400])
            result = cast(dict[str, object], json.loads(body))
            self.assertIs(result.get("applied"), False, result)
            self.assertEqual(result["action"], label)
            note = unapplied_saves.find(root, hold)
            assert isinstance(note, unapplied_saves.Note)
            self.assertEqual(note.words, words)
            sent.assert_called_once()
            recipient, _, message = cast(tuple[str, str, str], sent.call_args.args)
            self.assertEqual(recipient, note.producer)
            self.assertIn(label, message)
            self.assertIn(words, message)
            if note.keeper:
                item = list_records.load(note.keeper, note.identity)
                feedback = the_list.feedback_requests(item)[note.request]
                self.assertEqual((feedback.action, feedback.form_words, feedback.state), ("not-applied", words, "sent"))
            return note

    def post(self, path: str, body: str, *, origin: str = "", headers: Mapping[str, str] | None = None,
             wait_for_delivery: bool = True) -> tuple[int, bytes]:
        review_post = path in serve.CARD_SAVE_PATHS
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            sent = {"Content-Type": "application/x-www-form-urlencoded"}
            if origin:
                sent["Origin"] = origin
            connection.request("POST", path, body, {**sent, **(headers or {})})
            response = connection.getresponse()
            content = response.read()
            if wait_for_delivery:
                posts = self.review_posts if review_post else self.change_posts
                self.assertTrue(posts.wait_until_none_run())
            return response.status, content
        finally:
            connection.close()

    @contextmanager
    def without_review_page(self) -> Generator[None]:
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        send_head = handler.send_head
        review_post = handler.review_post

        def head(request: serve.ReviewLinksHandler) -> BinaryIO | None:
            if urlsplit(request.path).path == review_page.PAGE_PATH:
                request.send_error(404)
                return None
            return send_head(request)

        def post(request: serve.ReviewLinksHandler) -> None:
            if urlsplit(request.path).path == review_page.PAGE_PATH:
                request.send_error(404)
                return
            review_post(request)

        with patch.object(handler, "send_head", head), patch.object(handler, "review_post", post):
            yield

    def joined_picture_delete_forms(self) -> tuple[Path, dict[str, str], dict[str, str]]:
        from scripts.review_links.test_review_submissions import PNG

        keeper = self.configure_list_keeper()
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root)
        picture = image_store.register_file(shot, directory, "Layout")
        link = f'{images.PAGE_PATH}#image={picture["id"]}'
        first, second = (the_list.add(keeper.id, title, owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
                         for title in ("First item", "Second item"))
        for item in (first, second):
            _ = the_list.refresh_evidence(keeper.id, item.id, link)

        def fields(item: list_records.ListItem) -> dict[str, str]:
            request = uuid4().hex
            return {"keeper": keeper.id, "id": item.id, "request": request,
                    "token": list_page.request_token(self.root, keeper.id, item.id, request),
                    "action": "delete-picture", "words": picture['id'], "until": ""}

        _ = write_config_fixture(conf.path("review_links"), "undo_seconds.remove=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        return directory / picture['id'], fields(first), fields(second)

    def post_picture_delete_hold(self, fields: dict[str, str]) -> tuple[int, str, dict[str, object]]:
        return self.held_http("POST", studio_page.PAGE_PATH, urlencode(fields).encode(), headers={
            send_hold.HOLD_HEADER: list_page.PICTURE_DELETE_HOLD, "Content-Type": "application/x-www-form-urlencoded"})

    def open_for_you_browser(self, *, from_navigation: bool = False) -> Callable[[str], None]:
        """Open the Needs me rows of the Studio and return a browser assertion runner."""
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(alerts_page, "nav_alert", return_value={"level": "none", "name": ""}))
        browser = shared_chrome(self)

        def evaluate(expression: str) -> None:
            reply = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True}, browser.session)
            self.assertNotIn("exceptionDetails", reply, reply)

        place = "?page=settings" if from_navigation else FOR_YOU_QUERY
        browser.navigate(f"http://127.0.0.1:{self.port}/console/{place}")
        evaluate(r"""
(async()=>{
window.entry=document.querySelector('[data-page=studio]');
window.badge=entry.querySelector('[data-studio-count]');
window.badgeCount=()=>badge.hidden ? '0' : badge.textContent;
window.check=(ok,message)=>{if(!ok) throw new Error(message);};
window.until=async(predicate,ms=5000)=>{
 const end=performance.now()+ms;
 while(!predicate()){
  check(performance.now()<end,'The frame did not update.');
  await new Promise(resolve=>requestAnimationFrame(resolve));
 }
};
if(!document.querySelector('[data-console-page=studio]:not([hidden])')){
 await until(()=>!badge.hidden);
 window.previousBadgeStale=entry.hasAttribute('data-stale');
 // The Needs me link opens the Studio at its Needs me rows.
 document.querySelector('[data-mobile-page=studio]').click();
}
window.actionFrame=document.querySelector('[data-console-page=studio]');
window.page=()=>actionFrame.contentDocument;
window.stops=()=>page().querySelector('[data-stops-now]');
await until(()=>page()?.readyState==='complete' && page().querySelector('[data-stops-now]'),15000);
})();
""")
        return evaluate

    @staticmethod
    def for_you_fixture_row(key: str = "action/fixture", reason: str = "The release is waiting.") -> for_you.ForYouRow:
        return for_you.ForYouRow(key, "action", "Restore access", "github-warmup", "mac", "/fixture", "release",
                                 reason, "The release", "", "open", "manual")

    def check_for_you_refusal_answer_reads(self, *, legacy: bool) -> None:
        case = self.review_fixture()
        question = case.file_refusal(case.fixture.unit)
        update_registration.write_question_record(
            replace(question, status="closed", item={**question.item, "closed_by": "nate"}))
        attempt = "a" * 32
        row = f"{question.path.stem}/Studio/{attempt}"
        saved: change_page.StoredUserAnswer = {
            "saved": True, "source": str(question.path), "production": str(question.path.parent),
            "owner": question.owner, "question": "Move the file?", "answer": "Move it", "message": "Move it",
            "kind": "answer", "studio_delivery": True, "studio_delivery_row": row,
        }
        page = change_page.UserQuestionPage(question.path, question.path.parent, (row,), "", saved)
        status = case.status
        intent = change_page.DeliveryIntent(attempt, "verdict")
        slots = change_page.DeliverySlots(change_page.NoDelivery(), intent)
        delivery = change_page.MessageDelivery(page, row, (), "Move it", attempt)
        canonical = status.path(page, row)
        unreadable = case.root / (change_page.DELIVERY_PREFIX + "-")
        _ = unreadable.write_text(json.dumps({"history": "x" * 100_000}))
        damaged = case.root / (change_page.DELIVERY_PREFIX + "!")
        index = refusal_answer_index.RefusalAnswerIndexMaintenance(case.root)

        if legacy:
            index.upgrade()
            _ = damaged.write_text('{"history":' + "[" * 20_000 + "0" + "]" * 20_000 + "}")
            _ = canonical.write_text(json.dumps({"user_answer": saved, "verdict": {
                "attempt": attempt, "state": "pending", "recipients": [question.owner],
            }}))
            read_fields = delivery_state.read_fields

            def read_for_migration(path: Path) -> dict[str, object]:
                if path == unreadable:
                    raise PermissionError("The fixture delivery cannot be read.")
                return read_fields(path)

            with (patch.object(delivery_state, "read_fields", side_effect=read_for_migration) as migration,
                  patch.object(change_page, "send_to_staff",
                               return_value=change_page.DeliveryUnconfirmed(needs_staff_receipt=True)) as sent,
                  redirect_stderr(StringIO()) as log,
                  started_review_server(("127.0.0.1", 0), case.root) as restarted):
                self.assertEqual([call.args[0] for call in migration.call_args_list][:3], [damaged, unreadable, canonical])
                self.assertIn("index migration", log.getvalue())
                self.assertIn(f"review-links recovery {damaged.name}: maximum recursion", log.getvalue())
                sent.assert_called_once_with(question.owner, change_page.SENDER, delivery.message,
                                             key=change_page.review_delivery_key(question.path, row, attempt))
                status = restarted.delivery_status
                index = restarted.refusal_index
        else:
            index.upgrade()
            with status.locked():
                status.write_slots(page, row, slots)

        builtin_open = cast(Callable[..., IO[str] | BinaryIO], builtins.open)
        io_open = cast(Callable[..., IO[str] | BinaryIO], io.open)
        prefixes = (change_page.DELIVERY_PREFIX, change_page.CLOSEOUT_PREFIX)
        root = case.root.resolve()

        def check_routes(message: bytes, count: int, *, expect_partial: bool = False,
                         measure_index: bool = False) -> None:
            for route in (for_you_page.PAGE_PATH, "/console/for-you.json?view=console"):
                reads: dict[str, int] = {}
                index_reads: dict[str, int] = {}
                with self.subTest(route=route, count=count), ExitStack() as probes:
                    def observe_open(original: Callable[..., IO[str] | BinaryIO], file: object,
                                     *args: object, **kwargs: object) -> IO[str] | BinaryIO:
                        if not isinstance(file, (str, bytes, os.PathLike)):
                            return original(file, *args, **kwargs)
                        path = Path(os.fsdecode(file))
                        if path.name.startswith(prefixes) and path.resolve().parent == root:
                            measured = reads
                        elif path.parent.parent == root / refusal_answer_index.FOLDER:
                            measured = index_reads
                        else:
                            return original(file, *args, **kwargs)
                        _ = measured.setdefault(path.name, 0)
                        stream = original(file, *args, **kwargs)
                        read = stream.read

                        def count_read(size: int = -1) -> str | bytes:
                            data = read(size)
                            measured[path.name] += len(data.encode("utf-8") if isinstance(data, str) else data)
                            return data

                        _ = probes.enter_context(patch.object(stream, "read", side_effect=count_read))
                        return stream

                    _ = probes.enter_context(patch.object(builtins, "open", side_effect=partial(observe_open, builtin_open)))
                    _ = probes.enter_context(patch.object(io, "open", side_effect=partial(observe_open, io_open)))
                    reply = self.request(route)
                    self.assertEqual(reply.status, 200, reply.body[-1000:])
                    self.assertEqual(sum(reads.values()), 0, reads)
                    self.assertEqual(reads, {}, "The poll must leave delivery and closeout files unopened.")
                    if measure_index:
                        self.assertEqual(len(index_reads), 1, index_reads)
                        self.assertGreater(sum(index_reads.values()), 0)
                        self.assertLessEqual(sum(index_reads.values()), 1_024, index_reads)
                    if route == for_you_page.PAGE_PATH:
                        self.assertIn(message, reply.body)
                    else:
                        result = cast(dict[str, object], json.loads(reply.body))
                        parts = cast(list[str], result.get("kept_parts", []))
                        self.assertEqual(for_you.ForYouCountPart.REFUSAL_QUESTIONS in parts, expect_partial, result)
                        self.assertEqual(result["count"], count)

        rebuild = rebuild_row.RebuildAnswer((), False, needs=())
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(case.root)}),
              patch.object(self.server, "delivery_status", status),
              patch.object(rebuild_row, "read", return_value=rebuild),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            if legacy:
                check_routes(b"Sending answer.", 1, expect_partial=True)
                with (patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as repair,
                      redirect_stderr(StringIO()) as log):
                    self.assertFalse(index.maintain())
                self.assertEqual([call.args[0] for call in repair.call_args_list], [damaged, unreadable])
                self.assertIn("recursion", log.getvalue().lower())
                check_routes(b"Sending answer.", 1, expect_partial=True)
                _ = damaged.write_text("{}")
                _ = index.maintain()
            check_routes(b"Sending answer.", 1)
            error = "The owner is offline. " + 'é"\\' * 50_000 + "End of the error."
            with status.locked():
                status.record_studio_failure_locked(
                    delivery, [change_page.DeliveryFailure(question.owner, error)],
                    1, message="x" * 100_000)
            closeout = status.closeout_path(page, row)
            self.assertGreater(closeout.stat().st_size, 100_000)
            self.assertEqual(status.closeout_fields(page, row).get("failed_delivery", {}).get("last_error"), error)
            failed_notice = b"Answer saved. Delivery failed."
            check_routes(failed_notice, 1, measure_index=True)
            page = self.request(for_you_page.PAGE_PATH).body
            self.assertNotIn(b"The owner is offline.", page)
            reference = re.search(rb'data-refusal-failure="([^"]+)"', page)
            assert reference is not None
            detail_route = for_you_page.PAGE_PATH + "?" + urlencode({"answer-failure": reference[1].decode()})
            with patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as read_detail:
                detail = self.request(detail_route)
            self.assertEqual(detail.status, 200)
            self.assertEqual(json.loads(detail.body), {"error": error})
            read_detail.assert_called_once_with(closeout)

            good_closeout = closeout.read_bytes()
            _ = closeout.write_text(json.dumps({"failed_delivery": {"attempt": attempt, "last_error": "Bad record."}}))
            with redirect_stderr(StringIO()) as log:
                self.assertFalse(index.maintain())
            self.assertIn("Invalid delivery field review_list", log.getvalue())
            check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)
            with patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as read_stale:
                self.assertEqual(self.request(detail_route).status, 404)
            read_stale.assert_not_called()
            _ = closeout.write_bytes(good_closeout)
            _ = index.maintain()
            check_routes(failed_notice, 1)

            # Restore a completed delivery at the same path, with its original modification time.
            pending_delivery = canonical.read_bytes()
            original = canonical.stat()
            restored = canonical.with_suffix(".restored")
            _ = restored.write_text(json.dumps({"user_answer": saved}))
            os.utime(restored, ns=(original.st_atime_ns, original.st_mtime_ns))
            _ = restored.replace(canonical)
            check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)
            _ = index.maintain()
            check_routes(b'data-count="0"', 0)

            # Restore the pending record after maintenance removes the index entry.
            _ = restored.write_bytes(pending_delivery)
            os.utime(restored, ns=(original.st_atime_ns, original.st_mtime_ns))
            _ = restored.replace(canonical)
            _ = index.maintain()
            check_routes(failed_notice, 1)
            with patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as unchanged:
                _ = index.maintain()
            unchanged.assert_not_called()

            entry, = refusal_answer_index.entries(case.root, question.path, [])
            entry.unlink()
            with status.locked(), ThreadPoolExecutor(1) as worker, redirect_stderr(StringIO()) as log:
                self.assertFalse(worker.submit(index.maintain).result(TEST_HANG_GUARD_SECS))
                self.assertFalse(entry.exists())
            self.assertIn("A delivery write is in progress.", log.getvalue())
            check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)
            _ = index.maintain()
            self.assertTrue(entry.is_file())
            check_routes(failed_notice, 1, measure_index=True)

    def studio_clear_form(self, keeper: staff.StaffId, item: list_records.ListItem) -> dict[str, str]:
        query = urlencode({"item-state": item.id, "keeper": keeper})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200, response.body)
        detail = cast(dict[str, str], json.loads(response.body))["detail_html"]
        panel = re.search(r'<form method="post" data-feedback-form\b[^>]*>(.*?)</form>', detail, re.S)
        assert panel is not None
        self.assertIn('value="clear-top">Clear top priority', panel[1])
        return dict(re.findall(r'<input type="hidden" name="(keeper|id|request|token)" value="([^"]+)">', panel[1])) | {
            "action": "clear-top", "words": "", "until": "",
        }

    def add_list_filter_items(self) -> staff.StaffId:
        keeper = self.configure_list_keeper()
        producers = tuple(replace(keeper, id=staff.StaffId(name), name=name) for name in ("pa", "pb"))
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((keeper, *producers))):
            for number, producer, parked, unread in (
                    (1, "pa", True, True), (2, "pb", True, True), (3, "pa", True, False),
                    (4, "pa", False, True), (5, "pb", False, True)):
                item = the_list.add(keeper.id, f"Task {number}", owner=list_records.UnassignedOwner.NATE,
                                    source="nate", changes={"producer": staff.StaffId(producer)}, number=number)
                if parked:
                    _ = the_list.park(keeper.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
                if not unread:
                    _ = the_list.mark_read(keeper.id, item.id, source="nate")
        return keeper.id

    def list_filter_markup(self, query: str = "", *,
                           path: str = studio_page.PAGE_PATH) -> tuple[list[str], dict[tuple[str, str], tuple[str, str]]]:
        # The kept Studio page skips the render, so the count check needs a render on each read.
        with (patch.object(studio_cache.StudioPageCache, "current", return_value=False),
              patch.object(record_table, "count_filter_row", wraps=record_table.count_filter_row) as count):
            response = self.request(path + query)
        self.assertEqual(response.status, 200)
        count.assert_called()
        markup = response.body.decode()
        visible = [match[1] for match in re.finditer(
            r'<tbody data-list-item[^>]+ data-number="([^"]+)"([^>]*)>', markup) if not match[2].endswith(' hidden')]
        rows = re.finditer(r'<div [^>]*data-filter-row="(owner|producer|show)"[^>]*>(.*?)</div>', markup, re.S)
        chips = {(row[1], chip[1]): (chip[2], chip[3]) for row in rows for chip in re.finditer(
            r'<button [^>]*data-filter-value="([^"]+)" aria-pressed="([^"]+)" data-filter-count="([^"]+)"', row[2])}
        return visible, chips

    def unrouted_change_fixture(self) -> ReviewPageFixture:
        case = self.review_fixture(changes=1)
        listing = case.fixture.review_list
        original = listing.read_text(encoding='utf-8')
        replaced = original.replace(case.fixture.unit.id, 'unrouted-fixture-owner')
        self.assertNotEqual(original, replaced)
        _ = listing.write_text(replaced, encoding='utf-8')
        return case

    @staticmethod
    def studio_history_git(root: Path, *words: str) -> str:
        return subprocess.run(
            ['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
             '-c', 'commit.gpgsign=false', *words], check=True, capture_output=True, text=True).stdout.strip()

    def studio_former_proposal(self) -> tuple[ReviewPageFixture, str, str]:
        case = self.review_fixture()
        document = case.fixture.production
        root = document.parent
        git = partial(self.studio_history_git, root)
        _ = git('init', '-b', 'main')
        _ = git('add', '--', document.name)
        _ = git('commit', '-m', 'Add the production document')
        first = git('rev-parse', 'HEAD')
        folder = root / 'former-proposals'
        folder.mkdir()
        proposal = folder / 'former.md'
        owner = case.fixture.showrunner_id
        _ = proposal.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                                + f'proposed_by: {owner}\ndate_created: 2026-11-01\n---\nKeep the former proposal.\n')
        original = document.read_text()
        _ = document.write_text(original + f'- **Proposals:** `{folder}`\n')
        _ = git('commit', '-am', 'Declare the former store')
        _ = document.write_text(original)
        _ = git('commit', '-am', 'Use the default store')
        return case, review_items.proposal_record_key(proposal), first

    def held_repair(self) -> tuple[str, dict[str, str], str]:
        keeper = self.configure_list_keeper()
        owner = fixture_member("showrunner", name="repair-owner")
        members = staff.StaffSnapshot((keeper, owner))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(patch.object(staff, "authority_snapshot", return_value=members))
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        native = investigation.write_record(owner.id, "Check the menu", "The menu hides a choice.",
                                    waiting_why="The owner checks the menu.")
        report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(native), native.question)
        target = the_list.file_report(keeper.id, report, native.title, owner=owner.id, producer=keeper.id,
                                     unit="", source="nate", state=list_records.ItemState.WORKING)
        item = the_list.update(keeper.id, f"L{target.number}", {"state": list_records.ItemState.DELIVERED,
                                                              "next_step": "Check the menu."}, source=keeper.name)
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item),
                                                      list_page.form_secret(self.root))
        fields = {"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                  "action": "not works", "words": "The choice is still missing.", "until": ""}
        hold = send_hold.new_hold_id()
        endpoint = f"{send_hold.HOLD_PATH}/{hold}"
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold,
                   "Content-Type": "application/x-www-form-urlencoded"}
        self.assertEqual(self.held_http("POST", studio_page.PAGE_PATH, urlencode(fields).encode(), headers=headers)[:2],
                         (202, "held"))
        return endpoint, fields, hold

    def go_fixture(self, *, waiting: bool = False, producer: staff.StaffRow | None = None, target: staff.StaffRow | None = None,
                   page_path: str = list_page.PAGE_PATH
                   ) -> tuple[staff.StaffRow, staff.StaffRow, list_records.ListItem, list_records.Ask, str]:
        """Open one Go ask for a unit row; return the signed Go form body.

        The test client is a loopback address on natedev; a Go from natedev counts (List 1083).
        With waiting, the item waits for nate. With a producer, that row produces the item; else morty does.
        """
        _ = self.enterContext(patch.object(review_link, "tailscale_ip",
                                          side_effect={4: "192.0.2.1", 6: "2001:db8::1"}.__getitem__))
        morty, item = self.list_keeper_item("Merge the needsme unit")
        morty = replace(morty, duties=(staff.Duty.GO_COPIES,))
        unit = target or staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "devtools", staff.StaffRoot(),
                                        current_session=staff.StaffId("fixture-unit-session"))
        rows = (morty, unit) if producer is None else (morty, unit, producer)
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(rows)))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        if waiting:
            _ = the_list.update(morty.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME})}, source="morty")
        if producer is not None:
            with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(rows)):
                _ = the_list.move_open_producer(morty.id, item.id, morty.id, producer.id, source="morty")
        item = the_list.mark_read(morty.id, item.id, source="morty")
        ask = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Merge needsme to main.",
                               why="The merge needs nate's go.", config=False, requester=morty.id, source="morty")
        token = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id, go_ledger.token_prefix(ask.ask_id))
        body = urlencode({"keeper": morty.id, "id": item.id, "ask": ask.ask_id, "token": token,
                          "page": f"http://127.0.0.1:{self.port}{page_path}"})
        return morty, unit, list_records.load(morty.id, item.id), ask, body

    def go_ledger_records(self) -> list[Path]:
        return sorted((self.root / go_ledger.LEDGER_FOLDER).glob("*.json"))

    def post_go(self, body: str, *, client: str = "127.0.0.1",
                send_error: Exception | Callable[..., change_page.DeliveryOutcome | None] | None = None
                ) -> tuple[int, bytes, Mock]:
        """Post one Go and wait until its delivery and its save end, so the next Go of the item runs in its own request."""
        go_post = serve.ReviewLinksHandler.go_post

        def post_from_client(handler: serve.ReviewLinksHandler) -> None:
            handler.client_address = (client, handler.client_address[1])
            go_post(handler)

        with (patch.object(change_page, "send_to_staff", side_effect=send_error) as delivery,
              patch.object(list_page, "deliver_go", wraps=list_page.deliver_go) as deliver,
              patch.object(serve.ReviewLinksHandler, "go_post", new=post_from_client)):
            code, reply = self.post(go_ledger.GO_PATH, body)
            self.assertTrue(self.go_posts.wait_until_none_run(), "The Go POST did not finish.")
            self.assertEqual(deliver.called, code == 200, "A Go with code 200 starts its delivery.")
        return code, reply, delivery

    def sent_messages(self, delivery: Mock) -> dict[str, list[str]]:
        """Group the stubbed sends by recipient."""
        messages: dict[str, list[str]] = {}
        for sent_call in delivery.call_args_list:
            messages.setdefault(cast(str, sent_call.args[0]), []).append(cast(str, sent_call.args[2]))
        return messages

    @contextmanager
    def restarted_server(self) -> Generator[serve.ReviewLinksServer]:
        """Start a second server on the same root that answers requests, because a recovery sends each held action to it.

        Its periodic work stays off, so only the recovery changes the records."""
        replay_to = send_hold.replay_to
        def replay_from_the_new_port(address: str, port: int) -> send_hold.Replay:
            # The live server starts again on its old port. This one has a new port, so each stored origin must name it.
            replay = replay_to(address, port)
            return lambda path, headers, data: replay(path, {
                name: value.replace(f":{self.port}", f":{port}") for name, value in headers.items()}, data)
        with (patch.object(send_hold, "replay_to", replay_from_the_new_port),
              ReviewLinksTestServer(("127.0.0.1", 0), self.root) as restarted):
            answering = threading.Thread(target=restarted.serve_forever, daemon=True)
            answering.start()
            try:
                yield restarted
            finally:
                restarted.shutdown()
                answering.join(TEST_HANG_GUARD_SECS)
                self.assertFalse(answering.is_alive(), "The second server did not stop.")

    def restart_and_recover_all(self, send: Callable[..., None] | None = None) -> list[tuple[str, str]]:
        """Start a second server that runs the Go and List Tell recoveries; return each send and its message."""
        recovered = threading.Event()
        with (patch.object(change_page, "send_to_staff", side_effect=send) as delivery,
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending", side_effect=set_at_end(list_page.recover_pending, recovered)),
              self.restarted_server()):
            self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
        return [(cast(str, sent_call.args[0]), cast(str, sent_call.args[2])) for sent_call in delivery.call_args_list]

    def restart_and_recover_goes(self, send: Callable[..., None] | None = None) -> list[str]:
        """Start a second server on the same root and return the recipients of its Go resend."""
        recovered = threading.Event()
        with (patch.object(change_page, "send_to_staff", side_effect=send) as delivery,
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(list_page, "recover_goes", side_effect=set_at_end(list_page.recover_goes, recovered)),
              self.restarted_server() as restarted):
            for hold in restarted.send_holds.open_saves():
                self.assertIsInstance(restarted.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
            self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
        return [cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list]

    def post_sequence_hold(self, keeper: staff.StaffId, item: list_records.ListItem, number: int, *,
                           token_override: str = "", hold_id: str = "") -> tuple[int, str, dict[str, object]]:
        links, _ = the_list.folder_sequence_links(keeper)
        hold_id = hold_id or send_hold.new_hold_id()
        request = hold_id.ljust(32, "0")
        token = list_page.request_token(self.root, keeper, item.id, request)
        body = urlencode({"keeper": keeper, "id": item.id, "request": request, "token": token_override or token,
                          "action": "sequence-unlink", "until": "",
                          "words": json.dumps([number, [edge.fields() for edge in links.group(item.number)]])}).encode()
        return self.held_http("POST", studio_page.PAGE_PATH, body, headers={send_hold.HOLD_HEADER: "1",
            send_hold.REQUEST_HEADER: hold_id, "Content-Type": "application/x-www-form-urlencoded"})

    def accounts_form_config(self, config: Path) -> None:
        from scripts.lib import conf_fixture
        from scripts.review_links.test_accounts_page import LOGIN_CARD_SETTINGS

        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", config.parent / "readings.jsonl"))
        account_settings = conf_fixture.config_lines(
            "accounts.conf", "",
            overrides=LOGIN_CARD_SETTINGS + "# whole: 1..\ngithub_unlock_notice_days=3\n"
            + "# whole: 1..\ngroup_stop_drain_seconds=10\n"
            + "# whole: 1..\nrate.lookback_minutes=60\n"
            + "# whole: 1..\nrate.last_rise_reach_minutes=15\n"
            + "# whole: 1..\nrate.restart_usage_report_delay_minutes=5\n"
            + "# whole: 1..\nusage_stale_minutes=10\n"
            + "# whole: 1..\nprofile_publication.peer_timeout_seconds=3\n"
            + "# range: 0..100\nmove.next_percent=0\n"
            + "# whole: 1..\nfault_bug.after_minutes=15\n",
            settings=conf.settings, decimal=conf.decimal)
        _ = (config / "accounts.conf").write_text("\n".join(account_settings) + "\n", encoding="utf-8")
        _ = (config / "machines.conf").write_text(conf_fixture.TEST_CONFIG_DEFAULTS["machines.conf"], encoding="utf-8")
        _ = (config / "set_model.conf").write_text(
            "default_effort=high\n# range: 0..\nscreen_wait_seconds=0.01\n"
            + "# range: 0.01..\npane_timeout_seconds=1\n", encoding="utf-8")
        system = Path(self.enterContext(checkout_socket_directory()))
        with (config / "build_folders.conf").open("a", encoding="utf-8") as settings:
            _ = settings.write(
                f"\nroots.system={system}\n"
                + f"roots.build={config.parent / 'build'}\nroots.session={config.parent / 'sessions'}\n"
                + f"roots.workspace={config.parent / 'worktrees'}\n"
                + "# whole: 1..\nnames.suffix_length=8\n"
                + "names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789\n"
                + "patterns.legacy-unique={purpose}{suffix}\n"
                + "# range: 0..\nlocks.probe_wait_seconds=0.25\n"
                + "# range: 0.001..\nlocks.probe_retry_seconds=0.005\n"
            )

    def accounts_move_post(self, fields: Mapping[str, object], *, port: int | None = None,
                           server: serve.ReviewLinksServer | None = None) -> tuple[int, dict[str, object]]:
        """Post an Accounts move. For a submitted move, wait for its end and give its result."""
        status, reply = self.accounts_move_start(fields, port=port)
        if status != 200 or fields["action"] != "submit" or "when" in fields:
            return status, reply
        run = (server or self.server).profile_moves.find(str(fields["request_id"]))
        assert run is not None
        return run.reply.result(timeout=TEST_HANG_GUARD_SECS)

    def accounts_move_start(self, fields: Mapping[str, object], *, port: int | None = None,
                            press: str = "") -> tuple[int, dict[str, object]]:
        port = self.port if port is None else port
        with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=TEST_HANG_GUARD_SECS)) as connection:
            connection.request("POST", accounts_page.PAGE_PATH, json.dumps(dict(fields)),
                               {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                                **({send_hold.REQUEST_HEADER: press} if press else {})})
            response = connection.getresponse()
            return response.status, cast(dict[str, object], json.loads(response.read()))

    def accounts_move_data(self, port: int) -> dict[str, object]:
        path = f"{accounts_page.PAGE_PATH}?view=move-data"
        with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=TEST_HANG_GUARD_SECS)) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            return cast(dict[str, object], json.loads(response.read()))

    def accounts_move_preview(self, scope: dict[str, str], target: Mapping[str, object], *,
                              port: int | None = None, scheduled: bool = False) -> dict[str, object]:
        request_id = ("timed-" if scheduled else "") + uuid4().hex
        fields: dict[str, object] = {"action": "preview", "scope": scope, "target": dict(target), "request_id": request_id}
        status, preview = self.accounts_move_post(fields, port=port)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["request_id"], fields["request_id"])
        self.assertRegex(str(preview["preview_id"]), r"^[A-Za-z0-9-]{1,64}$")
        return {**fields, "action": "submit", "preview_id": preview["preview_id"]}

    def assert_accounts_publication_recovery(self, *, family_switch: bool) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.agents import restart, set_model, stop_resume
        from scripts.herdr import pane_reader, herdr
        from scripts.herdr.test_worker_panes import PaneWorld
        from scripts.lib import output_sweep_request
        from scripts.lib.fixture_test_support import set_up_fixture
        from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
        from scripts.lib.test_models_registry import write_registry
        from scripts.message import codex_daemon
        from scripts.production import session_staff, unit_lookup
        from scripts.review_links.test_accounts_page import status_row

        publication = set_up_fixture(self.addCleanup, ScriptRepositoryTestCase())
        registry = publication.repo / "config/models.conf"
        name = f"i1716-{uuid4().hex[:12]}-5-peer"
        old = "claude:opus:high"
        model = "sol" if family_switch else "opus"
        new = f"{'codex' if family_switch else 'claude'}:{model}:medium"
        destination = "codex2" if family_switch else "claude1"
        config = Path(os.environ["CONF_DIR"])
        self.accounts_form_config(config)
        _ = write_registry(registry, {"roles": {f"unit.{name}": old}},
                           base_text=MODEL_CONFIG_FIXTURE)
        _ = shutil.copyfile(config / "cli.conf", registry.with_name("cli.conf"))
        publication.seed()
        reader_root = self.root.parent / "peer-console"
        reader_root.mkdir()
        checkout = reader_root / "checkout"
        _ = publication.git("clone", "--quiet", "--branch", "main", str(publication.remote), str(checkout))
        peer_registry = checkout / "config/models.conf"
        peer_staff = reader_root / "staff.json"
        peer_moves = reader_root / "moves.jsonl"
        publications = moves.store_file().parent / "profile-move-publications"

        def read_publisher(filename: str) -> str:
            try:
                return (publications / filename).read_text(encoding="utf-8")
            except FileNotFoundError:
                return ""
        _ = self.enterContext(patch.object(moves, "read_peer_profile_publication", side_effect=read_publisher))
        peer_config = reader_root / "config"
        _ = write_accounts_console_config(peer_config)
        self.accounts_form_config(peer_config)
        for listener_config in (config, peer_config):
            _ = (listener_config / "main_push_lock.conf").write_text(
                "# whole: 1..\nrecord_days=3\n", encoding="utf-8")
            _ = (listener_config / "behavior_check.conf").write_text("enabled=false\n", encoding="utf-8")
            with (listener_config / "build_folders.conf").open("a", encoding="utf-8") as settings:
                _ = settings.write("patterns.tool={purpose}{suffix}\n")
        pane = "w1:p1"
        world = PaneWorld()
        world.bind_process_root(self)
        effort = "high"
        switched: list[str] = []
        source_account = publication.home / ".claude1"
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, datetime.now(timezone.utc))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))

        def member(data: dict[str, object]) -> dict[str, object]:
            return next(row for row in cast(list[dict[str, object]], data["members"]) if row["id"] == director.id)

        def footer(*args: object, **kwargs: object) -> tuple[str, ...]:
            del args, kwargs
            return (f"Opus 4.8 {effort}",)

        def switch(*args: object, publish_profile: Callable[[], object], **kwargs: object) -> stop_resume.ProfileSwitchPending:
            del args, kwargs
            _ = publish_profile()
            switched.append(destination)
            return stop_resume.ProfileSwitchPending("the live profile does not match")

        def native_proof(*args: object) -> set_model.SessionResult:
            del args
            if effort == "medium":
                return set_model.SessionResult(set_model.SessionState.CONFIRMED, account=destination)
            return set_model.SessionResult(set_model.SessionState.FAILED, "the live profile does not match")

        def peer(arguments: list[str], *, limit: remote.RemoteCallLimit) -> tuple[int, str]:
            del limit
            self.assertEqual(arguments[0], set_model.LOCAL_COMMAND)
            with (patch.object(unit_lookup, "observed_session_labels", return_value=observations),
                  redirect_stdout(StringIO()) as output):
                code = set_model.on_remote(arguments[1:])
            return code, output.getvalue()

        with ExitStack() as switch_fixture:
            _ = switch_fixture.enter_context(patch.object(output_sweep_request, "submit_merged_worktree_sweep"))
            _ = switch_fixture.enter_context(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
            _ = switch_fixture.enter_context(patch.object(accounts, "read_status", return_value=reading))
            _ = switch_fixture.enter_context(patch.object(accounts, "read_authoritative_role_map", return_value=routes))
            _ = switch_fixture.enter_context(patch.object(accounts, "claude_config_label", return_value="claude1"))
            _ = switch_fixture.enter_context(patch.object(herdr, "Herdr", return_value=world))
            _ = switch_fixture.enter_context(patch.object(pane_reader, "native_process", side_effect=world.native_process))
            _ = switch_fixture.enter_context(patch.object(codex_daemon, "read_daemons", return_value=[]))
            _ = switch_fixture.enter_context(patch.object(unit_lookup, "observed_session_labels",
                return_value=session_staff.SessionLabelObservations(())))
            _ = switch_fixture.enter_context(patch.object(remote, "run_remote", side_effect=peer))
            _ = switch_fixture.enter_context(patch.object(set_model, "claude_account_model", return_value="opus-4-8"))
            _ = switch_fixture.enter_context(patch.object(restart, "claude_account_model", return_value="opus-4-8"))
            update = switch_fixture.enter_context(patch.object(set_model, "update_pane", return_value=""))
            _ = switch_fixture.enter_context(patch.object(world, "command_footer", side_effect=footer))
            _ = cast(object, switch_fixture.enter_context(patch.dict(os.environ, {
                **publication.environment, "CLAUDE_CONFIG_DIR": str(publication.home / ".claude"),
                "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": "",
            })))
            if family_switch:
                _ = switch_fixture.enter_context(patch.object(stop_resume, "switch_profile", side_effect=switch))
                _ = switch_fixture.enter_context(patch.object(restart, "prepare_profile_switch"))
                _ = switch_fixture.enter_context(patch.object(set_model, "_profile_account_proof", side_effect=native_proof))
                choice = accounts.PickReason(destination, accounts.NoWindow(), accounts.NoWindow(), "picked", has_room=True)
                capacity = accounts.ProfileAccountCapacity(destination, (choice,))
                _ = switch_fixture.enter_context(patch.object(accounts, "profile_account_capacity", return_value=capacity))
            with (patch.object(models_registry, "DEFAULT_PATH", registry),
                  patch.dict(os.environ, {"CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(registry),
                                         "MODELS_CONFIG_PUBLISH": "1"})):
                parent = fixture_member("test_showrunner", name=name + "-parent")
                director = fixture_member("test_unit", name=name, parent=parent.id)
                _ = staff.set_home(director.id, staff.SessionHome(source_account))
                _ = peer_staff.write_text(staff.local_snapshot().encode(), encoding="utf-8")
                world.add(director, pane)
                pid = world.foreground[pane][0]
                native = world.processes[pid]
                native.environment["CLAUDE_CONFIG_DIR"] = str(source_account)
                live = session_staff.LiveClaude(director.name, native.current_identity, "", pid)
                label = session_staff.LabeledSession(director.name, live, herdr.HerdrPlace(world.session, pane),
                    session_staff.ObservedProcess(pid, "claude"), session_staff.LiveSession(native.current_identity),
                    generation=session_staff.ProvedProcessGeneration(pid, native.started))
                observations = session_staff.SessionLabelObservations((label,))
                scope, target = {"group": "units", "member": director.id}, {"profile": new}
                if family_switch:
                    target["account"] = destination
                self.assertEqual(member(self.accounts_move_data(self.port))["profile"], old)
                stale = self.accounts_move_preview(scope, target)
                submission = self.accounts_move_preview(scope, target)
                status, pending = self.accounts_move_post(submission)
                self.assertEqual((status, pending["state"]), (200, "pending"), pending)
                self.assertIn("the live profile does not match", str(pending["reason"]))
                state = self.accounts_move_data(self.port)
                self.assertEqual(member(state)["profile"], new)
                if family_switch:
                    choices = cast(dict[str, list[dict[str, object]]], state["capacity"])
                    self.assertEqual(choices[":".join(new.split(":")[:2])], [
                        {"label": destination, "left": "", "fable": "", "picked": True},
                    ])
                [record] = publications.glob("*.json")
                saved_publication = cast(dict[str, object], json.loads(record.read_text()))
                self.assertEqual(saved_publication["operation_id"], pending["operation_id"])
                subject = publication.git("log", "-1", "--format=%s").stdout.strip()
                self.assertEqual(subject, f"config(models): update role profile {staff.test_unit_profile_key(director.id)}")
                published_tip = publication.git("--git-dir", str(publication.remote), "rev-parse", "main").stdout

            self.server.shutdown()
            with (patch.object(moves, "store_file", return_value=peer_moves),
                  patch.object(models_registry, "DEFAULT_PATH", peer_registry),
                  patch.dict(os.environ, {"HOME": str(reader_root), "CLAUDE_CONFIG_DIR": str(reader_root / ".claude"),
                      "STAFF_FILE": str(peer_staff), "CONF_DIR": str(peer_config), "XDG_STATE_HOME": str(reader_root / "state"),
                      "MODELS_CONFIG_FILE": str(peer_registry), "MODELS_CONFIG_PUBLISH": "1"}),
                  patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
                  started_review_server(("127.0.0.1", 0), reader_root) as reader):
                thread = threading.Thread(target=reader.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    port = reader.server_port
                    self.assertNotEqual(self.port, port)
                    self.assertEqual(member(self.accounts_move_data(port))["profile"], old)
                    _ = publication.git("-C", str(checkout), "pull", "--ff-only", "--quiet")
                    recovered = self.accounts_move_data(port)
                    self.assertEqual((member(recovered)["profile"], member(recovered)["revision"]), (new, member(state)["revision"]))
                    self.assertEqual(recovered["receipts"], [])

                    status, refused = self.accounts_move_post(stale, port=port, server=reader)
                    self.assertEqual((status, refused["state"]), (409, "refused"), refused)
                    self.assertEqual(self.accounts_move_data(port)["receipts"], [])
                    status, unconfirmed = self.accounts_move_post(submission, port=port, server=reader)
                    self.assertEqual((status, unconfirmed["state"], unconfirmed["operation_id"]),
                                     (200, "pending", pending["operation_id"]), unconfirmed)
                    self.assertIn("the live profile does not match", str(unconfirmed["reason"]))
                    [receipt] = cast(list[dict[str, object]], self.accounts_move_data(port)["receipts"])
                    self.assertEqual((receipt["actual_profile"], receipt["state"]), (old, "pending"))
                    self.assertEqual((receipt["request_id"], receipt["preview_id"]),
                                     (submission["request_id"], submission["preview_id"]))
                    self.assertNotIn("proof", receipt)
                    inputs = set_model.profile_submission_inputs(
                        moves.ProfileMoveScope("unit", director.id),
                        moves.ProfileMoveTarget(model, "medium", destination if family_switch else ""))
                    stored = moves.read_profile_submission(str(submission["request_id"]), inputs, str(submission["preview_id"]))
                    self.assertIsNotNone(stored)
                    assert stored is not None
                    self.assertEqual(stored.operation_id, pending["operation_id"])
                    effort = "medium"
                    status, saved = self.accounts_move_post(submission, port=port, server=reader)
                    self.assertEqual((status, saved["state"], saved["operation_id"]),
                                     (200, "saved", unconfirmed["operation_id"]), saved)
                    [proved] = cast(list[dict[str, object]], self.accounts_move_data(port)["receipts"])
                    expected_profile = "codex:gpt-6.2-sol:medium" if family_switch else new
                    self.assertEqual((proved["state"], proved["proof"]), ("proved", {
                        "profile": expected_profile, "account": destination, "revision": member(recovered)["revision"]}))
                    self.assertEqual(self.accounts_move_post(submission, port=port, server=reader), (200, saved))
                    if family_switch:
                        self.assertEqual(switched, [destination])
                        update.assert_not_called()
                    else:
                        update.assert_called_once()
                    self.assertEqual(publication.git("--git-dir", str(publication.remote), "rev-parse", "main").stdout,
                                     published_tip)
                finally:
                    reader.shutdown()
                    thread.join(TEST_HANG_GUARD_SECS)

    def post_context_after_failed_publication(self, publish: Callable[..., bool]) -> tuple[int, bytes]:
        from scripts.accounts import accounts
        from scripts.lib import main_push_lock, waiting_rows

        _ = write_config_fixture(conf.path("accounts"))
        registry = self.root / "models.conf"
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "1"}),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts_page, "render_with_facts", side_effect=render),
              patch.object(models_registry, "DEFAULT_PATH", registry),
              patch.object(models_registry, "_publish_repository", return_value=models_registry.SharedRegistry(self.root, self.root)),
              patch.object(models_registry, "_on_main", return_value=False),
              patch.object(main_push_lock, "merge_running", return_value=False),
              patch.object(waiting_rows, "locked_journal"),
              patch.object(models_registry, "_publish", side_effect=publish)):
            self.assertIn(b'data-context-value="283800"', self.server.accounts_cache.get())
            return self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=275000",
                             origin=f"http://127.0.0.1:{self.port}")

    def publish_kill_rows(self, *references: str, outside: tuple[str, ...] = ()) -> None:
        folder = self.root / "builds"
        folder.mkdir(exist_ok=True)
        configuration = conf.path("review_links").parent / "memory_feed.conf"
        if not configuration.exists():
            _ = write_config_fixture(configuration, f"output_folder={folder}\n")
        _ = (folder / memory_files.DATA_NAME).write_text(json.dumps({
            "walk": [{"kill_ref": reference} for reference in references],
            "outside_queue": [{"kill_ref": reference} for reference in outside]}))

    def check_listed_kill_after_expiry(self, *, read_before_expiry: bool) -> None:
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        saved: kill_action.KillResult = {"reference": run.reference, "kill_number": 2, "step": run.step,
            "pid": run.row_pid, "stop": kill_action.StopState.STOPPED, "delivery": kill_action.DeliveryState.SENT,
            "time": "12:30 UTC", "recipient_name": "fixture", "recipient_role": "worker"}
        record = kill_action.SavedKillAction("a" * 32, run, saved, staff.StaffId("fixture"), "fixture",
                                              kill_action.FinishedStop(1000), kill_action.OutsideCommandTree())
        folder = self.root / ".review-link-build-kill"
        folder.mkdir(exist_ok=True)
        _ = (folder / f"{run.reference}.json").write_text(admission_wire.encode_record(record))
        self.publish_kill_rows(run.reference)
        actions = kill_action.KillActions(self.root)
        actions.resume()
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_merge_targets", return_value={}),
              patch.object(kill_action, "live_ci_targets", return_value={}),
              patch.object(time, "time", return_value=1000) as clock):
            if read_before_expiry:
                self.assertEqual(json.loads(self.request(kill_action.PATH).body)["results"], [saved])
            clock.return_value = 1100
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body)["results"], [saved])
            self.publish_kill_rows()
            self.assertEqual(json.loads(self.request(kill_action.PATH).body)["results"], [])

    @contextmanager
    def bounded_aws_publish(self) -> Generator[Path]:
        settings = conf.path('aws_target')
        ledger_test_support.install_aws_fixture_settings(settings.parent)
        ledger_test_support.override_fixture_settings(conf.path('cloud_gate'), 'spot_candidate_regions=us-east-2\n')
        directory = test_aws_page.seed_publish_history(self.root, settings)
        output = self.root / 'aws-publish'

        def read_images(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn('describe-images', arguments)
            return subprocess.CompletedProcess(arguments, 0, '{"Images": []}', '')

        api = AwsCli('fixture', 'us-east-2', 1, execute=read_images)
        clock = SimpleNamespace(time=lambda: test_aws_page.PUBLISH_AT, perf_counter=time.perf_counter)
        with (test_aws_page.require_bounded_publish(), patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(aws_page, 'output_folder', return_value=output), patch.object(aws_page, 'time', clock),
              patch.object(aws_reads, 'deliver'),
              patch.object(admin_secrets, 'credentials_file', return_value=self.root / 'credentials'),
              patch.object(aws_target, 'scaler_snapshot_api', return_value=api),
              patch.object(aws_config, 'account_settings_path', return_value=settings),
              patch.object(aws_config, 'cloud_gate_launch_switch', return_value=aws_page.GATE_SWITCH_ON),
              patch('scripts.build_targets.target_config.ssh_target_state_directory', return_value=directory)):
            yield output / aws_page.PAGE_NAME


def unpack_index(payload: str) -> list[review_page.ReviewIndexEntry]:
    """Decode the compact wire fields for exact index assertions."""
    packed = cast(dict[str,list[list[str | int | float | list[str] | None]]],json.loads(payload))
    names = cast(list[list[str]],packed['n'])
    entries: list[review_page.ReviewIndexEntry] = []
    for row in packed['r']:
        fields = cast(list[str | int | float], row[:11])
        key, item_id, kind, owner_ref, source_ref, title, state, filed, updated, hidden_until, urgency = fields
        owner, source = names[int(owner_ref)], names[int(source_ref)]
        entry = review_page.ReviewIndexEntry(key=str(key), id=str(item_id or key),
            type=review_page.WIRE_TYPES[int(kind)], owner=owner[0], sourceOwner=source[0],
            ownerName=owner[1], sourceName=source[1], title=str(title), state=review_page.INDEX_STATES[int(state)],
            filed=int(filed), updated=str(updated), hiddenUntil=float(hidden_until), urgency=str(urgency or 'normal'),
            ownerHtml=owner[2], sourceHtml=source[2])
        if len(row) > 11 and isinstance(handoff := row[11], list):
            entry['handoff'] = (handoff[0], handoff[1])
        if len(row) > 12 and isinstance(why := row[12], str):
            entry['waitingWhy'] = why
        if len(row) > 13 and row[13] is True:
            entry['type'] = review_items.ReviewType.RESPONSE
        if len(row) > 15 and row[15] is True:
            entry['unreadAnswer'] = True
        if len(row) > 16 and row[16] is True:
            entry['answering'] = True
        entries.append(entry)
    return entries


# A normal frame comes in well under this time, so a wait still sees the page draw.
# When Firefox draws no frames, the timer ends the wait, so each probe deadline still fires.
NEXT_FRAME_FALLBACK_MS = 1000


NEXT_FRAME_SCRIPT = r"""function nextFrame(count=1){
 return new Promise(resolve=>{
  let frame;
  const finish=()=>{clearTimeout(timer);cancelAnimationFrame(frame);resolve();};
  const timer=setTimeout(finish,FALLBACK_MS);
  const advance=()=>{
   if(--count>0) frame=requestAnimationFrame(advance);
   else finish();
  };
  frame=requestAnimationFrame(advance);
 });
}
// Under load a frame can take longer than the fallback, so a check of a saved state waits for it here.
async function frameUntil(test,limitMs=10000){
 for(const end=performance.now()+limitMs;!test() && performance.now()<end;) await nextFrame();
 return test();
}
""".replace('FALLBACK_MS', str(NEXT_FRAME_FALLBACK_MS))


BODY_READY_SCRIPT = NEXT_FRAME_SCRIPT + r"""async function waitForReview(ready){
 const end=performance.now()+8000;
 while(!ready()){
  if(performance.now()>end) return false;
  await nextFrame();
 }
 return true;
}
async function readyReviewCard(row){
 if(!row) throw new Error('The summary row is missing.');
 if(!await waitForReview(()=>recordDetails(row).querySelector('[data-review-form]')))
  throw new Error('The card body did not load: '+row.dataset.key);
 return recordDetails(row).querySelector('[data-review-form]');
}
"""


CONTROL_SAVE_TIMEOUT = r"""
const saveTimeout=new AbortController(),originalTimeout=AbortSignal.timeout;
AbortSignal.timeout=milliseconds=>{
 AbortSignal.timeout=originalTimeout;
 check(milliseconds===5000,'The save uses the 5 s timeout.');
 return saveTimeout.signal;
};
"""


EXPIRE_SAVE = "saveTimeout.abort(new DOMException('The save timed out.','TimeoutError'));"


FIXTURE_REFRESH_SCRIPT = r"""
let fixtureRefresh;
function trackFixtureRefresh(load){
 return (...args)=>(fixtureRefresh=load(...args));
}
async function waitForFixtureRefresh(trigger){
 fixtureRefresh=undefined;
 trigger();
 if(!await fixtureRefresh) throw new Error('The requested Review refresh did not apply.');
}
function showReview(){
 return waitForFixtureRefresh(()=>dispatchEvent(
  new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'})));
}
// The trace only adds words to the failure message; it changes no wait and no check.
const fixtureSaveTrace=[];
function traceFixtureSave(stage){
 fixtureSaveTrace.push(Math.round(performance.now())+' '+stage);
 if(fixtureSaveTrace.length>40) fixtureSaveTrace.shift();
}
function fixtureSaveState(){
 let page;
 try{page=window.fixtureSavePage?.();}catch(error){page={error:String(error)};}
 // A timeline far behind now means the frame got no refresh ticks; a pending start means no paint started it.
 const time=value=>value===null ? null : Math.round(Number(value));
 const animations=document.getAnimations().map(animation=>({state:animation.playState,pending:animation.pending,
  start:time(animation.startTime),current:time(animation.currentTime),
  duration:animation.effect?.getComputedTiming().duration,target:animation.effect?.target?.className || ''}));
 return JSON.stringify({...page,animations,timeline:time(document.timeline.currentTime),
  visibility:document.visibilityState,focus:document.hasFocus(),now:Math.round(performance.now()),trace:fixtureSaveTrace});
}
let onSaveRefresh,saveRefreshStep=0;
function nextSaveRefresh(){
 const step=++saveRefreshStep;
 traceFixtureSave('arm '+step);
 return new Promise((resolve,reject)=>{
  const timeout=setTimeout(()=>{
   onSaveRefresh=undefined;
   reject(new Error('The Review save did not request a refresh. Step '+step+': '+fixtureSaveState()));
  },8000);
  onSaveRefresh=refresh=>{
   clearTimeout(timeout);
   refresh.then(resolve,reject);
  };
 });
}
function refreshAfterSave(pageRefresh){
 traceFixtureSave('refresh '+(onSaveRefresh ? 'armed' : 'unarmed'));
 const notify=onSaveRefresh;
 onSaveRefresh=undefined;
 if(notify) notify(waitForFixtureRefresh(()=>pageRefresh.refresh(true)));
 else void pageRefresh.refresh(true);
}
"""


WAIT_FOR_BROWSER_STATE = r"""const until=(predicate,label,extraRoot,timeoutMs=HANG_GUARD_MS)=>new Promise((resolve,reject)=>{
 const cleanup=()=>{
  clearTimeout(timer);
  observer.disconnect();
  document.removeEventListener('fixture-progress',ready);
 };
 const ready=()=>{
  try{
   if(!predicate()) return;
  }catch(error){
   cleanup();reject(error);return;
  }
  cleanup();resolve();
 };
 const observer=new MutationObserver(ready);
 const options={childList:true,subtree:true,attributes:true,characterData:true};
 observer.observe(document,options);
 if(extraRoot) observer.observe(extraRoot,options);
 document.addEventListener('fixture-progress',ready);
 const timer=setTimeout(()=>{
  cleanup();reject(new Error('Timed out waiting for '+label+'.'));
 },timeoutMs);
 ready();
});""".replace('HANG_GUARD_MS', str(TEST_HANG_GUARD_SECS * 1000))


SNAPSHOT_FETCH_SCRIPT = r"""<script>
const snapshots=SNAPSHOTS;
let shown='initial';
const realFetch=fetch;
window.fetch=async(url,options={})=>{
 if(options.method==='POST') return new Promise(()=>{});
 const params=new URL(url,location.href).searchParams,current=snapshots[shown];
 if(params.has('body'))
  return new Response(current.bodies[params.get('body')],{headers:{'X-Review-Version':current.version}});
 if(params.has('index')) return new Response(current.index);
 if(params.get('version')==='1') return new Response(JSON.stringify({version:current.version,facts:current.facts}));
 return realFetch(url,options);
};
</script>"""


SNAPSHOT_PROBE = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const until=async (predicate,label)=>{
  const end=performance.now()+8000;
  while(!predicate()){if(performance.now()>end) throw new Error('Timed out waiting for '+label+'.');await nextFrame(2);}
 };
 const row=number=>document.querySelector('[data-list-item][data-key="change-'+number+'"]');
 const summary=number=>row(number)?.querySelector('.list-row');
 const refresh=()=>{
  shown='fresh';
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 };
 try{
STEPS
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""


def snapshot_probe_page(page: str, snapshots: dict[str, dict[str, object]], steps: str) -> bytes:
    """Serve the snapshots to the page, then run the probe steps against change-N rows."""
    setup = SNAPSHOT_FETCH_SCRIPT.replace('SNAPSHOTS', json.dumps(snapshots).replace('</', '<\\/'))
    return (page.replace('<head>', '<head>'+setup, 1)
            .replace('<script>', '<script>'+BODY_READY_SCRIPT+'</script><script>', 1)
            .replace('</body>', SNAPSHOT_PROBE.replace('STEPS', steps)+'</body>')).encode()


def patch_snapshot_records(cards: list[review_items.ReviewItem]) -> AbstractContextManager[Mock]:
    numbered = tuple(item for item in cards
                     if item.type in (*review_items.QUESTION_TYPES, *review_items.INVESTIGATION_TYPES))
    records = review_page.SnapshotReviewRecords(cards, numbered, review_page.ListReviewPublicationInputs.read())
    return patch.object(review_page, 'snapshot_review_records', return_value=records)


def browser_markup(root: Path, *, show: str = 'open') -> str:
    """Adapt the existing fake refresh responses to the snapshot protocol."""
    return browser_pages(review_page.build_snapshot(root), (show,))[show]


def retained_body(snapshot: review_page.ReviewSnapshot, key: str) -> bytes:
    """Render retained evidence without requesting a Review row."""
    return snapshot.render_body(snapshot.records[key], snapshot.assets)


@contextmanager
def old_review_report_rows() -> Generator[None]:
    """Build an earlier Review document for tests of existing browser drafts."""
    omitted = (review_items.ReviewType.INVESTIGATION, review_items.ReviewType.PROPOSAL, review_items.ReviewType.EFFICIENCY)
    chips = (*review_page.SHELL_TYPE_CHIPS, *(record_table.Chip(kind, review_page.icon(kind) + kind.value.capitalize())
                                            for kind in omitted))
    filters = review_page.SHELL_FILTERS.replace(record_table.chip_row('Type', review_page.SHELL_TYPE_CHIPS, 'all'),
                                                record_table.chip_row('Type', chips, 'all'), 1)
    with (patch.object(review_page, 'shows_on_review', return_value=True),
          patch.object(review_page, 'SHELL_TYPE_CHIPS', chips),
          patch.object(review_page, 'SHELL_FILTERS', filters)):
        yield


def old_review_markup(root: Path) -> str:
    with old_review_report_rows():
        return browser_markup(root)


def browser_pages(snapshot: review_page.ReviewSnapshot, shows: Sequence[str], *, track_refresh: bool = False) -> dict[str, str]:
    bodies = {key:snapshot.body(key).decode() for key, item in snapshot.records.items()
              if review_page.shows_on_review(item)}
    bridge = r"""
const fixtureFetch=fetch,fixtureBodies=FIXTURE_BODIES;
let fixtureVersion=0,fixtureIndexResponse,fixtureSequence;
window.fetch=async(url,options={})=>{
 if(options.method==='POST') return fixtureFetch(url,options);
 const params=new URL(url,location.href).searchParams;
 if(params.has('body')){
  const key=params.get('body'),text=fixtureBodies[key];
  const headers=new Headers({'X-Review-Version':fixtureIndexResponse?.version || document.querySelector('[data-review]').dataset.version});
  return {ok:true,headers,text:async()=>fixtureVersion && window.transformFixtureBody ? window.transformFixtureBody(text,key) : text};
 }
 if(params.has('index') && fixtureIndexResponse) return {ok:true,json:async()=>fixtureIndexResponse};
 const response=await fixtureFetch(url,options);
 if(!response.ok) return response;
 const text=await response.text(),page=new DOMParser().parseFromString(text,'text/html');
 const data=page.querySelector('[data-review-index]');
 const facts=pageRefreshFacts(page),version='fixture-'+(++fixtureVersion);
 const previous=fixtureSequence ?? pageRefreshFacts().sequence;
 facts.sequence=fixtureSequence=Math.max(facts.sequence,previous+1);
 fixtureIndexResponse={version,index:JSON.parse(data.textContent),facts};
 return {ok:true,json:async()=>fixtureIndexResponse,text:async()=>text};
};
""".replace('FIXTURE_BODIES',json.dumps(bodies).replace('</','<\\/'))
    refresh_script = FIXTURE_REFRESH_SCRIPT if track_refresh else ''
    script = '<script>' + BODY_READY_SCRIPT + refresh_script + bridge + '</script><script>'
    pages = {show: snapshot.render(show=show).decode().replace('<script>', script, 1) for show in shows}
    if track_refresh:
        return {show: _traced_saves(page.replace('createPageRefresh(refresh,()=>content.dataset.refreshSeconds)',
                                                 'createPageRefresh(trackFixtureRefresh(refresh),()=>content.dataset.refreshSeconds)')
                                    .replace('if(!pendingSaves.size) void pageRefresh.refresh(true);',
                                             "traceFixtureSave('settled saves='+pendingSaves.size);"
                                             + 'if(!pendingSaves.size) refreshAfterSave(pageRefresh);'))
                for show, page in pages.items()}
    return pages


# Each mark records one save stage for the failure message of nextSaveRefresh.
SAVE_STAGE_MARKS = {
    'const pendingSaves=new Map(),recovering=new Map();':
        'const pendingSaves=new Map(),recovering=new Map();'
        + 'window.fixtureSavePage=()=>({saves:pendingSaves.size,rowMotion:view.hasActiveRowAnimations});',
    'await saved(result);': "traceFixtureSave('saved start');await saved(result);traceFixtureSave('saved end');",
    'await finished(conflict,result);':
        "traceFixtureSave('finished start');await finished(conflict,result);traceFixtureSave('finished end');",
    "if(outcome==='later') await afterRowAnimations(applySaved);":
        "if(outcome==='later'){traceFixtureSave('later wait');await afterRowAnimations(applySaved);"
        + "traceFixtureSave('later applied');}",
}


def _traced_saves(page: str) -> str:
    """Add the save stage marks; each page anchor must occur once."""
    for anchor, marked in SAVE_STAGE_MARKS.items():
        if page.count(anchor) != 1:
            raise AssertionError(f'The save stage anchor is not unique in the page: {anchor}')
        page = page.replace(anchor, marked)
    return page


class ReviewWatchFixtureCache(review_page.ReviewSnapshotCache):
    def check_once(self) -> None:
        remaining = iter((True, False))

        def wait(_interval: float) -> bool:
            if not next(remaining):
                self._stop.set()
            return False

        with patch.object(self.readers.review.ready, 'wait', side_effect=wait):
            self._update()
        self._stop.clear()


@dataclass(frozen=True)
class ReviewFirefox:
    send: Callable[..., object]
    page_load_strategy: str

    def __call__(self, name: str, **parameters: object) -> object:
        return self.send(name, **parameters)


class ReviewPageFixture(unittest.TestCase):
    fixture: test_change_page.ChangePageTests = test_change_page.ChangePageTests("runTest")

    browser_session: ClassVar[tuple[Callable[..., object], ExitStack] | None] = None

    root: Path = Path()

    status: change_page.DeliveryStatus = change_page.DeliveryStatus(Path())

    def use_legacy_change_index(self) -> None:
        """Supply Change rows to browser probes for an older Review tab."""
        if 'id="filter-type-change"' in review_page.SHELL_FILTERS:
            return

        def listed(item: review_items.ReviewItem) -> bool:
            return review_page.shows_on_review(item) and not review_items.on_list(item)

        _ = self.enterContext(patch.object(review_page, 'listed_in_review', listed))
        kind = review_items.ReviewType.CHANGE
        chip = record_table.Chip(kind, review_page.icon(kind) + 'Changes')
        for_you, *other = review_page.SHELL_TYPE_CHIPS
        current = record_table.chip_row('Type', review_page.SHELL_TYPE_CHIPS, 'all')
        chips = (for_you, chip, *other)
        legacy = record_table.chip_row('Type', chips, 'all')
        _ = self.enterContext(patch.object(review_page, 'SHELL_TYPE_CHIPS', chips))
        _ = self.enterContext(patch.object(review_page, 'SHELL_FILTERS', review_page.SHELL_FILTERS.replace(
            current, legacy, 1)))

    def refusal_studio_body(self, snapshot: review_page.ReviewSnapshot, key: str) -> tuple[bytes, str]:
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        studio_item = f'{destination.keeper}/L{destination.number}'
        body = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=studio_item)
        return body, page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(
            destination.keeper, destination.number, only_item=True)

    def refusal_answer(self, snapshot: review_page.ReviewSnapshot, key: str, words: str) -> str:
        body, _ = self.refusal_studio_body(snapshot, key)
        self.assertIn(b'value="answer"', body)
        revision = re.search(rb'name="revision" value="([^"]+)"', body)
        assert revision is not None
        return self.body(key, 'answer', words) + '&' + urlencode({'revision': revision[1].decode()})

    def file_refusal(self, unit: staff.StaffRow, tool: str = 'refusal', *,
                     command: str = 'mv old new') -> update_registration.QuestionRecord:
        draft = update_registration.RefusalQuestion(
            f'{unit.id}/{unit.current_session}/{tool}', 'The unit tried to move it.', command,
            'The permission check refused the command.', 'The archive needs the file.',
            (update_registration.RefusalAnswer('Move it', 'The archive gets the file.'),
             update_registration.RefusalAnswer('Keep it', 'The file stays here.')), 'Move the file?')
        return update_registration.file_refusal_question(unit, datetime.now(user_zone()), draft)

    def assert_command_only_in_closed_detail(self, body: bytes, command: str) -> None:
        """The command shows only inside the closed Refused command detail."""
        start = body.index(b'<details class="refusal-command"><summary>Refused command</summary>')
        end = body.index(b'</details>', start) + len(b'</details>')
        block = page_frame.copy_code_block(command).encode()
        self.assertNotIn(b'<details class="refusal-command" open', body)
        self.assertIn(block, body[start:end])
        self.assertNotIn(block, body[:start] + body[end:])

    def reopen_legacy_refusal(self, record: update_registration.QuestionRecord) -> update_registration.QuestionRecord:
        saved = update_registration.read_question_record(record.path, record.owner)
        first = saved.item.get('permission_refusals', [])
        identity = f'{self.fixture.unit.id}/{self.fixture.unit.current_session}/second'
        item = replace(saved, status='open', item={
            **saved.item, 'permission_refusals': [*first, identity], 'permission_refusals_settled': first,
            'permission_refusal_reopened_by': identity,
            'question': saved.item.get('question', '') + '\n\nThe work stopped again.',
        })
        update_registration.write_question_record(item)
        answer_sources.file_saved_question(item, staff.snapshot())
        return item

    def deliver_review_message(self, delivery: review_page.ReviewActionDelivery,
                               status: change_page.DeliveryStatus) -> None:
        assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
        assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
        change_page.deliver(delivery, status)

    def card_details(self, item: review_items.ReviewItem) -> str:
        snapshot = review_page.build_snapshot(self.root)
        assets: dict[str, str] = {}
        review_page.retain_asset(item, assets)
        inputs = review_page.ReviewBodyInputs(snapshot.browser, snapshot.members, snapshot.words_rows,
            assets, snapshot.zone, snapshot.names)
        return review_page.details(item, inputs)

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        _ = self.enterContext(fsync_skipped())
        self.fixture = test_change_page.ChangePageTests('runTest')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.set_up_review(changes=3)
        self.fixture.page = change_page.ReviewPage(
            self.fixture.review_list, self.fixture.production, ('C1', 'C2', 'C3'), 'selected-fixture')
        self.configure_review()

    def configure_review(self) -> None:
        config = self.fixture.temporary / 'config'
        _ = write_config_fixture(config / "send.conf")
        _ = write_config_fixture(config / "production.conf", "question_title_max_chars=100\n")
        _ = write_config_fixture(config / "console.conf",
            "status.round_trip_limit_seconds=1\nstatus.render_limit_seconds=1\n"
            + "status.reading_delay_seconds=1\nstatus.review.age_limit_seconds=45\n")
        _ = write_config_fixture(config / "review_links.conf",
            "review_words_rows=4\nlater_soon_minutes=60\nlater_morning=09:00\n"
            + "later_week_day=Monday\nlater_week_time=09:00\npark_time_step_minutes=15\n"
            + "frame_retry_seconds=2\ncard_fade_out_ms=450\ncard_fade_in_ms=600\n")
        self.root = self.fixture.root
        _ = change_page.console_folder(self.root)
        self.status = change_page.DeliveryStatus(self.root)
        document = self.fixture.production.read_text()
        _ = self.fixture.production.write_text(document+'- **Merge branch:** main\n')

    def question(self, title: str = 'Which layout should the page use?') -> str:
        return self.fixture.file_user_question(title)

    def ready_submission_recipient(self) -> staff.StaffRow:
        doc = self.fixture.production
        issues = doc.parent / 'native-proposals'
        _ = doc.write_text(doc.read_text() + f'> **Status: PRODUCTION — running.**\n- **Proposals:** {issues}\n')
        owner = staff.snapshot().by_doc(local_machine(), doc)
        assert owner is not None
        return owner

    def submission_request(self, kind: new_item_dialog.SubmissionKind, recipient: staff.StaffId
                           ) -> new_item_dialog.NewItemRequest:
        return new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-{kind}-{recipient}', kind, recipient,
                                              f'Check the {kind} record.', new_item_dialog.NoEvidence())

    def check_response_delivery_failure(self, *, lost: bool) -> None:
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=30\n')
        owner = self.ready_submission_recipient()
        with legacy_question_store():
            sent = review_submissions.submit(self.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        with patch.object(answer_sources, 'file_saved_submission'):
            self.assertTrue(review_submissions.answer(sent.key, 'Use the wide layout.', sent.owner))
        receipt = serve.SavedReviewAttempt(
            words_saved=True, hold_id='a'*24,
            response_delivery=serve.ResponseFeedbackDeliveryTarget(sent.key, sent.path, 'Thank you for the answer.'),
            delivery_outcome=serve.ReviewDeliveryInProgress('a'*24))
        pending = {'pending': True, **receipt.reply_fields()}
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),heldFetch=window.fetch,failures=[];
 const content=document.querySelector('[data-review]'),lost=LOST;
 const row=()=>content.querySelector('[data-list-item][data-type="response"]');
 const empty={version:'after-save',index:{n:[],r:[]},facts:pageRefreshFacts()};
 const key=row().dataset.key;
 let reads=0,finish;
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath) failures.push('A saved Response needs no report from the page.');
  if(String(url).endsWith('/'+'a'.repeat(24))){
   reads++;
   if(lost && reads===1) return Promise.reject(new TypeError('Lost reply.'));
   if(reads===(lost ? 2 : 1)) return Promise.resolve(Response.json(PENDING_REPLY,
    {status:202,headers:{'X-Send-Hold':'pending'}}));
   return new Promise(resolve=>{finish=resolve;});
  }
  const query=new URL(url,location.href).searchParams;
  if(query.get('version')==='1' || query.has('index')) return Promise.resolve(Response.json(empty));
  return heldFetch(url,options);
 };
 try{
  row().querySelector('.list-toggle').click();
  const form=await readyReviewCard(row()),words='Thank you for the answer.';
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="read"]'));
  const toast=()=>top.document.querySelector('[data-send-undo]');
  await until(()=>toast()?.getAnimations().length,'The Undo toast did not show.');
  toast().getAnimations()[0].finish();
  await until(()=>content.dataset.version===empty.version,'The refreshed index did not arrive.');
  await until(()=>finish,'The server did not receive the next result read.');
  if(reviewDraftWords(key)) failures.push('The draft stayed after the save.');
  if(row() && recordIsOpen(row())) failures.push('The card stayed open after the save.');
  if(content.querySelector('.review-drafts') || /Delivery failed|Save failed|Got it/.test(content.innerText))
   failures.push('A pending message needs no action on the page.');
  finish(Response.json({answer:'feedback sent',words_saved:true,detail_closed:true},{headers:{'X-Send-Hold-Outcome':'result'}}));
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        probe = probe.replace('PENDING_REPLY', json.dumps(pending)).replace('LOST', json.dumps(lost))
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    def check_response_refusal_notice(self, *, retry: bool) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=30\n')
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),heldFetch=window.fetch,failures=[];
 const retry=RETRY,content=document.querySelector('[data-review]'),reason='This item changed.';
 const responseRow=()=>content.querySelector('[data-list-item][data-type="response"]');
 const first=responseRow(),key=first.dataset.key;
 const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
 const fresh={version:'after-close',index:retry ? index : {...index,r:index.r.filter(row=>row[0]!==key)},facts:pageRefreshFacts()};
 const other=()=>content.querySelector('[data-list-item][data-key="page-owner/C1"]');
 const toast=()=>top.document.querySelector('[data-send-undo]');
 let refused=false;
 window.fetch=(url,options)=>{
  if(String(url).endsWith('/'+'a'.repeat(24))){
   const headers={'X-Send-Hold-Outcome':'result'};
   if(refused) return Promise.resolve(Response.json(
    {answer:'feedback sent',words_saved:true,detail_closed:true,state:'Done'},{headers}));
   refused=true;
   return Promise.resolve(Response.json({reason},{status:409,headers}));
  }
  const query=new URL(url,location.href).searchParams;
  if(refused && (query.has('index') || query.get('version')==='1')) return Promise.resolve(Response.json(fresh));
  return heldFetch(url,options);
 };
 try{
  first.querySelector('.list-toggle').click();
  const form=await readyReviewCard(first),words='These words belong to the Response.';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>toast()?.getAnimations().length,'The Undo toast did not show.');
  other().querySelector('.list-toggle').click();
  const otherForm=await readyReviewCard(other()),otherWords='These words belong to the Change.';
  otherForm.elements.feedback.value=otherWords;
  otherForm.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  toast().getAnimations()[0].finish();
  await until(()=>content.dataset.version===fresh.version,'The index did not refresh after the refusal.');
  const notice=()=>content.querySelector('[data-unsaved-review-key="'+CSS.escape(key)+'"]');
  const draft=notice()?.querySelector('textarea[data-review-draft]');
  if(!draft?.getClientRects().length || draft.value!==words || !draft.closest('section')?.textContent.includes(reason))
   failures.push('The refused Response shows its words after the user opens another card.');
  if(!recordIsOpen(other()) || recordDetails(other()).querySelector('[name="feedback"]').value!==otherWords)
   failures.push('The other card keeps its own words.');
  if(retry){
   responseRow().querySelector('.list-toggle').click();
   const recovered=await readyReviewCard(responseRow());
   if(recovered.elements.feedback.value!==words) failures.push('The form restores the refused words.');
   recovered.requestSubmit(recovered.querySelector('[value="read"]'));
   await until(()=>toast()?.getAnimations().length,'The retry did not request a hold.');
   await until(notice,'The retry did not show the draft after the fade.');
   if(notice()?.querySelector('textarea')?.value!==words)
    failures.push('The notice keeps the words until the retry is confirmed.');
   toast().getAnimations()[0].finish();
   await until(()=>!recovered.dataset.sending,'The retry did not finish.');
   if(notice()) failures.push('The confirmed retry removes the refusal notice for its words.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root).replace('</body>', probe.replace('RETRY', json.dumps(retry))+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    def long_review_with_response(self) -> str:
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=0\n')
        owner = self.ready_submission_recipient()
        with legacy_question_store():
            sent = review_submissions.submit(self.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        # Exercise the Review response before a List migration.
        with patch.object(answer_sources, 'file_saved_submission'):
            self.assertTrue(review_submissions.answer(sent.key, 'Use the wide layout.', sent.owner))
        items = review_items.read(self.root)
        change = next(item for item in items if item.type == review_items.ReviewType.CHANGE)
        rows = [*items, *(replace(change, key=f'change-{number}', id=f'C{number}', title=f'Check layout change {number}')
                          for number in range(4, 85))]
        with patch_snapshot_records(rows):
            return browser_markup(self.root)

    def change_with_unread_answer(self) -> str:
        key = 'page-owner/C1'
        delivery, _ = review_page.submit(self.root, self.body(key, 'question', 'Did the check pass?'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        pending = self.status.slots(delivery.page, delivery.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        with patch.object(answer_sources, 'file_saved_review'):
            self.assertTrue(change_page.answer_item(key, 'The check passed.', pending.question_id, self.status))
        return key

    def check_not_saved_list(self, steps: str, *, card_key: str = '', listing: bytes | None = None) -> None:
        self.use_legacy_change_index()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[],content=document.querySelector('[data-review]');
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const requests=[],filings=[];
 window.fetch=(url,options)=>{
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  if(url===reviewSaveFailurePath)
   return new Promise(respond=>filings.push({respond,body:new URLSearchParams(options.body)}));
  if(options?.method==='POST') return new Promise(resolve=>requests.push(resolve));
  if(new URL(url,location.href).searchParams.get('version')==='1')
   return Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}));
  return realFetch(url,options);
 };
 const refuse=(request,status,reason,failedAttempt)=>requests[request](Response.json({reason,failure_attempt:failedAttempt},{status}));
 const row=key=>content.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
 const open=async row=>{
  row.querySelector('.list-toggle').click();
  return readyReviewCard(row);
 };
 const inline=key=>content.querySelector('[data-unsaved-review-key="'+CSS.escape(key)+'"]');
 const entry=key=>reviewDrafts.get(key);
 const noAlert=()=>!/(Save failed at|save-holder)/.test(content.innerText);
 const visibleReason=reason=>content.innerText.includes(reason);
 const currentForm=key=>recordDetails(row(key))?.querySelector('[data-review-form]');
 try{
  top.document.body.style.margin='0';
  frameElement.style.cssText='display:block;width:100vw;height:100vh;border:0';
  await nextFrame(2);
  const cardKey=CARD_KEY;
  const card=cardKey ? row(cardKey) : content.querySelector('[data-list-item][data-type="response"]');
  const key=card.dataset.key,form=await open(card);
  const words='Keep these draft words.';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  STEPS
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        script = probe.replace('CARD_KEY', json.dumps(card_key)).replace('STEPS', steps)
        markup = self.long_review_with_response().replace('</body>', script+'</body>')
        if listing is None:
            self.assertEqual(firefox_probe_results(markup.encode(), window_size=(1440, 900)), [[]])
        else:
            from scripts.review_links.test_page_frame import window_probe_results

            pages = {review_page.PAGE_PATH: markup.encode(), list_page.PAGE_PATH: listing}
            self.assertEqual(window_probe_results(pages, review_page.PAGE_PATH, 'firefox'), [[]])

    def check_not_saved_snapshot_retry(self, page: str, initial: dict[str, object], fresh: dict[str, object],
                                       steps: str, *, other_key: str = 'page-owner/C2') -> None:
        setup = r"""
  const fetchSnapshot=window.fetch,posts=[],replies=[];
  window.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(options?.method!=='POST') return fetchSnapshot(url,options);
   posts.push(new URLSearchParams(options.body));
   return new Promise(resolve=>replies.push(resolve));
  };
  const card=key=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  const open=async key=>{
   const row=card(key);
   row.querySelector('.list-toggle').click();
   return readyReviewCard(row);
  };
  const refuse=async key=>{
   await until(()=>posts.length===1,'the first POST');
   await open(OTHER_KEY);
   shown='fresh';
   replies[0](Response.json({reason:'this item changed while Review was open.'},{status:409}));
   await until(()=>document.querySelector('[data-review]').dataset.version===snapshots.fresh.version,'the refreshed index');
   return open(key);
  };
""".replace('OTHER_KEY', json.dumps(other_key))
        self.assertEqual(firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, setup+steps)), [[]])

    def assert_index_title(self, item: review_items.ReviewItem, title: str) -> None:
        members = staff.snapshot()
        entry = review_page.card_entry(item, members, staff_names.StaffNames(members), user_zone())
        self.assertEqual(entry['title'], title)
        self.assertEqual(unpack_index(review_page.index_json([entry]))[0]['title'], title)

    def investigation(self, ready: bool = True, *, kind: InvestigationKind = InvestigationKind.INVESTIGATION
                      ) -> investigation.Investigation:
        item = investigation.write_record(self.fixture.unit.id, 'Why did the gate stop?', 'Read the gate log.',
                                  waiting_why='The owner must complete the investigation.', kind=kind)
        return investigation.answer(item.owner,item.id,'The test failed. The repair is ready.') if ready else item

    def legacy_investigation(self, *, kind: InvestigationKind = InvestigationKind.INVESTIGATION) -> investigation.Investigation:
        """Keep the answer on Review when List filing fails."""
        with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
            return self.investigation(kind=kind)

    def decisions(self) -> tuple[str, str]:
        """File one proposal and one efficiency for the page owner; return their Review keys."""
        folder = self.fixture.temporary / 'decision-proposals'
        folder.mkdir()
        _ = (folder / 'P1.md').write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
            +f'proposed_by: {self.fixture.unit.id}\nproposal_id: P1\ndate_created: 2026-11-01\n---\n'
            +'# Smaller checks\n\nRun fewer checks.\n')
        ledger = self.fixture.temporary / 'decision-efficiency.md'
        _ = ledger.write_text('- 2026-11-01 tests: Faster checks — proposed\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text()+f'- **Proposals:** {folder}\n- **Efficiency ledger:** {ledger}\n')
        items = review_items.read(self.root)
        return (next(item.key for item in items if item.type == review_items.ReviewType.PROPOSAL),
                next(item.key for item in items if item.type == review_items.ReviewType.EFFICIENCY))

    def assert_studio_report(self, snapshot: review_page.ReviewSnapshot, key: str, url: str) -> None:
        request = console.NewsRequest(self.root)
        with self.subTest(key=key, boundary='table'):
            self.assertNotIn(key, {entry['key'] for entry in snapshot.entries})
            self.assertNotIn(key.encode(), snapshot.full_index.body)
        with self.subTest(key=key, boundary='body'):
            with self.assertRaises(review_page.OpenStudioReport) as body:
                _ = snapshot.body(key)
            self.assertEqual(body.exception.url, url)
        with self.subTest(key=key, boundary='card'):
            with self.assertRaises(review_page.OpenStudioReport) as card:
                _ = snapshot.linked_card(self.root, key)
            self.assertEqual(card.exception.url, url)
            self.assertEqual(snapshot.filed_item_url(self.root, key, include_done=True), url)
        with self.subTest(key=key, boundary='badge'):
            for source in (snapshot, None):
                self.assertFalse(any(entry.startswith(key + '/')
                                     for entry in review_page.waiting_items(request, snapshot=source)))

    def assert_filed_decision(self, snapshot: review_page.ReviewSnapshot, key: str,
                              kind: list_records.ReportKind) -> list_records.ListItem:
        destination = snapshot.records[key].moved_report
        assert isinstance(destination, list_destination.ListDestination), key
        row = list_records.load(destination.keeper, f"L{destination.number}")
        assert isinstance(row.report, list_records.ListReport), row.id
        self.assertEqual((row.report.kind, row.report.evidence_key), (kind, key))
        self.assertEqual(list_records.item_type(row), list_records.TYPE_BY_REPORT[kind])
        self.assert_studio_report(snapshot, key, review_page.filed_item_target(destination, snapshot.item_targets).studio_url())
        return row

    def body(self, key: str, outcome: str, words: str = '') -> str:
        token, initial = change_browser.browser_manifest(change_page.console_folder(self.root))
        browser = change_page.ReviewBrowser(token,initial)
        return urlencode({'row':key,'token':change_browser.row_token(browser,key),'outcome':outcome,'feedback':words})

    def card_body(self, snapshot: review_page.ReviewSnapshot, key: str, outcome: str, words: str = '') -> str:
        fields = self.body(key, outcome, words)
        if not review_page.shows_on_review(item := snapshot.records[key]):
            return fields + '&' + urlencode({'revision': review_page.record_revision(item, snapshot.assets, snapshot.members)})
        revision = re.search(rb'name="revision" value="([^"]+)"', snapshot.body(key))
        return fields+'&'+urlencode({'revision':revision[1].decode()}) if revision else fields

    def prepare_list_handoff(self, *changes: str) -> staff.StaffId:
        keeper = fixture_member('producer', name='morty').id
        seed = the_list.add(keeper, 'Keep the existing List open', owner=self.fixture.unit.id,
                            source='test', changes={})
        with patch.object(change_review, '_commit'):
            for change in changes:
                change_review.record_review_log(self.fixture.review_list, change, f'moved to List item {seed.number + 1}',
                                                self.fixture.production)
        return keeper

    def file_list_handoff(self, keeper: staff.StaffId) -> Path:
        report = list_records.ListReport(list_records.ReportKind.CHANGE, 'page-owner/C1', 'Check the moved change.')
        saved = the_list.file_report(keeper, report, 'Check the moved change', owner=self.fixture.unit.id,
                                     producer=keeper, unit='', source='test')
        return list_records.folder(keeper) / f'L{saved.number}.md'

    def done_change_and_list_item(self) -> tuple[staff.StaffId, str, str]:
        with patch.object(change_review, '_commit'):
            _ = change_review.save_verdict(self.fixture.review_list, 'C1', 'works', self.fixture.production)
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Follow up on the change', owner=self.fixture.unit.id, source='test', changes={})
        return keeper, item.id, 'page-owner/C1'

    def completed_list_investigation(self) -> tuple[staff.StaffId, str, str, Path]:
        owner = self.fixture.unit.id
        report = investigation.write_record(owner, 'Original cause', 'Why did it stop?',
                                    waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(owner, report.id, 'The cause is known.')
        _ = investigation.mark_read(owner, report.id)
        path = investigation.review_record_path(owner, report.id)
        keeper = fixture_member('producer', name='morty').id
        key = f'investigation/{owner}/{report.id}'
        item = the_list.add(keeper, 'Follow up on the investigation', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, item.id, (key,), source='test')
        return keeper, item.id, key, path

    def linked_question_copies(self) -> tuple[staff.StaffId, str, str, update_registration.QuestionRecord, Path]:
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Follow up on the question', owner=self.fixture.unit.id, source='test', changes={})
        key = self.question('Current question copy')
        _ = the_list.link(keeper, item.id, (key,), source='test')
        current = update_registration.read_question_record(self.question_path(key))
        archive = current.path.parent / 'archive' / current.path.name
        archive.parent.mkdir()
        archived = replace(current, path=archive, status='closed',
                           item={**current.item, 'text': 'Archived question copy', 'since': '2026-11-13T12:00'})
        update_registration.write_question_record(archived)
        return keeper, item.id, key, current, archive

    def assert_list_scan_failure_rebuilds_snapshot(self, *, unreadable_folder: bool) -> None:
        keeper = self.prepare_list_handoff('C1')
        path = self.file_list_handoff(keeper)
        unknown_folder = list_records.folder(staff.StaffId('unindexed-list-keeper'))
        unknown_folder.mkdir(parents=True)
        reported = threading.Event()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, interval=0.02,
                                                report=lambda _line: reported.set())
        self.addCleanup(cache.close)
        previous = cache.get()
        self.assertEqual(previous.notices, ())
        self.assertNotIn('page-owner/C1', {entry['key'] for entry in previous.entries})
        index = the_list.handoff_index_path()
        good_index = index.read_bytes()
        stamps = index.with_suffix('.stamps')
        good_stamps = stamps.read_bytes()
        good_row = path.read_bytes()
        iterdir = Path.iterdir

        def read_folder(folder: Path) -> Iterator[Path]:
            if folder == unknown_folder or (unreadable_folder and folder == path.parent):
                raise PermissionError('The fixture List folder is unreadable.')
            return iterdir(folder)

        if unreadable_folder:
            (path.parent / 'changed').touch()
        else:
            atomic_file.write_bytes_atomic(path, b'This List record has no frontmatter.')
        failed = path.parent if unreadable_folder else path
        with (patch.object(Path, 'iterdir', autospec=True, side_effect=read_folder),
              patch.object(review_save_bug, 'file_source_failure') as file_bug,
              patch.object(review_page, 'build_snapshot', wraps=review_page.build_snapshot) as full,
              self.assertLogs(review_page.__name__, level='WARNING') as log):
            cache.start()
            self.assertTrue(reported.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
            cache.close()
            full.assert_called_once_with(self.root, prepared=ANY)
        current = cache.get()
        self.assertIn(f'Could not load {failed}.', current.notices)
        self.assertIn(f'Could not load {unknown_folder}.', current.notices)
        self.assertIn('page-owner/C2', current.records)
        file_bug.assert_called_once()
        self.assertEqual(file_bug.call_args.args[0], str(failed))
        self.assertEqual(index.read_bytes(), good_index)
        self.assertEqual(stamps.read_bytes(), good_stamps)
        line, = log.output
        self.assertIn('Review List handoff update (', line)
        self.assertIn('A List handoff source could not be read.', line)
        if not unreadable_folder:
            atomic_file.write_bytes_atomic(path, good_row)
        with patch.object(review_save_bug, '_send', return_value="sent to morty") as send:
            review_save_bug.file_source_failure(str(failed), 'The List source was unreadable.')
            restored = review_page.build_snapshot(self.root)
        self.assertNotIn(f'Could not load {failed}.', restored.notices)
        self.assertEqual(review_save_bug.failed_sources(), set())
        first, clear = (cast(str, call.args[0]) for call in send.call_args_list)
        self.assertIn(review_save_bug.LOAD_TITLE, first)
        self.assertIn('Review loads work again', clear)

    def question_sequence_path(self) -> Path:
        state = self.fixture.temporary / "showrunner-state"
        self.assertEqual(record_store.state_root(), state)
        return state / "record-ids" / "question.water"

    def question_path(self, key: str) -> Path:
        source = next(item.source for item in review_items.read(self.root) if item.key == key)
        assert isinstance(source, review_items.QuestionSource)
        return source.record.path

    def browser_snapshot(self, records: list[review_items.ReviewItem]) -> tuple[str, dict[str, object]]:
        """Render the page for these records, with the data its fetches read."""
        with patch_snapshot_records(records):
            built = review_page.build_snapshot(self.root)
        return built.render(show='all').decode(), {
            'version': built.version, 'facts': built.facts(), 'index': built.index_response().decode(),
            'bodies': {key: built.body(key).decode() for key, item in built.records.items()
                       if review_page.shows_on_review(item)}}

    def studio_card_refresh_probe(self, steps: str) -> None:
        key = self.change_with_unread_answer()
        snapshot = review_page.build_snapshot(self.root)
        card = snapshot.body(key, view=review_page.ReviewBodyView.CARD)
        revision = re.search(rb'name="revision" value="([^"]+)"', card)
        self.assertIsNotNone(revision)
        assert revision is not None
        fresh = card.replace(revision[0], b'name="revision" value="fresh-revision"', 1)
        probe = r"""<div data-list-review-dialog><iframe style="width:960px;height:800px"></iframe></div><script>
(async()=>{
 const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
 const frame=document.querySelector('iframe');
 const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 frame.src='/reload';
 await loaded;
 const win=frame.contentWindow,doc=frame.contentDocument;
 const form=()=>doc.querySelector('[data-review-form]');
 const original=form(),field=original.elements.feedback,revision=()=>form().elements.revision.value;
 const show=doc.querySelector('[data-show-record-updates]');
 const fresh=()=>new win.Response(FRESH_CARD);
 const refresh=()=>win.dispatchEvent(new win.MessageEvent('message',
  {source:window,origin:location.origin,data:'console-shown'}));
 const frames=()=>new Promise(resolve=>win.requestAnimationFrame(()=>win.requestAnimationFrame(resolve)));
 WAIT_FOR_BROWSER_STATE
 win.matchMedia=()=>({matches:true});
 try{
STEPS
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        probe = probe.replace("WAIT_FOR_BROWSER_STATE", WAIT_FOR_BROWSER_STATE).replace("STEPS", steps)
        probe = probe.replace("FRESH_CARD", json.dumps(fresh.decode()).replace('</', '<\\/'))
        self.assertEqual(self.firefox_probe_results(probe.encode(), reload_page=pasted_image.with_assets(card)), [[]])

    def long_log_records(self, extra: int = 0) -> list[review_items.ReviewItem]:
        """Return three change rows; change-2 has a log of 40 entries plus extra newer entries."""
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        start = datetime(2026, 11, 1, 9, tzinfo=ZoneInfo('UTC'))
        log = tuple(review_events.ReviewLog(start + timedelta(minutes=index), change.owner,
                                            f'Log entry {index}. The producer reports a completed check.')
                    for index in range(40 + extra))
        return [replace(change, key=f'change-{number}', id=f'C{number}', title=f'Review change {number}',
                        source_unit=change.owner, state=review_items.ReviewState.OPEN,
                        log=log if number == 2 else change.log)
                for number in range(1, 4)]

    def assert_saved_detail_keeps_the_open_log_position(self, reply: str) -> None:
        self.use_legacy_change_index()
        """Save feedback on the open row with a scrolled log; the new detail has one more log entry."""
        (page, initial), (_, fresh) = (self.browser_snapshot(self.long_log_records()),
                                       self.browser_snapshot(self.long_log_records(extra=1)))
        steps = r"""
  frameElement.style.width='1440px';frameElement.style.height='800px';
  await nextFrame(2);
  const pageFetch=window.fetch,originalRow=row(2);
  window.fetch=async(url,options={})=>{
   if(options.method!=='POST') return pageFetch(url,options);
   // Hold the reply until the table removes the original row.
   await until(()=>!originalRow.isConnected,'the original row to leave');
   shown='fresh';
   return Response.json({answer:'saved',words_saved:true,version:snapshots.fresh.version,delivery_pending:false,state:'Waiting',REPLY});
  };
  row(2).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(2));
  const openLog=()=>recordDetails(row(2))?.querySelector('.list-log-scroll');
  const log=openLog(),entries=log.querySelectorAll('[data-log-index]').length;
  log.scrollTop=Math.round(log.scrollHeight/2);
  await nextFrame(2);
  const logTop=log.getBoundingClientRect().top;
  const first=[...log.querySelectorAll('[data-log-index]')].find(entry=>entry.getBoundingClientRect().bottom>logTop);
  const index=first.dataset.logIndex,offset=first.getBoundingClientRect().top-logTop;
  check(log.scrollTop>0,'The log scrolls before the save.');
  form.elements.feedback.value='Check the log.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  let restored=false;
  window.addEventListener('review-log-restored',event=>{
   if(event.detail===originalRow.dataset.key) restored=true;
  });
  form.requestSubmit(form.querySelector('[value="feedback"]'));
  await until(()=>restored && openLog()?.querySelectorAll('[data-log-index]').length>entries,
   'Review to restore the log position with the saved entry');
  const savedLog=openLog(),entry=savedLog.querySelector('[data-log-index="'+index+'"]');
  const found=entry.getBoundingClientRect().top-savedLog.getBoundingClientRect().top;
  check(savedLog!==log,'The saved detail replaces the log.');
  check(savedLog.scrollTop>0 && Math.abs(found-offset)<1,
   'The log keeps its first visible entry at the same place. Expected '+offset+' px, found '+found+' px.');
""".replace('REPLY', reply)
        markup = snapshot_probe_page(page, {'initial': initial, 'fresh': fresh}, steps)
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    def assert_own_save_keeps_the_open_row(self, opener: str) -> None:
        self.use_legacy_change_index()
        """Open change-15 with the opener, save feedback, and check the row stays open at the same pixel."""
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'change-{number}', id=f'C{number}', title=f'Review change {number}',
                           state=review_items.ReviewState.OPEN) for number in range(1, 31)]
        waiting = [replace(record, state=review_items.ReviewState.WAITING) if record.key == 'change-15' else record
                   for record in records]
        (page, initial), (_, fresh) = self.browser_snapshot(records), self.browser_snapshot(waiting)
        steps = r"""
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await nextFrame(2);
  const pageFetch=window.fetch;
  window.fetch=async(url,options={})=>{
   if(options.method!=='POST') return pageFetch(url,options);
   const saved=document.createElement('template');saved.innerHTML=snapshots.initial.bodies['change-15'];
   saved.content.querySelector('form').remove();
   saved.content.querySelector('[data-review-body]').insertAdjacentHTML('afterbegin','<p>The saved words.</p>');
   return Response.json({answer:'saved',words_saved:true,version:snapshots.fresh.version,delivery_pending:false,state:'Waiting',
    detail_html:saved.innerHTML});
  };
  OPENER
  await until(()=>row(15) && recordIsOpen(row(15)),'the open row');
  const form=await readyReviewCard(row(15));
  form.elements.feedback.value='Check the header.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  const top=row(15).getBoundingClientRect().top;
  form.requestSubmit(form.querySelector('[value="feedback"]'));
  const shows=()=>row(15) && recordDetails(row(15))?.textContent.includes('The saved words.');
  await until(()=>shows() || !row(15),'the saved detail or a removed row');
  for(let count=0;count<5;count++) await nextFrame(2);
  check(Boolean(row(15)) && recordIsOpen(row(15)),'After the save, the open row is still on the page.');
  check(!row(15) || Math.abs(row(15).getBoundingClientRect().top-top)<1,'After the save, the open row stays at the same pixel.');
""".replace('OPENER', opener)
        markup = snapshot_probe_page(page, {'initial': initial, 'fresh': fresh}, steps)
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    def handed_change_page(self, *, stale: bool = False) -> bytes:
        self.use_legacy_change_index()
        """Return a probe page whose change-15 feedback save waits for finishSave().

        With stale, the page also serves a 'stale' snapshot: a new version that still shows change-15 Open.
        """
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'change-{number}', id=f'C{number}', title=f'Review change {number}',
                           state=review_items.ReviewState.OPEN) for number in range(1, 31)]
        waiting = [replace(record, state=review_items.ReviewState.WAITING) if record.key == 'change-15' else record
                   for record in records]
        (page, initial), (_, fresh) = self.browser_snapshot(records), self.browser_snapshot(waiting)
        snapshots = {'initial': initial, 'fresh': fresh}
        if stale:
            renamed = [replace(record, title='Renamed change 3') if record.key == 'change-3' else record
                       for record in records]
            snapshots['stale'] = self.browser_snapshot(renamed)[1]
        return snapshot_probe_page(page, snapshots, r"""
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await nextFrame(2);
  const pageFetch=window.fetch;
  let finishSave;
  window.fetch=async(url,options={})=>{
   if(options.method!=='POST') return pageFetch(url,options);
   const saved=document.createElement('template');saved.innerHTML=snapshots.initial.bodies['change-15'];
   saved.content.querySelector('form').remove();
   saved.content.querySelector('[data-review-body]').insertAdjacentHTML('afterbegin','<p>The saved words.</p>');
   const reply=Response.json({answer:'saved',words_saved:true,version:snapshots.fresh.version,delivery_pending:false,state:'Waiting',
    detail_html:saved.innerHTML});
   return new Promise(resolve=>{finishSave=()=>resolve(reply);});
  };
  const follow=async key=>{
   const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
   location.hash=new URLSearchParams({item:key});
   await changed;
   for(let count=0;count<10;count++) await nextFrame(2);
  };
  const open15=()=>Boolean(row(15)) && recordIsOpen(row(15));
  await follow('change-15');
  await until(open15,'the open row');
  const form=await readyReviewCard(row(15));
  const saved=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{if(!form.dataset.sending){observer.disconnect();resolve();}});
   observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
  });
  form.elements.feedback.value='Check the header.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="feedback"]'));
  AFTER_SUBMIT
""")

    def assert_relink_after_own_save_hides_the_row(self, leave: str) -> None:
        """Save feedback on a linked change, leave its row, then link to it again before the next snapshot."""
        steps = r"""
  finishSave();await saved;
  for(let count=0;count<10;count++) await nextFrame(2);
  check(open15(),'The own save keeps the linked row open.');
  LEAVE
  for(let count=0;count<10;count++) await nextFrame(2);
  check(!row(15),'The handed change leaves the page after its row closes.');
  await follow('change-15');
  check(!row(15),'A new link to the handed change shows no row before the next snapshot.');
""".replace('LEAVE', leave)
        markup = self.handed_change_page().decode().replace('AFTER_SUBMIT', steps).encode()
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    @classmethod
    def firefox(cls) -> Callable[..., object]:
        if cls.browser_session is not None:
            return cls.browser_session[0]
        with ExitStack() as startup:
            send = startup.enter_context(cls.start_firefox())
            _ = startup.callback(setattr, cls, 'browser_session', None)
            session = startup.pop_all()
        cls.addClassCleanup(session.close)

        def command(name: str, **parameters: object) -> object:
            try:
                return send(name, **parameters)
            except Exception as error:
                cls.discard_firefox(error)
                raise

        cls.browser_session = command, session
        return command

    @classmethod
    def discard_firefox(cls, error: Exception) -> None:
        if cls.browser_session is not None:
            try:
                cls.browser_session[1].close()
            except Exception as cleanup_error:
                error.add_note(f'Firefox cleanup failed: {cleanup_error}')

    @classmethod
    @contextmanager
    def start_firefox(cls) -> Generator[ReviewFirefox]:
        with tempfile.TemporaryDirectory(prefix='review-firefox-') as temporary:
            profile = Path(temporary)
            _ = (profile / 'user.js').write_text(FIREFOX_TEST_PREFS)
            environment = {**os.environ, 'MOZ_HEADLESS_WIDTH': '1600', 'MOZ_HEADLESS_HEIGHT': '1100',
                           'XDG_CACHE_HOME': str(profile / 'cache'), 'XDG_STATE_HOME': str(profile / 'state')}
            with launch(['firefox', '--headless', '--no-remote', '--profile', str(profile),
                         '--marionette', 'about:blank'], env=firefox_test_environment(profile, environment),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as browser:
                try:
                    with cls.marionette_commands(browser) as command:
                        yield command
                finally:
                    browser.stop(STOP_WAIT_SECONDS)
                if browser.returncode not in (0, -signal.SIGTERM):
                    raise AssertionError(f'Firefox exited with an error: {browser.returncode}')

    @staticmethod
    @contextmanager
    def marionette_commands(browser: ManagedProcess[bytes]) -> Generator[ReviewFirefox]:
        output = browser.stdout
        assert output is not None
        descriptor = output.fileno()
        log = b''
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        with selectors.DefaultSelector() as startup:
            _ = startup.register(output, selectors.EVENT_READ)
            while startup.select(timeout=max(0, deadline - time.monotonic())):
                chunk = os.read(descriptor, 4096)
                if not chunk:
                    break
                log += chunk
                if re.search(rb'Listening on port (\d+)\b', log):
                    break
                if time.monotonic() >= deadline:
                    break
        if not (match := re.search(rb'Listening on port (\d+)\b', log)):
            raise AssertionError(firefox_start_failure(browser, log.decode(errors='replace')))
        port = int(match[1])

        def drain_output(reader: int) -> None:
            with os.fdopen(reader, 'rb') as stream:
                while stream.read(8192):
                    pass

        threading.Thread(target=drain_output, args=(os.dup(descriptor),), daemon=True).start()
        with (socket.create_connection(('127.0.0.1', port), timeout=TEST_HANG_GUARD_SECS) as connection,
              connection.makefile('rb') as reader):
            def receive() -> object:
                length = bytearray()
                while (character := reader.read(1)) != b':':
                    if not character:
                        raise AssertionError('Firefox closed the Marionette connection.')
                    if not character.isdigit():
                        raise AssertionError('Marionette sent an invalid message length.')
                    length.extend(character)
                size = int(length)
                payload = reader.read(size)
                if len(payload) != size:
                    raise AssertionError('Marionette sent an incomplete message.')
                return cast(object, json.loads(payload))

            sequence = 0

            def command(name: str, *, timeout: float = USE_SESSION_TIMEOUT, **parameters: object) -> object:
                nonlocal sequence
                sequence += 1
                payload = json.dumps([0, sequence, name, parameters]).encode()
                with marionette_limit(connection, timeout), marionette_command(browser, name):
                    connection.sendall(str(len(payload)).encode() + b':' + payload)
                    message = receive()
                if not isinstance(message, list):
                    raise AssertionError(f'{name}: {message}')
                fields = cast(list[object], message)
                if len(fields) != 4 or fields[:3] != [1, sequence, None]:
                    raise AssertionError(f'{name}: {fields}')
                return fields[3]

            _ = receive()
            session = cast(dict[str, dict[str, str]], command('WebDriver:NewSession', pageLoadStrategy='none'))
            _ = command('WebDriver:SetTimeouts', script=30000)
            connection.settimeout(45)
            yield ReviewFirefox(command, session['capabilities']['pageLoadStrategy'])

    @contextmanager
    def firefox_commands(self, url: str) -> Generator[Callable[..., object]]:
        def window_handle(result: object, field: str) -> str:
            handle = cast(dict[str, object], result).get(field) if isinstance(result, dict) else None
            if not isinstance(handle, str) or not handle:
                raise AssertionError(f'Firefox returned an invalid window handle: {result!r}')
            return handle

        def open_tab(send: Callable[..., object]) -> str:
            try:
                original = window_handle(send('WebDriver:GetWindowHandle'), 'value')
                # A tab opened in the background and then selected can keep a page that never paints,
                # so its new animations stay pending.
                tab = window_handle(send('WebDriver:NewWindow', type='tab', focus=True), 'handle')
                if tab == original:
                    raise AssertionError('Firefox returned the original window as the new tab.')
                _ = send('WebDriver:SwitchToWindow', handle=tab)
                _ = send('WebDriver:Navigate', url=url)
                return original
            except Exception as error:
                self.discard_firefox(error)
                raise

        send = self.firefox()
        opened = send, open_tab(send)

        def command(name: str, **parameters: object) -> object:
            nonlocal opened
            send = self.firefox()
            if send is not opened[0]:
                opened = send, open_tab(send)
                wait_for_firefox_load(send, url)
            return send(name, **parameters)

        def close_tab() -> None:
            send, original = opened
            if self.browser_session is not None and send is self.browser_session[0]:
                _ = send('WebDriver:CloseWindow')
                _ = send('WebDriver:SwitchToWindow', handle=original)

        try:
            yield command
        except BaseException as error:
            try:
                close_tab()
            except Exception as cleanup_error:
                error.add_note(f"Firefox tab cleanup failed: {cleanup_error}")
            raise
        else:
            close_tab()

    def run_browser_probe(self, handler: type[BaseHTTPRequestHandler], complete: threading.Event,
                          route: str = '/') -> None:
        browser = shared_firefox()
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            try:
                with browser.single_origin_page(f'http://127.0.0.1:{server.server_port}{route}', 1600, 1100):
                    if not complete.wait(TEST_HANG_GUARD_SECS):
                        self.fail(browser.probe_failure('The browser did not post the probe result.'))
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
                self.assertFalse(thread.is_alive(), 'The Review test server did not stop.')

    def firefox_probe_results(self, page: bytes, *, width: int | None = None,
                              reload_page: bytes = b'', image: bytes = b'',
                              legacy_pages: Mapping[str, bytes] | None = None) -> list[list[str]]:
        results: list[list[str]] = []
        complete = threading.Event()
        frame = b'<iframe src="/accounts"></iframe>' if width is None else (
            f'<iframe src="/page" style="border:0;width:{width}px;height:900px"></iframe>'.encode())

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                route = urlsplit(self.path)
                if legacy_pages is not None and route.path == '/console/changes.html':
                    self.send_response(303)
                    self.send_header('Location', review_page.legacy_url(route.path, route.query))
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'image/svg+xml' if route.path == '/fixture-image.svg'
                                 else 'text/html; charset=utf-8')
                self.end_headers()
                if route.path == '/' and not route.query:
                    body = frame
                elif reload_page and route.path == '/reload':
                    body = reload_page
                elif image and route.path == '/fixture-image.svg':
                    body = image
                elif legacy_pages is not None and route.path == '/console/review.html':
                    show = parse_qs(route.query).get('show', ['open'])[0]
                    body = legacy_pages.get(show, legacy_pages['open'])
                else:
                    body = frame if width is not None and route.path != '/page' else page
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers['Content-Length'] or 0))
                if self.path.endswith('/confirm'):
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    _ = self.wfile.write(b'{}')
                    return
                results.append(cast(list[str], json.loads(payload)))
                self.send_response(204)
                self.end_headers()
                complete.set()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_browser_probe(Probe, complete)
        return results

    def check_owner_refresh(self, page: str, initial: dict[str, object], fresh: dict[str, object],
                            selected: str, expected: str, keys: tuple[str, ...]) -> None:
        self.assertNotEqual(initial['version'], fresh['version'])
        steps = r"""
  const {selected,expected,keys}=OWNER_FIXTURE;
  const ownerRow=document.querySelector('[data-filter-row="owner"]');
  const chip=key=>ownerRow.querySelector('[data-filter-value="'+CSS.escape(key ? staffChipValue(key) : 'all')+'"]');
  const visibleKeys=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')]
   .map(row=>row.dataset.key).sort().join();
  document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
  chip(selected).click();
  chip(selected).focus();
  check(chip(selected).getAttribute('aria-pressed')==='true','The original chip starts selected.');
  refresh();
  await until(()=>document.querySelector('[data-review]').dataset.version===snapshots.fresh.version,'the fresh index');
  check(!chip(selected),'Refresh removes the original chip.');
  check(chip(expected)?.getAttribute('aria-pressed')==='true','Refresh selects the expected chip.');
  check(document.activeElement===chip(expected),'Focus moves to the expected chip.');
  check(new URLSearchParams(location.hash.slice(1)).get('owner')===expected,'The link records the expected owner.');
  check(visibleKeys()===keys.join(),'The filter shows the expected rows after refresh.');
"""
        fixture = json.dumps({'selected': selected, 'expected': expected, 'keys': sorted(keys)})
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps.replace('OWNER_FIXTURE', fixture))), [[]])

    def studio_item_detail(self, keeper: staff.StaffId, item: list_records.ListItem) -> str:
        return list_page.render_item_detail(self.root, list_page.ListRecord(keeper, item),
            status=self.status, review_records=list_page.LinkedReviewRead.FROM_DISK).decode()

    def assert_interrupted_legacy_bug_move(self) -> None:
        keeper = fixture_member("producer", name="morty")
        native = investigation.write_record(self.fixture.unit.id, "Check the menu", "The last entry clips.",
                                    waiting_why="The owner checks the menu.", kind=investigation.InvestigationKind.BUG)
        path = investigation.review_record_path(native.owner, native.id)
        prior = path.read_bytes()
        key = review_items.investigation_record_key(native)
        members = staff.snapshot()
        with patch.object(investigation, "_save", side_effect=OSError("The intent write stopped.")):
            with self.assertRaisesRegex(OSError, "The intent write stopped"):
                _ = the_list.move_review_bugs(members)
        self.assertEqual(path.read_bytes(), prior)
        self.assertEqual(the_list.records(keeper.id), [])

        invalid = list_records.folder(keeper.id) / "L9.md"
        invalid.parent.mkdir(parents=True, exist_ok=True)
        _ = invalid.write_text("Invalid row.")
        with self.assertRaises(list_records.IncompleteListScan):
            _ = the_list.move_review_bugs(members)
        pending = investigation.PendingListMove(investigation.ListFilingMode.MOVE_BUG)
        self.assertEqual(investigation.load(native.owner, native.id), replace(native, list_move=pending))
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(key, {item["key"] for item in snapshot.entries})
        self.assertIn(f"Could not load {invalid}.", snapshot.notices)
        invalid.unlink()

        with patch.object(the_list, "_save", side_effect=OSError("The List write stopped.")):
            with self.assertRaisesRegex(OSError, "The List write stopped"):
                _ = the_list.move_review_bugs(members)
        destination = list_destination.ListDestination(keeper.id, 1)
        self.assertEqual(investigation.load(native.owner, native.id),
                         replace(native, list_move=replace(pending, destination=destination)))
        self.assertEqual(investigation.records(keeper.id), [])
        self.assertEqual(the_list.records(keeper.id), [])
        extra = the_list.add(keeper.id, "Keep another row", owner=native.owner, source="nate", changes={})
        self.assertEqual(extra.number, 2)
        self.assertEqual(the_list.move_review_bugs(members), [destination])
        saved, other = the_list.records(keeper.id)
        self.assertEqual((saved.number, other), (destination.number, extra))
        moved = investigation.load(native.owner, native.id)
        self.assertIs(moved.purpose, investigation.InvestigationPurpose.MOVING_LEGACY_BUG)
        self.assertIs(moved.list_move, investigation.NoListMove.ABSENT)
        self.assertNotIn(key, {item["key"] for item in review_page.build_snapshot(self.root).entries})

    def publish_validation_change(self, keeper: staff.StaffId) -> list_records.ListItem:
        change = change_review.Visible('Dialog change', 'Open the dialog', 'Check the margin')
        with patch.object(change_review, '_commit'):
            _ = change_review.append_rows(
                self.fixture.review_list, pictured_changes([change]), date(2026, 11, 1), '',
                self.fixture.production, producers=[self.fixture.unit.id], record=staff.snapshot(), bind_items=True)
        item, = the_list.records(keeper)
        return item

    def waiting_actions(self, kind: review_items.ReviewType, actions: tuple[str, ...], wait: str = 'question') -> None:
        """Use a fresh record for each action and check the displaced answer."""
        for action in actions:
            with self.subTest(kind=kind, wait=wait, action=action):
                case = ReviewPageFixture('runTest')
                case.setUp()
                try:
                    if kind == review_items.ReviewType.QUESTION:
                        key = case.question()
                    elif kind == review_items.ReviewType.INVESTIGATION:
                        report = case.investigation(False) if wait == 'native' else case.legacy_investigation()
                        key = f'investigation/{report.owner}/{report.id}'
                    else:
                        proposal, efficiency = case.decisions()
                        key = proposal if kind == review_items.ReviewType.PROPOSAL else efficiency
                        _ = write_config_fixture(conf.path('nightly_review'), 'state_folder=nightly-review\ntitle_characters=90\n')
                    old_id = ''
                    if wait in ('question', 'validate'):
                        delivery, _ = review_page.submit(case.root, case.body(key, wait, 'Check the old case.'), case.status)
                        assert isinstance(delivery, change_page.MessageDelivery)
                        old = case.status.slots(delivery.page, delivery.row).question
                        old_id = old.question_id if isinstance(old, change_page.OpenQuestion) else ''
                        change_page.deliver(delivery, case.status)
                    elif wait == 'deferred':
                        item = next(item for item in review_items.read(case.root) if item.key == key)
                        assert isinstance(item.source, review_items.EfficiencySource)
                        _ = item.source.path.write_text(item.source.path.read_text().replace(' — proposed', ' — deferred'))
                    before = next(item for item in review_items.read(case.root) if item.key == key)
                    self.assertEqual(before.state, review_items.ReviewState.WAITING)
                    delivery, _ = review_page.submit(case.root, case.body(key, action, 'Use the new case.'), case.status)
                    self.deliver_review_message(delivery, case.status)
                    updated = next(item for item in review_items.read(case.root) if item.key == key)
                    expected = review_items.ReviewState.WAITING if action in ('question', 'validate') else review_items.ReviewState.DONE
                    self.assertEqual(updated.state, expected)
                    self.assertTrue(any('superseded' in event.words.casefold() for event in updated.log))
                    self.assertTrue(any('Use the new case.' in event.words for event in updated.log))
                    owner = staff.snapshot().by_id(updated.owner)
                    assert owner is not None
                    owner_log = read_production(owner, staff.snapshot()).log.read_text()
                    self.assertIn('superseded', owner_log.casefold())
                    if kind == review_items.ReviewType.QUESTION and wait == 'question' and action == 'question':
                        assert isinstance(delivery, change_page.MessageDelivery)
                        request = case.status.slots(delivery.page, delivery.row).question
                        self.assertTrue(change_page.answer_item(key, 'An old answer.', old_id, case.status))
                        after = next(item for item in review_items.read(case.root) if item.key == key)
                        assert isinstance(after.source, review_items.QuestionSource)
                        self.assertEqual(after.state, review_items.ReviewState.WAITING)
                        self.assertEqual(case.status.slots(delivery.page, delivery.row).question, request)
                        self.assertEqual([(exchange.get('question_id'), exchange['followup'], exchange['reply'])
                                          for exchange in after.source.record.item.get('followups', [])],
                                         [(old_id, 'Check the old case.', 'An old answer.')])
                    elif wait in ('question', 'native'):
                        record_before = updated
                        with self.assertRaises((ValueError, update_registration.RegistrationFailure)):
                            _ = change_page.answer_item(key, 'An old answer.', old_id, case.status)
                        after = next(item for item in review_items.read(case.root) if item.key == key)
                        self.assertEqual(after, record_before)
                    if action == 'question':
                        assert isinstance(delivery, change_page.MessageDelivery)
                        request = case.status.slots(delivery.page, delivery.row).question
                        self.assertIsInstance(request, change_page.OpenQuestion)
                        assert isinstance(request, change_page.OpenQuestion)
                        self.assertNotEqual(request.question_id, old_id)
                        self.assertIn('--question '+request.question_id, delivery.message)
                        _ = change_page.answer_item(key, 'The new case passes.', request.question_id, case.status)
                        self.assertEqual(next(item.state for item in review_items.read(case.root) if item.key == key),
                                         review_items.ReviewState.OPEN)
                finally:
                    case.doCleanups()

    def file_sent_question(self, recipient: staff.StaffId | None = None) -> str:
        document = self.fixture.production
        _ = document.write_text(document.read_text().replace(
            '# Demo\n', '# Demo\n\n> **Status: PRODUCTION — running.**\n', 1))
        owner = recipient if recipient is not None else next(
            row.id for row in staff.snapshot().rows if row.name == 'page-owner')
        kind = review_submissions.SubmissionKind.QUESTION
        request_id = f'r1-{"a" * 32}-{kind}-{owner}'
        filed = review_submissions.submit(review_submissions.NewItemRequest(
            request_id, kind, owner, 'Which layout should the page use?', review_submissions.NoEvidence()))
        return f'question/{owner}/{filed.path.name}'

    def file_response(self, owner: staff.StaffId) -> str:
        request = self.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner)
        with legacy_question_store():
            saved = review_submissions.submit(request)
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            self.assertTrue(review_submissions.answer(saved.key, 'Use the wide layout.', saved.owner))
        return f'question/{owner}/{saved.path.name}'

    def ask_question_from_unit(self, owner: staff.StaffRow, words: str) -> None:
        key = self.fixture.file_user_question(asker=self.fixture.unit)
        snapshot = review_page.build_snapshot(self.root)
        delivery, result = review_page.submit(self.root, self.card_body(snapshot, key, 'question', words),
                                              self.status, snapshot=snapshot)
        self.assertEqual(result, 'question sent')
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (owner.id,))

    def assert_question_footer_counts_for_owner(self, owner: staff.StaffRow) -> None:
        identities = update_registration.QuestionStaff.read()
        instance = self.fixture.temporary / ('showrunner-' + owner.id)
        owner_counts, _ = counts_row.row(instance, [], identities=identities, require_complete=True)
        unit_counts, _ = counts_row.row(instance, [], identities=identities, source=self.fixture.unit.id,
                                        require_complete=True)
        self.assertRegex(owner_counts, r'\b1 question(?:, |$)')
        self.assertNotRegex(unit_counts, r'\b\d+ questions?\b')

    def assert_optional_action_words(self, item: review_items.ReviewItem, action: str, words: str,
                                     *, later: str = '') -> None:
        snapshot = review_page.build_snapshot(self.root)
        body = self.card_body(snapshot, item.key, action, words)
        if later:
            body += '&' + urlencode({'later': later})
        delivery, _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
        if not words.strip():
            self.assertIsInstance(delivery, change_page.NoMessageDelivery)
            return
        self.assertIsInstance(delivery, change_page.MessageDelivery)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (item.owner,))
        self.assertTrue(delivery.message.endswith("\n\nNate's words:\n" + words.strip()))
        with patch.object(change_page, 'send_to_staff') as send:
            change_page.deliver(delivery, self.status)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], delivery.message)

    def check_later_investigation_answer(self, legacy_answer: bool) -> None:
        record = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        key = f'investigation/{record.owner}/{record.id}'
        now = datetime.now(user_zone())
        until = now + timedelta(days=1)
        item = review_page.build_snapshot(self.root).records[key]
        _ = review_actions.later(item, until.isoformat(), '')
        before = review_page.build_snapshot(self.root)
        self.assertFalse(before.records[key].for_you(now))

        path = investigation.folder(record.owner) / (record.id + '.md')
        earlier_log = next(line for line in path.read_text().splitlines() if line.startswith('review_log: '))
        _ = investigation.answer(record.owner, record.id, 'The gate log has the answer.')
        if legacy_answer:
            lines = path.read_text().splitlines(keepends=True)
            _ = path.write_text(''.join(earlier_log + '\n' if line.startswith('review_log: ') else line for line in lines))
        _ = write_config_fixture(conf.path('user_zone'), 'zone=America/New_York\n')
        with patch.dict(os.environ):
            _ = os.environ.pop('USER_ZONE', None)
            answered = review_page.build_snapshot(self.root)
            reads = self.fixture.temporary / 'index-reads'
            _ = reads.write_text('')
            with conf_reads.record_reads(reads):
                self.assertTrue(answered.records[key].for_you(now))
                entries = unpack_index(review_page.index_json(answered.entries))
                self.assertTrue(answered.records[key].unread_answer)
            self.assertNotIn('user_zone', reads.read_text().splitlines())
        self.assertTrue(next(entry for entry in entries if entry['key'] == key).get('unreadAnswer'))
        self.assertIn(b'value="read"', answered.body(key))
        self.assertEqual(review_later.times()[key], until)
        if shutil.which('firefox'):
            proof = """<script>
const row=document.querySelector('[data-list-item][data-key="'+KEY+'"]');
const marked=row?.querySelector('[data-new-answer]')?.textContent==='New answer';
void fetch('/results',{method:'POST',body:JSON.stringify(marked ? [] : ['The Open row needs a New answer mark.'])});
</script>""".replace('KEY', json.dumps(key))
            markup = answered.render().replace(b'</body>', proof.encode() + b'</body>')
            self.assertEqual(self.firefox_probe_results(markup), [[]])

        delivery, result = review_page.submit(self.root, self.card_body(answered, key, 'read'), self.status, snapshot=answered)
        self.assertIsInstance(delivery, change_page.NoMessageDelivery)
        self.assertEqual(result, 'marked read')
        current = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertFalse(current.unread_answer)
        self.assertTrue(current.hidden_until(now))
        self.assertEqual(review_later.times()[key], until)

    def check_later_deadlines(self, now: datetime, cases: tuple[tuple[datetime, bool], ...],
                              earliest: datetime | None) -> None:
        key = self.question()
        snapshot = review_page.build_snapshot(self.root)
        item = snapshot.records[key]
        owner = next(member for member in snapshot.members.rows if member.id == item.owner)
        identities = update_registration.QuestionStaff.for_record(snapshot.members)
        items = [replace(item, times=replace(item.times, later=deadline)) for deadline, _ in cases]
        for candidate, (deadline, active) in zip(items, cases, strict=True):
            with self.subTest(deadline=deadline.isoformat()):
                self.assertEqual(candidate.hidden_until(now), active)
        expected = '' if earliest is None else str(int(earliest.timestamp()))
        stored = {str(i): deadline for i, (deadline, _) in enumerate(cases)}
        clock = Mock(now=Mock(return_value=now))
        with (patch.object(review_items, 'read_kind', return_value=items),
              patch.object(review_items, 'datetime', clock),
              self.subTest(reader='Question counts')):
            self.assertEqual(review_items.question_counts(owner, snapshot.zone, identities, None),
                             (sum(not active for _, active in cases), expected))
        with (patch.object(review_later, 'times', return_value=stored),
              patch.object(review_later, 'datetime', clock),
              self.subTest(reader='Status deadline')):
            self.assertEqual(review_later.deadline(), expected)

    def new_item_filter_page(self, kind: new_item_dialog.SubmissionKind | Literal['enhancement'], *,
                             matches_filters: bool = False, hold_review_only: bool = False,
                             clears_hidden_notice: bool = False) -> bytes:
        owner = self.ready_submission_recipient()
        proposal = kind == new_item_dialog.SubmissionKind.PROPOSAL
        recipient = fixture_member('producer', name='proposal-producer') if proposal else owner
        _ = self.question('Keep this question')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        before = cache.get()
        filed_kind = new_item_dialog.SubmissionKind.INVESTIGATION if kind == 'enhancement' else kind
        request = replace(self.submission_request(filed_kind, recipient.id), kind=kind)
        if matches_filters:
            request = replace(request, words='Keep this question too.')
        delivery = review_submissions.InitialDelivery() if proposal else review_submissions.NO_INITIAL_DELIVERY
        with patch.object(record_store, "list_keeper", return_value=None) if kind == new_item_dialog.SubmissionKind.QUESTION else nullcontext():
            created = cache.create_submission(request, initial_delivery=delivery)
        fresh = cache.get()
        expect_report = filed_kind in (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.INVESTIGATION)
        values: dict[str, object] = {
            'owner': owner.id, 'recipient': recipient.id, 'key': created.key, 'id': created.saved.id, 'kind': kind,
            'held': expect_report or hold_review_only,
            'words': request.words, 'matches': matches_filters, 'clearsHiddenNotice': clears_hidden_notice,
            'body': retained_body(fresh, created.key).decode(), 'snapshot': cast(object, json.loads(fresh.index_response())),
        }
        receipt: dict[str, object] = {'id': created.saved.id, 'key': created.key, 'version': fresh.version}
        if not review_page.shows_on_review(created.item):
            receipt['studio_report'] = review_page.studio_report_url(created.item)
        if expect_report:
            self.assertIsInstance(created.saved.record, investigation.Investigation)
            row = review_actions.submission_report_row(created.saved)
            assert isinstance(row, list_records.ListItem)
            assert isinstance(row.report, list_records.ListReport)
            mockup = "" if kind == new_item_dialog.SubmissionKind.INVESTIGATION else f"\n\n{new_item_dialog.MOCKUP_FIRST}"
            self.assertEqual((row.report.kind.value.lower(), row.report.evidence_key, row.report.words),
                             (kind, created.key, request.words + mockup))
            assert not isinstance(row.owner, list_records.UnassignedOwner)
            receipt.update(list_number=row.number, list_owner=review_items.name(row.owner, created.members),
                           list_producer=review_items.name(row.producer, created.members))
        values['receipt'] = receipt
        setup = r'''<script>
const fixture=FIXTURE, nativeFetch=fetch;
const hold='a'.repeat(24), filing=Promise.withResolvers(), confirmFiling=Promise.withResolvers();
let sent=false;
const selection={owner:fixture.owner,type:fixture.matches?fixture.kind:'question',
 show:fixture.matches?'all':'open',q:'keep this question'};
history.replaceState(null,'','#'+new URLSearchParams(selection));
window.fetch=async(url,options={})=>{
 const route=new URL(url,location.href);
 if(route.pathname.endsWith('/confirm')) return Response.json({});
 if(route.pathname==='/send-hold/'+hold){
  filing.resolve();
  await confirmFiling.promise;
  sent=true;
  return Response.json(fixture.receipt,{headers:{'X-Send-Hold-Outcome':'result'}});
 }
 if(route.pathname==='/console/review/new-item'){
  if(options.method==='POST'){
   if(JSON.parse(options.body).page_capture) return Response.json({});
   if(fixture.held && new Headers(options.headers).get('X-Undo-Hold')==='1')
    return Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
   sent=true;
   return Response.json(fixture.receipt);
  }
  return Response.json({token:'fixture',page_owner:fixture.owner,
   recipients:[{id:fixture.recipient,name:'page-owner',proposal:true}]});
 }
 if(sent && route.searchParams.has('body')) return new Response(fixture.body,{
  headers:{'X-Review-Version':fixture.snapshot.version}
 });
 if(sent && (route.searchParams.has('index') || route.searchParams.has('version')))
  return Response.json(fixture.snapshot);
 return nativeFetch(url,options);
};
</script>'''.replace('FIXTURE', json.dumps(values).replace('</', '<\\/'))
        probe = r'''<script>(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const review=document.querySelector('[data-review]'), dialog=document.querySelector('#review-new-item');
 const params=()=>new URLSearchParams(location.hash.slice(1));
 const host=window.top.document, toast=()=>host.querySelector('[data-send-undo]');
 const visible=message=>toast()===message && !message.hidden && message.getClientRects().length>0 &&
  host.defaultView.getComputedStyle(message).opacity==='1';
 try {
  const previous=history.length, previousHash=location.hash;
  check(params().get('owner')===fixture.owner, 'The original owner filter is active.');
  const recipients=dialog.querySelector('[data-recipients]');
  const ready=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    const recipient=recipients.querySelector('input');
    if(recipient){observer.disconnect();resolve(recipient);}
   });
   observer.observe(recipients,{childList:true});
  });
  document.querySelector('[data-owner-new]').click();
  if(!dialog.open) throw new Error('The owner button must open the dialog.');
  dialog.querySelector('[name="include_page"]').click();
  dialog.querySelector('[name="kind"][value="'+fixture.kind+'"]').click();
  (await ready).click();
  const words=dialog.querySelector('[name="words"]');
  words.value=fixture.words;
  words.dispatchEvent(new Event('input',{bubbles:true}));
  const refreshed=new Promise(resolve=>review.addEventListener('review-refreshed',resolve,{once:true}));
  const created=new Promise(resolve=>document.addEventListener('review-item-created',resolve,{once:true}));
  const receipt=fixture.receipt;
  let message;
  const shown=fixture.held && new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(toast()?.querySelector('button')){observer.disconnect();resolve(toast());}
   });
   observer.observe(host.body,{childList:true,subtree:true});
  });
  dialog.querySelector('[type="submit"]').click();
  if(shown){
   message=await shown;
   check(visible(message) && message.querySelector('button').textContent==='Undo' &&
         message.querySelector('span').textContent==='Sent to page-owner.', 'The hold shows the recipient and Undo.');
   const [countdown]=message.getAnimations();
   countdown.pause();
   countdown.currentTime=29000;
   const opacity=Number(host.defaultView.getComputedStyle(message).opacity);
   check(!message.hidden && opacity>0 && opacity<.2 && message.querySelector('button')?.textContent==='Undo',
         'The message fades during the hold and still offers Undo.');
   countdown.finish();
   await filing.promise;
   check(message.hidden && !message.querySelector('button') &&
         message.querySelector('span').textContent==='Sent to page-owner.',
         'The message hides when the hold ends and the server still has no result.');
   confirmFiling.resolve();
  }
  const event=await created;
  check(!dialog.open && event.detail.id===fixture.id,'Send closes the dialog and reports the saved ID.');
  if(receipt.list_number){
   const text='List item '+receipt.list_number+'. Owner '+receipt.list_owner+'. Producer '+receipt.list_producer+'.';
   check(visible(message) && !message.querySelector('button') && message.querySelector('span').textContent===text,
         'The same message shows the saved List number, owner, and producer at full opacity.');
   const [fade]=message.getAnimations();
   check(fade.effect.getTiming().duration===3000,'The List receipt starts a new three-second fade.');
   fade.finish();
   await fade.finished;
   check(!toast(), 'The List receipt fades.');
  }else check(!toast(), 'A Review-only send leaves no List receipt.');
  await refreshed;
  const row=review.querySelector('[data-key="'+CSS.escape(fixture.key)+'"]');
  check(Object.entries(selection).every(([key,value])=>params().get(key)===value),
        'Send keeps every filter in the address.');
  check(review.querySelector('[data-filter-row="show"] [data-filter-value][aria-pressed="true"]').dataset.filterValue===selection.show &&
   review.querySelector('[data-filter-row="type"] [data-filter-value][aria-pressed="true"]').dataset.filterValue===selection.type &&
   filterControl.ownerId(review.querySelector('[data-filter-row="owner"] [data-filter-value][aria-pressed="true"]'))===selection.owner &&
   review.querySelector('#list-search').value===selection.q,'Send keeps each selected control.');
  if(fixture.matches){
   check(row && recordIsOpen(row),'The new item opens when it matches the filters.');
   check(history.length===previous+1,'Opening the item adds one history entry.');
   if(history.length===previous+1){
    const restored=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
    history.back();
    await restored;
    check(location.hash===previousHash && !params().has('item') &&
     !recordIsOpen(review.querySelector('[data-key="'+CSS.escape(fixture.key)+'"]')),
     'Back restores the previous filters and closes the new item.');
   }
  }else{
   check(!row && history.length===previous,'Send keeps a hidden item outside the view.');
   const notice=review.querySelector('[data-review-notice]');
   if(receipt.studio_report){
    const link=notice.querySelector('a');
    const destination=link && new URL(link.href);
    check(!notice.hidden && destination?.searchParams.get('page')==='studio' &&
     destination.searchParams.get('at.studio')===receipt.studio_report && link.target==='_top',
     'Review links the saved report to Studio.');
   }else if(receipt.list_number)
    check(notice.hidden,'Review leaves the List report outside its filters.');
   else
    check(notice.textContent==='The current filters hide '+fixture.id+'.',
          'Review explains why the saved item is hidden.');
   if(fixture.clearsHiddenNotice){
    review.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
    check(!notice.hidden,'The notice stays while the search hides the saved item.');
    const search=review.querySelector('#list-search');
    search.value='';
    search.dispatchEvent(new Event('input',{bubbles:true}));
    await new Promise(resolve=>requestAnimationFrame(resolve));
    const visible=review.querySelector('[data-key="'+CSS.escape(fixture.key)+'"]:not([hidden])');
    check(visible && notice.hidden,'The notice clears when the saved item matches the filters.');
   }
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        markup = page_frame.with_owner(before.render(), 'review', owner, staff.StaffSnapshot((owner,)),
                                       new_item_dialog.render)
        return markup.replace(b'<head>', b'<head>'+setup.encode(), 1).replace(b'</body>', probe.encode()+b'</body>', 1)

    def last_owner_card_markup(self) -> str:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        other = fixture_member('showrunner', name='builds')
        origin = change.source
        assert isinstance(origin, review_items.ChangeSource)
        change = replace(change, source=replace(origin, row={**origin.row, 'Image': ''}),
                         log=tuple(replace(entry, who='page-owner') for entry in change.log))
        records = [
            replace(change, source_unit=change.owner, title='Review the console layout'),
            replace(change, key='builds/C1', id='builds/C1', owner=other.id, source_unit=other.id, title='Check the build'),
        ]
        with patch_snapshot_records(records):
            return browser_markup(self.root)

    def check_card_motion(self, source: str, steps: str) -> None:
        setup = r"""<script>
const realFetch=fetch,posts=new Map(),animate=Element.prototype.animate;
let postCount=0;
window.setInterval=()=>0;
window.fetch=(url,options)=>{
 if(options?.method!=='POST') return realFetch(url,options);
 if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 postCount++;
 return new Promise(resolve=>posts.set(new URLSearchParams(options.body).get('row'),resolve));
};
Element.prototype.animate=function(...args){
 const motion=animate.apply(this,args);
 if(this.classList.contains('record-motion-clip')){motion.pause();motion.currentTime=0;}
 return motion;
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const rows=()=>[...document.querySelectorAll('[data-list-item]')];
 const top=node=>node.getBoundingClientRect().top;
 const halfway=animation=>{animation.currentTime=animation.effect.getTiming().duration/2;};
 const near=(a,b,tolerance=2)=>Math.abs(a-b)<tolerance;
 const motionKey=row=>row.dataset.key;
 const copy=key=>document.querySelector('[data-record-motion-key="'+CSS.escape(key)+'"] .record-motion-clip');
 const openCard=async row=>{row.querySelector('.list-toggle').click();return readyReviewCard(row);};
 const send=form=>form.requestSubmit(form.querySelector('button[value="works"]'));
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  document.documentElement.style.overflowAnchor='none';
  await nextFrame(2);
""" + steps + r"""
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = source.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>')
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    def check_review_address_cases(self, *cases: str) -> None:
        self.use_legacy_change_index()
        setup = r"""<script>
const sendProbe=fetch;
window.setInterval=()=>0;
window.fetch=(url,options={})=>{
 if(options.method==='POST') return Promise.resolve(Response.json({answer:'works',words_saved:true}));
 return sendProbe(url,options);
};
const reloaded=Boolean(sessionStorage.getItem('review-reload'));
const copied=CASE.startsWith('copied');
const copiedRow=CASE.endsWith('-row');
const legacyCopy=CASE.startsWith('copied-legacy');
const lateCollision=CASE==='copied-legacy-refresh';
if(!reloaded){
 const place=copiedRow ? {show:'all'} : {item:INITIAL_ITEM};
 if(CASE==='verdict' || CASE==='appearance') place['item-kind']='id';
 history.replaceState(null,'','#'+new URLSearchParams(place));
}
if((copied || CASE==='appearance') && reloaded) history.replaceState(null,'');
const initialHistory=history.state;
</script>"""
        count_requests = r"""<script>
let arrivingReviewRow;
const removeSavedRow=(CASE==='restored' || copied) && reloaded;
if(CASE==='appearance' || removeSavedRow){
 const node=document.querySelector('[data-review-index]'),index=JSON.parse(node.textContent);
 const key=removeSavedRow ? 'page-owner/C1' : 'page-owner/C2';
 const [removed]=index.r.splice(index.r.findIndex(entry=>entry[0]===key),1);
 if(!removeSavedRow){arrivingReviewRow=removed;arrivingReviewRow[1]='builds/C2';}
 if(lateCollision){
  [arrivingReviewRow]=index.r.splice(index.r.findIndex(entry=>entry[0]==='page-owner/C2'),1);
 }
 node.textContent=JSON.stringify(index);
}
const initialBodyRequests=[],fetchBody=fetch;
window.fetch=(url,options)=>{
 const key=new URL(url,location.href).searchParams.get('body');
 if(key) initialBodyRequests.push(key);
 return fetchBody(url,options);
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],key='page-owner/C1',otherKey='page-owner/C2';
 const check=(condition,message)=>{if(!condition) failures.push(message);};
 const content=document.querySelector('[data-review]');
 const row=(item=key)=>content.querySelector('[data-key="'+item+'"]');
 const expanded=item=>row(item)?.querySelector('.list-toggle').getAttribute('aria-expanded')==='true';
 const notice=content.querySelector('[data-missing-item]');
 const addressItem=()=>new URLSearchParams(location.hash.slice(1)).get('item');
 const fetchCard=fetch;
 window.fetch=(url,options)=>new URL(url,location.href).search==='?version=1'
  ? Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}))
  : fetchCard(url,options);
 const follow=async params=>{
  const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams(params);
  await changed;
 };
 const refreshIndex=async update=>{
  const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
  update(index);
  const facts=pageRefreshFacts(),version='confirmed';
  window.fetch=(url,options)=>{
   const params=new URL(url,location.href).searchParams;
   if(params.has('index')) return Promise.resolve(Response.json({index,version,facts}));
   if(params.has('version') && !params.has('body')) return Promise.resolve(Response.json({version,facts}));
   return fetchCard(url,options);
  };
  const refreshed=new Promise(resolve=>content.addEventListener('review-refreshed',resolve,{once:true}));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await refreshed;
 };
 try{
  if(CASE==='appearance'){
   check(!notice.hidden && addressItem()==='builds/C2' && !row(otherKey),
    'Review shows the notice while the shown ID is missing.');
   if(!reloaded && !failures.length){
    sessionStorage.setItem('review-reload','1');location.reload();return;
   }
   check(initialHistory===null,'The missing shown ID loads without browser history state.');
   await refreshIndex(index=>index.r.push(arrivingReviewRow));
   await readyReviewCard(row(otherKey));
   check(expanded(otherKey) && notice.hidden && addressItem()===otherKey,
    'A refresh resolves the missing shown ID and opens its card.');
  }else if(!reloaded){
   if(CASE==='verdict'){
    const form=await readyReviewCard(row());
    check(expanded(key) && notice.hidden,
     'A link opens the Change by its shown ID with different letter case.');
    check(addressItem()===key,'The address uses the row key after the shown ID resolves.');
    check(initialBodyRequests.length===1 && initialBodyRequests[0]===key,
     'The first card request uses the row key and loads the body once.');
    const saved=new Promise(resolve=>{
     const observer=new MutationObserver(()=>{
      if(!form.dataset.sending){observer.disconnect();resolve();}
     });
     observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
    });
    form.requestSubmit(form.querySelector('[value="works"]'));
    await saved;
    history.replaceState(null,'','#item=page-owner%2FC1');
   }else if(CASE==='restored' || copied){
    if(copiedRow) row().querySelector('.list-toggle').click();
    check(expanded(key) && notice.hidden && history.state?.recordTable?.opened[0]===key,
     'Review saves the key of the open card.');
    if(legacyCopy){
     const place=new URLSearchParams(location.hash.slice(1));
     place.delete('item-kind');
     history.replaceState(history.state,'','#'+place);
    }
   }else content.querySelector('[data-filter-row="show"] [data-filter-value="open"]').click();
   if(!failures.length){
    sessionStorage.setItem('review-reload','1');
    location.reload();return;
   }
  }else if(CASE==='verdict'){
   const savedKey='review-saved-verdicts:'+location.pathname;
   check(!row() && !notice.hidden && sessionStorage.getItem(savedKey),
    'A reload hides the completed Change while the snapshot still contains it.');
   await refreshIndex(index=>{index.r=index.r.filter(entry=>entry[0]!==key);});
   check(!row() && !sessionStorage.getItem(savedKey),
    'The new snapshot confirms the removal and clears the saved verdict marker.');
   await follow({item:'BUILDS/c2','item-kind':'id'});
   check(expanded(otherKey) && notice.hidden && addressItem()===otherKey,
    'A new link resolves the shown ID and clears the missing item notice.');
   await follow({item:'unknown/C1'});
   check(!notice.hidden && notice.textContent==='This review is no longer on the Review page.',
    'An unknown ID shows the missing item notice.');
   await follow({show:'all','filter-id':'builds/C2'});
   const shown=[...content.querySelectorAll('[data-list-item]:not([hidden])')];
   check(shown.length===1 && shown[0].dataset.key===otherKey && !expanded(otherKey),
    'A filter link shows the row with the matching ID and keeps its card closed.');
  }else if(CASE==='restored' || copied){
   if(copied) check(initialHistory===null,'The copied address loads without browser history state.');
   if(lateCollision){
    check(!row() && !row(otherKey) && !notice.hidden,'Review shows the missing notice before the other row arrives.');
    await refreshIndex(index=>index.r.push(arrivingReviewRow));
   }
   check(!row() && row(otherKey) && !expanded(otherKey) && !notice.hidden && addressItem()===key,
    'A missing saved key does not open a card with the same shown ID.');
   if(legacyCopy) check(new URLSearchParams(location.hash.slice(1)).get('item-kind')==='key',
    'The old address keeps its value as a stored key.');
   check(initialBodyRequests.length===0,'Review does not request a card for the missing saved key.');
  }else{
   check(content.dataset.show==='open' && !row(),'A reload restores Open when the address names a Done Change.');
  }
 }catch(error){failures.push(String(error));}
 await sendProbe('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        for case in cases:
            with self.subTest(case=case):
                if case == 'show':
                    _ = change_review.record_verdict(self.fixture.review_list, 'C1', 'works',
                                                     datetime.now(user_zone()).date(), self.fixture.production)
                shown_ids = {'page-owner/C1': 'builds/C1', 'page-owner/C2': 'builds/C2'} if case == 'verdict' else {}
                if case == 'restored' or case.startswith('copied'):
                    shown_ids = {'page-owner/C2': 'page-owner/C1'}
                if shown_ids:
                    records = [replace(item, id=shown_ids[item.key]) if item.key in shown_ids else item
                               for item in review_items.read(self.root)]
                    with patch_snapshot_records(records):
                        page = browser_markup(self.root)
                else:
                    page = browser_markup(self.root)
                item = {'verdict': 'BUILDS/c1', 'appearance': 'builds/C2'}.get(case, 'page-owner/C1')
                page = page.replace('<head>', '<head>'+setup.replace('INITIAL_ITEM', json.dumps(item))
                                    .replace('CASE', json.dumps(case)), 1)
                request_script = '<script>'+review_page.CARD_REQUEST_SCRIPT
                page = page.replace(request_script, count_requests.replace('CASE', json.dumps(case))+request_script, 1)
                page = page.replace('</body>', probe.replace('CASE', json.dumps(case))+'</body>', 1)
                self.assertEqual(self.firefox_probe_results(page.encode()), [[]])

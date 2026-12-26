"""Test the console with private configuration and pages."""
from __future__ import annotations

from html import escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import timezone
from io import StringIO
import threading
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from typing import Literal, cast, override
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from scripts.accounts import moves
from scripts.console_text.test_support import accepting_console_text
from scripts.agents.remote import local_machine
from scripts.aws_target import aws_page
from scripts.build_queue import memory_feed
from scripts.disks import disks_page
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.production import (
    investigation, list_records, list_settings, producer_map, record_store, staff, the_list, workflow,
)
from scripts.production.change_routing import UnavailableProduction
from scripts.rebuild import need
from scripts.review_links import (
    accounts_page, change_browser, change_page, console, for_you, item_links, list_page, page_frame, record_table, review_link,
    review_items, review_page, review_submissions, serve,
)
from scripts.review_links.browser_test_support import firefox_probe_results, firefox_until_complete
from scripts.review_links.list_page_test_support import complete_studio_detail
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture
from scripts.review_links.test_page_frame import WINDOW_BROWSERS, window_probe_results
from scripts.review_links.test_for_you import comparison_cache_details
from scripts.statusline import rebuild_row


class ConsoleMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.pages: list[str] = []
        self.sources: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("class") == "nav-entry" and "hidden" not in values and (identity := values.get("data-page")):
            self.pages.append(identity)
        if tag in ("script", "link", "img", "iframe"):
            self.sources.extend(value for key in ("src", "href") if (value := values.get(key)))


class AccountsMoveRequestTests(unittest.TestCase):
    def test_role_history_keeps_each_request_until_clear(self) -> None:
        names: dict[staff.StaffId, str] = {}

        def log() -> str:
            _, history = console._move_receipts(names)  # pyright: ignore[reportPrivateUsage]
            return accounts_page.role_move_history(history, timezone.utc, {})

        with tempfile.TemporaryDirectory() as directory, patch.object(moves, "store_file", return_value=Path(directory) / "store"):
            inputs = moves.profile_submission_inputs(moves.ProfileMoveScope("test"), moves.ProfileMoveTarget("opus", "high"))
            before = dict(family="claude", model="fable", effort="medium")
            after = dict(family="claude", model="opus", effort="high")
            ids: list[str] = []
            for request in ("old", "new", "open"):
                report: dict[str, object] = dict(role="test", request_id=request, preview_id="preview", source="test",
                    eligible=True, reason="", actual_profile=before, profile=after, account="claude6", revision="rev")
                if request == "new":
                    report["members"] = [dict(member=name, owner=name, account="claude6", actual_profile=before,
                        profile=after, eligible=True, reason="Full reason", short_reason="the tab closed", revision="rev",
                        operation_id=name, status="rolled back") for name in ("first", "second")]
                with moves.claim_profile_submission(request, inputs, "preview", json.dumps(report)) as saved:
                    ids.append("role:" + saved.log_id)
                    if request == "open":
                        continue
                    if request == "new":
                        report.update(status="rolled back", reason="Full reason")
                    else:
                        report.update(status="scheduled")
                    moves.finish_profile_submission(saved, json.dumps(report))
            old, new, running = ids
            path = Path(directory) / "profile-move-requests" / (old.removeprefix("role:") + ".json")
            fields = cast(dict[str, object], json.loads(path.read_text()))
            self.assertIsInstance(fields.pop("ended_ns"), int)
            _ = path.write_text(json.dumps({**fields, "ended_ns": 0}))
            os.utime(path, (3600, 3600))
            self.assertIn("Thu 00:00 UTC", log())
            original = json.dumps(fields)
            _ = path.write_text(original)
            os.utime(path, (0, 0))
            page = log()
            self.assertEqual(path.read_text(), original)
            self.assertIn("Thu 00:00 UTC", page)
            self.assertEqual(page.count("workers · test"), 3)
            self.assertEqual(page.count("data-move-row="), 2)
            self.assertLess(page.index("Pending"), page.index(new))
            self.assertLess(page.index(new), page.index(old))
            self.assertNotIn(running, page)
            self.assertEqual(page.count(">Pending</strong>"), 1)
            self.assertEqual(page.count(">Saved</strong>"), 1)
            self.assertIn("Not moved.</strong> 2 did not move (first, second). The tab closed.", page)
            self.assertIn('title="first: Full reason\nsecond: Full reason"', page)
            self.assertIn("Claude · fable · medium", page)
            self.assertIsInstance(console.clear_moves(running), accounts_page.Refused)
            self.assertIsInstance(console.clear_moves(old), accounts_page.Saved)
            self.assertNotIn(old, log())
            self.assertIn(new, log())
            with moves.claim_profile_submission("old", inputs, "preview", "") as repeated:
                self.assertTrue(repeated.result)
            self.assertEqual([item.request_id for item in moves.profile_submissions()], ["old", "new", "open"])
            bad = path.with_name("a" * 64 + ".json")
            _ = bad.write_text("{")
            [action] = [match[1] for match in re.finditer(r'data-clear-move="(role:all:[0-9]+)"', page)]
            self.assertIsInstance(console.clear_moves(action), accounts_page.Saved)
            self.assertEqual(bad.read_text(), "{")
            bad.unlink()
            self.assertEqual(log().count("workers · test"), 1)
            self.assertNotIn("data-clear-move", log())
            with moves.claim_profile_submission("later", inputs, "preview", json.dumps(report)) as later:
                moves.finish_profile_submission(later, json.dumps({**report, "status": "scheduled"}))
            self.assertIsInstance(console.clear_moves(action), accounts_page.Saved)
            self.assertIn("role:" + later.log_id, log())
            for ended in (-62135596801 * 10**9, 253402300800 * 10**9):
                _ = path.write_text(json.dumps({**fields, "ended_ns": ended}))
                with self.assertRaises(ValueError):
                    _ = moves.profile_submission_for_request("old")
                with redirect_stderr(StringIO()):
                    self.assertIn("role:" + later.log_id, log())
            _ = path.write_text(original)

            for team in ("alpha", "beta"):
                director = staff.StaffRow(staff.StaffId(team), "unit", team, staff.StaffRoot(),
                                          current_session=staff.StaffId(team + "-session"))
                worker = staff.StaffRow(staff.StaffId(team + "-worker"), "worker", "impl", staff.ReportsTo(director.id),
                                        current_session=staff.StaffId(team + "-pass"), role=staff.KnownWorkerRole("impl"))
                names[worker.id] = staff.StaffSnapshot((director, worker)).name_with_runner(worker)
                scope = moves.ProfileMoveScope("worker", f"group/{team}/impl")
                inputs = moves.profile_submission_inputs(scope, moves.ProfileMoveTarget("opus", "high"))
                item = dict(member=worker.name, owner=worker.id, account="claude6", actual_profile=before,
                            profile=after, eligible=True, reason="", revision="rev", operation_id=team, status="scheduled")
                result = json.dumps({**report, "role": "worker", "request_id": team, "members": [item], "status": "scheduled"})
                with moves.claim_profile_submission(team, inputs, "preview", result) as saved:
                    moves.finish_profile_submission(saved, result)
            page = log()
            self.assertIn("alpha/impl", page)
            self.assertIn("beta/impl", page)

    def test_role_history_skips_bad_fields_and_keeps_mixed_results(self) -> None:
        profile = dict(family="claude", model="opus", effort="high")
        inputs = moves.profile_submission_inputs(moves.ProfileMoveScope("test"), moves.ProfileMoveTarget("opus", "high"))
        with tempfile.TemporaryDirectory() as directory, patch.object(moves, "store_file", return_value=Path(directory) / "store"):
            for request in ("family", "account", "time", "mixed"):
                report: dict[str, object] = dict(role="test", request_id=request, preview_id="preview", source="test",
                    eligible=True, reason="", actual_profile=profile, profile=profile, account="claude6", revision="rev")
                with moves.claim_profile_submission(request, inputs, "preview", json.dumps(report)) as saved:
                    if request == "family":
                        report["profile"] = {**profile, "family": None}
                    elif request == "account":
                        report["account"] = None
                    elif request == "time":
                        # The last UTC second of year 9999 falls in year 10000 in this zone.
                        with patch("time.time_ns", return_value=253402300799 * 10**9):
                            moves.finish_profile_submission(saved, json.dumps(report))
                        continue
                    else:
                        item = dict(account="claude6", actual_profile=profile, profile=profile, eligible=True,
                                    revision="rev", operation_id=request)
                        report["members"] = [
                            dict(item, member="one", owner="a", status="pending", reason="Waiting."),
                            dict(item, member="two", owner="b", status="rolled back", reason='A "long" reason.',
                                 short_reason="tab closed")]
                    moves.finish_profile_submission(saved, json.dumps(report))
            zone = ZoneInfo("Asia/Ho_Chi_Minh")
            with redirect_stderr(StringIO()) as errors:
                rows, history = console._move_receipts({}, zone)  # pyright: ignore[reportPrivateUsage]
            for field in ("family", "account", "time"):
                self.assertIn(f"Accounts move receipt {field}:", errors.getvalue())
            self.assertEqual(len(rows), 2)
            self.assertEqual(len(history), 1)
            page = accounts_page.role_move_history(history, timezone.utc, {})
            self.assertIn("Not confirmed.</strong> 1 did not move (two). Tab closed.", page)
            self.assertIn('title="two: A &quot;long&quot; reason."', page)
            self.assertIsInstance(console.clear_moves("role:" + history[0].log_id), accounts_page.Saved)
            self.assertFalse(console._move_receipts({}, zone)[1])  # pyright: ignore[reportPrivateUsage]

    def test_open_role_move_shows_the_failure_of_a_finished_member(self) -> None:
        profile = dict(family="claude", model="opus", effort="high")
        inputs = moves.profile_submission_inputs(moves.ProfileMoveScope("unit"), moves.ProfileMoveTarget("opus", "high"))
        item = dict(account="claude6", actual_profile=profile, profile=profile, eligible=True, reason="", revision="rev",
                    operation_id="", status="preview")
        members = [dict(item, member=name, owner=name) for name in ("one", "two")]
        preview = dict(item, role="unit", source="unit", request_id="open", preview_id="preview", members=members)
        failed = dict(members[1], status="rolled back", reason="The tab closed. Start again.", short_reason="the tab closed")
        saved = moves.ProfileSubmission("open", inputs, "preview", "a" * 32, json.dumps(preview))

        def line(progress: str) -> accounts_page.RoleMove:
            with patch.object(moves, "ordered_profile_submissions", return_value=[(1, replace(saved, progress=progress))]):
                _, history = console._move_receipts({})  # pyright: ignore[reportPrivateUsage]
            [entry] = history
            self.assertEqual((entry.state, entry.ended_ns), ("pending", None))
            return entry

        entry = line(json.dumps({"members": [failed]}))
        self.assertEqual(entry.reason, "1 did not move (two). The tab closed.")
        self.assertEqual(entry.title, "two: The tab closed. Start again.")
        for progress in ('{"members":null}', '[]', '{'):
            self.assertEqual(line(progress), line(""))

    def test_profile_requests_reject_account_timing_fields(self) -> None:
        request = {"action": "preview", "scope": {"role": "unit"}, "request_id": "a" * 32,
                   "target": {"profile": "codex:sol:high", "account": "codex1"}}
        self.assertIs(type(console.accounts_move_request(request)), console.AccountsMoveRequest)
        for fields in ({"reset": "2026-12-10T00:00:00+00:00"},
                       {"percent": "7", "measure": "fable"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                _ = console.accounts_move_request({**request, **fields})


class OldConsoleAddressTests(ReviewLinksServerFixture):
    def test_saved_console_places_follow_the_family_route(self) -> None:
        case, key, row = self.filed_studio_team_question()
        members = self.server.review_cache.get().members
        morty = next((member.id for member in members.rows if member.name == "morty"), "morty")
        folder = list_records.folder(row.keeper)
        headers = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}

        def wrapper(page: str, place: str) -> str:
            return "/console/?" + urlencode({"page": page, "at." + page: place})

        studio = page_frame.STUDIO_PAGE_PATH
        selected = wrapper("review", "/console/review.html?show=all#" + urlencode({"jump": key}))
        untyped = wrapper("review", "/console/review.html#q=layout")
        list_settings.write_routes(folder, {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        # With one moved family, a link without a type opens the full Review page.
        reply = self.request(untyped, headers=headers)
        self.assertEqual((reply.status, reply.headers.get("location")), (303, "/console/review.html#q=layout"))
        reply = self.request(selected, headers=headers)
        self.assertEqual((reply.status, reply.headers.get("location")),
                         (303, wrapper("studio", studio + "#show=all&" + urlencode({"item": row.key}))))
        list_settings.write_routes(folder, {family: list_settings.Route.MOVED for family in list_settings.Family})
        for bookmark, place in (
            (untyped, studio + "#q=layout"),
            (wrapper("questions", "/console/questions.html#showrunner=morty&q=layout"),
             studio + "#type=question&owner=" + morty + "&q=layout"),
            (wrapper("questions", "/console/changes.html?type=questions#showrunner=page-owner"),
             studio + "#type=question&owner=" + case.fixture.showrunner_id),
            (wrapper("investigations", "/console/investigations.html?sort=Owner&dir=desc"),
             studio + "#type=investigation&sort=Owner&dir=desc"),
            (wrapper("changes", "/console/changes.html?state=working"), studio + "#show=working"),
            ("/console/?page=review", studio),
            (wrapper("review", "/console/review.html?type=for-you"), studio + "#show=needs-me"),
            (wrapper("review", "/console/review.html#" + urlencode({"filter-key": key})),
             studio + "#" + urlencode({"key": row.key})),
        ):
            with self.subTest(bookmark=bookmark):
                reply = self.request(bookmark, headers=headers)
                self.assertEqual((reply.status, reply.headers.get("location")), (303, wrapper("studio", place)))


class ConsoleTests(unittest.TestCase):
    root: Path = Path()
    configuration: Path = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="console-test-")))
        self.configuration = self.root / "config"
        self.configuration.mkdir()
        for stem in ("console", "review_links", "change_review", "user_zone"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{stem}.conf",
                                         self.configuration / f"{stem}.conf")
        _ = write_config_fixture(self.configuration / "user_zone.conf")
        _ = write_config_fixture(self.configuration / "console.conf",
            "page.accounts.label=Accounts\npage.accounts.title=Accounts\npage.accounts.icon=users\n"
            + "page.accounts.url=python:scripts.review_links.accounts_page:page_url\n"
            + "page.aws.label=AWS\npage.aws.title=AWS\npage.aws.icon=cloud\n"
            + "page.aws.url=python:scripts.aws_target.aws_page:page_url\n"
            + "page.builds.icon=hammer\npage.builds.label=Builds\npage.builds.title=Builds\n"
            + "page.builds.url=python:scripts.build_queue.memory_feed:page_url\n"
            + "page.disks.label=Disks\npage.disks.title=Disks\npage.disks.icon=hard-drive\n"
            + "page.disks.url=python:scripts.disks.disks_page:page_url\n"
            + "page.images.label=Images\npage.images.title=Images\npage.images.icon=image\n"
            + "page.images.url=python:scripts.review_links.images:page_url\n"
            + "page.studio.label=Studio\npage.studio.icon=clapperboard\npage.studio.title=The Studio\n"
            + "page.studio.url=python:scripts.review_links.studio_page:page_url\n"
            + "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
        configuration = self.configuration / "console.conf"
        _ = configuration.write_text(re.sub(r"^page\.list\.(label|icon|title|url|items)=.*\n", "", configuration.read_text(), flags=re.M))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(self.configuration), "REVIEW_LINKS_ROOT": str(self.root / "snapshots"),
            "REVIEW_LINKS_HOST": "127.0.0.1", "STAFF_FILE": str(self.root / "staff.json"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state")})))

    def test_phone_link_uses_the_workflow_mark(self) -> None:
        text = (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")
        text = text.replace("marks.needs_me.shown=Needs me", "marks.needs_me.shown=Read & decide")
        _ = conf.path("workflow").write_text(text, encoding="utf-8")
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page"))
        with patch.object(workflow, "read", wraps=workflow.read) as reads:
            source = console.render((studio,), console.AvailablePage("/rebuilds")).decode()
        reads.assert_called_once()
        link = source.split('<a class="mobile-needs-me"', 1)[1].split("</a>", 1)[0]
        self.assertIn(f'href="{escape(FOR_YOU_QUERY)}"', link)
        self.assertIn("<span>Read &amp; decide</span>", link)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_failed_mac_probe_shows_one_natedev_request_without_stale_text(self) -> None:
        self.assert_failed_mac_probe_shows_natedev_request(saved_mac_path=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_failed_mac_probe_without_a_saved_path_shows_one_natedev_request(self) -> None:
        self.assert_failed_mac_probe_shows_natedev_request(saved_mac_path=False)

    def assert_failed_mac_probe_shows_natedev_request(self, *, saved_mac_path: bool) -> None:
        cache = self.root / "rebuild-cache"
        _ = write_config_fixture(self.configuration / "statusline.conf", f"rebuild.cache={cache}\n")
        revision = "a" * 40
        expected = rebuild_row.ExpectedSystems(revision, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/current-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev},
                                           rebuild_row.RunningSystemProbes(True, False))
        _ = cache.write_text(f"\n9999999999\n\n{details}\n", encoding="utf-8")
        if saved_mac_path:
            _ = rebuild_row.changes_path(cache).write_text(json.dumps({"mac": {
                "running_path": expected.mac, "active_revision": revision,
                "configured_revision": revision, "commits": []}}), encoding="utf-8")
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(()))):
            need.add_need("natedev", revision, "Apply the console settings.", "admin-console", "morty")
            payload = console.for_you_payload(delivery_status=change_page.DeliveryStatus(self.root / "reviews"))
        self.assertTrue(payload["available"])
        assert payload["available"] is True
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload.get("partial", False), not saved_mac_path)
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page"))
        source = console.render((studio,), console.UnavailablePage())
        setup = b"<script>const fixture=" + json.dumps(payload).encode() + br""";
const nativeFetch=window.fetch.bind(window);
window.fetch=(url,options)=>String(url).includes('for-you.json')
 ? Promise.resolve(Response.json(fixture))
 : String(url)==='/console/news' ? Promise.resolve(Response.json({new:[]}))
 : nativeFetch(url,options);
</script>"""
        probe = br"""<script>
(async()=>{
 // The console shell loads nested frames of this page, so only the probe page itself reports.
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const entry=document.querySelector('[data-page=studio]');
  const badge=entry.querySelector('[data-studio-count]');
  for(const width of [1440,390]){
   frameElement.style.width=width+'px';await flush();
   if(width===390) document.getElementById('mobile-nav-toggle').click();
   check(badge.getBoundingClientRect().width>0 && badge.textContent==='1','The badge shows one.');
   check(!entry.hasAttribute('data-stale'),'The comparison-only count omits the stale state.');
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup, window_size=(1440, 900)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the New mark.")
    def test_a_failed_seen_save_puts_the_new_mark_back(self) -> None:
        # List 3134: each console page action is async (docs/console_pages.md).
        with (patch.object(memory_feed, "page_url", return_value="/builds/memory_live.html", create=True),
              patch.object(aws_page, "page_url", return_value="/aws/aws_prices.html"),
              patch.object(disks_page, "page_url", return_value="/disks/disks.html")):
            source = console.render(console.read_pages(), console.read_rebuilds())
        setup = br"""<script>
document.hasFocus=()=>true;
const nativeFetch=window.fetch.bind(window);
window.fetch=(url,options)=>{
 if(String(url)!=='/console/news') return nativeFetch(url,options);
 const open=new URLSearchParams(String(options.body)).get('open');
 return Promise.resolve(open==='images' ? new Response('',{status:503}) : Response.json({new:['images']}));
};
</script>"""
        probe = br"""<script>
(async()=>{
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const wait=async test=>{for(let step=0;step<80 && !test();step++) await new Promise(resolve=>setTimeout(resolve,25));};
 try{
  const entry=document.querySelector('nav [data-page=images]');
  const mark=entry.querySelector('.new-mark');
  await wait(()=>!mark.hidden);
  check(!mark.hidden,'Mockups shows its New mark.');
  entry.click();
  check(mark.hidden,'The mark leaves at the press.');
  await wait(()=>!mark.hidden);
  check(!mark.hidden,'A failed seen-save puts the mark back.');
  check(entry.getAttribute('aria-label').endsWith('New items'),'The label names the new items again.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup, window_size=(1440, 900)), [[]])

    def test_an_unavailable_page_keeps_its_navigation_entry(self) -> None:
        self.assertIn("server", console.ICON_NAMES)
        self.assertTrue((page_frame.ICONS / "server.svg").is_file())
        self.assertIn('class="lucide lucide-server"', console.icon_svg("server"))
        with patch.object(aws_page, "page_url", side_effect=FileNotFoundError("fixture page absent")):
            pages = console.read_pages()
        aws = next(page for page in pages if page.identity == "aws")
        self.assertIsInstance(aws.destination, console.UnavailablePage)
        source = console.render(pages, console.UnavailablePage()).decode()
        self.assertIn('data-page="aws" data-url="" data-title="AWS" aria-label="AWS — Not available"', source)

    def test_new_item_tooltip_names_the_owner_in_the_dialog_route_for_each_page(self) -> None:
        production = self.root / "production.md"
        _ = production.write_text("# Production\n> **Status: PRODUCTION — running.**\n")
        showrunner = staff.StaffRow(staff.StaffId("showrunner-staff"), "showrunner", "natedev", staff.STAFF_ROOT,
                                    current_session=staff.StaffId("showrunner-session"),
                                    doc=staff.LiveDoc(local_machine(), production))
        producer = staff.StaffRow(staff.StaffId("01a00000-0000-7000-8000-0000000000f3"), "producer", "morty", staff.STAFF_ROOT,
                                  current_session=staff.StaffId("producer-session"))
        owners = {
            page: producer if page in ("list", "studio") else staff.StaffRow(
                staff.StaffId(page + "-staff"), "unit", page, staff.ReportsTo(showrunner.id),
                current_session=staff.StaffId(page + "-session"), unit_type=staff.UnitDetails("direct"))
            for page in sorted(page_frame.OWNER_PAGES)
        }
        owners["accounts"] = replace(owners["accounts"], parent=staff.ReportsTo(staff.StaffId("missing-parent")))
        members = staff.StaffSnapshot((showrunner, producer, *(row for row in owners.values() if row != producer)))
        _ = write_config_fixture(self.configuration / "console.conf", "".join(
            f"page.{page}.owner={row.id}\n" for page, row in owners.items()) + "owner.default=missing-owner\n")
        _ = (self.configuration / f"{producer_map.STEM}.conf").write_text(
            f"{showrunner.id}={producer.id}\n{owners['accounts'].id}={producer.id}\n")
        settings = conf.read_or_repository("console")
        self.assertIsInstance(review_submissions.page_owners("accounts", settings, members).route,
                              review_submissions.PageOwnerUnavailable)
        document = change_page.document("<h1>Fixture page</h1>")
        unavailable = console.UnavailablePage()
        pages = tuple(console.ConsolePage(page, page, "inbox", page, unavailable)
                      for page in owners if page != "rebuilds")
        with patch.object(staff, "local_snapshot", return_value=members):
            shell = console.render(pages, unavailable).decode()
            for page, owner in owners.items():
                for surface, route_page in (("unavailable", page), ("document", "list" if page == "studio" else page)):
                    with self.subTest(page=page, surface=surface):
                        routing = review_submissions.new_item_routing(route_page, settings, members)
                        self.assertEqual(routing["page_assignee"], "" if route_page in ("list", "studio") else owner.id)
                        assignee = next((choice["name"] for choice in routing["assignees"]
                                         if choice["id"] == routing["page_assignee"]), "")
                        if surface == "document":
                            markup = serve.owned_document(document, route_page).decode()
                            control = markup.partition(f'data-page-owner="{route_page}"')[2].partition("</div>")[0]
                        else:
                            control = shell.partition(f'data-unavailable-owner="{page}"')[2].partition("</div>")[0]
                        label_name = owner.name if route_page == "studio" else assignee
                        label = f"New item for {label_name}" if label_name else "New item"
                        self.assertIn(f'aria-label="{label}" title="{label}"', control)

        without_producer = replace(members, rows=(showrunner, owners["accounts"]))
        accounts_pages = tuple(page for page in pages if page.identity == "accounts")
        with patch.object(staff, "local_snapshot", return_value=without_producer):
            surfaces = {
                "unavailable": console.render(accounts_pages, unavailable),
                "document": serve.owned_document(document, "accounts"),
            }
        for surface, markup in surfaces.items():
            with self.subTest(page="accounts", surface=surface, producer="unavailable"):
                self.assertIn(b'data-page-owner="accounts"', markup)
                self.assertNotIn(b'data-owner-new aria-label=', markup)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the owner dialog.")
    def test_unavailable_page_opens_new_item_for_its_owner(self) -> None:
        production = self.root / "builds.md"
        _ = production.write_text("# Builds\n> **Status: PRODUCTION — running.**\n")
        builds = staff.StaffRow(staff.StaffId("builds-staff"), "showrunner", "builds", staff.STAFF_ROOT,
                                current_session=staff.StaffId("builds-session"),
                                doc=staff.LiveDoc(local_machine(), production))
        production = self.root / "sdlc.md"
        _ = production.write_text("# SDLC\n> **Status: PRODUCTION — running.**\n")
        sdlc = staff.StaffRow(staff.StaffId("sdlc-staff"), "showrunner", "sdlc", staff.STAFF_ROOT,
                              current_session=staff.StaffId("sdlc-session"),
                              doc=staff.LiveDoc(local_machine(), production))
        morty = staff.StaffRow(staff.StaffId("morty-staff"), "producer", "morty", staff.STAFF_ROOT,
                               current_session=staff.StaffId("morty-session"))
        dwight = staff.StaffRow(staff.StaffId("dwight-staff"), "producer", "dwight", staff.STAFF_ROOT,
                                current_session=staff.StaffId("dwight-session"))
        aws = staff.StaffRow(staff.StaffId("aws-staff"), "unit", "aws", staff.ReportsTo(builds.id),
                             current_session=staff.StaffId("aws-session"),
                             unit_type=staff.UnitDetails("direct"))
        _ = write_config_fixture(self.configuration / "console.conf",
                                 f"page.aws.owner={aws.id}\npage.studio.owner={morty.id}\n")
        _ = (self.configuration / f"{producer_map.STEM}.conf").write_text(f"{builds.id}={morty.id}\n")
        pages = (console.ConsolePage("aws", "AWS", "cloud", "AWS", console.UnavailablePage()),
                 console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.UnavailablePage()))
        members = staff.StaffSnapshot((aws, builds, sdlc, morty, dwight))
        with patch.object(staff, "local_snapshot", return_value=members):
            source = console.render(pages, console.UnavailablePage())
        settings = conf.read_or_repository("console")
        options: dict[str, object] = {}
        for page in pages:
            options[page.identity] = {"token": "fixture",
                                      **review_submissions.new_item_routing(page.identity, settings, members)}
        probe = b"""<script>
(async()=>{
 const failures=[], check=(ok,message)=>{if(!ok) failures.push(message);};
 const realFetch=window.fetch.bind(window), requests=[], captures=[];
 const pageOptions=__PAGE_OPTIONS__;
 window.fetch=async (input, options)=>{
  const route=new URL(input, location.href);
  const newItem = ['/console/review/new-item', '/console/studio/new-item'].includes(route.pathname);
  if(newItem && route.search) {
   const page=route.searchParams.get('page');
   check(route.pathname===(page==='studio' ? '/console/studio/new-item' : '/console/review/new-item'),
         'Options use the route for '+page+'.');
   check(options?.headers?.['X-New-Item-Route']==='producer', 'The dialog requests producer routing.');
   requests.push(route.search);
   return Response.json(pageOptions[route.searchParams.get('page')]);
  }
  if(newItem && options?.method==='POST') {
   captures.push(route.pathname);
   return Response.json({id:'I1',key:'fixture/I1'});
  }
  return Response.json({}, {status:400});
 };
 try {
  const pane=document.querySelector('#page-unavailable');
  const control=pane.querySelector('[data-page-owner="aws"]');
  const button=control.querySelector('[data-owner-new]');
  check(!pane.hidden && pane.textContent.includes('Not available'), 'The unavailable notice is visible.');
  check(control.getClientRects().length && control.querySelector('.page-owner-name').textContent==='aws',
        'The unavailable page shows its configured owner.');
  check(button.getAttribute('aria-label')==='New item for aws', 'The button names the page owner.');
  const dialog=document.querySelector('#review-new-item'), recipients=dialog.querySelector('[data-recipients]');
  const loaded=()=>new Promise(resolve=>{
   const observer=new MutationObserver(()=>{if(recipients.firstChild){observer.disconnect();resolve();}});
   observer.observe(recipients,{childList:true});
  });
  const awsOptions=loaded();
  button.click();
  check(dialog.open, 'The owner button opens the shared dialog.');
  await awsOptions;
  check(requests.join()==='?page=aws' && recipients.querySelector('input:checked')?.value==='morty-staff',
        'The dialog selects the producer for AWS.');
  check(dialog.querySelector('[data-route-assignee]').textContent==='aws',
        'The dialog preselects the owner named in the tooltip.');
  const choices=()=>[...recipients.querySelectorAll('[data-button-face]')].map(chip=>chip.textContent).sort().join();
  check(choices()==='dwight,morty', 'The dialog offers both producers.');
  const screenshot=dialog.querySelector('[name=include_page]');
  check(!screenshot.getClientRects().length && !screenshot.checked,
        'The unavailable page offers no screenshot.');
  check(dialog.querySelector('[data-capture-slot]').hidden && captures.length===0,
        'The unavailable page starts no capture.');
  recipients.querySelector('input[value=dwight-staff]').closest('label').click();
  check(recipients.querySelector('input:checked')?.value==='dwight-staff',
        'A producer chip changes the selected recipient.');
  dialog.querySelector('[data-close]').click();
  document.querySelector('[data-page=studio]').click();
  const listOwner=pane.querySelector('[data-page-owner=studio]');
  check(!control.getClientRects().length && listOwner.getClientRects().length,
        'The owner changes with the selected unavailable page.');
  const listButton=listOwner.querySelector('[data-owner-new]');
  check(listButton.title==='New item for morty', 'The Studio tooltip names its owner.');
  const listOptions=loaded();
  listButton.click();
  await listOptions;
  check(requests.join()==='?page=aws,?page=studio' &&
        recipients.querySelector('input:checked')?.value==='morty-staff',
        'The Studio dialog selects its producer.');
  check(dialog.querySelector('[data-route-assignee]').textContent==='morty assigns it',
        'The Studio dialog lets the producer assign the item.');
  check(choices()==='dwight,morty', 'The Studio dialog offers both producers.');
  const words=dialog.querySelector('textarea');
  words.value='Save from unavailable Studio.';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  const posted=new Promise(resolve=>document.addEventListener('review-item-created',resolve,{once:true}));
  dialog.querySelector('[type=submit]').click();
  await posted;
  check(captures.join()==='/console/studio/new-item','The Studio Send uses the Studio route.');
 } catch(error) {failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace(b"__PAGE_OPTIONS__", json.dumps(options).encode())
        self.assertEqual(firefox_probe_results(source.replace(b"</body>", probe + b"</body>")), [[]])
        _ = write_config_fixture(self.configuration / "review_links.conf",
                                 "# whole: 1..4\nnew_item.max_images=0\n")
        errors = StringIO()
        with patch.object(staff, "local_snapshot", return_value=members), redirect_stderr(errors):
            unavailable = console.render(pages, console.UnavailablePage())
        self.assertIn(b"<title>Hana console</title>", unavailable)
        self.assertNotIn(b'class="unavailable-owners"', unavailable)
        self.assertNotIn(b'id="review-new-item"', unavailable)
        self.assertIn("new_item.max_images", errors.getvalue())

    def test_publication_reuses_the_changes_link_and_inlines_only_local_icons(self) -> None:
        registry = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        workflow = "".join(line for line in registry.read_text().splitlines(keepends=True)
                           if line.startswith("page.workflow."))
        _ = write_config_fixture(self.configuration / "console.conf", workflow)
        with (patch.object(memory_feed, "page_url", return_value="/builds/memory_live.html", create=True),
              patch.object(aws_page, "page_url", return_value="/aws/aws_prices.html"),
              patch.object(disks_page, "page_url", return_value="/disks/disks.html")):
            source = console.render(console.read_pages(), console.read_rebuilds()).decode()
        self.assertEqual(change_page.console_url(), f"http://127.0.0.1:{conf.read('review_links').whole('server_port')}/console/")
        folder = self.root / "snapshots" / change_page.CONSOLE_FOLDER
        self.assertTrue((folder / change_page.BROWSER_MANIFEST).is_file())
        markup = ConsoleMarkup()
        markup.feed(source)
        self.assertEqual(markup.pages, ["accounts", "alerts", "aws", "builds", "disks", "images",
                                        "placement_disk", "studio", "workflow", "settings"])
        self.assertEqual(markup.sources, [])
        self.assertEqual(source.count('aria-hidden="true" focusable="false"'), 24)
        self.assertEqual(source.count('class="lucide lucide-sparkle"'), 10)
        self.assertEqual(source.count('<span class="new-mark" hidden>'), 9)
        self.assertIn('<span class="new-mark" id="menu-new" hidden>', source)
        self.assertIn('data-news="/console/news"', source)
        self.assertIn("showNews();\n    loadNews();\n    if (navigate && phone.matches) collapse(true);", source)
        self.assertIn("const value = fresh.has(entry.dataset.page) && (!entry.hasAttribute('aria-current') || entry.dataset.page === unsaved);", source)
        self.assertIn("function refresh() { loadRebuilds(); loadNews(); badges.refresh(); }", source)
        base = f"/{change_page.CONSOLE_FOLDER}"
        self.assertNotIn(f"{base}/review.html", source)
        self.assertNotIn('data-page="questions"', source)
        self.assertNotIn('data-page="investigations"', source)
        self.assertIn('data-url="/console/studio.html" data-title="The Studio"', source)
        self.assertNotIn('data-page="review"', source)
        self.assertIn(f'data-url="{base}/{change_page.REBUILDS_NAME}" data-title="Rebuilds needed" hidden>', source)
        retry = conf.read("review_links").number("frame_retry_seconds")
        self.assertIn(f'data-frame-retry-seconds="{retry}"', source)
        self.assertIn("try { loaded = frame.contentWindow.location.origin === location.origin; } catch (_) {}", source)
        self.assertIn('<a class="rebuild-link" id="rebuild-link" href="?page=rebuilds" data-page="rebuilds"', source)
        self.assertIn("const pages = [...entries, rebuildLink];", source)
        self.assertIn("if (shown) shown.replaceWith(shown.ownerDocument.importNode(parsed, true));", source)
        self.assertIn("const opened = current === rebuildLink || !document.hasFocus()", source)
        self.assertIn("body: new URLSearchParams({open: opened})", source)
        self.assertNotIn("<iframe", source)
        self.assertIn(".frame-area iframe[hidden]{display:block!important;visibility:hidden;pointer-events:none}", source)

        self.assertIn("const placeKey = identity => 'at.' + identity;", source)
        self.assertIn("const path = new URL(base, location.href).pathname;", source)
        self.assertIn("target.origin === location.origin && (target.pathname === path || target.pathname === oldPath)", source)
        self.assertIn("event.data !== 'console-place'", source)
        self.assertIn("if (opened) frame.contentWindow.postMessage('console-shown', location.origin);", source)
        self.assertIn("frame.contentWindow.postMessage('console-space', location.origin);", source)
        self.assertIn("if (event.target.closest?.('input, textarea, select, button, summary, [contenteditable]')) return;", source)
        # The outage view is the only dialog of the shell.
        self.assertEqual(source.count("<dialog"), 1)
        self.assertIn('<dialog id="console-down"', source)
        self.assertNotIn("lucide-x", source)
        self.assertIn('class="lucide lucide-refresh-cw"', source)
        self.assertIn("/builds/memory_live.html", source)
        self.assertIn("/aws/aws_prices.html", source)
        self.assertIn('class="lucide lucide-cloud"', source)
        self.assertNotIn("Workspace", source)
        self.assertNotIn("sidebar-footer", source)
        self.assertEqual(source.count("<h1>Hana console</h1>"), 2)
        self.assertIn("<title>Hana console</title>", source)
        self.assertIn("document.title = 'Hana console · ' + title", source)
        self.assertIn('class="mobile-header"', source)
        self.assertIn('id="mobile-nav-toggle"', source)
        self.assertIn('aria-label="Open navigation"', source)
        self.assertIn('class="lucide lucide-menu"', source)
        self.assertIn('.sidebar .brand,.collapsed .sidebar{display:none}', source)
        self.assertIn(f'@media {console.PHONE_QUERY}', source)
        self.assertIn(f"matchMedia('{console.PHONE_QUERY}')", source)
        self.assertNotIn('page-header', source)
        self.assertIn('.workspace{flex:1;width:100%}', source)
        self.assertIn("mobileToggle.setAttribute('aria-expanded', String(!value))", source)

    def test_repository_config_names_staff_for_every_console_page(self) -> None:
        path = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        settings = conf.read(path).values()
        pages = {key.split(".")[1] for key in settings if key.startswith("page.") and key.endswith(".url")}
        self.assertNotIn("review", pages)
        # Old Review documents still send to the Review owner.
        self.assertEqual(pages | {"list", "rebuilds", "review", "settings"}, page_frame.OWNER_PAGES)
        for page in page_frame.OWNER_PAGES:
            with self.subTest(page=page):
                self.assertRegex(settings[f"page.{page}.owner"], r"^[a-f0-9-]{36}$")
        self.assertEqual(settings["owner.default"], settings["page.review.owner"])

    def test_repository_config_shows_the_jack_panel_and_placement_disk_tabs_in_label_order(self) -> None:
        path = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        settings = conf.read(path).values()
        pages = [key.split(".")[1] for key in settings if key.startswith("page.") and key.endswith(".url")]
        self.assertEqual(pages[-2:], ["placement_disk", "jack_panel"])
        self.assertEqual(settings["page.placement_disk.icon"], "torus")
        self.assertIn('class="lucide lucide-torus"', console.icon_svg("torus"))
        prefixes = ("page.placement_disk.", "page.jack_panel.")
        _ = (self.configuration / "console.conf").write_text("".join(
            f"{key}={value}\n" for key, value in settings.items() if key.startswith(prefixes)))
        poc_pages = console.read_pages()
        jack = console.ConsolePage("jack_panel", "Jack panel", "plug", "Jack panel",
                                   console.AvailablePage("/console/jack-panel.html"))
        self.assertEqual(poc_pages[0], jack)
        source = console.render(poc_pages, console.UnavailablePage()).decode()
        markup = ConsoleMarkup()
        markup.feed(source)
        self.assertEqual(markup.pages, ["jack_panel", "placement_disk", "settings"])
        self.assertIn('data-page="jack_panel" data-url="/console/jack-panel.html"', source)
        self.assertIn('class="lucide lucide-plug"', source)

    def test_repository_config_puts_the_studio_in_the_list_menu_position(self) -> None:
        path = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        settings = conf.read(path).values()
        pages = [key.split(".")[1] for key in settings if key.startswith("page.") and key.endswith(".url")]
        self.assertEqual(pages[pages.index("images") + 1], "studio")
        self.assertNotIn("list", pages)
        self.assertNotIn("page.list.items", settings)
        self.assertEqual(settings["page.studio.items"], "python:scripts.review_links.list_page:waiting_updates")
        self.assertEqual((settings["page.studio.label"], settings["page.studio.title"]), ("Studio", "The Studio"))
        self.assertEqual(settings["page.studio.url"], "python:scripts.review_links.studio_page:page_url")
        self.assertEqual(settings["page.studio.owner"], settings["page.list.owner"])
        self.assertNotIn("status.studio.age_limit_seconds", settings)
        self.assertIn(settings["page.studio.icon"], console.ICON_NAMES)
        self.assertTrue((page_frame.ICONS / "clapperboard.svg").is_file())
        self.assertIn('class="lucide lucide-clapperboard"', console.icon_svg("clapperboard"))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test.")
    def test_retired_list_bookmark_uses_the_list_place_before_the_studio_place(self) -> None:
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio",
                                    console.AvailablePage("/console/studio.html"))
        review = console.ConsolePage("review", "Review", "inbox", "Review",
                                    console.AvailablePage("/console/review.html"))
        source = console.render((studio, review), console.UnavailablePage())
        studio_home = "/console/studio.html"
        studio_place = studio_home + "#show=working&q=new&item=L35"
        list_suffix = "?unread=1#show=parked&q=old&item=L20"
        probe = b"""<script>
const failures=[];
const address=new URL(location.href).searchParams;
const frame=document.querySelector('iframe[title="The Studio"]');
const expected=EXPECTED_PLACE;
if(address.get('page')!=='studio' || address.has('at.list') || address.get('at.studio')!==expected)
 failures.push('The address has the expected Studio place.');
if(frame?.getAttribute('src')!==expected)
 failures.push('The Studio frame opens at the expected place.');
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>"""
        card_place = "/console/studio/card?body=page-owner%2FC1"
        cases = (
            ("/console/list.html" + list_suffix, studio_place, studio_home + list_suffix),
            ("", studio_place, studio_place),
            ("", card_place, card_place),
            ("/console/review.html#item=C1", studio_place, studio_place),
            ("/console/review.html", "https://elsewhere.invalid/console/studio.html", studio_home),
        )
        for list_bookmark, studio_bookmark, expected in cases:
            with self.subTest(list_bookmark=list_bookmark, studio_bookmark=studio_bookmark):
                query = urlencode({"page": "list", "at.list": list_bookmark, "at.studio": studio_bookmark})
                script = probe.replace(b"EXPECTED_PLACE", json.dumps(expected).encode())
                page = source.replace(b"</body>", script + b"</body>")
                self.assertEqual(window_probe_results({
                    "/console/": page, studio_home: b"<title>Studio fixture</title>",
                    "/console/studio/card": complete_studio_detail("<title>Studio card fixture</title><body></body>").encode(),
                }, "/console/?" + query, "firefox"), [[]])

        with self.subTest(open_studio=True):
            probe = b"""<script>
addEventListener('load', async () => {
 const failures=[];
 const studio=document.querySelector('iframe[data-console-page="studio"]');
 const studioDocument=studio.contentDocument;
 const words=studioDocument.querySelector('textarea');
 const draft='Keep these unsent Tell words.';
 words.value=draft;
 const place=studio.contentWindow.location.hash;
 const reviewTab=document.querySelector('[data-page="review"]');
 reviewTab.click();
 const review=document.querySelector('iframe[data-console-page="review"]');
 await new Promise(resolve=>review.addEventListener('load',resolve,{once:true}));
 for(const link of review.contentDocument.querySelectorAll('a')){
  reviewTab.click();
  link.click();
  if(studio.hidden || new URL(location.href).searchParams.get('page')!=='studio')
   failures.push(link.textContent+' must show the Studio.');
  if(studio.contentDocument!==studioDocument || studio.contentWindow.location.hash!==place ||
     studio.contentDocument.querySelector('textarea')?.value!==draft)
   failures.push(link.textContent+' must keep the open Studio place and Tell draft.');
 }
 void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
            page = source.replace(b"</body>", probe + b"</body>")
            review_links = (
                b'<a target="_top" href="/console/?page=list">List link without a place</a>'
                b'<a target="_top" href="/console/?page=list&amp;at.list=%2Fconsole%2Freview.html'
                b'&amp;at.studio=%2Fconsole%2Fchanges.html">List link with invalid places</a>'
            )
            query = urlencode({"page": "studio", "at.studio": studio_place})
            self.assertEqual(window_probe_results({
                "/console/": page,
                studio_home: b'<textarea name="words" aria-label="Tell draft"></textarea>',
                "/console/review.html": review_links,
            }, "/console/?" + query, "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test.")
    def test_review_item_number_opens_studio_and_keeps_the_question_open(self) -> None:
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio",
                                    console.AvailablePage(page_frame.STUDIO_PAGE_PATH))
        review = console.ConsolePage("review", "Review", "inbox", "Review",
                                     console.AvailablePage("/console/review.html"))
        keeper = staff.StaffId("01a00000-0000-7000-8000-0000000000f2")
        target = item_links.ItemLinkTarget(keeper, 2262, "Compare the result", True)
        link = item_links.link_html("Check item 2262.", item_links.LinkTargets({2262: target}, frozenset()),
                                    item_links.ItemLinkLocation.STUDIO_PAGE)
        question = f'<details open><summary>The question</summary><p>{link}</p></details>'
        probe = b"""<script>
addEventListener('load',async()=>{
 const failures=[];
 const review=document.querySelector('[data-console-page="review"]');
 const question=review.contentDocument.querySelector('details');
 question.querySelector('a').click();
 const studio=document.querySelector('[data-console-page="studio"]');
 const place=new URL(location.href).searchParams;
 if(studio?.hidden!==false || place.get('page')!=='studio' ||
    studio.getAttribute('src')!=='/console/studio.html#item=KEEPER%2FL2262&reveal=1')
  failures.push('The link must open the item at its Studio place.');
 document.querySelector('[data-page="review"]').click();
 if(review.hidden || review.contentDocument.querySelector('details[open]')!==question)
  failures.push('Review must keep its open question.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>""".replace(b"KEEPER", keeper.encode())
        shell = console.render((studio, review), console.UnavailablePage()).replace(b"</body>", probe + b"</body>")
        self.assertEqual(window_probe_results({
            "/console/": shell, page_frame.STUDIO_PAGE_PATH: b"<title>Studio fixture</title>",
            "/console/review.html": question.encode(),
        }, "/console/?page=review", "firefox"), [[]])

        with self.subTest(studio="open with an unsaved description"):
            producer = staff.StaffRow(keeper, "producer", "keeper", staff.StaffRoot(), current_session=keeper)
            members = staff.StaffSnapshot((producer,))
            root = self.root / "snapshots"
            _ = write_config_fixture(self.configuration / "user_zone.conf", "zone=UTC\n")
            with (patch.object(record_store, "list_keeper", return_value=producer),
                  patch.object(staff, "authority_snapshot", return_value=members),
                  patch.object(staff, "snapshot", return_value=members)):
                draft = the_list.add(keeper, "Draft source", owner=keeper, number=2261, source="test",
                                     changes={"description": "The saved description."})
                closed = the_list.add(keeper, target.title, owner=keeper, number=target.number, source="test",
                                      changes={})
                closed = the_list.close(keeper, closed.id, "The check passed.", source="test")
                dialog_draft = the_list.add(keeper, "Edit this item in the dialog", owner=keeper, number=2263,
                                            source="test", changes={"description": "The saved dialog description."})
                second = the_list.add(keeper, "Check the second result", owner=keeper, number=2264, source="test",
                                      changes={})
                late = the_list.add(keeper, "Read the closed result", owner=keeper, number=2265, source="test",
                                    changes={})
                late = the_list.close(keeper, late.id, "The check passed.", source="test")
                dialog_draft = the_list.update(keeper, dialog_draft.id, {"related_to": (second.number,)}, source="test")
                linked_review = investigation.write_record(keeper, "Check the result", "Read item 2262.", waiting_why="Work continues.")
                review_key = review_items.investigation_record_key(linked_review)
                second = the_list.link(keeper, second.id, (review_key,), source="test")
                draft = the_list.update(keeper, draft.id, {"related_to": (closed.number, dialog_draft.number)},
                                         source="test")
                status = change_page.DeliveryStatus(root)
                review_records = {record.key: record for record in review_items.investigation_items(
                    members, owners=(keeper,), sources=[])}
                details = {f"{keeper}/{item.id}": list_page.render_item_detail(
                    root, list_page.ListRecord(keeper, item), status=status, review_records=review_records).decode()
                    for item in (draft, closed, dialog_draft, second, late)}
                studio_page = list_page.render(root, include_counts=False, status=status, review_records=review_records)
                closed_rows = list_page.render_closed_rows(root)
                with (patch.object(change_browser, "browser_manifest", return_value=("test-token", "")),
                      patch.object(review_items, "read", return_value=list(review_records.values()))):
                    review_card = review_page.build_snapshot(root).linked_card(
                        root, review_key, view=review_page.ReviewBodyView.STUDIO_QUESTION,
                        surface=review_page.CardSurface.STUDIO_LINKED)
            second_target = item_links.ItemLinkTarget(str(keeper), second.number, second.title, False)
            second_link = item_links.link_html(
                "Then check item 2264.", item_links.LinkTargets({second.number: second_target}, frozenset()),
                item_links.ItemLinkLocation.STUDIO_PAGE)
            editor_target = item_links.ItemLinkTarget(str(keeper), dialog_draft.number, dialog_draft.title, False)
            editor_link = item_links.link_html(
                "Return to item 2263.", item_links.LinkTargets({dialog_draft.number: editor_target}, frozenset()),
                item_links.ItemLinkLocation.STUDIO_PAGE)
            warm_question = question.replace("</details>", f"<p>{second_link}</p><p>{editor_link}</p></details>")
            studio_setup = br"""<script>
const fixtureDetails=FIXTURE_DETAILS,nativeFetch=window.fetch.bind(window);
window.fetch=(path,options)=>{
 const params=new URL(path,location.href).searchParams;
 const detail=fixtureDetails[params.get('item')];
 if(params.get('detail')==='1' && detail) return Promise.resolve(new Response(detail));
 return nativeFetch(path,options);
};
</script>""".replace(b"FIXTURE_DETAILS", json.dumps(details).replace("</", "<\\/").encode())
            studio_page = studio_page.replace(b"<head>", b"<head>" + studio_setup, 1)
            warm_probe = br"""<script>
addEventListener('load',async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const until=async(predicate,label)=>{
  const limit=performance.now()+8000;
  while(!predicate()){
   if(performance.now()>limit) throw new Error(label);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 try{
  const studio=document.querySelector('[data-console-page="studio"]');
  const page=studio.contentDocument;
  const saved=page.querySelector('[data-number="2261"]');
  saved.querySelector('.list-toggle').click();
  const detail=()=>studio.contentWindow.recordDetails(saved);
  await until(()=>detail().querySelector('[data-edit-description]'),'The Description editor did not load.');
  detail().querySelector('[data-edit-description]').click();
  const editor=detail().querySelector('[data-description-editor]');
  const words='Keep the unsaved description.';
  editor.elements.description.value=words;
  document.querySelector('[data-page="review"]').click();
  const review=document.querySelector('[data-console-page="review"]');
  await new Promise(resolve=>review.addEventListener('load',resolve,{once:true}));
  const question=review.contentDocument.querySelector('details');
  question.querySelector('a').click();
  const dialog=page.querySelector('[data-list-review-dialog]');
  await until(()=>studio.contentDocument!==page || dialog.querySelector('[data-number="2262"]'),
   'Studio did not open the linked item.');
  check(!studio.hidden && studio.contentDocument===page,'Studio must keep the existing document.');
  check(dialog.open && dialog.querySelector('[data-number="2262"]'),'Studio must open the closed target.');
  check(editor.isConnected && !editor.hidden && editor.elements.description.value===words,
   'The Description editor must keep the unsaved text.');
  if(dialog.open) dialog.querySelector('[data-close]').click();
  check(editor.isConnected && editor.elements.description.value===words,'Closing the target must keep the draft.');
  document.querySelector('[data-page="review"]').click();
  check(review.contentDocument.querySelector('details[open]')===question,'Review must keep the question open.');

  document.querySelector('[data-page="studio"]').click();
  editor.querySelector('[data-cancel-description]').click();
  const itemLink=(scope,number)=>[...scope.querySelectorAll('[data-list-linked-card]')]
   .find(link=>link.textContent==='#'+number);
  const draftLink=itemLink(detail(),2263),close=()=>dialog.querySelector('[data-close]').click();
  const dialogItem=number=>dialog.querySelector('[data-number="'+number+'"]');
  const editDialog=()=>dialogItem(2263)?.querySelector('[data-edit-description]');
  const dialogWords='Keep the unsaved Description.\nKeep  the spaces.';
  const openDialogEditor=async()=>{
   draftLink.focus();draftLink.click();
   await until(editDialog,'The dialog Description editor did not load.');
   editDialog().click();
   const form=dialogItem(2263).querySelector('[data-description-editor]');
   form.elements.description.value=dialogWords;
   return form;
  };
  const openReviewTargets=async()=>{
   for(const [index,number] of [[0,2262],[1,2264]]){
    document.querySelector('[data-page="review"]').click();
    question.querySelectorAll('a')[index].click();
    await until(()=>dialogItem(number) || page.querySelector('[data-list] [data-number="'+number+'"] .list-row.open'),
     'Studio did not open item '+number+'.');
    check(dialog.open && dialogItem(number),'Review link '+(index+1)+' must open its target in the dialog.');
   }
  };
  const editorRestored=dialogEditor=>dialog.open && dialogItem(2263)?.contains(dialogEditor) && !dialogEditor.hidden &&
    dialogEditor.elements.description.value===dialogWords && page.activeElement===dialogEditor.elements.description;
  const reviewLink=()=>dialogItem(2264)?.querySelector('[data-list-review-card]');
  const openLinkedReview=async()=>{
   await until(reviewLink,'Item 2264 did not show its Review link.');
   reviewLink().click();
   const frame=dialog.querySelector('iframe');
   await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
   return frame;
  };
  const dialogEditor=await openDialogEditor();
  await openReviewTargets();
  if(dialog.open) close();
  check(dialog.open && dialogItem(2263)?.contains(dialogEditor) && !dialogEditor.hidden &&
    dialogEditor.elements.description.value===dialogWords && page.activeElement===dialogEditor.elements.description,
    'Closing the last target must restore the dialog editor, its draft, and focus.');

  itemLink(dialogItem(2263),2264).click();
  check(dialog.open && dialogItem(2264),'The Studio link must open its target over the editor.');
  close();
  check(editorRestored(dialogEditor),'Closing the Studio target must restore the same editor, draft, and focus.');
  if(dialog.open) close();

  const heldEditor=await openDialogEditor();
  itemLink(dialogItem(2263),2264).click();
  const coveringPencil=()=>dialogItem(2264)?.querySelector('[data-edit-description]');
  await until(coveringPencil,'Item 2264 did not show its Description pencil.');
  const pencil=coveringPencil(),coveringItem=dialogItem(2264);
  check(!pencil.hidden && pencil.getClientRects().length,'F007: The covering item keeps its pencil visible.');
  check(coveringItem.innerText.includes('Item #2263 has an open Description editor. Close this card to return to it.'),
   'F007: The covering item names the open editor and explains how to return.');
  pencil.dispatchEvent(new MouseEvent('click',{bubbles:true}));
  check(coveringItem.querySelector('[data-description-editor]').hidden,'F007: A second Description editor cannot open.');
  const heldReview=await openLinkedReview();
  close();
  check(!heldReview.isConnected && editorRestored(heldEditor),'F007: Close restores the original editor, text, and focus.');
  heldEditor.querySelector('[data-cancel-description]').click();
  itemLink(dialogItem(2263),2264).click();
  await until(coveringPencil,'Item 2264 did not load after Cancel.');
  coveringPencil().click();
  check(!dialogItem(2264).querySelector('[data-description-editor]').hidden,
   'F007: The covering item allows edits after Cancel.');
  close();

  for(const action of ['Close','cancel','Escape']){
   const form=await openDialogEditor();
   await openReviewTargets();
   const frame=await openLinkedReview();
   check(frame.contentWindow.location.pathname==='/console/studio/card'
    && new URLSearchParams(frame.contentWindow.location.search).has('body'),'Studio must load a Review card.');
   check(dialog.open && !frame.hidden && !dialogItem(2263) && !dialogItem(2264),
    action+': the dialog must show only the Review card.');
   if(action==='Close') close();
   if(action==='cancel') dialog.dispatchEvent(new Event('cancel',{cancelable:true}));
   if(action==='Escape') frame.contentDocument.body.dispatchEvent(new KeyboardEvent('keydown',
    {key:'Escape',bubbles:true,cancelable:true}));
   check(!frame.isConnected && editorRestored(form),
    action+': dismissing Review must remove its frame and restore the same editor, draft, and focus.');
   if(dialog.open) close();
   check(!dialog.open && page.activeElement===draftLink,
    action+': closing the editor card must focus the original Studio link.');
   if(frame.isConnected) close();
  }

  const feedbackWords='Keep the unsent feedback.\nKeep  the spaces.';
  const feedbackField=frame=>frame.contentDocument.querySelector('[data-review-form] textarea[name="feedback"]');
  const followConsoleLink=async index=>{
   document.querySelector('[data-page="review"]').click();
   await new Promise(resolve=>requestAnimationFrame(resolve));
   check(dialog.querySelector('iframe:not([hidden])'),'F008: A tab switch keeps the Review card with feedback.');
   question.querySelectorAll('a')[index].click();
  };
  const form=await openDialogEditor();
  itemLink(dialogItem(2263),2264).click();
  const frame=await openLinkedReview();
  feedbackField(frame).value=feedbackWords;
  await followConsoleLink(0);
  if(!frame.isConnected) await until(()=>dialogItem(2262),'The Console link did not load item 2262.');
  check(!studio.hidden && dialog.open && dialogItem(2262) && !dialogItem(2263) && !frame.isConnected,
   'F008: The Console link must replace Review with only item 2262.');
  close();
  check(editorRestored(form),'F008: Studio restores the original Description editor, text, and focus.');
  itemLink(dialogItem(2263),2264).click();
  const reopened=await openLinkedReview();
  check(feedbackField(reopened).value===feedbackWords,'F008: The reopened Review card keeps its exact unsent feedback.');
  await followConsoleLink(2);
  check(!reopened.isConnected && editorRestored(form),'F008: A link to the suspended item restores its editor directly.');
  close();
  check(!dialog.open && page.activeElement===draftLink,'F008: Close focuses the original Studio link.');

  const consolePage=document;
  const nestedWords='Keep this feedback from Review.\nKeep  these spaces.';
  const nestedEditor=await openDialogEditor();
  itemLink(dialogItem(2263),2264).click();
  const nestedFrame=await openLinkedReview();
  feedbackField(nestedFrame).value=nestedWords;
  const nestedPage=nestedFrame.contentDocument;
  const nestedLink=nestedPage.querySelector('a.list-number-reference');
  check(nestedLink?.textContent==='2262' && nestedLink.target==='_top','F011: Review renders the closed item link.');
  nestedPage.addEventListener('click',event=>{
   check(event.defaultPrevented,'F011: Console must handle the nested link.');
   // Keep the probe running if native navigation would replace it.
   event.preventDefault();
  },{once:true});
  nestedLink.click();
  if(!nestedFrame.isConnected) await until(()=>dialogItem(2262),'The nested link did not load item 2262.');
  check(window.frameElement.contentDocument===consolePage && studio.contentDocument===page,
   'F011: Console and Studio must keep their documents.');
  check(dialog.open && dialogItem(2262) && !dialogItem(2263) && !nestedFrame.isConnected,
   'F011: The nested link opens only the closed target.');
  close();
  check(editorRestored(nestedEditor),'F011: Close restores the same Description editor, words, and focus.');
  itemLink(dialogItem(2263),2264).click();
  const nestedReopened=await openLinkedReview();
  check(feedbackField(nestedReopened).value===nestedWords,'F011: Review keeps the exact unsent feedback.');
  close();
  close();

  const laterField=frame=>frame.contentDocument.querySelector('[data-review-form] [name="later"]');
  const laterDate='2026-12-01T09:00';
  const dateEditor=await openDialogEditor();
  itemLink(dialogItem(2263),2264).click();
  const dateFrame=await openLinkedReview();
  const dateWords=feedbackField(dateFrame);
  dateWords.value='';
  dateWords.dispatchEvent(new Event('input',{bubbles:true}));
  laterField(dateFrame).value=laterDate;
  laterField(dateFrame).dispatchEvent(new dateFrame.contentWindow.CustomEvent('input',{bubbles:true,detail:{edited:true}}));
  await followConsoleLink(0);
  if(!dateFrame.isConnected) await until(()=>dialogItem(2262),'The Console link did not load item 2262.');
  check(!dateFrame.isConnected,'L2306: The Console link replaces the Review card that holds only a date.');
  close();
  check(editorRestored(dateEditor),'L2306: Close restores the Description editor.');
  itemLink(dialogItem(2263),2264).click();
  const dateReopened=await openLinkedReview();
  check(laterField(dateReopened).value===laterDate && !feedbackField(dateReopened).value,
   'L2306: The reopened Review card keeps a draft that holds only a date.');
  close();
  close();

  let finishSave;
  const view=studio.contentWindow,studioFetch=view.fetch;
  view.fetch=(path,options)=>new URLSearchParams(options?.body).get('action')==='edit-description'
   ? new Promise(resolve=>{finishSave=resolve;}) : studioFetch(path,options);
  const savingEditor=await openDialogEditor();
  savingEditor.requestSubmit();
  await until(()=>finishSave,'The Description save did not start.');
  itemLink(dialogItem(2263),2264).click();
  await until(()=>dialogItem(2264)?.querySelector('[data-edit-description]'),'Item 2264 did not load during the save.');
  finishSave(new Response(JSON.stringify({description:dialogWords,description_html:'<p>Saved.</p>'})));
  for(let frame=0;frame<5;frame++) await new Promise(resolve=>requestAnimationFrame(resolve));
  view.fetch=studioFetch;
  const afterSave=dialogItem(2264);
  check(!afterSave.querySelector('[data-edit-description]').disabled
   && afterSave.querySelector('[data-description-held]').hidden,
   'L2306: After a save, the covering item has its pencil and no held notice.');
  afterSave.querySelector('[data-edit-description]').click();
  check(!afterSave.querySelector('[data-description-editor]').hidden,'L2306: The covering item allows edits after a save.');
  close();
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
            warm_review = replace(review, destination=console.AvailablePage("/console/review"))
            warm_shell = console.render((studio, warm_review), console.UnavailablePage()).replace(
                b"</body>", warm_probe + b"</body>")
            self.assertEqual(window_probe_results({
                "/console/": warm_shell, page_frame.STUDIO_PAGE_PATH: studio_page,
                "/console/review": warm_question.encode(), list_page.STUDIO_CARD_PATH: review_card,
            }, "/console/?page=studio", "firefox"), [[]])

        with self.subTest(studio="open without an editor"):
            late_target = item_links.ItemLinkTarget(str(keeper), late.number, late.title, True)
            late_link = item_links.link_html("Read item 2265.", item_links.LinkTargets({late.number: late_target}, frozenset()),
                                            item_links.ItemLinkLocation.STUDIO_PAGE)
            reveal_question = change_page.document(
                page_frame.title("Review", "review")
                + f'<details open><summary>The question</summary>{second_link} {late_link}</details>'
                + '<img hidden src="/fixture-review-load.svg" alt="">'
                + '<script src="/fixture-review-parse.js"></script>', "Review")
            reveal_page = studio_page.replace(b'data-show-closed="true"', b'data-show-closed="false"')
            reveal_page = reveal_page.replace(
                (page_frame.STUDIO_PAGE_PATH + "?" + list_page.CLOSED_ROWS_QUERY).encode(), b"/fixture-closed-rows")
            reveal_page = reveal_page.replace(b"<head>", b"""<head><style>
[data-number="2261"] .list-row{height:1400px}
</style>""", 1)
            reveal_probe = br"""<script>
addEventListener('load',async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const until=async(predicate,label)=>{
  const limit=performance.now()+8000;
  while(!predicate()){
   if(performance.now()>limit) throw new Error(label);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 try{
  const studio=document.querySelector('[data-console-page="studio"]');
  const page=studio.contentDocument,view=studio.contentWindow;
  const row=number=>page.querySelector('[data-list] [data-number="'+number+'"] .list-row');
  const place=()=>new URLSearchParams(view.location.hash.slice(1));
  const reviewTab=document.querySelector('[data-page="review"]');
  check(place().get('show')==='new' && place().get('q')==='Draft source','Studio starts with both filters.');
  reviewTab.click();
  const review=document.querySelector('[data-console-page="review"]');
  await until(()=>review.contentDocument.querySelector('details a'),'Review did not show its links.');
  for(const [index,number] of [[0,2264],[1,2265]]){
   if(index) reviewTab.click();
   const historyLength=view.history.length;
   if(number===2265) check(!row(number),'The closed row must wait for its link.');
   check(review.contentDocument.readyState==='loading','Click the Review link before parsing ends.');
   const link=review.contentDocument.querySelectorAll('details a')[index];
   let followed=false;
   review.contentWindow.addEventListener('click',event=>{
    followed=event.defaultPrevented;
    event.preventDefault();
   },{once:true});
   link.click();
   if(!followed) throw new Error('Console did not handle the Review link for item '+number+'.');
   await until(()=>studio.contentDocument!==page || row(number)?.classList.contains('open'),
    'Studio did not expand item '+number+'.');
   await new Promise(resolve=>view.requestAnimationFrame(()=>view.requestAnimationFrame(resolve)));
   check(!studio.hidden && studio.contentDocument===page,'Studio must keep its document for item '+number+'.');
   check(view.history.length===historyLength+1,'Studio must add one history entry for item '+number+'.');
   const box=row(number)?.getBoundingClientRect(),header=page.querySelector('.page-top').getBoundingClientRect();
   check(box?.height>0 && box.top>=header.bottom && box.bottom<=view.innerHeight,
    'Studio must show the row for item '+number+' between the frozen header and the viewport bottom.');
   if(number===2264){
    check(place().get('show')==='new','The matching Show filter must remain.');
    check(place().get('q')==='','The conflicting search filter must clear.');
   }
  }
  if(view.fixtureClosedRowReads!==undefined)
   check(view.fixtureClosedRowReads===1,'The refresh must use the pending closed-row response.');
 }catch(error){failures.push(String(error));}
 await fetch('/fixture-release-review');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
            reveal_shell = console.render((studio, warm_review), console.UnavailablePage()).replace(
                b"</body>", reveal_probe + b"</body>")
            start = urlencode({"page": "studio", "at.studio": page_frame.STUDIO_PAGE_PATH + "#show=new&q=Draft+source"})
            documents = {
                "/console/": reveal_shell, page_frame.STUDIO_PAGE_PATH: reveal_page,
                "/console/review": reveal_question,
                "/fixture-review-load.svg": b'<svg xmlns="http://www.w3.org/2000/svg"/>',
                "/fixture-review-parse.js": b"",
                "/fixture-release-review": b"",
                "/fixture-closed-rows": closed_rows,
            }

            def check_delayed_review() -> None:
                released = threading.Event()

                class DelayedReviewDocuments(dict[str, bytes]):
                    @override
                    def __getitem__(self, path: str) -> bytes:
                        if path in ("/fixture-review-load.svg", "/fixture-review-parse.js"):
                            if not released.wait(TEST_HANG_GUARD_SECS):
                                raise TimeoutError("The probe did not release the Review resources.")
                        elif path == "/fixture-release-review":
                            released.set()
                        return super().__getitem__(path)

                try:
                    self.assertEqual(window_probe_results(DelayedReviewDocuments(documents),
                                                          "/console/?" + start, "firefox"), [[]])
                finally:
                    released.set()

            check_delayed_review()

            with self.subTest(closed_rows="refresh replaces the list during the read"):
                hold_closed_rows = br"""<script>
const fetchBeforeHold=window.fetch;
window.fixtureClosedRowReads=0;
window.fetch=(path,options)=>{
 const response=fetchBeforeHold(path,options);
 if(path!=='/fixture-closed-rows' || ++window.fixtureClosedRowReads!==1) return response;
 // Hold the response until the refresh on return to Studio replaces the list.
 const list=document.querySelector('[data-list]');
 const replaced=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(list.isConnected) return;
   observer.disconnect();resolve();
  });
  observer.observe(list.parentNode,{childList:true});
 });
 return Promise.all([response,replaced]).then(([result])=>result);
};
</script>"""
                documents[page_frame.STUDIO_PAGE_PATH] = reveal_page.replace(b"</head>", hold_closed_rows + b"</head>", 1)
                check_delayed_review()

    def test_builds_url_resolves_from_its_public_function(self) -> None:
        folder = self.root / "snapshots/builds"
        folder.mkdir(parents=True)
        page = folder / "memory_live.html"
        _ = page.write_text("<!doctype html><title>Builds</title><h1>Builds</h1>")
        _ = (self.configuration / "memory_feed.conf").write_text(f"output_folder={folder}\n")
        pages = console.read_pages()
        self.assertEqual(pages[3].destination, console.AvailablePage("/builds/memory_live.html"))
        self.assertIn('data-url="/builds/memory_live.html" data-title="Builds"', console.render(pages, console.UnavailablePage()).decode())
        self.assertEqual(page.read_text(), "<!doctype html><title>Builds</title><h1>Builds</h1>")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required to check Rebuilds.")
    def test_rebuilds_keeps_the_frame_and_count_after_a_cut_read(self) -> None:
        setup = br"""<script>
const realFetch=window.fetch.bind(window);
let cut=true,checkedRead;
window.fetch=async(url,options)=>{
 if(url!=='/rebuilds') return realFetch(url,options);
 const done=checkedRead;
 checkedRead=null;
 const response=await realFetch(cut ? '/short' : '/complete-rebuilds',options);
 return {ok:response.ok,text:async()=>{
  const text=await response.text();
  if(done) requestAnimationFrame(()=>requestAnimationFrame(done));
  return text;
 }};
};
</script>"""
        probe = br"""<script>
addEventListener('load',async()=>{
 const failures=[];
 try{
  const frame=document.querySelector('[data-console-page="rebuilds"]');
  const label=document.querySelector('#rebuild-count');
  const view=()=>frame.contentDocument.querySelector('[data-rebuilds]');
  const refresh=async()=>{
   const ready=new Promise(resolve=>{checkedRead=resolve;});
   dispatchEvent(new Event('focus'));
   await ready;
  };
  const old=view(),count=label.textContent;
  await refresh();
  if(view()!==old || label.textContent!==count) failures.push('The cut read changed Rebuilds.');
  cut=false;
  await refresh();
  if(view()?.textContent!=='New rebuild list' || label.textContent!=='2')
   failures.push('The complete read showed '+JSON.stringify([view()?.textContent,label.textContent,frame.src])+'.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
        initial = b'<div data-rebuilds data-count="1" data-label="One rebuild">Old rebuild list</div>'
        fresh = page_frame.complete_detail(
            b'<div data-rebuilds data-count="2" data-label="Two rebuilds">New rebuild list</div>')
        shell = console.render((), console.AvailablePage("/rebuilds")).replace(b'<head>', b'<head>' + setup, 1)
        shell = shell.replace(b'</body>', probe + b'</body>', 1)
        self.assertEqual(window_probe_results({"/console/": shell, "/rebuilds": initial, "/short": fresh[:-1],
                                               "/complete-rebuilds": fresh}, "/console/?page=rebuilds", "firefox"), [[]])

    def test_navigation_sorts_labels_and_keeps_unavailable_pages_visible(self) -> None:
        configuration = self.configuration / "console.conf"
        config_text = configuration.read_text()
        with self.subTest(config_order="Disks, Alerts, Accounts"):
            lines = config_text.splitlines()
            _ = configuration.write_text("\n".join(
                line for identity in ("disks", "alerts", "accounts")
                for line in lines if line.startswith(f"page.{identity}.")
            ) + "\n")
            markup = ConsoleMarkup()
            markup.feed(console.render(console.read_pages(), console.UnavailablePage()).decode())
            self.assertEqual(markup.pages, ["accounts", "alerts", "disks", "settings"])

        _ = configuration.write_text("\n\n".join(reversed(config_text.split("\n\n"))))
        with patch.object(memory_feed, "page_url", side_effect=FileNotFoundError("fixture page absent"), create=True):
            pages = console.read_pages()
        self.assertEqual([page.identity for page in pages], ["accounts", "alerts", "aws", "builds",
                                                             "disks", "images", "placement_disk", "studio"])
        self.assertIsInstance(pages[5].destination, console.AvailablePage)
        self.assertIsInstance(pages[3].destination, console.UnavailablePage)
        markup = ConsoleMarkup()
        source = console.render(pages, console.UnavailablePage()).decode()
        self.assertEqual(source.count(page_frame.BUTTON_STATES), 1)
        markup.feed(source)
        self.assertEqual(markup.pages, ["accounts", "alerts", "aws", "builds", "disks", "images",
                                        "placement_disk", "studio", "settings"])
        self.assertIn('data-page="rebuilds"\ndata-url="" data-title', source)
        self.assertIn('aria-label="Builds — Not available"', source)
        self.assertNotIn("fixture page absent", source)

    def test_a_missing_url_function_keeps_the_entry_unavailable(self) -> None:
        configuration = self.configuration / "console.conf"
        source = configuration.read_text().replace(
            "python:scripts.build_queue.memory_feed:page_url",
            "python:scripts.build_queue.memory_feed:fixture_page_url_absent")
        _ = configuration.write_text(source)
        pages = console.read_pages()
        self.assertEqual([page.identity for page in pages], ["accounts", "alerts", "aws", "builds",
                                                             "disks", "images", "placement_disk", "studio"])
        self.assertIsInstance(pages[3].destination, console.UnavailablePage)
        self.assertIsInstance(pages[-2].destination, console.AvailablePage)
        self.assertIn('aria-label="Builds — Not available"', console.render(pages, console.read_rebuilds()).decode())

    def test_url_functions_cannot_put_an_external_page_in_the_frame(self) -> None:
        port = 8123
        _ = write_config_fixture(self.configuration / "review_links.conf", f"server_port={port}\n")
        for path in ("https://example.invalid/page", "//example.invalid/page", "/../outside", "/%2e%2e/outside",
                     "http://127.0.0.1:1/page", f"https://127.0.0.1:{port}/page"):
            with self.subTest(path=path), patch.object(memory_feed, "page_url", return_value=path, create=True):
                pages = console.read_pages()
                self.assertIsInstance(pages[3].destination, console.UnavailablePage)

    def news_pages(self, changes: set[str], questions: set[str]) -> tuple[console.ConsolePage, ...]:
        return (console.ConsolePage("changes", "Changes", "list-checks", "Changes", console.AvailablePage("/console/review.html"),
                    lambda _request: frozenset(changes)),
                console.ConsolePage("questions", "Questions", "list-checks", "Questions", console.AvailablePage("/console/review.html"),
                    lambda _request: frozenset(questions)))

    def test_a_page_is_new_when_an_item_arrives_after_its_last_open(self) -> None:
        root = self.root / "snapshots"
        # The first visit records every page's items, so nothing shows as new.
        self.assertEqual(console.news(root, self.news_pages({"a/C1"}, {"q1"}), "changes"), ())
        self.assertEqual(console.news(root, self.news_pages({"a/C1"}, {"q1", "q2"}), "changes"), ("questions",))
        # A new change on the open page is seen at once.
        self.assertEqual(console.news(root, self.news_pages({"a/C1", "a/C2"}, {"q1", "q2"}), "changes"), ("questions",))
        self.assertEqual(console.news(root, self.news_pages({"a/C1", "a/C2"}, {"q1", "q2"}), "questions"), ())
        # A question answered on its page and filed again is new again.
        self.assertEqual(console.news(root, self.news_pages({"a/C1", "a/C2"}, {"q2"}), "questions"), ())
        self.assertEqual(console.news(root, self.news_pages({"a/C2"}, {"q1", "q2"}), "changes"), ("questions",))
        self.assertTrue(review_link.private_name(console.SEEN_NAME))

    def test_a_failing_or_unavailable_page_shows_no_mark_and_keeps_its_record(self) -> None:
        root = self.root / "snapshots"
        _ = console.news(root, self.news_pages({"a/C1"}, {"q1"}), "changes")
        with (patch.object(change_browser, "waiting_changes", return_value=frozenset({"a/C1"})),
              patch.object(change_browser, "waiting_questions", side_effect=OSError("fixture list unreadable"))):
            pages = tuple(console.ConsolePage(page.identity,page.label,page.icon,page.title,page.destination,
                change_browser.waiting_questions if page.identity == "questions" else page.items)
                for page in self.news_pages({"a/C1"}, {"q1"}))
        self.assertEqual(console.news(root, pages, "questions"), ())
        self.assertEqual(console.news(root, self.news_pages({"a/C1"}, {"q1", "q2"}), "changes"), ("questions",))
        unavailable = tuple(console.ConsolePage(page.identity, page.label, page.icon, page.title, console.UnavailablePage(), page.items)
                            for page in self.news_pages({"a/C1"}, {"q1", "q2"}))
        self.assertEqual(console.news(root, unavailable, "changes"), ())

    def test_one_news_request_reads_the_change_lists_once_for_both_pages(self) -> None:
        change = change_browser.WaitingChange("a/C1", "a", UnavailableProduction(Path("fixture.md")), {"#": "C1"})
        question = cast(change_browser.WaitingQuestion, cast(object, SimpleNamespace(key="question/q1")))
        reviews = change_browser.PreparedReviews(
            changes=(change,), queues={}, orders={}, questions=(question,), question_tabs=(), record=staff.StaffSnapshot(()))
        with patch.object(change_browser, "console_reviews", return_value=reviews) as read:
            self.assertEqual(console.news(self.root / "snapshots", (
                console.ConsolePage("changes","Changes","list-checks","Changes",console.AvailablePage("/console/review.html"),change_browser.waiting_changes),
                console.ConsolePage("questions","Questions","list-checks","Questions",console.AvailablePage("/console/review.html"),change_browser.waiting_questions)), "changes"), ())
        self.assertEqual(read.call_count, 1)
        seen = cast(dict[str, list[str]], json.loads((self.root / "snapshots" / change_page.CONSOLE_FOLDER / console.SEEN_NAME).read_text()))
        self.assertEqual((seen["changes"], seen["questions"]), (["a/C1"], ["question/q1"]))


class ConsoleMenuTests(unittest.TestCase):
    def test_the_version_changes_only_with_the_menu(self) -> None:
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio",
                                     console.AvailablePage("/console/studio.html"))
        changes = console.ConsolePage("changes", "Changes", "inbox", "Changes", console.UnavailablePage())
        version = console.menu_version((studio, changes), console.UnavailablePage())
        self.assertIn(f'data-menu-version="{version}"',
                      console.render((studio, changes), console.UnavailablePage()).decode())
        with patch.object(console, "_unavailable_owner_controls", return_value="<p>A new owner name</p>"):
            page = console.render((studio, changes), console.UnavailablePage()).decode()
        self.assertIn("A new owner name", page)
        self.assertIn(f'data-menu-version="{version}"', page)
        renamed = replace(changes, label="Change list")
        self.assertNotEqual(console.menu_version((studio, renamed), console.UnavailablePage()), version)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test.")
    def test_a_page_that_is_not_read_keeps_its_new_mark_until_an_answer_has_a_result(self) -> None:
        setup = b"""<script>
const nativeFetch=window.fetch.bind(window);
let news={new:['builds'],not_read:['review']};
window.fetch=async(url,options)=>String(url)==='/console/news' ? Response.json(news) : nativeFetch(url,options);
</script>"""
        # Each answer also changes the mark of another page, so the probe knows when the page used the answer.
        probe = b"""<script>
addEventListener('load',async()=>{
 const failures=[];
 const marked=page=>!document.querySelector('[data-page="'+page+'"] .new-mark').hidden;
 const until=async(test,label)=>{
  const end=performance.now()+60000;
  while(!test()){if(performance.now()>end) throw new Error(label);await new Promise(resolve=>setTimeout(resolve,20));}
 };
 const answer=value=>{news=value;dispatchEvent(new Event('focus'));};
 try{
  await until(()=>marked('builds'),'The first answer gave no mark.');
  if(marked('review')) failures.push('A page that is not read got a mark.');
  answer({new:['review']});
  await until(()=>marked('review')&&!marked('builds'),'Review got no mark.');
  answer({new:['builds'],not_read:['review']});
  await until(()=>marked('builds'),'The incomplete answer had no effect.');
  if(!marked('review')) failures.push('Review lost its mark while it was not read.');
  answer({new:[]});
  await until(()=>!marked('builds'),'The last answer had no effect.');
  if(marked('review')) failures.push('Review kept its mark after an answer with no new items.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
        pages = tuple(console.ConsolePage(identity, identity.capitalize(), icon, identity.capitalize(),
                                          console.AvailablePage(f"/console/{identity}.html"))
                      for identity, icon in (("studio", "clapperboard"), ("builds", "hammer"), ("review", "inbox")))
        shell = console.render(pages, console.UnavailablePage())
        shell = shell.replace(b"<head>", b"<head>" + setup, 1).replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({"/console/": shell, "/console/studio.html": b"<p>Studio</p>"},
                                              "/console/?page=studio", "firefox"), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test.")
    def test_a_new_menu_loads_after_words_and_sends_end_and_keeps_the_place(self) -> None:
        setup = b"""<script>
const nativeFetch=window.fetch.bind(window);
const loads=Number(sessionStorage.getItem('loads') || 0)+1;
sessionStorage.setItem('loads',loads);
let answers=0,menu='';
window.fetch=async(url,options)=>{
 if(String(url)!=='/console/news') return nativeFetch(url,options);
 answers++;
 return Response.json({new:[],menu});
};
</script>"""
        probe = b"""<script>
addEventListener('load',async()=>{
 const failures=[];
 const pause=milliseconds=>new Promise(resolve=>setTimeout(resolve,milliseconds));
 const until=async(test,label)=>{
  const end=performance.now()+8000;
  while(!test()){if(performance.now()>end) throw new Error(label);await pause(20);}
 };
 const page=name=>document.querySelector('iframe[data-console-page="'+name+'"]');
 const news=async()=>{const before=answers;dispatchEvent(new Event('focus'));await until(()=>answers>before,'No news answer.');};
 const report=()=>nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
 const type=(field,value)=>{field.value=value;field.dispatchEvent(new InputEvent('input',{bubbles:true}));};
 try{
  if(loads>1){
   const stage=sessionStorage.getItem('stage');
   if(stage!=='free') failures.push('The menu loaded again during: '+stage);
   if(location.href!==sessionStorage.getItem('address')) failures.push('The address changed to '+location.href);
   if(page('studio').contentWindow.location.hash!=='#item=L35') failures.push('The Studio lost its place.');
   menu='new menu';
   await news();
   await pause(1300);
   await report();
   return;
  }
  menu=document.getElementById('console-shell').dataset.menuVersion;
  sessionStorage.setItem('stage','the same menu');
  await news();
  await pause(1300);
  document.querySelector('[data-page="review"]').click();
  await until(()=>page('review')?.contentDocument?.querySelector('textarea'),'Review did not open.');
  const hidden=page('review').contentDocument.querySelector('textarea');
  document.querySelector('[data-page="studio"]').click();
  const studio=page('studio').contentWindow,box=studio.document.querySelector('textarea');
  await until(()=>studio.document.querySelector('iframe').contentDocument?.querySelector('textarea'),'The card did not open.');
  const card=studio.document.querySelector('iframe').contentDocument.querySelector('textarea');
  let answer;
  const holds=[
   ['words in the open page',()=>type(box,'My words'),()=>type(box,'')],
   ['words in a hidden page',()=>type(hidden,'My words'),()=>type(hidden,'')],
   ['words in a card in the page',()=>type(card,'My words'),()=>type(card,'')],
   ['an active save',()=>{void studio.save(new Promise(resolve=>{answer=resolve;}));},()=>answer()],
   ['a send without a result',()=>{studio.document.sendActive=()=>true;},()=>{delete studio.document.sendActive;}],
   ['an open dialog',()=>studio.document.querySelector('dialog').showModal(),()=>studio.document.querySelector('dialog').close()],
  ];
  menu='new menu';
  let release=()=>{};
  for(const [label,hold,end] of holds){
   hold();
   sessionStorage.setItem('stage',label);
   release();
   await news();
   await pause(1300);
   release=end;
  }
  sessionStorage.setItem('address',location.href);
  sessionStorage.setItem('stage','free');
  release();
  await pause(8000);
  failures.push('The new menu did not load.');
 }catch(error){failures.push(String(error));}
 await report();
},{once:true});
</script>"""
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio",
                                     console.AvailablePage("/console/studio.html"))
        review = console.ConsolePage("review", "Review", "inbox", "Review",
                                     console.AvailablePage("/console/review.html"))
        shell = console.render((studio, review), console.UnavailablePage())
        shell = shell.replace(b"<head>", b"<head>" + setup, 1).replace(b"</body>", probe + b"</body>", 1)
        studio_page = (b"<script>let saved;window.fetch=()=>saved;"
                       + b"function save(answer){saved=answer;return fetch('/console/studio.html',{method:'POST'});}"
                       + page_frame.REFRESH_SCRIPT.encode()
                       + b'</script><textarea></textarea><dialog>Item</dialog><iframe src="/card"></iframe>')
        query = urlencode({"page": "studio", "at.studio": "/console/studio.html#item=L35"})
        self.assertEqual(window_probe_results({
            "/console/": shell, "/console/studio.html": studio_page, "/console/review.html": b"<textarea></textarea>",
            "/card": b"<textarea></textarea>"}, "/console/?" + query, "firefox"), [[]])


class ForYouNotifierTests(unittest.TestCase):
    'Use fixture snapshots for the notifier and browser controls.'

    def delivery_status(self) -> change_page.DeliveryStatus:
        return change_page.DeliveryStatus(Path(self.enterContext(tempfile.TemporaryDirectory())))

    @staticmethod
    def action(key: str = "action/fixture", status: Literal["open", "done", "withdrawn", "unknown"] = "open") -> for_you.ForYouRow:
        return for_you.ForYouRow(key, "action", "Restore GitHub access", "github-warmup", "natedev",
                                 "/fixture", "sdlc", "Login needs your browser.", "Release check", "",
                                 status, "manual")

    def test_notifier_counts_each_open_row_without_a_preview(self) -> None:
        rows = (self.action(), replace(self.action("rebuild/mac"), kind="rebuild", machine="mac"),
                self.action("action/third"), replace(self.action("action/done"), status="done"))
        with patch.object(for_you, "read", return_value=for_you.ForYouSnapshot(rows, ())):
            result = console.for_you_payload(delivery_status=self.delivery_status())
        self.assertTrue(result["available"])
        assert result["available"] is True
        self.assertEqual(result["count"], 3)
        self.assertNotIn("entries", result)

    def test_zero_and_unavailable_counts_have_distinct_answers(self) -> None:
        for failures, available in (((), True), ((for_you.UnavailableSource("fixture", "Read failed."),), False)):
            with self.subTest(available=available), patch.object(for_you, "read", return_value=for_you.ForYouSnapshot((), failures)):
                answer = console.for_you_payload(delivery_status=self.delivery_status())
                self.assertEqual(answer["available"], available)
                expected: console.ForYouPayload = ({"available": True, "count": 0} if available
                                                  else {"available": False, "unavailable": ["fixture"]})
                self.assertEqual(answer, expected)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for notifier controls.")
    def test_for_you_navigation_on_desktop_and_phone(self) -> None:
        for width in (1400, 390, 681, 700, 715, 716):
            with self.subTest(width=width):
                assert_for_you_navigation(self, width)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_navigation_hides_zero_and_retains_the_last_count(self) -> None:
        settings = Path(__file__).resolve().parents[2] / "config"
        with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
            studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page"))
            source = console.render((studio,), console.UnavailablePage())
        setup = br"""<script>
const nativeFetch=window.fetch.bind(window);
let answer=Response.json({available:false});
window.fetch=(url,options)=>String(url).includes('for-you.json')
 ? Promise.resolve(answer.clone())
 : String(url)==='/console/news' ? Promise.resolve(Response.json({new:[]}))
 : nativeFetch(url,options);
</script>"""
        probe = br"""<script>
(async()=>{
 // The console shell loads nested frames of this page, so only the probe page itself reports.
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const badge=doc=>doc.querySelector('[data-page=studio] [data-studio-count]');
 const show=(doc,count)=>!badge(doc).hidden && badge(doc).textContent===String(count);
 try{
  await flush();
  check(badge(document).hidden,'The first failed read leaves the count hidden.');
  answer=Response.json({available:true,count:0});
  dispatchEvent(new Event('focus'));await flush();
  check(badge(document).hidden,'A confirmed zero leaves the count hidden.');
  answer=Response.json({available:true,count:3});
  dispatchEvent(new Event('focus'));await flush();
  check(show(document,3),'A complete read shows the count.');
  answer=Response.json({available:true,count:0,stale:true,partial:true});
  dispatchEvent(new Event('focus'));await flush();
  check(badge(document).hidden,'The count hides when the current count is zero.');
  const frame=document.createElement('iframe');
  frame.src=location.pathname+'?reload';
  await new Promise(resolve=>{frame.onload=resolve;document.body.append(frame);});
  answer=Response.json({available:false});
  dispatchEvent(new Event('focus'));await flush();
  frame.contentWindow.dispatchEvent(new Event('focus'));await flush();
  check(show(document,3) && show(frame.contentDocument,3),'An incomplete read keeps the last complete count.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup), [[]])

    @unittest.skipUnless(WINDOW_BROWSERS, "A browser is required for the action badge.")
    def test_notifier_keeps_the_newest_complete_count_when_the_server_has_no_count(self) -> None:
        self.assert_notifier_count_fallback(0, {
            "available": True, "count": 1, "stale": True,
            "kept_parts": (for_you.ForYouCountPart.REBUILD_COMPARISON,),
        }, "no count", 1)

    @unittest.skipUnless(WINDOW_BROWSERS, "A browser is required for the action badge.")
    def test_notifier_restores_the_complete_count_after_a_partial_count_and_transport_failure(self) -> None:
        self.assert_notifier_count_fallback(3, {
            "available": True, "count": 0, "stale": True, "partial": True,
            "kept_parts": (for_you.ForYouCountPart.REBUILD_REQUESTS,),
        }, "transport", 3)

    def assert_notifier_count_fallback(
        self, confirmed: int, interim: console.StudioCount,
        failure: Literal["no count", "transport"], expected: int,
    ) -> None:
        settings = Path(__file__).resolve().parents[2] / "config"
        with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
            studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page"))
            source = console.render((studio,), console.UnavailablePage())
        fixture = json.dumps({"confirmed": confirmed, "interim": interim, "failure": failure, "expected": expected})
        setup = b"<script>const fixture=" + fixture.encode() + br""";
const nativeFetch=window.fetch.bind(window);
let answer={available:true,count:fixture.confirmed};
let finishRead;
const nextRead=()=>new Promise(resolve=>{finishRead=resolve;});
const firstRead=nextRead();
window.fetch=(url,options)=>{
 if(String(url)==='/console/news') return Promise.resolve(Response.json({new:[]}));
 if(!String(url).includes('for-you.json')) return nativeFetch(url,options);
 const done=finishRead;
 if(answer===null){
  queueMicrotask(done);
  return Promise.reject(Error('Fixture transport failure.'));
 }
 const response=Response.json(answer);
 return Promise.resolve({ok:response.ok,json:async()=>{
  const value=await response.json();
  // Resume the probe after the notifier processes this result.
  queueMicrotask(done);
  return value;
 }});
};
</script>"""
        probe = br"""<script>
(async()=>{
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const refresh=value=>{
  answer=value;
  const finished=nextRead();
  dispatchEvent(new Event('focus'));
  // A timer runs after all promise steps of the shell.
  return finished.then(()=>new Promise(resolve=>setTimeout(resolve)));
 };
 const entry=document.querySelector('[data-page=studio]'),badge=entry.querySelector('[data-studio-count]');
 const hasCount=count=>badge.hidden===(count===0) && badge.textContent===String(count);
 try{
  await firstRead;
  check(hasCount(fixture.confirmed),'The entry uses the confirmed count.');
  await refresh(fixture.interim);
  check(hasCount(fixture.interim.count),'The entry uses the latest response.');
  await refresh(fixture.failure==='transport' ? null : {available:false});
  check(hasCount(fixture.expected),'The entry uses the latest complete count after '+fixture.failure+'.');
  check(entry.hasAttribute('data-stale'),'The retained count is stale.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        for browser in WINDOW_BROWSERS:
            with self.subTest(browser=browser):
                self.assertEqual(window_probe_results({"/notifier": markup}, "/notifier", browser), [[]])


def assert_for_you_navigation(case: unittest.TestCase, width: int) -> None:
    'Exercise the real shell with controlled reads and timers.'
    settings = Path(__file__).resolve().parents[2] / "config"
    pages = (console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page")),
             console.ConsolePage("images", "Images", "image", "Images", console.AvailablePage("/console/images.html")),
             console.ConsolePage("accounts", "Accounts", "users", "Accounts", console.AvailablePage("/accounts")))
    with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
        source = console.render(pages, console.UnavailablePage()).decode()
    setup = r'''<script>
const nativeFetch=window.fetch.bind(window),timers=new Map();
let mode='failed',reads=0,visibility='visible',finishRead;
let accountsQuota={level:'urgent',name:'Urgent: 4% left'};
Object.defineProperty(document,'visibilityState',{get:()=>visibility});
window.setInterval=(run,ms)=>{const id=timers.size+1;timers.set(id,{run,ms});return id;};
window.clearInterval=id=>timers.delete(id);
window.fetch=async(url,options)=>{
 if(String(url).includes('for-you.json')){reads++;if(mode==='failed') throw Error('Read failed.');
  const unavailable=mode==='unavailable' || mode==='http-unavailable';
  const payload=unavailable ? {available:false}
   : {available:true,count:mode==='zero'?0:6,...(mode==='saved' ? {saved:2} : {})};
  payload.accounts_quota=accountsQuota;
  const status=mode==='http-unavailable' ? 503 : 200;
  const answer={status,ok:status===200,json:async()=>payload};
  if(mode==='delayed') return new Promise(resolve=>{finishRead=()=>resolve(answer);});
  return answer;}
 if(options?.method==='POST') return new Response('{"new":[]}');
 return nativeFetch(url,options);
};
</script>'''
    probe = r'''<script>
(async()=>{
const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
try{
 await flush();
 const entry=document.querySelector('[data-page=studio]'),shell=document.querySelector('.shell');
 const badge=entry.querySelector('[data-studio-count]');
 const header=document.querySelector('.mobile-header [data-mobile-page=studio]');
 check(!document.querySelector('[data-page=for-you]') && !document.querySelector('[data-go-entry]'),'The For you and Go entries are absent.');
 check(header?.getAttribute('href')===__NEEDS_ME__,'The phone link points to the Needs me list.');
 check(badge.hidden,'A failed first read leaves the count hidden.');
 check(header?.hidden,'A failed first read leaves the header control hidden.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 check(!badge.hidden && badge.textContent==='6','The Studio entry shows the Studio count.');
 check(!header?.hidden && header?.querySelector('b').textContent==='6','The header control shows the same count.');
 check(Boolean(header?.getBoundingClientRect().width)===(innerWidth<=680),'Only the phone displays the header control.');
 if(innerWidth<=680) document.getElementById('mobile-nav-toggle').click();
 check(badge.getBoundingClientRect().width>0,'The count is visible in the navigation.');
 mode='failed';dispatchEvent(new Event('focus'));await flush();
 check(entry.hasAttribute('data-stale') && badge.textContent==='6','A failed read keeps the last count.');
 mode='saved';dispatchEvent(new Event('focus'));await flush();
 check(badge.textContent==='4' && header?.querySelector('b').textContent==='4','A saved answer leaves the count.');
 mode='failed';dispatchEvent(new Event('focus'));await flush();
 check(entry.hasAttribute('data-stale') && badge.textContent==='4','A failed read keeps the count without the saved answers.');
 visibility='hidden';document.dispatchEvent(new Event('visibilitychange'));const before=reads;
 for(const timer of timers.values()) timer.run();await flush();
 check(reads===before && timers.size===0,'Hidden pages stop timed reads.');
 mode='good';visibility='visible';document.dispatchEvent(new Event('visibilitychange'));await flush();
 check(reads>before && timers.size>0,'Visibility resumes reads and the timer.');
 const frame=document.querySelector('[data-console-page=studio]');
 const queued=reads;mode='delayed';dispatchEvent(new Event('focus'));
 check(reads===queued+1 && typeof finishRead==='function','The fixture starts one blocked read.');
 const completion={origin:location.origin,source:frame.contentWindow,data:'for-you-completed'};
 dispatchEvent(new MessageEvent('message',completion));
 dispatchEvent(new MessageEvent('message',completion));
 check(reads===queued+1,'Completion does not start a concurrent read.');
 mode='zero';finishRead();await flush();
 check(reads===queued+2 && badge.hidden && !entry.hidden,'Completion queues one read and zero hides only the count.');
 check(header?.hidden,'Zero hides the phone header control.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 mode='zero';document.dispatchEvent(new Event('for-you-snapshot'));await flush();
 check(badge.hidden,'A Studio row change reads the count again.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 if(innerWidth<=680 && header){
  document.querySelector('[data-page=images]').click();
  await flush();
  header.click();
  const url=new URL(location.href);
  check(!frame.hidden && url.searchParams.get('page')==='studio' && header.getAttribute('aria-current')==='page'
   && url.searchParams.get('extra')==='kept','The phone header opens the Studio and keeps the other parameters.');
 }
 if(innerWidth>680){
  document.getElementById('nav-toggle').click();await flush();
  check(badge.getBoundingClientRect().width>0,'The collapsed rail keeps the badge.');
 }
 if(innerWidth===1400){
  const badge=document.querySelector('[data-page=accounts] #nav-quota');
  check(!badge.hidden && badge.getBoundingClientRect().width>0 && badge.getAttribute('aria-label')==='Urgent: 4% left',
   'the collapsed Accounts entry shows the urgent icon and its accessible name');
  if(shell.classList.contains('collapsed')) document.getElementById('nav-toggle').click();
  accountsQuota={level:'warning',name:'Warning: 9% left'};
  dispatchEvent(new Event('focus'));await flush();
  check(badge.getBoundingClientRect().width>0 && badge.querySelector('.lucide-triangle-alert')
   && !badge.querySelector('.lucide-octagon-alert'),'the next count read changes the open entry to warning');
  accountsQuota={level:'none',name:''};
  dispatchEvent(new Event('focus'));await flush();
  check(badge.hidden,'the next count read removes the last alert');
  const listLoaded=()=>new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  const loaded=listLoaded();
  frame.src='/page?filter=mine&restart=1#q=auto';
  await loaded;
  const list=frame.contentWindow;
  const cleared=new Promise(resolve=>list.addEventListener('hashchange',resolve,{once:true}));
  list.location.hash='q=';
  await cleared;
  const saved=new URL(location.href).searchParams.get('at.studio');
  check(saved==='/page?filter=mine&restart=1#q=','The console saves the cleared List address.');
  const failedLoad=listLoaded();
  frame.src='data:text/html,Unavailable';
  await failedLoad;
  await listLoaded();
  check(list.location.pathname+list.location.search+list.location.hash===saved,
   'The frame retry opens the last saved List address with the words cleared.');
 }
}catch(error){failures.push(String(error));}
await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
    layout = source.replace('</head>', setup + '</head>')
    probe = probe.replace('__NEEDS_ME__', json.dumps(FOR_YOU_QUERY))
    page = layout.replace('</body>', probe + '<img hidden src="/complete"></body>').encode()
    list_fixture = (
        '<!doctype html><title>List fixture</title><button>Fixture control</button>'
        + record_table.words_box('list-search', 'Filter by words')
        + '<script>' + record_table.SCRIPT
        + "filterControl.bind(document.querySelector('[data-filter-words]'),()=>{});</script>"
    ).encode()
    results: list[list[str]] = []
    complete = threading.Event()

    class Probe(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            if self.path == '/complete':
                _ = complete.wait(35)
            elif self.path.startswith('/?'):
                _ = self.wfile.write(page)
            elif self.path.startswith('/page?'):
                _ = self.wfile.write(list_fixture)
            else:
                _ = self.wfile.write(b'<!doctype html><title>Fixture</title><button>Fixture control</button>')

        def do_POST(self) -> None:
            results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(204)
            self.end_headers()
            complete.set()

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Probe) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Keep the shared Firefox tab open until the probe posts its results.
            firefox_until_complete(
                f'http://127.0.0.1:{server.server_port}/?page=studio&at.studio=%2Fpage%3Ffilter%3Dmine&extra=kept',
                complete, window_size=(width, 800), dark=True, timeout=40)
        finally:
            server.shutdown()
            thread.join(5)
    case.assertEqual(results, [[]])


if __name__ == "__main__":
    _ = unittest.main()

"""Test the console with private configuration and pages."""
from __future__ import annotations

from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import redirect_stderr
from dataclasses import replace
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

from scripts.console_text.test_support import accepting_console_text
from scripts.agents.remote import local_machine
from scripts.aws_target import aws_page, machines_page
from scripts.build_queue import memory_feed
from scripts.disks import disks_page
from scripts.lib import conf
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.production import investigation, producer_map, staff
from scripts.production.change_routing import UnavailableProduction
from scripts.rebuild import need
from scripts.review_links import (
    change_browser, change_page, console, for_you, investigations_page, page_frame, record_table, review_link,
    review_submissions, serve,
)
from scripts.review_links.browser_test_support import firefox_probe_results, firefox_until_complete
from scripts.review_links.test_page_frame import window_probe_results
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


class ConsoleTests(unittest.TestCase):
    root: Path = Path()
    configuration: Path = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="console-test-")))
        self.configuration = self.root / "config"
        self.configuration.mkdir()
        for stem in ("console", "review_links", "change_review"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{stem}.conf",
                                         self.configuration / f"{stem}.conf")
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
            + "page.review.label=Review\npage.review.icon=inbox\npage.review.title=Review\n"
            + "page.review.url=python:scripts.review_links.review_page:page_url\n"
            + "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
        configuration = self.configuration / "console.conf"
        _ = configuration.write_text(re.sub(r"^page\.list\.(label|icon|title|url|items)=.*\n", "", configuration.read_text(), flags=re.M))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(self.configuration), "REVIEW_LINKS_ROOT": str(self.root / "snapshots"),
            "REVIEW_LINKS_HOST": "127.0.0.1", "STAFF_FILE": str(self.root / "staff.json"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state")})))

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
            payload = console.for_you_payload()
        self.assertTrue(payload["available"])
        assert payload["available"] is True
        self.assertEqual((payload["count"], [row["key"] for row in payload["entries"]]), (1, ["rebuild/natedev"]))
        self.assertEqual(payload.get("partial", False), not saved_mac_path)
        source = console.render((), console.UnavailablePage())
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
  const entry=document.querySelector('[data-page=for-you]');
  const badge=entry.querySelector('[data-for-you-count]');
  for(const width of [1440,390]){
   frameElement.style.width=width+'px';await flush();
   if(width===390) document.getElementById('mobile-nav-toggle').click();
   check(badge.getBoundingClientRect().width>0 && badge.textContent==='1','The badge shows one.');
   check(!entry.hasAttribute('data-stale') && entry.getAttribute('aria-label')==='For you: 1',
         'The comparison-only count omits the stale state.');
  }
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup, window_size=(1440, 900)), [[]])

    def test_aws_machines_stays_next_to_aws_when_the_page_is_unavailable(self) -> None:
        self.assertIn("server", console.ICON_NAMES)
        self.assertTrue((page_frame.ICONS / "server.svg").is_file())
        self.assertIn('class="lucide lucide-server"', console.icon_svg("server"))
        with patch.object(machines_page, "output_folder", return_value=self.root / "snapshots/aws"):
            pages = console.read_pages()
        aws = next(index for index, page in enumerate(pages) if page.identity == "aws")
        self.assertEqual(pages[aws + 1].identity, "aws_machines")
        self.assertIsInstance(pages[aws + 1].destination, console.UnavailablePage)
        source = console.render(pages, console.UnavailablePage()).decode()
        self.assertIn('data-page="aws_machines" data-url="" data-title="AWS Machines" aria-label="AWS Machines — Not available"', source)

    def test_new_item_tooltip_names_the_owner_in_the_dialog_route_for_each_page(self) -> None:
        production = self.root / "production.md"
        _ = production.write_text("# Production\n> **Status: PRODUCTION — running.**\n")
        showrunner = staff.StaffRow(staff.StaffId("showrunner-staff"), "showrunner", "natedev", staff.STAFF_ROOT,
                                    current_session=staff.StaffId("showrunner-session"),
                                    doc=staff.LiveDoc(local_machine(), production))
        producer = staff.StaffRow(staff.StaffId("producer-staff"), "producer", "morty", staff.STAFF_ROOT,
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
    def test_unavailable_aws_machines_opens_new_item_for_aws(self) -> None:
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
                                 f"page.aws_machines.owner={aws.id}\npage.studio.owner={morty.id}\n")
        _ = (self.configuration / f"{producer_map.STEM}.conf").write_text(f"{builds.id}={morty.id}\n")
        pages = (console.ConsolePage("aws_machines", "AWS Machines", "server", "AWS Machines", console.UnavailablePage()),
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
  if(route.pathname==='/console/review/new-item' && route.search) {
   check(options?.headers?.['X-New-Item-Route']==='producer', 'The dialog requests producer routing.');
   requests.push(route.search);
   return Response.json(pageOptions[route.searchParams.get('page')]);
  }
  if(route.pathname==='/console/review/new-item' && options?.method==='POST') {
   captures.push(options.body);
  }
  return Response.json({}, {status:400});
 };
 try {
  const pane=document.querySelector('#page-unavailable');
  const control=pane.querySelector('[data-page-owner="aws_machines"]');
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
  check(requests.join()==='?page=aws_machines' && recipients.querySelector('input:checked')?.value==='morty-staff',
        'The dialog selects the producer for AWS Machines.');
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
  check(requests.join()==='?page=aws_machines,?page=studio' &&
        recipients.querySelector('input:checked')?.value==='morty-staff',
        'The Studio dialog selects its producer.');
  check(dialog.querySelector('[data-route-assignee]').textContent==='morty assigns it',
        'The Studio dialog lets the producer assign the item.');
  check(choices()==='dwight,morty', 'The Studio dialog offers both producers.');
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
        output = self.root / "snapshots/aws"
        output.mkdir(parents=True)
        _ = (output / machines_page.PAGE_NAME).write_text("<title>AWS Machines</title>", encoding="utf-8")
        with (patch.object(memory_feed, "page_url", return_value="/builds/memory_live.html", create=True),
              patch.object(aws_page, "page_url", return_value="/aws/aws_prices.html"),
              patch.object(machines_page, "output_folder", return_value=output),
              patch.object(disks_page, "page_url", return_value="/disks/disks.html")):
            source = console.render(console.read_pages(), console.read_rebuilds()).decode()
        self.assertEqual(change_page.console_url(), f"http://127.0.0.1:{conf.read('review_links').whole('server_port')}/console/")
        folder = self.root / "snapshots" / change_page.CONSOLE_FOLDER
        self.assertTrue((folder / change_page.BROWSER_MANIFEST).is_file())
        markup = ConsoleMarkup()
        markup.feed(source)
        self.assertEqual(markup.pages, ["accounts", "aws", "aws_machines", "builds", "disks", "alerts", "images", "studio",
                                        "review", "placement_disk", "settings"])
        self.assertEqual(markup.sources, [])
        self.assertEqual(source.count('aria-hidden="true" focusable="false"'), 27)
        self.assertEqual(source.count('class="lucide lucide-sparkle"'), 11)
        self.assertEqual(source.count('<span class="new-mark" hidden>'), 10)
        self.assertIn('<span class="new-mark" id="menu-new" hidden>', source)
        self.assertIn('data-news="/console/news"', source)
        self.assertIn("showNews();\n    loadNews();\n    if (navigate && phone.matches) collapse(true);", source)
        self.assertIn("const value = fresh.has(entry.dataset.page) && !entry.hasAttribute('aria-current');", source)
        self.assertIn("function refresh() { loadRebuilds(); loadNews(); badges.refresh(); }", source)
        base = f"/{change_page.CONSOLE_FOLDER}"
        changes = f"{base}/review.html"
        self.assertIn(f'data-url="{changes}" data-title="Review"', source)
        self.assertNotIn('data-page="questions"', source)
        self.assertNotIn('data-page="investigations"', source)
        self.assertIn('data-url="/console/studio.html" data-title="The Studio"', source)
        self.assertIn('data-page="review"', source)
        self.assertIn(f'data-url="{base}/{change_page.REBUILDS_NAME}" data-title="Rebuilds needed" hidden>', source)
        retry = conf.read("review_links").number("frame_retry_seconds")
        self.assertIn(f'data-frame-retry-seconds="{retry}"', source)
        self.assertIn("try { loaded = frame.contentWindow.location.origin === location.origin; } catch (_) {}", source)
        self.assertIn('<a class="rebuild-link" id="rebuild-link" href="?page=rebuilds" data-page="rebuilds"', source)
        self.assertIn("const pages = [...entries, rebuildLink];", source)
        self.assertIn("if (shown) shown.replaceWith(shown.ownerDocument.importNode(parsed, true));", source)
        self.assertIn("const opened = current === rebuildLink || current.dataset.page === 'for-you' || !document.hasFocus()", source)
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
        for removed in ("<dialog", "showModal", "lucide-x"):
            self.assertNotIn(removed, source)
        self.assertIn('class="lucide lucide-refresh-cw"', source)
        self.assertIn("/builds/memory_live.html", source)
        self.assertIn("/aws/aws_prices.html", source)
        self.assertIn('data-url="/aws/machines.html" data-title="AWS Machines"', source)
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
        self.assertEqual(pages | {"list", "rebuilds", "settings"}, page_frame.OWNER_PAGES)
        for page in page_frame.OWNER_PAGES:
            with self.subTest(page=page):
                self.assertRegex(settings[f"page.{page}.owner"], r"^[a-f0-9-]{36}$")
        self.assertEqual(settings["owner.default"], settings["page.review.owner"])

    def test_repository_config_puts_the_placement_disk_tab_last_with_the_torus_icon(self) -> None:
        path = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        settings = conf.read(path).values()
        pages = [key.split(".")[1] for key in settings if key.startswith("page.") and key.endswith(".url")]
        self.assertEqual(pages[-1], "placement_disk")
        self.assertEqual(settings["page.placement_disk.icon"], "torus")
        self.assertIn("torus", console.ICON_NAMES)
        self.assertTrue((page_frame.ICONS / "torus.svg").is_file())
        self.assertIn('class="lucide lucide-torus"', console.icon_svg("torus"))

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
        cases = (
            ("/console/list.html" + list_suffix, studio_place, studio_home + list_suffix),
            ("", studio_place, studio_place),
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

    def test_config_order_and_unavailable_pages_remain_visible(self) -> None:
        source = (self.configuration / "console.conf").read_text()
        blocks = source.split("\n\n")
        _ = (self.configuration / "console.conf").write_text("\n\n".join(reversed(blocks)))
        with patch.object(memory_feed, "page_url", side_effect=FileNotFoundError("fixture page absent"), create=True):
            pages = console.read_pages()
        self.assertEqual([page.identity for page in pages], ["placement_disk", "review", "studio", "images", "alerts",
                                                             "disks", "builds", "aws_machines", "aws", "accounts"])
        self.assertIsInstance(pages[3].destination, console.AvailablePage)
        self.assertIsInstance(pages[6].destination, console.UnavailablePage)
        markup = ConsoleMarkup()
        source = console.render(pages, console.UnavailablePage()).decode()
        self.assertEqual(source.count(page_frame.BUTTON_STATES), 1)
        markup.feed(source)
        self.assertEqual(markup.pages, ["placement_disk", "review", "studio", "images", "alerts", "disks", "builds",
                                        "aws_machines", "aws", "accounts", "settings"])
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
        self.assertEqual([page.identity for page in pages], ["accounts", "aws", "aws_machines", "builds", "disks", "alerts", "images", "studio",
                                                             "review", "placement_disk"])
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

    def test_ready_investigation_answers_mark_the_page_until_a_visit(self) -> None:
        pages = (console.ConsolePage("investigations", "Investigations", "search", "Investigations",
                    console.AvailablePage("/console/review.html"), investigations_page.waiting_investigations),)
        root = self.root / "snapshots"
        owner = staff.StaffId("orphan-owner")
        self.assertEqual(console.news(root, pages, "changes"), ())
        item = investigation.file(owner, "Find the cause", "Why?", waiting_why='The owner must complete the investigation.')
        self.assertEqual(console.news(root, pages, "changes"), ())
        ready = investigation.answer(owner, item.id, "Found it.")
        self.assertEqual(investigations_page.waiting_investigations(console.NewsRequest(root)),
                         frozenset({f"{owner}/{item.id}/{ready.answered}"}))
        self.assertEqual(console.news(root, pages, "changes"), ("investigations",))
        self.assertEqual(console.news(root, pages, "investigations"), ())
        self.assertEqual(console.news(root, pages, "changes"), ())
        _ = investigation.mark_read(owner, item.id)
        self.assertEqual(investigations_page.waiting_investigations(console.NewsRequest(root)), frozenset())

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


class ForYouNotifierTests(unittest.TestCase):
    'Use fixture snapshots for the notifier and browser controls.'

    @staticmethod
    def action(key: str = "action/fixture", status: Literal["open", "done", "withdrawn", "unknown"] = "open") -> for_you.ForYouRow:
        return for_you.ForYouRow(key, "action", "Restore GitHub access", "github-warmup", "natedev",
                                 "/fixture", "sdlc", "Login needs your browser.", "Release check", "",
                                 status, "manual", "")

    def test_notifier_counts_each_open_row_and_limits_the_panel_to_two_entries(self) -> None:
        rows = (self.action(), replace(self.action("rebuild/mac"), kind="rebuild", machine="mac"),
                self.action("action/third"), replace(self.action("action/done"), status="done"))
        with patch.object(for_you, "read", return_value=for_you.ForYouSnapshot(rows, ())):
            result = console.for_you_payload()
        self.assertTrue(result["available"])
        assert result["available"] is True
        self.assertEqual(result["count"], 3)
        self.assertEqual(len(result["entries"]), 2)
        self.assertEqual(result["entries"][1]["machine"], "mac")
        self.assertEqual([entry["href"] for entry in result["entries"]], ["?page=for-you", "?page=for-you"])

    def test_zero_and_unavailable_counts_have_distinct_answers(self) -> None:
        for failures, available in (((), True), ((for_you.UnavailableSource("fixture", "Read failed."),), False)):
            with self.subTest(available=available), patch.object(for_you, "read", return_value=for_you.ForYouSnapshot((), failures)):
                answer = console.for_you_payload()
                self.assertEqual(answer["available"], available)
                expected: console.ForYouPayload = ({"available": True, "count": 0, "entries": []} if available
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
            source = console.render((), console.UnavailablePage())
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
 const entry=doc=>doc.querySelector('[data-page=for-you]');
 const show=(doc,count)=>!entry(doc).hidden && entry(doc).querySelector('b').textContent===String(count);
 try{
  await flush();
  check(entry(document).hidden,'The first failed read leaves For you hidden.');
  answer=Response.json({available:true,count:0,entries:[]});
  dispatchEvent(new Event('focus'));await flush();
  check(entry(document).hidden,'A confirmed zero leaves For you hidden.');
  answer=Response.json({available:true,count:3,entries:[]});
  dispatchEvent(new Event('focus'));await flush();
  check(show(document,3),'A complete read shows For you with the count.');
  answer=Response.json({available:true,count:0,entries:[],stale:true,partial:true});
  dispatchEvent(new Event('focus'));await flush();
  check(entry(document).hidden,'For you hides when the current count is zero.');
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

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_notifier_keeps_the_newest_complete_count_when_the_server_has_no_count(self) -> None:
        rebuild: console.ForYouEntry = {
            "key": "rebuild/natedev", "kind": "rebuild", "title": "Apply the new settings",
            "command": "rebuild", "machine": "natedev", "requested_by": "watcher",
            "href": "?page=review&at.review=%2Fconsole%2Freview.html",
        }
        self.assert_notifier_count_fallback(0, {
            "available": True, "count": 1, "entries": [rebuild], "stale": True,
            "kept_parts": (for_you.ForYouCountPart.REBUILD_COMPARISON,),
        }, "no count", 1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_notifier_restores_the_complete_count_after_a_partial_count_and_transport_failure(self) -> None:
        self.assert_notifier_count_fallback(3, {
            "available": True, "count": 0, "entries": [], "stale": True, "partial": True,
            "kept_parts": (for_you.ForYouCountPart.REBUILD_REQUESTS,),
        }, "transport", 3)

    def assert_notifier_count_fallback(
        self, confirmed: int, interim: console.StaleForYouPayload | console.PartialForYouPayload,
        failure: Literal["no count", "transport"], expected: int,
    ) -> None:
        settings = Path(__file__).resolve().parents[2] / "config"
        with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
            source = console.render((), console.UnavailablePage())
        fixture = json.dumps({"confirmed": confirmed, "interim": interim, "failure": failure, "expected": expected})
        setup = b"<script>const fixture=" + fixture.encode() + br""";
const nativeFetch=window.fetch.bind(window);
let answer={available:true,count:fixture.confirmed,entries:[]};
window.fetch=(url,options)=>{
 if(String(url)==='/console/news') return Promise.resolve(Response.json({new:[]}));
 if(!String(url).includes('for-you.json')) return nativeFetch(url,options);
 if(answer===null) return Promise.reject(Error('Fixture transport failure.'));
 return Promise.resolve(Response.json(answer));
};
</script>"""
        probe = br"""<script>
(async()=>{
 // The console shell loads nested frames of this page, so only the probe page itself reports.
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const refresh=async value=>{answer=value;dispatchEvent(new Event('focus'));await flush();};
 const entry=document.querySelector('[data-page=for-you]');
 const hasCount=count=>entry.hidden===(count===0) && entry.querySelector('b').textContent===String(count);
 try{
  await flush();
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
        self.assertEqual(firefox_probe_results(markup), [[]])


def assert_for_you_navigation(case: unittest.TestCase, width: int) -> None:
    'Exercise the real shell with controlled reads and timers.'
    settings = Path(__file__).resolve().parents[2] / "config"
    pages = (console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page")),
             console.ConsolePage("review", "Review", "inbox", "Review", console.AvailablePage("/console/review.html")),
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
  const payload=unavailable ? {available:false} : {available:true,count:mode==='zero'?0:2,entries:[]};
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
 const entry=document.querySelector('[data-page=for-you]'),shell=document.querySelector('.shell');
 const badge=entry.querySelector('b');
 const header=document.querySelector('.mobile-header [data-mobile-page=for-you]');
 check(entry.getAttribute('href')==='?page=for-you','The navigation link points to For you.');
 check(header?.getAttribute('href')==='?page=for-you','The phone link points to For you.');
 check(entry.hidden,'A failed first read leaves For you hidden.');
 check(header?.hidden,'A failed first read leaves the header control hidden.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 check(!entry.hidden && badge.textContent==='2','The entry shows two actions.');
 check(!header?.hidden && header?.querySelector('b').textContent==='2','The header control shows two actions.');
 check(Boolean(header?.getBoundingClientRect().width)===(innerWidth<=680),'Only the phone displays the header control.');
 check(!document.querySelector('#action-popover') && !document.querySelector('.for-you-slot'),'The old panel is absent.');
 check(document.querySelector('[data-page=review]'),'Review stays in navigation.');
 if(innerWidth<=680) document.getElementById('mobile-nav-toggle').click();
 check(badge.getBoundingClientRect().width>0,'The count is visible in the navigation.');
 mode='failed';dispatchEvent(new Event('focus'));await flush();
 check(entry.hasAttribute('data-stale') && badge.textContent==='2','A failed read keeps the last count.');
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
 check(reads===queued+2 && entry.hidden,'Completion queues one read and zero hides the entry.');
 check(header?.hidden,'Zero hides the phone header control.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 entry.click();
 const actionFrame=document.querySelector('[data-console-page=for-you]');
 const url=new URL(location.href);
 check(actionFrame && !actionFrame.hidden && new URL(actionFrame.src).pathname==='/console/for-you.html',
  'The entry opens the For you page in the console.');
 check(url.searchParams.get('page')==='for-you' && url.searchParams.get('at.studio')==='/page?filter=mine'
  && url.searchParams.get('extra')==='kept','The For you link preserves the other console parameters.');
 await new Promise(resolve=>actionFrame.addEventListener('load',resolve,{once:true}));
 const publish=count=>{
  actionFrame.contentDocument.body.innerHTML='<div data-for-you-cards data-count-confirmed data-count="'+count+'"></div>';
  actionFrame.dispatchEvent(new Event('for-you-snapshot',{bubbles:true}));
 };
 mode='zero';dispatchEvent(new Event('focus'));await flush();
 check(!entry.hidden && badge.textContent==='2','Other badge reads cannot change the open frame count.');
 publish(0);
 check(entry.hidden && !actionFrame.hidden,'Zero hides the entry while the For you page stays open.');
 mode='good';publish(2);dispatchEvent(new Event('focus'));await flush();
 if(innerWidth<=680 && header){
  document.querySelector('[data-page=studio]').click();
  await flush();
  header.click();
  const reopened=document.querySelector('[data-console-page=for-you]');
  check(reopened && !reopened.hidden && header.getAttribute('aria-current')==='page',
   'The phone header opens For you in the console.');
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
  const fixture=document.createElement('iframe');
  fixture.style.cssText='position:fixed;left:0;top:0;width:716px;height:800px;border:0';
  const bookmark='/console/?page=investigations&at.investigations='+
   encodeURIComponent('/console/investigations.html?show=all&sort=Age&dir=asc'+
    '#state=open&showrunner=builds&q=shard&sort=Owner&dir=desc');
  fixture.src=bookmark;
  await new Promise(resolve=>{fixture.addEventListener('load',resolve,{once:true});document.body.append(fixture);});
  const layout=fixture.contentDocument;
  const opened=new URL(fixture.contentWindow.location.href);
  const reviewFrame=layout.querySelector('iframe[title="Review"]');
  const filters=new URLSearchParams(new URL(reviewFrame.src).hash.slice(1));
  check(opened.searchParams.get('page')==='review' && filters.get('type')==='investigations' &&
   filters.get('show')==='all' && filters.get('source-owner')==='builds' && filters.get('q')==='shard',
   'the legacy Console bookmark opens the combined filter and preserves its filters');
  check(filters.get('sort')==='Owner' && filters.get('dir')==='desc',
   'The legacy tab uses the sort and direction from the fragment.');
  fixture.remove();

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
            elif self.path.startswith('/console/?page=investigations'):
                _ = self.wfile.write(layout.encode())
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
            shown = firefox_until_complete(
                f'http://127.0.0.1:{server.server_port}/?page=studio&at.studio=%2Fpage%3Ffilter%3Dmine&extra=kept',
                complete, window_size=(width, 800), dark=True, timeout=40)
            case.assertTrue(shown, 'Firefox did not post the probe result.')
        finally:
            server.shutdown()
            thread.join(5)
    case.assertEqual(results, [[]])


if __name__ == "__main__":
    _ = unittest.main()

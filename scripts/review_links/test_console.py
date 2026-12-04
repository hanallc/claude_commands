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
from scripts.production import investigation, producer_map, record_store, staff, the_list
from scripts.production.change_routing import UnavailableProduction
from scripts.rebuild import need
from scripts.review_links import (
    change_browser, change_page, console, for_you, investigations_page, item_links, list_page, page_frame, record_table, review_link,
    review_items, review_page, review_submissions, serve,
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
        if values.get("class") == "nav-entry" and (identity := values.get("data-page")):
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
 ? Promise.resolve(Response.json(fixture)) : nativeFetch(url,options);
</script>"""
        probe = br"""<script>
(async()=>{
 // The console shell loads nested frames of this page, so only the probe page itself reports.
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  frameElement.style.width='1440px';await flush();
  const desktop=document.querySelector('.for-you-slot button');
  const badge=desktop.querySelector('[data-for-you-count]');
  check(innerWidth===1440 && !badge.hidden && badge.textContent==='1','The desktop badge shows one.');
  check(desktop.querySelector('[data-for-you-state]').hidden &&
        desktop.getAttribute('aria-label')==='For you: 1','The desktop badge omits the stale state.');
  desktop.click();await flush();
  const panel=document.querySelector('#action-popover');
  check(!panel.hidden && panel.querySelector('article').dataset.key==='rebuild/natedev',
        'The panel shows the natedev request.');
  check(panel.querySelector('[data-for-you-failure]').hidden,'The panel omits the stale text.');
  frameElement.style.width='390px';await flush();
  const phone=document.querySelector('.mobile-header [data-for-you-toggle]');
  const phoneBadge=phone.querySelector('[data-for-you-count]');
  check(innerWidth===390 && phoneBadge.getBoundingClientRect().width>0 &&
        phoneBadge.textContent==='1' && getComputedStyle(phoneBadge).outlineStyle==='none',
        'The phone badge shows one without a stale outline.');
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
        # Settings has an icon. Each other page has an icon and a new mark.
        self.assertEqual(source.count('aria-hidden="true" focusable="false"'), 30)
        self.assertEqual(source.count('class="lucide lucide-sparkle"'), 11)
        self.assertEqual(source.count('<span class="new-mark" hidden>'), 10)
        self.assertIn('<span class="new-mark" id="menu-new" hidden>', source)
        self.assertIn('data-news="/console/news"', source)
        self.assertIn("showNews();\n    loadNews();\n    if (navigate && phone.matches) collapse(true);", source)
        self.assertIn("const value = fresh.has(entry.dataset.page) && !entry.hasAttribute('aria-current');", source)
        self.assertIn("function refresh() { loadRebuilds(); loadNews(); actions.refresh(); }", source)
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
        self.assertIn("const opened = current === rebuildLink || !document.hasFocus() ? '' : current.dataset.page;", source)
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
        self.assertEqual(source.count(f'@media {console.PHONE_QUERY}'), 2)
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

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test.")
    def test_review_item_number_opens_studio_and_keeps_the_question_open(self) -> None:
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio",
                                    console.AvailablePage(page_frame.STUDIO_PAGE_PATH))
        review = console.ConsolePage("review", "Review", "inbox", "Review",
                                     console.AvailablePage("/console/review.html"))
        target = item_links.ItemLinkTarget("keeper", 2262, "Compare the result", True)
        link = item_links.link_html("Check item 2262.", {2262: target}.get, item_links.ItemLinkLocation.STUDIO_PAGE)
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
    studio.getAttribute('src')!=='/console/studio.html#item=keeper%2FL2262&reveal=1')
  failures.push('The link must open the item at its Studio place.');
 document.querySelector('[data-page="review"]').click();
 if(review.hidden || review.contentDocument.querySelector('details[open]')!==question)
  failures.push('Review must keep its open question.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
        shell = console.render((studio, review), console.UnavailablePage()).replace(b"</body>", probe + b"</body>")
        self.assertEqual(window_probe_results({
            "/console/": shell, page_frame.STUDIO_PAGE_PATH: b"<title>Studio fixture</title>",
            "/console/review.html": question.encode(),
        }, "/console/?page=review", "firefox"), [[]])

        with self.subTest(studio="open with an unsaved description"):
            keeper = staff.StaffId("keeper")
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
                linked_review = investigation.file(keeper, "Check the result", "Read item 2262.", waiting_why="Work continues.")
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
                    review_card = review_page.build_snapshot(root).body(
                        review_key, view=review_page.ReviewBodyView.STUDIO_QUESTION)
            second_target = item_links.ItemLinkTarget(str(keeper), second.number, second.title, False)
            second_link = item_links.link_html(
                "Then check item 2264.", {second.number: second_target}.get, item_links.ItemLinkLocation.STUDIO_PAGE)
            editor_target = item_links.ItemLinkTarget(str(keeper), dialog_draft.number, dialog_draft.title, False)
            editor_link = item_links.link_html(
                "Return to item 2263.", {dialog_draft.number: editor_target}.get, item_links.ItemLinkLocation.STUDIO_PAGE)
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
   check(frame.contentWindow.location.search.includes('view=card'),'Studio must load a Review card.');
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
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
            warm_review = replace(review, destination=console.AvailablePage("/console/review"))
            warm_shell = console.render((studio, warm_review), console.UnavailablePage()).replace(
                b"</body>", warm_probe + b"</body>")
            self.assertEqual(window_probe_results({
                "/console/": warm_shell, page_frame.STUDIO_PAGE_PATH: studio_page,
                "/console/review": warm_question.encode(), review_page.PAGE_PATH: review_card,
            }, "/console/?page=studio", "firefox"), [[]])

        with self.subTest(studio="open without an editor"):
            late_target = item_links.ItemLinkTarget(str(keeper), late.number, late.title, True)
            late_link = item_links.link_html("Read item 2265.", {late.number: late_target}.get,
                                            item_links.ItemLinkLocation.STUDIO_PAGE)
            reveal_question = f'<details open><summary>The question</summary>{second_link} {late_link}</details>'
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
  for(const [index,number] of [[0,2264],[1,2265]]){
   reviewTab.click();
   const review=document.querySelector('[data-console-page="review"]');
   await until(()=>review.contentDocument.querySelector('details a'),'Review did not load.');
   const historyLength=view.history.length;
   if(number===2265) check(!row(number),'The closed row must wait for its link.');
   review.contentDocument.querySelectorAll('details a')[index].click();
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
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
            reveal_shell = console.render((studio, warm_review), console.UnavailablePage()).replace(
                b"</body>", reveal_probe + b"</body>")
            start = urlencode({"page": "studio", "at.studio": page_frame.STUDIO_PAGE_PATH + "#show=new&q=Draft+source"})
            self.assertEqual(window_probe_results({
                "/console/": reveal_shell, page_frame.STUDIO_PAGE_PATH: reveal_page,
                "/console/review": reveal_question.encode(), "/fixture-closed-rows": closed_rows,
            }, "/console/?" + start, "firefox"), [[]])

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
        self.assertEqual(result["entries"][0]["href"],
                         "?page=review&at.review=%2Fconsole%2Freview.html%3Ftype%3Dfor-you%26show%3Dopen%26item%3Daction%252Ffixture")

    def test_zero_and_unavailable_counts_have_distinct_answers(self) -> None:
        for failures, available in (((), True), ((for_you.UnavailableSource("fixture", "Read failed."),), False)):
            with self.subTest(available=available), patch.object(for_you, "read", return_value=for_you.ForYouSnapshot((), failures)):
                answer = console.for_you_payload()
                self.assertEqual(answer["available"], available)
                expected: console.ForYouPayload = ({"available": True, "count": 0, "entries": []} if available
                                                  else {"available": False, "unavailable": ["fixture"]})
                self.assertEqual(answer, expected)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for notifier controls.")
    def test_notifier_controls_on_desktop_and_phone(self) -> None:
        for width in (1400, 390, 681, 700, 715, 716):
            with self.subTest(width=width):
                assert_notifier_browser(self, width)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the action badge.")
    def test_notifier_waits_for_first_count_and_retains_the_last_count(self) -> None:
        settings = Path(__file__).resolve().parents[2] / "config"
        with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
            source = console.render((), console.UnavailablePage())
        setup = br"""<script>
const nativeFetch=window.fetch.bind(window);
let answer=Response.json({available:false});
window.fetch=(url,options)=>String(url).includes('for-you.json')
 ? Promise.resolve(answer.clone()) : nativeFetch(url,options);
</script>"""
        probe = br"""<script>
(async()=>{
 // The console shell loads nested frames of this page, so only the probe page itself reports.
 if(window.parent!==window.top) return;
 const failures=[];
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const badges=doc=>[...doc.querySelectorAll('[data-for-you-count]')].map(badge=>badge.textContent);
 const hasCount=(doc,count)=>JSON.stringify(badges(doc))===JSON.stringify([count,count]);
 try{
  await flush();
  check(hasCount(document,'') && [...document.querySelectorAll('[data-for-you-count]')].every(badge=>badge.hidden),
        'The first failed read leaves both badges hidden.');
  answer=Response.json({available:true,count:0,entries:[],stale:true});
  dispatchEvent(new Event('focus'));await flush();
  check(hasCount(document,'0') && document.querySelector('[data-for-you-toggle]').dataset.state==='stale',
        'A server count of zero appears with its stale state.');
  answer=Response.json({available:true,count:3,entries:[]});
  dispatchEvent(new Event('focus'));await flush();
  check(hasCount(document,'3'),'A complete read sets both badges.');
  answer=Response.json({available:true,count:0,entries:[],stale:true,partial:true});
  dispatchEvent(new Event('focus'));await flush();
  check(hasCount(document,'0'),'The badges show the partial count from the current read.');
  const frame=document.createElement('iframe');
  frame.src=location.pathname+'?reload';
  await new Promise(resolve=>{frame.onload=resolve;document.body.append(frame);});
  check(hasCount(frame.contentDocument,'3'),'A new page starts with the last complete count.');
  answer=Response.json({available:false});
  dispatchEvent(new Event('focus'));await flush();
  check(hasCount(document,'3'),'An incomplete read keeps the last complete count.');
  const button=document.querySelector('.for-you-slot button');
  button.click();await flush();
  const panel=document.querySelector('#action-popover');
  check(panel.querySelector('[data-panel-count]').textContent==='3' &&
        !panel.textContent.toLowerCase().includes('unavailable'),
        'The panel keeps the number and omits the unavailable message.');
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
 const badges=[...document.querySelectorAll('[data-for-you-count]')];
 const hasCount=count=>badges.length===2 && badges.every(badge=>!badge.hidden && badge.textContent===String(count));
 const panel=document.querySelector('#action-popover');
 try{
  await flush();
  check(hasCount(fixture.confirmed),'The badges show the confirmed count.');
  document.querySelector('.for-you-slot button').click();await flush();
  await refresh(fixture.interim);
  check(hasCount(fixture.interim.count),'The badges show the latest response.');
  check(panel.querySelectorAll('article').length===fixture.interim.entries.length,'The panel shows the latest entries.');
  await refresh(fixture.failure==='transport' ? null : {available:false});
  check(hasCount(fixture.expected),'The badges retain the newest complete count after '+fixture.failure+'.');
  check(panel.querySelector('[data-panel-count]').textContent===String(fixture.expected),
        'The panel retains the newest complete count.');
  check(document.querySelector('[data-for-you-toggle]').dataset.state==='stale','The retained count is stale.');
 }catch(error){failures.push(String(error));}
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = source.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup), [[]])


def assert_notifier_browser(case: unittest.TestCase, width: int) -> None:
    'Exercise the real shell with controlled reads, timers, and clipboard writes.'
    settings = Path(__file__).resolve().parents[2] / "config"
    pages = (console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/page")),
             console.ConsolePage("review", "Review", "inbox", "Review", console.AvailablePage("/console/review.html")),
             console.ConsolePage("accounts", "Accounts", "users", "Accounts", console.AvailablePage("/accounts")))
    with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
        source = console.render(pages, console.UnavailablePage()).decode()
    setup = r'''<script>
const nativeFetch=window.fetch.bind(window),timers=new Map();
let mode='failed',reads=0,visibility='visible',copied='',finishRead;
let accountsQuota={level:'urgent',name:'Urgent: 4% left'};
Object.defineProperty(document,'visibilityState',{get:()=>visibility});
window.setInterval=(run,ms)=>{const id=timers.size+1;timers.set(id,{run,ms});return id;};
window.clearInterval=id=>timers.delete(id);
const entries=[{key:'rebuild/natedev',kind:'rebuild',title:'Apply the new console settings',command:'rebuild',
 machine:'natedev',requested_by:'',href:'?page=review&at.review=%2Fconsole%2Freview.html%3Ftype%3Dfor-you%26show%3Dopen%26item%3Drebuild%252Fnatedev'},
 {key:'action/demo',kind:'action',title:'Restore GitHub access',command:'github-warmup',machine:'mac',requested_by:'sdlc',href:'?page=review&at.review=%2Fconsole%2Freview.html%3Ftype%3Dfor-you%26show%3Dopen%26item%3Daction%252Fdemo'}];
Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{copied=text;}}});
window.fetch=async(url,options)=>{
 if(String(url).includes('for-you.json')){reads++;if(mode==='failed') throw Error('Read failed.');
  const unavailable=mode==='unavailable' || mode==='http-unavailable';
  const payload=unavailable ? {available:false} : {available:true,count:mode==='zero'?0:2,entries:mode==='zero'?[]:entries};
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
 const trigger=[...document.querySelectorAll('[data-for-you-toggle]')].find(node=>node.getBoundingClientRect().width);
 const panel=document.querySelector('#action-popover'),shell=document.querySelector('.shell');
 check(Boolean(trigger),'a visible notifier exists');
 if(!trigger) throw Error('Missing notifier.');
 check(trigger.dataset.state==='pending' && trigger.querySelector('b').hidden,
  'The first failed read shows no count.');
 mode='good';trigger.click();await flush();
 check(!panel.hidden && trigger.getAttribute('aria-expanded')==='true','the button opens the panel');
 check(trigger.textContent.includes('2') && panel.querySelectorAll('article').length===2,'the count and two entries appear');
 check(panel.textContent.includes('natedev') && panel.textContent.includes('mac'),'the entries name each machine');
 check([...panel.querySelectorAll('[data-entry-machine]')].map(n=>n.textContent).join('|')==='natedev|mac · sdlc',
  'a machine line shows no dot before an empty requester');
 check(panel.getBoundingClientRect().right<=innerWidth && panel.getBoundingClientRect().left>=0,'the panel fits the viewport');
 const copy=panel.querySelector('[data-copy-code]');copy.focus();copy.click();await flush();
 check(copied==='rebuild' && !copy.querySelector('[data-copied-icon]').hasAttribute('hidden'),'Copy writes the command and shows a check');
 const code=panel.querySelector('code'),selection=getSelection(),range=document.createRange();
 range.selectNodeContents(code);selection.removeAllRanges();selection.addRange(range);
 mode='good';dispatchEvent(new Event('focus'));await flush();
 check(document.activeElement===copy && selection.toString()==='rebuild','refresh keeps focus and command selection');
 entries[0].command='rebuild --new';dispatchEvent(new Event('focus'));await flush();
 check(document.activeElement===copy && selection.toString()==='rebuild' && code.textContent==='rebuild','changed entries wait for the focused selection');
 selection.removeAllRanges();trigger.focus();await flush();
 check(panel.querySelector('code').textContent==='rebuild --new','released commands receive the pending refresh');
 const note=panel.querySelector('[data-for-you-summary]');
 const crossCode=panel.querySelector('code');
 selection.setBaseAndExtent(note.firstChild,0,crossCode.firstChild,crossCode.textContent.length);
 const selected=selection.toString();
 entries[0].command='rebuild --later';dispatchEvent(new Event('focus'));await flush();
 check(selected.includes('rebuild --new') && selection.toString()===selected &&
  panel.querySelector('code')===crossCode,'a selection from the panel note into a command survives refresh');
 selection.removeAllRanges();await flush();
 check(panel.querySelector('code').textContent==='rebuild --later','releasing a cross-entry selection applies the update');
 const heading=panel.querySelector('[data-panel-count]');
 for(const result of ['zero','unavailable','http-unavailable']){
  mode='good';dispatchEvent(new Event('focus'));await flush();
  const start=heading.firstChild,end=panel.querySelector('code').firstChild;
  selection.setBaseAndExtent(start,0,end,end.length);
  const text=selection.toString(), count=result==='zero'?'0':'2';
  mode=result;dispatchEvent(new Event('focus'));await flush();
  check(trigger.querySelector('b').textContent===count,result+' updates the badge during selection');
  check(text.startsWith('2') && text.endsWith('rebuild --later') && selection.toString()===text &&
   selection.anchorNode===start && selection.focusNode===end,result+' preserves the panel count and command selection');
  selection.removeAllRanges();await flush();
  check(heading.textContent===count && panel.querySelectorAll('article').length===0 &&
   panel.querySelector('.panel-note:not([hidden])').textContent===(result==='zero'?'No actions required.':'The action count is stale.'),
   result+' updates the panel after selection ends');
 }
 mode='good';dispatchEvent(new Event('focus'));await flush();
 mode='failed';dispatchEvent(new Event('focus'));await flush();
 check(trigger.dataset.state==='stale' && trigger.textContent.includes('2'),'a failed read keeps the last count and marks it stale');
 if(innerWidth<=680){
  const toggle=document.querySelector('#mobile-nav-toggle');
  const initial=shell.classList.contains('collapsed');
  for(const collapsed of [true,false]){
   if(shell.classList.contains('collapsed')!==collapsed) toggle.click();
   const badge=trigger.querySelector('b');
   check(badge.getBoundingClientRect().width>0 && getComputedStyle(badge).outlineStyle==='dotted',
    'the phone badge shows stale with '+(collapsed?'closed':'open')+' navigation');
  }
  if(shell.classList.contains('collapsed')!==initial) toggle.click();
 }
 mode='unavailable';dispatchEvent(new Event('focus'));await flush();
 check(trigger.dataset.state==='stale' && trigger.querySelector('b').textContent==='2' &&
  panel.querySelectorAll('article').length===0,'An incomplete read keeps the last count and clears the entries.');
 visibility='hidden';document.dispatchEvent(new Event('visibilitychange'));const before=reads;
 for(const timer of timers.values()) timer.run();await flush();
 check(reads===before && timers.size===0,'hidden pages stop timed reads');
 mode='good';visibility='visible';document.dispatchEvent(new Event('visibilitychange'));await flush();
 check(reads>before && timers.size>0,'visibility resumes reads and the timer');
 const completed=reads;dispatchEvent(new MessageEvent('message',{origin:location.origin,source:document.querySelector('iframe').contentWindow,data:'for-you-completed'}));await flush();
 check(reads>completed,'completion refreshes actions');
 const frame=document.querySelector('iframe');
 const queued=reads;mode='delayed';dispatchEvent(new Event('focus'));
 check(reads===queued+1 && typeof finishRead==='function','the fixture starts one blocked read');
 const completion={origin:location.origin,source:frame.contentWindow,data:'for-you-completed'};
 dispatchEvent(new MessageEvent('message',completion));
 dispatchEvent(new MessageEvent('message',completion));
 check(reads===queued+1,'completion does not start a concurrent read');
 mode='zero';finishRead();await flush();
 check(reads===queued+2 && trigger.dataset.state==='quiet','completion queues one read after a read in progress');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 const collapsed=shell.classList.contains('collapsed');
 const escapeInFrame=()=>new frame.contentWindow.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true});
 const frameSearch=frame.contentDocument.querySelector('[data-filter-words]');
 frameSearch.value='auto';
 frameSearch.focus();
 frameSearch.dispatchEvent(escapeInFrame());
 check(!panel.hidden && frameSearch.value==='' && frame.contentDocument.activeElement===frameSearch,
  'Escape clears the List filter and keeps For you open.');
 const frameButton=frame.contentDocument.querySelector('button');
 frameButton.focus();
 check(document.activeElement===frame && frame.contentDocument.activeElement===frameButton,'focus enters the page frame');
 frameButton.dispatchEvent(new frame.contentWindow.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 await flush();
 check(panel.hidden && document.activeElement===trigger,'Escape in the page frame closes the panel and restores focus');
 check(shell.classList.contains('collapsed')===collapsed,'frame Escape preserves sidebar state');
 if(panel.hidden) trigger.click();
 trigger.focus();
 trigger.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 check(panel.hidden && document.activeElement===trigger,'Escape in the shell closes the panel and restores focus');
 check(shell.classList.contains('collapsed')===collapsed,'shell Escape preserves sidebar state');
 await flush();
 mode='zero';trigger.click();await flush();
 check(trigger.dataset.state==='quiet' && trigger.textContent.includes('0'),'zero uses a quiet visible notifier');
 check(panel.textContent.includes('No actions required.'),'the empty panel names the zero state');
 mode='http-unavailable';dispatchEvent(new Event('focus'));await flush();
 check(trigger.dataset.state==='stale' && trigger.querySelector('b').textContent==='0',
  'An HTTP 503 keeps the last count of zero.');
 mode='zero';dispatchEvent(new Event('focus'));await flush();
 mode='unavailable';dispatchEvent(new Event('focus'));await flush();
 check(trigger.dataset.state==='stale' && trigger.querySelector('b').textContent==='0',
  'An incomplete read keeps the last count of zero.');
 mode='good';dispatchEvent(new Event('focus'));await flush();
 const link=panel.querySelector('[data-for-you-card]');
 check(new URL(link.href).searchParams.get('at.studio')==='/page?filter=mine','the card href keeps the saved List location');
 link.click();
 const reviewFrame=document.querySelector('[data-console-page=review]');
 await new Promise(resolve=>reviewFrame.addEventListener('load',resolve,{once:true}));
 const url=new URL(location.href),place=new URL(url.searchParams.get('at.review'),location.origin);
 check(url.searchParams.get('page')==='review' && place.searchParams.get('type')==='for-you' &&
 place.searchParams.get('item')==='rebuild/natedev','a card opens Review with the reserved parameters and key');
 check(panel.hidden,'a card closes the panel');
 check(url.searchParams.get('at.studio')==='/page?filter=mine' && url.searchParams.get('extra')==='kept',
  'opening a card preserves unrelated console parameters');
 const original=reviewFrame.contentDocument;
 trigger.click();await flush();
 const reloaded=new Promise(resolve=>reviewFrame.addEventListener('load',resolve,{once:true}));
 panel.querySelector('footer a').click();
 await reloaded;
 const footerURL=new URL(location.href),footerPlace=new URL(footerURL.searchParams.get('at.review'),location.origin);
 const child=new URL(reviewFrame.contentWindow.location.href);
 check(reviewFrame.contentDocument!==original && child.search===footerPlace.search,
  'The footer reloads the fixture at the recorded query.');
 check(footerURL.searchParams.get('at.studio')==='/page?filter=mine' && footerURL.searchParams.get('extra')==='kept' &&
  footerPlace.searchParams.get('type')==='for-you' && !footerPlace.searchParams.has('item'),
  'opening the footer preserves unrelated parameters and clears the card key');
 if(innerWidth>680){document.getElementById('nav-toggle').click();await flush();
  check(trigger.getBoundingClientRect().width>0 && trigger.querySelector('b').getBoundingClientRect().width>0,'collapsed navigation keeps the icon and badge');
  trigger.click();await flush();
  const bounds=panel.getBoundingClientRect();
  check(bounds.width>0 && bounds.left>=0 && bounds.right<=innerWidth,'the panel fits beside collapsed navigation');}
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
  const sidebar=layout.querySelector('.shell'),toggle=layout.querySelector('#nav-toggle');
  const box=layout.querySelector('#action-popover');
  const button=layout.querySelector('.for-you-slot button');
  button.click();
  for(const collapsed of [false,true]){
   if(sidebar.classList.contains('collapsed')!==collapsed) toggle.click();
   for(let width=681;width<=716;width++){
    fixture.style.width=width+'px';
    const bounds=box.getBoundingClientRect();
    check(bounds.width>0 && bounds.left>=0 && bounds.right<=width,
     'the panel fits at '+width+' px with '+(collapsed?'collapsed':'expanded')+' navigation');
   }
  }
  fixture.style.width='390px';
  await flush();
  const mobile=layout.querySelector('.mobile-header [data-for-you-toggle]');
  layout.dispatchEvent(new fixture.contentWindow.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
  check(box.hidden && layout.activeElement===mobile,'Escape restores focus to the visible button after resizing');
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

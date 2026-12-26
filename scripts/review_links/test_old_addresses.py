"""Check saved places against the family routes in a temporary List."""
from contextlib import ExitStack
from dataclasses import replace
import time
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from scripts.for_you import action
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, list_settings, the_list, update_registration
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, console, console_paths, old_addresses, page_frame, review_actions, review_items, review_page
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox
from scripts.review_links.old_addresses import Card, NoChange, Studio
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, old_review_place


class OldAddressTests(ReviewLinksServerFixture):
    def test_saved_places(self) -> None:
        case, key, row = self.filed_studio_team_question(changes=1)
        second = case.question("Which color should the page use?")
        before = review_page.build_snapshot(case.root)
        source = before.records[second].source
        assert isinstance(source, review_items.QuestionSource)
        answer_sources.file_saved_question(source.record, before.members, required=True)
        other, = (item for item in the_list.records(row.keeper) if item.id != row.item.id)
        proposal, efficiency = case.decisions()
        report = case.investigation(ready=False)
        command = action.ActionStore().add(
            title="Check the path", command="pwd", machine="natedev", cwd=str(case.root),
            requested_by=case.fixture.unit.id, reason="Confirm the folder.", waits="The release check",
            concerns="Review", dedupe_key="check-path")
        closed = case.question("Which label should the page use?")
        record = update_registration.read_question_record(case.question_path(closed))
        update_registration.write_question_record(replace(record, status="closed", item={**record.item, "review_id": "Q7"}))
        snapshot = review_page.build_snapshot(case.root)
        folder = list_records.folder(row.keeper)
        studio = page_frame.STUDIO_PAGE_PATH
        item = studio + page_frame.list_item_fragment(row.keeper, row.item.number)
        change = snapshot.records["page-owner/C1"]
        report_key = f"investigation/{report.owner}/{report.id}"
        evidence = review_page.PAGE_PATH + "#" + urlencode({"item": report_key})
        notice = console_paths.console_place_url("review", evidence)
        linked = urlencode([("filter-key", second), ("key", key), ("state", "Done"), ("sort", "Id"), ("dir", "desc")])
        keys = urlencode([("key", row.key), ("key", f"{row.keeper}/{other.id}")])
        owner = case.fixture.showrunner_id
        user = case.fixture.unit
        renamed = replace(change, id="builds/C1")
        question = replace(before.records[second], type=review_items.ReviewType.RESPONSE, id="page-owner/Q8")
        cards = dict(snapshot.records)
        cards[change.key] = renamed
        cards[second] = question
        snapshot = replace(snapshot, records=cards)
        query = "/console/review.html?"
        missing = old_addresses.Message("The server could not find this record. Check the link or select the item in Studio.")
        selected = review_actions.studio_card_url(change.key)
        other_item = studio + page_frame.list_item_fragment(row.keeper, other.number)
        cases: tuple[tuple[str, old_addresses.Result], ...] = (
            (old_review_place(key), Studio(item)),
            (query + "item=builds/C1", missing),
            (query + "filter-key=builds/C1", missing),
            (query + "key=builds/C1", missing),
            (query + "item=builds/C1&item-kind=id", Card(selected)),
            (query + "item=page-owner/Q8&item-kind=id", Studio(other_item)),
            (query + "filter-id=page-owner/Q8", Studio(studio + "#" + urlencode({"key": f"{row.keeper}/{other.id}"}))),
            (query + "item=Q7", Studio(studio + "#" + urlencode({"stored-question": closed}))),
            (query + "owner=page-owner&source-owner=other&producer=" + user.name,
             Studio(studio + "#" + urlencode({"owner": owner, "producer": user.id}))),
            (query + urlencode([("key", change.key), ("key", "missing/C9"), ("key", key)]),
             Studio(studio + "#" + urlencode({"key": row.key}))),
            (query + urlencode([("key", "missing/C9"), ("filter-key", change.key), ("key", proposal)]), Card(selected)),
            (query + urlencode({"key": "missing/C9", "item": key}), Studio(item)),
            (console_paths.console_place_url("questions", "/console/changes.html?type=questions#showrunner=page-owner"),
             Studio(console_paths.console_place_url("studio", studio + "#type=question&owner=" + owner))),
            (notice, Card(console_paths.console_place_url("studio", review_actions.studio_card_url(report_key)))),
            ("/console/investigations.html?" + urlencode({"source-owner": report.owner, "row": report.id}),
             Card(review_actions.studio_card_url(report_key))),
            ("/console/changes.html?" + urlencode({"showrunner": change.owner, "row": "C1"}),
             Card(review_actions.studio_card_url(change.key))),
            ("/console/review?" + urlencode({"jump": proposal}), Card(review_actions.studio_card_url(proposal))),
            ("/console/review.html?" + urlencode({"item": efficiency}), Card(review_actions.studio_card_url(efficiency))),
            ("/console/review.html?" + linked, Studio(studio + "#show=closed&sort=%23&dir=desc&" + keys)),
            ("/console/review.html?type=proposal&show=Waiting&q=two+words&sort=Age", Studio(studio + "#type=proposal&q=two+words")),
            ("/console/changes.html?type=questions&show=answered", Studio(studio + "#type=question&show=answered")),
            ("/console/investigations.html?source-owner=unit", Studio(studio + "#type=investigation&owner=unit")),
            ("/console/review.html?type=efficiency&state=Closed", Studio(studio + "#show=closed")),
            (query + "type=for-you", Studio(studio + "#show=needs-me")),
            (query + "type=for-you&show=all#q=layout", Studio(studio + "#show=needs-me")),
            ("/console/review.html?type=bug&sort=State", Studio(studio + "#type=bug&sort=State")),
            (old_review_place(command.key), NoChange()),
            ("/console/" + action.FOR_YOU_QUERY, NoChange()),
            ("/console/review.html?body=" + key + "&view=card", NoChange()),
            ("/console/review.html?item=" + key + "&version=1", NoChange()),
        )
        for route in (Route.SOURCE, Route.MOVED):
            list_settings.write_routes(folder, {family: route for family in Family})
            for address, target in cases:
                with self.subTest(route=route, address=address):
                    url = urlsplit(address)
                    actual = old_addresses.resolve(case.root, url.path, url.query, snapshot)
                    self.assertEqual(actual, target if route == Route.MOVED else NoChange())

        # A closed question and an active question from another owner share a number.
        active = replace(question, id=user.name + "/Q7", owner=user.id)
        duplicate = replace(snapshot, records={**cards, second: active})
        self.assertEqual(old_addresses.resolve(case.root, review_page.PAGE_PATH, "item=Q7", duplicate),
                         old_addresses.Message("More than one record has this ID. Select the item in Studio."))
        report_item = replace(cards[report_key], source_unit=owner, owner=user.id)
        foreign = f"investigation/{owner}/{report.id}"
        reassigned = replace(snapshot, records={**cards, report_key: report_item},
                             saved_links={**snapshot.saved_links, foreign: item})
        scoped = urlencode({"item": report.id, "source-owner": owner})
        self.assertEqual(old_addresses.resolve(case.root, review_page.PAGE_PATH, scoped, reassigned),
                         Card(review_actions.studio_card_url(report_key)))

        store = action.ActionStore()
        withdrawn = store.add(title="Check the folder", command="pwd", machine="natedev", cwd=str(case.root),
                              requested_by=user.id, reason="Check the release.", waits="The release",
                              concerns="Review", dedupe_key="check-folder")
        finished = store.mark_done(command.key, evidence="The folder contains the release.")
        cancelled = store.withdraw(withdrawn.key, requested_by=user.id, reason="The release ended.")
        for saved in (finished, cancelled):
            with self.subTest(status=saved.status):
                link = urlsplit(old_review_place(saved.key))
                target = old_addresses.resolve(case.root, link.path, link.query, self.server.review_cache.get())
                self.assertEqual(target, NoChange())
                response = self.request(link.geturl())
                self.assertEqual((response.status, response.headers["location"]), (303, "/console/" + action.FOR_YOU_QUERY))

    def test_console_places_without_a_review_entry(self) -> None:
        case, _, _ = self.filed_studio_team_question(changes=1)
        self.assertNotIn("review", {page.identity for page in self.server.console_pages()})
        studio = console_paths.console_place_url("studio", page_frame.STUDIO_PAGE_PATH)
        place = console_paths.console_place_url
        for address, target in (
            ("/console/?page=review", studio),
            ("/console/?page=questions", studio),
            (place("review", "https://elsewhere.invalid/console/review.html"), studio),
            (place("review", "/console/studio.html"), studio),
            (place("review", "/console/review.html?type=question#q=layout"), "/console/review.html?type=question#q=layout"),
            (place("changes", "/console/changes.html?state=working"), "/console/changes.html?state=working"),
        ):
            with self.subTest(address=address):
                reply = self.request(address)
                self.assertEqual((reply.status, reply.headers.get("location")), (303, target))
        # An open console from before the change still names Review. Its news request gives it the new menu.
        status, body = self.post("/console/news", "open=review")
        self.assertEqual((status, b'"menu"' in body), (200, True), body)
        self.assertEqual(self.post("/console/news", "open=nowhere")[0], 400)
        # An open change row keeps its card before its family moves.
        change = review_page.build_snapshot(case.root).records["page-owner/C1"]
        old = place("review", review_page.PAGE_PATH + "?" + urlencode({"item": change.key}))
        reply = self.request(old)
        self.assertEqual((reply.status, reply.headers.get("location")),
                         (303, review_page.PAGE_PATH + "?" + urlencode({"item": change.key})))

    def assert_console_facts(self, browser: MarionetteFirefox, expected: list[object]) -> None:
        """Read the page parameter, the open frame, its type and search, the Review entries and the error view.

        A new frame shows an empty document first. The facts count only after its page is loaded.
        """
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        wanted = [*expected, True]
        while (facts := browser.script("""
const frame=document.querySelector('.frame-area iframe:not([hidden])');
const place=new URLSearchParams(frame?.contentWindow.location.hash.slice(1));
return [new URL(location.href).searchParams.get('page'),frame?.dataset.consolePage,
 place.get('type')||'',place.get('q')||'',document.querySelectorAll('[data-page=review]').length,
 document.querySelector('#page-unavailable')?.hidden,document.querySelector('#console-down')?.open,
 frame?.contentDocument?.readyState==='complete' && frame.contentWindow.location.href!=='about:blank'];
""", [])) != wanted and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(facts, wanted)

    def test_browser_open_review_tab_and_old_review_link_change_to_studio(self) -> None:
        _, _, row = self.filed_studio_team_question()
        review = console.ConsolePage("review", "Review", "inbox", "Review", console.AvailablePage(review_page.PAGE_PATH))
        origin = f"http://127.0.0.1:{self.port}"
        before = ExitStack()
        self.addCleanup(before.close)
        _ = before.enter_context(patch.object(self.server, "console_pages", return_value=(*self.server.console_pages(), review)))
        _ = before.enter_context(patch.object(old_addresses, "wrapped_place", return_value=""))
        browser = shared_firefox()
        with browser.page(origin + "/console/?page=review", 1200, 800):
            self.assert_console_facts(browser, ["review", "review", "", "", 1, True, False])
            before.close()
            list_settings.write_routes(list_records.folder(row.keeper), {family: Route.MOVED for family in Family})
            # The tab reads the news again when it gets the focus.
            _ = browser.script("dispatchEvent(new Event('focus'));", [])
            self.assert_console_facts(browser, ["studio", "studio", "", "", 0, True, False])
            link = console_paths.console_place_url("review", review_page.PAGE_PATH + "?type=question#q=layout")
            _ = browser.script("""
const page=document.querySelector('.frame-area iframe:not([hidden])').contentDocument;
const link=page.createElement('a');
link.href=arguments[0];link.target='_top';
page.body.append(link);
link.click();
""", [link])
            self.assert_console_facts(browser, ["studio", "studio", "question", "layout", 0, True, False])

    def test_source_places_after_a_partial_move(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        question = case.question("Which layout fits the phone?")
        list_settings.write_routes(list_records.folder(row.keeper), {Family.CHANGES: Route.MOVED})
        self.server.review_cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(self.server.review_cache.close)
        origin = f"http://127.0.0.1:{self.port}"
        browser = shared_firefox()
        start = origin + review_page.PAGE_PATH + "?type=question"
        with browser.page(start, 1200, 800):
            browser.wait_for_load(start)
            for fragment, search, opened in (("q=layout", "layout", ""), (urlencode({"item": question}), "", question)):
                with self.subTest(fragment=fragment):
                    response = browser.command("WebDriver:ExecuteAsyncScript", {"script": """
const [fragment,selected,done]=arguments;
const frame=document.createElement('iframe');
frame.onload=()=>{
 const doc=frame.contentDocument;
 if(!doc.querySelector('[data-review]')) return;
 const deadline=setTimeout(()=>done(doc.body.innerText.slice(0,400)),5000);
 const read=()=>{
  const input=doc.querySelector('#list-search');
  const key=doc.querySelector('[data-review-form] [name="row"]')?.value || '';
  if(selected && !key) return;
  clearTimeout(deadline);
  observer.disconnect();
  const url=frame.contentWindow.location;
  done([url.pathname,url.search,input.value,key]);
  frame.remove();
 };
 const observer=new MutationObserver(read);
 observer.observe(doc.body,{childList:true,subtree:true});
 read();
};
frame.src='/console/review.html#'+fragment;
document.body.append(frame);
""", "args": [fragment, opened]})
                    self.assertEqual(response, {"value": [review_page.PAGE_PATH, "", search, opened]})
            wrong_owner = browser.command("WebDriver:ExecuteAsyncScript", {"script": """
const done=arguments[0],frame=document.createElement('iframe');
frame.onload=()=>{
 const text=frame.contentDocument.body.innerText;
 if(text.trim()) done(text);
};
frame.src='/console/review.html?item=C1#showrunner=another-owner';
document.body.append(frame);
""", "args": []})
            self.assertIn("could not find this record", str(wrong_owner))

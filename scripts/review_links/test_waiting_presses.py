"""Test the answers of nate that the server or the browser still holds."""
from __future__ import annotations

import errno
import json
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from scripts.production import list_records, list_settings, plan_document, staff, the_list
from scripts.review_links import (
    change_page, for_you, for_you_page, go_ledger, list_page, new_item_dialog, page_frame, review_page, send_hold, serve, studio_page,
    unapplied_saves, waiting_presses,
)
from scripts.review_links.list_page_test_support import MORTY, OWNER, ListPageFixture, complete_studio_detail
from scripts.review_links.list_page_test_support import load_tests as load_tests
from scripts.review_links.waiting_presses import WaitingPress

LIST_PATHS = frozenset((list_page.PAGE_PATH, studio_page.PAGE_PATH))
# The texts for the causes that the server and the browser name. A name that the page does not know has the last text.
REASONS = {
    "no_network": "because this device has no network", "no_answer": "because the Studio does not answer",
    "older_save": "because an earlier save is not finished yet", "disk_full": "because the disk of the Studio is full",
    "write_failed": "because the Studio cannot write to its disk", "other": "because of a fault in the Studio",
    "a_later_name": "because of a fault in the Studio",
}


def not_saved(reason: str, kind: str = "answer") -> str:
    return f"Your {kind} is not saved yet, {REASONS[reason]}. It stays here until it is saved. You do nothing."


def words_not_saved(reason: str) -> str:
    return f"Your words are not saved yet, {REASONS[reason]}. They stay here until they are saved. You do nothing."


ON_ITS_WAY = "The Studio is saving your answer. It stays here until it is saved."
NOT_SAVED = not_saved("other")
NO_ANSWER = not_saved("no_answer")

# The page loses each answer while "block" is set. It gets no reply with "silent". The server refuses it with "refuse".
# The server has it but cannot save it with "fail". With "wait", the server has it and has no result yet.
LOSE_ANSWERS = r"""
const networkFetch=window.fetch;
window.fetch=(path,options={})=>{
 const mode=localStorage.getItem('test-answers');
 const url=new URL(String(path),location.href).pathname;
 if(mode && options.method==='POST' && ANSWER_PATHS.includes(url)){
  if(mode==='fail' || mode==='wait') return Promise.resolve(Response.json({hold:new Headers(options.headers).get('X-Undo-Request'),seconds:0},
   {status:202,headers:{'X-Send-Hold':'held'}}));
  if(mode==='silent') return new Promise(()=>{});
  if(mode==='refuse') return Promise.resolve(Response.json({reason:'Disk full.'},{status:400}));
  return Promise.reject(new TypeError('The reply was lost.'));
 }
 if((mode==='fail' || mode==='wait') && url.startsWith('/send-hold/') && options.method!=='POST')
  return Promise.resolve(Response.json({pending:true,save_failed:mode==='fail'},{status:202,headers:{'X-Send-Hold':'pending'}}));
 return networkFetch(path,options);
};
""".replace("ANSWER_PATHS", json.dumps(
    [go_ledger.GO_PATH, go_ledger.GO_NO_PATH, new_item_dialog.STUDIO_CARD_PATH, *sorted(LIST_PATHS)]))


class HeldBodies:
    def __init__(self, bodies: dict[str, tuple[bytes, ...]]) -> None:
        self.bodies: dict[str, tuple[bytes, ...]] = bodies

    def active_bodies(self, path: str) -> tuple[bytes, ...]:
        return self.bodies.get(path, ())


def body(**fields: str) -> bytes:
    return urlencode({name.replace("_", "-") if name == "delivery_mode" else name: value for name, value in fields.items()}).encode()


class WaitingPressReadTests(ListPageFixture):
    def test_the_list_names_each_answer_and_no_words(self) -> None:
        item = self.add("Approve the report")
        approval = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Approve the report.",
                                    why="Check the result.", config=False, requester=MORTY.id, source="morty")
        place = {"keeper": str(MORTY.id), "id": item.id, "token": "secret-token", "words": "Private words."}
        held = HeldBodies({
            go_ledger.GO_PATH: (body(**place, ask=approval.ask_id), body(**place, ask="A9", answer="Keep"),
                                body(**place, ask="A8", delivery_mode="words")),
            go_ledger.GO_NO_PATH: (body(**place, ask="A7"),),
            studio_page.PAGE_PATH: (body(**place, action="works"), body(**place, action="tell"), body(**place, action="park"),
                                    body(**place, action="remove"),
                                    body(**place, action="answer-question", question_id="question/one", answer="words"), b"%ff=1", b""),
            new_item_dialog.STUDIO_CARD_PATH: (
                body(studio_item=f"{MORTY.id}/{item.id}", row="question/two", outcome="answer", words="Private words."),
                body(studio_item=f"{MORTY.id}/{item.id}", row="question/two", outcome="question", words="Private words.")),
        })
        presses = waiting_presses.read(held, LIST_PATHS)
        key = f"{MORTY.id}/{item.id}"
        self.assertEqual(presses, (
            WaitingPress(key, approval.ask_id, "Approved"), WaitingPress(key, "A9", "Keep"), WaitingPress(key, "A7", "No"),
            WaitingPress(key, "question/two", "Answer"), WaitingPress(key, "", "Works"), WaitingPress(key, "", "Tell"),
            WaitingPress(key, "", "Close item", "action"), WaitingPress(key, "question/one", "Answer")))
        text = waiting_presses.text(presses)
        self.assertTrue(text.isascii())
        for private in ("Private words.", "secret-token"):
            self.assertNotIn(private, text)

    def test_a_page_without_held_answers_has_an_empty_list(self) -> None:
        self.assertEqual(waiting_presses.text(waiting_presses.read(HeldBodies({}), LIST_PATHS)), "[]")


class SavedAnswerTests(ListPageFixture):
    """Show saved answers below the rows that wait for nate."""

    def ask(self, title: str, kind: list_records.AskKind) -> tuple[list_records.ListItem, str]:
        item = self.add(title)
        ask = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what=title + ".", why="Check the result.",
                               config=False, requester=MORTY.id, source="morty")
        return item, ask.ask_id

    @contextmanager
    def held(self, *presses: WaitingPress) -> Generator[list[WaitingPress]]:
        """Let the server hold these answers. A test can change the list."""
        waiting = list(presses)

        def read(_holds: waiting_presses.ActiveBodies, _paths: frozenset[str]) -> tuple[WaitingPress, ...]:
            return tuple(waiting)

        with patch.object(waiting_presses, "read", read):
            yield waiting

    def shown(self) -> dict[str, object]:
        """Read what nate sees in Needs me."""
        return cast(dict[str, object], self.studio_evaluate(r"""(()=>{
 const seen=node=>Boolean(node?.getClientRects().length),text=node=>node.innerText.replace(/\s+/g,' ').trim();
 const saved=document.querySelector('[data-saved-answers]');
 const rows=[...document.querySelectorAll('[data-saved-answer]')].filter(row=>row.matches('.stop-row') && seen(row));
 return {
  heading:seen(saved) ? saved.querySelector('h2').textContent : '',
  saved:rows.map(row=>text(row.querySelector('[data-saved-text]'))),
  // The title opens the item. It sends nothing.
  buttons:rows.flatMap(row=>[...row.querySelectorAll('button:not(.stop-heading button),input,textarea')].filter(seen).map(text)),
  below:rows.every(row=>[...document.querySelectorAll('.stop-row:not([data-saved-answer])')].filter(seen)
   .every(other=>other.getBoundingClientRect().bottom<=row.getBoundingClientRect().top+1)),
  open:[...document.querySelectorAll('.stop-row:not([data-saved-answer])')].filter(seen).length,
  chip:document.getElementById('filter-show-needs-me').dataset.filterCount,
  count:document.querySelector('[data-list-count]').textContent,
 };
})()"""))

    def console_count(self) -> list[object]:
        return cast(list[object], self.studio_evaluate(
            "fetch('/console/for-you.json').then(reply=>reply.json()).then(value=>[value.count,value.saved ?? null])"))

    def waiting_text(self, action: str) -> str:
        return f"You pressed {action}. Your answer is saved and waits. You do not need to do anything."

    def test_saved_answers_leave_each_count_and_come_last(self) -> None:
        publish, go = self.ask("Publish the change", list_records.AskKind.GO)
        report, approval = self.ask("Approve the report", list_records.AskKind.APPROVAL)
        _ = self.ask("Approve the picture", list_records.AskKind.APPROVAL)
        _ = self.add("Read the plan")
        presses = (WaitingPress(f"{MORTY.id}/{publish.id}", go, "Go"), WaitingPress(f"{MORTY.id}/{report.id}", approval, "Approved"))
        snapshot = for_you.ForYouSnapshot((), (), members=staff.snapshot())
        with (patch.object(for_you, "read_for_console", return_value=snapshot), self.held(*presses) as waiting,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait("document.querySelectorAll('.stop-row[data-saved-answer] [data-saved-text]').length===2")
            self.assertEqual(self.shown(), {
                "heading": "Your answers · 2 · not yet applied", "saved": [self.waiting_text("Go"), self.waiting_text("Approved")],
                "buttons": [], "below": True, "open": 1, "chip": "1", "count": "1 thing needs you"})
            self.assertEqual(self.console_count(), [3, 2])

            waiting.clear()
            self.reload_studio()
            self.studio_wait("document.querySelector('[data-stops-count]')?.textContent==='1'")
            shown = self.shown()
            self.assertEqual((shown["heading"], shown["saved"], shown["open"], shown["chip"]), ("", [], 3, "3"))
            self.assertEqual(self.console_count(), [3, None])

    def test_only_saved_answers_show_no_empty_page(self) -> None:
        report, approval = self.ask("Approve the report", list_records.AskKind.APPROVAL)
        with self.held(WaitingPress(f"{MORTY.id}/{report.id}", approval, "Approved")), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait("document.querySelector('.stop-row[data-saved-answer] [data-saved-text]')")
            shown = self.shown()
            self.assertEqual((shown["heading"], shown["open"], shown["chip"]), ("Your answers · 1 · not yet applied", 0, "0"))
            self.assertIs(self.studio_evaluate("""[...document.querySelectorAll('[data-empty-result],[data-empty],[data-waits-heading]')]
                .some(node=>node.getClientRects().length)"""), False)

    def test_an_open_item_shows_the_saved_answer_and_keeps_its_composer(self) -> None:
        report, approval = self.ask("Approve the report", list_records.AskKind.APPROVAL)
        for answer, action in ((approval, "Approved"), ("", "Tell")):
            with (self.subTest(action=action), self.held(WaitingPress(f"{MORTY.id}/{report.id}", answer, action)),
                  self.studio_review_server() as origin):
                self.open_studio_review_fixture(origin, "#show=all")
                self.studio_review_check(f"""
 const detail=await openRow(row({report.number}));
 const ask=detail.querySelector('.list-ask[data-ask]');
 await until(()=>ask.hasAttribute('data-saved-answer'));
 check(ask.querySelector('[data-saved-text]').textContent==={json.dumps(self.waiting_text(action))},'Show the saved answer.');
 check(ask.querySelector('h3').textContent==='Your approval','The heading asks for nothing.');
 check(![...ask.querySelectorAll('button')].some(button=>button.getClientRects().length),'Show no button in the ask.');
 check(detail.querySelector('[data-feedback-form]').getClientRects().length,'Keep the composer.');
""")

    def test_a_saved_answer_ends_with_its_result(self) -> None:
        """A refused answer gets its buttons back. An applied answer leaves the page and shows no button on its way."""
        for kind, place in ((list_records.AskKind.GO, "[data-stops-now]"), (list_records.AskKind.APPROVAL, "[data-wait-cell]")):
            for refused in (True, False):
                with self.subTest(kind=kind, refused=refused):
                    self.check_result(kind, place, refused=refused)

    def test_a_dialog_shows_one_saved_answer_and_gets_its_buttons_back(self) -> None:
        """The dialog copies the loaded details of the row, which already show the saved answer."""
        report, _ = self.ask("Approve the report", list_records.AskKind.APPROVAL)
        source = self.add("Read the plan")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (report.number,)}, source="morty")
        ask = "document.querySelector('[data-list-linked-overlay] .list-ask[data-ask]')"
        button = f"{ask}?.querySelector('[data-go-form] button')"
        with self.lost_answers(report) as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','block')")
            self.studio_review_check(f"""
 (await openRow(row({report.number}))).querySelector('.list-ask [data-go-form] button').click();
""")
            self.studio_wait("Object.values(localStorage).some(value=>value.includes('pressedAt'))")

            self.reload_studio()
            self.studio_review_check(f"""
 const detail=await openRow(row({report.number}));
 await until(()=>detail.querySelector('[data-saved-text]'));
 (await openRow(row({source.number}))).querySelector('[data-list-linked-card]').click();
 check(recordDetails(row({report.number})).querySelectorAll('[data-saved-text]').length===1,'The closed row keeps its line.');
""")
            # The copied row has its own line in a cell that the dialog does not show.
            self.studio_wait("JSON.stringify([...document.querySelectorAll('[data-list-linked-overlay] [data-saved-text]')]"
                             + ".filter(line=>line.getClientRects().length).map(line=>line.textContent))==="
                             + f"JSON.stringify([{json.dumps(NO_ANSWER)}])")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','wait');dispatchEvent(new Event('online'))")
            self.studio_wait("[...document.querySelectorAll('[data-list-linked-overlay] [data-saved-text]')]"
                             + ".filter(line=>line.getClientRects().length).map(line=>line.textContent).join()==="
                             + json.dumps(self.waiting_text("Approved")))

            _ = self.studio_evaluate("localStorage.setItem('test-answers','refuse');dispatchEvent(new Event('online'))")
            self.studio_wait(f"{button}?.getClientRects().length")
            self.assertEqual(self.studio_evaluate(f"""[[...document.querySelectorAll('[data-list-linked-overlay] [data-saved-text]')]
                .filter(line=>line.getClientRects().length).length,{ask}.querySelector('h3').textContent]"""), [0, "Needs your approval"])
            _ = self.studio_evaluate("localStorage.removeItem('test-answers')")
            self.studio_click(button)
            self.studio_wait(f"!{ask} && !document.sendActive()")
            self.assertFalse(any(saved.is_open for saved in list_records.load(MORTY.id, report.id).asks))

    @contextmanager
    def lost_answers(self, item: list_records.ListItem) -> Generator[str]:
        """Start a page that can lose or refuse the answers of nate."""
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            browser = self.chrome()
            added = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": LOSE_ANSWERS}, browser.session)
            try:
                yield origin
            finally:
                _ = self.studio_evaluate("localStorage.clear()")
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": added["identifier"]}, browser.session)
                if not list_records.load(MORTY.id, item.id).closed:
                    _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")

    def test_an_answer_does_not_say_saved_before_the_server_has_it(self) -> None:
        item, _ = self.ask("Publish the change", list_records.AskKind.GO)
        button = "document.querySelector('[data-stops-now] .stop-row:not([data-saved-answer]) .stop-controls button')"
        with self.lost_answers(item) as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','block')")
            self.studio_wait(f"{button}?.getClientRects().length")
            self.studio_click(button)
            self.studio_wait("Object.values(localStorage).some(value=>value.includes('pressedAt'))")
            self.reload_studio()
            # The page draws the row one time. Its text then follows the server without a reload.
            for mode, text in (("block", NO_ANSWER),
                               ("wait", self.waiting_text("Go")),
                               ("fail", NOT_SAVED),
                               ("wait", self.waiting_text("Go"))):
                with self.subTest(mode=mode):
                    _ = self.studio_evaluate(f"localStorage.setItem('test-answers','{mode}');dispatchEvent(new Event('online'))")
                    self.studio_wait("[...document.querySelectorAll('.stop-row[data-saved-answer] [data-saved-text]')]"
                                     + f".map(line=>line.textContent).join()==={json.dumps(text)}")
            _ = self.studio_evaluate("localStorage.removeItem('test-answers');dispatchEvent(new Event('online'))")
            self.studio_wait("![...document.querySelectorAll('.stop-row')].some(row=>row.getClientRects().length)")
            self.assertEqual([ask.is_open for ask in list_records.load(MORTY.id, item.id).asks], [False])

    def request_studio_refresh(self) -> None:
        _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    def test_a_failed_answer_shows_its_reason_on_the_page_of_the_press(self) -> None:
        for kind, place in ((list_records.AskKind.GO, '[data-stops-now] [data-go-box-form="go"] button'),
                            (list_records.AskKind.GO, '[data-stops-now] [data-go-box-form="no"] button'),
                            (list_records.AskKind.APPROVAL, "[data-wait-cell] .stop-row:not([data-saved-answer]) .stop-controls button")):
            with self.subTest(kind=kind, place=place):
                item, _ = self.ask("Publish the change", kind)
                button = f"document.querySelector({json.dumps(place)})"
                with self.lost_answers(item) as origin:
                    self.open_studio_review_fixture(origin, "#show=needs-me")
                    _ = self.studio_evaluate("localStorage.setItem('test-answers','fail')")
                    self.studio_wait(f"{button}?.getClientRects().length")
                    self.studio_click(button)
                    self.studio_wait("document.querySelector('.stop-row[data-saved-answer] [data-saved-text]')")
                    shown = self.shown()
                    self.assertEqual((shown["saved"], shown["buttons"], shown["open"], shown["chip"]), ([NOT_SAVED], [], 0, "0"))
                    # The refresh must show the new row and keep the unsaved answer without buttons.
                    other = self.add("Read the plan")
                    self.request_studio_refresh()
                    self.studio_wait(f"document.querySelector('[data-list-item][data-number=\"{other.number}\"]')")
                    self.assertEqual(self.shown(), shown)
                    _ = the_list.close(MORTY.id, other.id, "The test is complete.", source="nate")
                    _ = self.studio_evaluate("localStorage.removeItem('test-answers');dispatchEvent(new Event('online'))")
                    self.studio_wait("![...document.querySelectorAll('.stop-row')].some(row=>row.getClientRects().length)")
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.assertFalse(any(ask.is_open for ask in list_records.load(MORTY.id, item.id).asks))

    def test_a_go_refusal_leaves_the_outbox_when_the_card_returns(self) -> None:
        item, _ = self.ask("Publish the change", list_records.AskKind.GO)
        button = """document.querySelector('[data-stops-now] [data-go-box-form="go"] button')"""
        with self.lost_answers(item) as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait(f"{button}?.getClientRects().length")
            self.studio_review_check("""
 const later=window.setTimeout;
 window.setTimeout=(run,ms,...args)=>later(run,ms===5000 ? 0 : ms,...args);
 localStorage.setItem('test-answers','refuse');
""")
            self.studio_click(button)
            self.studio_wait("document.body.innerText.includes('Disk full.')")
            self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-refused:'))")
            self.reload_studio()
            self.studio_wait(f"{button}?.getClientRects().length")
            self.assertNotIn("Disk full.", str(self.studio_evaluate("document.body.innerText")))

    def test_a_waiting_press_names_what_is_not_saved(self) -> None:
        """A press names its words, its answer or its action. The end of the save removes the failure text."""
        item = self.add("Read the plan")
        place = {"keeper": str(MORTY.id), "id": item.id}
        go = {"path": go_ledger.GO_PATH, "body": urlencode({**place, "ask": "A1", "words": "Merge it."}), "button": "Go"}
        works, tell, question = ({"path": studio_page.PAGE_PATH, "body": urlencode({**place, "action": action, "words": words}),
                                  "button": button}
                                 for action, words, button in (("works", "", "Works"), ("tell", "Check it.", "Tell"),
                                                               ("question", "Is it ready?", "Ask")))
        later = {"path": new_item_dialog.STUDIO_CARD_PATH, "button": "Later",
                 "body": urlencode({"studio_item": f"{MORTY.id}/{item.id}", "row": "Q1", "outcome": "later"})}
        def sent(path: str, **fields: str) -> dict[str, str]:
            return {"path": path, "body": urlencode({**place, **fields}), "button": "Press"}

        def on_card(outcome: str, feedback: str = "") -> dict[str, str]:
            return sent(new_item_dialog.STUDIO_CARD_PATH, studio_item=f"{MORTY.id}/{item.id}", row="C1", outcome=outcome,
                        feedback=feedback)

        # The field `words` of the last actions holds a value of the page. Nate did not write it as words.
        actions = {**{action: sent(studio_page.PAGE_PATH, action=action) for action in (
                       "read", "remove", "park", "schedule", "unpark", "unschedule", "start-now", "top", "clear-top", "unpause",
                       "work-on-now", "add-to-queue", "turn-into", "approve-plan", "work-item-task")},
                   **{action: sent(studio_page.PAGE_PATH, action=action, words="A value") for action in (
                       "choose-mockup", "add-tag", "remove-tag", "delete-picture", "sequence")},
                   "undoTitle": sent(studio_page.PAGE_PATH, action="edit-title", words='["New","Old"]') | {"hasWords": False},
                   "linkedRead": sent(review_page.PAGE_PATH, list_item=f"{MORTY.id}/{item.id}", row="C1", outcome="read"),
                   "retry": sent(go_ledger.GO_PATH, ask="A1", words="Merge it.") | {
                       "body": urlencode({**place, "ask": "A1", "words": "Merge it.", "delivery-mode": "retry"})},
                   **{outcome: on_card(outcome) for outcome in ("works", "not works", "validate")}}
        with_words = {
            "title": sent(studio_page.PAGE_PATH, action="edit-title", words=json.dumps(["Read it", "Read the plan"])),
            "description": sent(studio_page.PAGE_PATH, action="edit-description", words=json.dumps(["", "Read each page."])),
            "top": sent(studio_page.PAGE_PATH, action="top", words="Do this first."),
            "goWords": {"path": go_ledger.GO_PATH, "button": "Send words",
                        "body": urlencode({**place, "ask": "A1", "words": "Merge it.", "delivery-mode": "words"})},
            "change": on_card("not works", "The line is too long.")}
        no_press = {"shown": sent(studio_page.PAGE_PATH, action="read-shown"),
                    "goState": {"path": go_ledger.GO_PATH, "button": "Go",
                                "body": urlencode({**place, "ask": "A1", "delivery-mode": "status"})}}
        close_with_words = {"path": studio_page.PAGE_PATH, "button": "Close",
                            "body": urlencode({**place, "action": "remove", "words": "It is done."})}
        close = {**actions["remove"], "button": "Close"}
        clear = {"path": for_you_page.CLEAR_PATH, "body": urlencode({"card": "one"}), "button": "Clear"}
        # Restart the server with an interrupted save. Use its pending reply for the page text.
        holds = send_hold.Holds(self.root / "reviews" / send_hold.HOLD_FOLDER, Mock())
        with patch.object(holds, "_start_timer"):
            key = holds.hold(works["path"], {}, works["body"].encode(), 0)["hold"]
            self.assertTrue(holds.update_approval(key, {**holds.open_saves()[key], "state": "applying", "request_id": key}))
        with (patch("scripts.review_links.save_receipts.check", side_effect=OSError(errno.EIO, "Read failed")),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            # A new page object reads each save, as a page does after a reload.
            shown = self.studio_evaluate("""(async()=>{
 const hold=""" + json.dumps(key) + """;
 const reply=await fetch('/send-hold/'+hold,{headers:{'X-Undo-Request':hold}});
 const fault=reply.headers.get('X-Save-Fault');
 const [go,works,tell,question,later]=""" + json.dumps([go, works, tell, question, later]) + """,actions=""" + json.dumps(actions) + """,
  withWords=""" + json.dumps(with_words) + """,noPress=""" + json.dumps(no_press) + """,key=""" + json.dumps(f"{MORTY.id}/{item.id}") + """;
 function opened(save){
  let entries=[],check;
  const changes=[],window={saveOutbox:{unanswered:()=>entries,active:new Map()},
   addEventListener:(_name,listener)=>{check=listener;}};
  window.top=window;
  const addEventListener=()=>{};
  """ + waiting_presses.script(LIST_PATHS) + """
  const presses=createWaitingPresses({resolve:key=>key,changed:ended=>changes.push(ended)});
  return {
   scan(...states){
    entries=states.filter(Boolean).map((state,index)=>({key:String(index),id:String(index),stored:true,...save,...state}));
    changes.length=0;
    check();
    return [...changes];
   },
   items:()=>[...presses.unsavedItems()],
   shows:()=>Boolean(presses.unsaved(key)),
   text:(answer,item=key)=>savedAnswerText(presses.unsaved(item) ?? presses.find(item,answer)),
  };
 }
 const result={};
 result.pending=[reply.status,(await reply.json()).save_failed,fault];
 const tag={...actions['add-tag'],unsavedReason:'server_error',fault:'write_failed'};
 const message={...tell,unsavedReason:'save_failed',fault:'check_failed'};
 result.bothOrders=[[tag,message],[message,tag]].map(pair=>{
  const page=opened({});
  page.scan(...pair);
  return page.text('');
 });
 result.check=[works,tell,{...works,stored:false}].map(save=>{
  const page=opened(save);
  page.scan({hold,unsavedReason:'save_failed',fault});
  return page.text('');
 });
 const unreadable=[{path:works.path,body:'id=L7&action=top'},{path:go.path,body:'ask=A1'},
  {path:'http://[',body:''},...['{','null','[1,2]'].map(words=>({path:works.path,
    body:new URLSearchParams({...Object.fromEntries(new URLSearchParams(works.body)),action:'edit-title',words}).toString()}))];
 result.invalid=unreadable.map(save=>{const page=opened(save);page.scan({unsavedReason:'no_answer'});return page.items();});
 const choice=opened({...later,body:later.body.replace('later','answer')+'&feedback=Approve',hasWords:false});
 choice.scan({unsavedReason:'no_network'});
 result.choice=choice.text('Q1');
 for(const [name,save,answer] of [['go',go,'A1'],['works',works,''],['tell',tell,'']]){
  const page=opened(save),lines=result[name]=[];
  for(const state of [{},{hold:'one',unsavedReason:'save_failed',fault:'disk_full'},undefined]){
   const changes=page.scan(state);
   lines.push([page.text(answer),changes]);
  }
 }
 const faults=""" + json.dumps(list(REASONS)) + """;
 const texts=(save,answer)=>{const page=opened(save);return faults.map(fault=>{page.scan({unsavedReason:'server_error',fault});return page.text(answer);});};
 result.question=texts(question,'');
 // The outbox of an older page gives no cause.
 const older=opened(works);
 older.scan({unsavedReason:'no_answer'});
 result.olderPage=older.text('');
 result.later=texts(later,'Q1')[0];
 result.actions=Object.fromEntries(Object.entries(actions).map(([name,save])=>[name,texts(save,'')[0]]));
 result.withWords=Object.fromEntries(Object.entries(withWords).map(([name,save])=>[name,texts(save,'')[0]]));
 result.noPress=Object.values(noPress).map(save=>{const page=opened(save);page.scan({unsavedReason:'no_network'});return page.shows();});
 // The server has a Close and waits to do it.
 const closing=opened(""" + json.dumps(close) + """);
 closing.scan({hold:'one'});
 closing.scan();
 result.close=closing.text('');
 const heldClose=opened(""" + json.dumps(close_with_words) + """);
 heldClose.scan({hold:'one'});
 result.heldClose=heldClose.text('');
 result.closeWithWords=texts(""" + json.dumps(close_with_words) + """,'')[0];
 const cleared=opened(""" + json.dumps(clear) + """);
 cleared.scan({unsavedReason:'server_error',fault:'disk_full'});
 result.clear=cleared.text('one','');
 const sending=opened({...works,stored:false});
 sending.scan({});
 result.onItsWayNotStored=sending.text('');
 result.notStored=[[go,'A1'],[works,''],[tell,''],[question,'']].map(([save,answer])=>texts({...save,stored:false},answer));
 return result;
})()""")
        # The save of a press that is on its way did not fail.
        words = "The Studio is saving your words. They stay here until they are saved."
        not_stored_words = [f"Your words are not saved yet, {reason}. Keep this page open until they are saved."
                            for reason in REASONS.values()]
        check_words = "The Studio could not check if your words are saved. It tries again. They stay here until they are saved. You do nothing."
        self.assertEqual(shown, {
            **{name: [[text, [False]], [failed, [False]], [self.waiting_text(button), [True]]]
               for name, button, text, failed in (
                   ("go", "Go", words, words_not_saved("disk_full")), ("works", "Works", ON_ITS_WAY, not_saved("disk_full")),
                   ("tell", "Tell", words, words_not_saved("disk_full")))},
            "pending": [202, True, "check_failed"],
            "bothOrders": [check_words, check_words],
            "check": [
                "The Studio could not check if your answer is saved. It tries again. It stays here until it is saved. You do nothing.",
                check_words,
                "The Studio could not check if your answer is saved. It tries again. Keep this page open until it is saved.",
            ],
            "olderPage": NO_ANSWER,
            "later": not_saved("no_network"),
            "actions": dict.fromkeys(actions, not_saved("no_network", "action")),
            "withWords": dict.fromkeys(with_words, words_not_saved("no_network")),
            "noPress": [False, False],
            "close": "You pressed Close. Your action is saved and waits. You do not need to do anything.",
            "invalid": [[] for _ in range(6)],
            "choice": not_saved("no_network"),
            "heldClose": "You pressed Close. Your action is saved and waits. You do not need to do anything.",
            "closeWithWords": words_not_saved("no_network"),
            "clear": not_saved("disk_full", "action"),
            "onItsWayNotStored": "The Studio is saving your answer. Keep this page open until it is saved.",
            "question": [words_not_saved(reason) for reason in REASONS],
            "notStored": [not_stored_words, [f"Your answer is not saved yet, {reason}. Keep this page open until it is saved."
                           for reason in REASONS.values()], not_stored_words, not_stored_words]})

    def saved_line(self, item: list_records.ListItem) -> str:
        """Return the expression that reads the visible text of a press on this open item."""
        return f"""[...new Set([...recordDetails(document.querySelector('[data-list-item][data-number="{item.number}"]'))
 ?.querySelectorAll('[data-saved-text]') ?? []].filter(node=>node.getClientRects().length).map(node=>node.textContent))].join()"""

    def test_refused_edits_keep_both_drafts_and_a_later_message(self) -> None:
        item = self.add("Read the plan")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            records: dict[str, str] = {}
            for action, words in (("edit-title", '["Old","New title"]'), ("edit-description", '["","New description"]'),
                                  ("bad", "{"), ("tell", "Read it again."), ("retry-words", "")):
                body = urlencode({"keeper": MORTY.id, "id": item.id, "action": "edit-title" if action == "bad" else action,
                                  "words": words})
                records["console-refused:" + action] = json.dumps({
                    "path": studio_page.PAGE_PATH, "body": body,
                    "reply": {"status": 400, "body": json.dumps({"reason": "Cannot save " + action})}})
            _ = self.studio_evaluate("Object.assign(localStorage," + json.dumps(records) + ") && true")
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.studio_wait("['edit-title','edit-description','tell'].every(action=>"
                             + "document.body.innerText.includes('Cannot save '+action))")
            text = str(self.studio_evaluate("document.body.innerText"))
            for action in ("tell", "retry-words"):
                self.assertEqual(text.count("Cannot save " + action), 1, action)
            self.assertEqual(self.studio_evaluate("""[...document.querySelectorAll('input,textarea')]
 .filter(box=>box.getClientRects().length).map(box=>box.value).filter(value=>value.startsWith('New ') || value==='Read it again.').sort()"""),
                             ["New description", "New title", "Read it again."])

            self.studio_review_check("""
 for(const box of document.querySelectorAll('[data-title-editor] input,[data-description-editor] textarea')){
  box.value+=' again';
  box.dispatchEvent(new Event('input',{bubbles:true}));
 }
""")
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertEqual(self.studio_evaluate("""[...document.querySelectorAll(
 '[data-title-editor] input,[data-description-editor] textarea')].filter(box=>box.getClientRects().length).map(box=>box.value).sort()"""),
                             ["New description again", "New title again"])
            self.studio_review_check("""
 document.querySelector('[data-cancel-title]').click();
 document.querySelector('[data-cancel-description]').click();
""")
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertNotIn("Cannot save edit-", str(self.studio_evaluate("document.body.innerText")))

    def test_live_refused_edits_keep_the_exact_input_after_reload(self) -> None:
        item = self.add("Read the plan")
        with self.lost_answers(item) as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const item=row(NUMBER),detail=await openRow(item);
 localStorage.setItem('test-answers','refuse');
 item.querySelector('[data-edit-title]').click();
 const title=item.querySelector('[data-title-editor]');
 title.elements.title.value='  New title  ';
 title.requestSubmit();
 await until(()=>item.querySelector('[data-title-error]')?.innerText.includes('Disk full.'));
 detail.querySelector('[data-edit-description]').click();
 const form=detail.querySelector('[data-description-editor]');
 form.elements.description.value='\nNew description\n';
 form.requestSubmit();
 await until(()=>detail.querySelector('[data-description-error]')?.innerText.includes('Disk full.'));
""".replace("NUMBER", str(item.number)))
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertEqual(self.studio_evaluate("""[document.querySelector('[data-title-editor] input').value,
 document.querySelector('[data-description-editor] textarea').value]"""), ["  New title  ", "\nNew description\n"])

    def test_a_closed_item_shows_the_refused_title_at_its_status_line(self) -> None:
        item = self.add("Read the plan")
        source = self.add("Read the link")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
        _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=closed")
            body = urlencode({"keeper": MORTY.id, "id": item.id, "action": "edit-title", "words": '["Old","New title"]'})
            record = {"path": studio_page.PAGE_PATH, "body": body,
                      "reply": {"status": 409, "body": '{"reason":"The item closed."}'}}
            _ = self.studio_evaluate("localStorage.setItem('console-refused:title',JSON.stringify(" + json.dumps(record) + "))")
            self.reload_studio()
            self.studio_wait(f"""document.querySelector('[data-list-item][data-number="{item.number}"]')""")
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertIn("The item closed. You wrote: “New title”", str(self.studio_evaluate(
                f"""recordDetails(document.querySelector('[data-number="{item.number}"]')).innerText""")))

            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.studio_wait("document.body.innerText.includes('New title')")
            self.studio_review_check(f"row({item.number}).querySelector('.list-toggle').click();")
            self.assertNotIn("New title", str(self.studio_evaluate("document.body.innerText")))
            self.reload_studio()
            self.assertIsNone(self.studio_evaluate("localStorage.getItem('console-refused:title')"))

            record["body"] = urlencode({"keeper": MORTY.id, "id": item.id, "action": "edit-description",
                                        "words": '["Old","New description"]'})
            _ = self.studio_evaluate("localStorage.setItem('console-refused:description',JSON.stringify(" + json.dumps(record) + "))")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_wait("document.body.innerText.includes('New description')")
            self.studio_review_check(f"""
 (await openRow(row({source.number}))).querySelector('[data-list-linked-card]').click();
 await until(()=>dialog.innerText.includes('New description'));
 close();
 await paint();
 check(!document.body.innerText.includes('New description'),'The window kept the refused description.');
""")
            self.assertIsNone(self.studio_evaluate("localStorage.getItem('console-refused:description')"))

            record["body"] = body
            _ = self.studio_evaluate(f"localStorage.setItem('console-refused:shared',JSON.stringify({json.dumps(record)}))")
            self.open_studio_review_fixture(origin, "?show=closed")
            self.studio_review_check(f"""
 const item=row({item.number}),detail=await openRow(item);
 check(detail.innerText.includes('New title'),'The status line must show the earlier title.');
 saveOutbox.updateEdit('shared','Title from another window');
 item.querySelector('.list-toggle').click();
""")
            self.reload_studio()
            self.assertIn("Title from another window", str(self.studio_evaluate("document.body.innerText")))

    def test_a_save_ends_only_the_matching_refusal_after_reload(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        tagged = self.add("Read the plan")
        _ = the_list.add_tag(MORTY.id, tagged.id, list_records.Tag("layout"), source="nate")
        delayed = self.add("Review the plan")
        self.add_after(delayed, tagged.number)
        titled = self.add("Publish the plan")
        cases = ((tagged, "remove-tag", "layout"), (delayed, "start-delay", "[0,24]"), (titled, "edit-title", '["New","Old"]'))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            for item, action, words in cases:
                record = {"path": studio_page.PAGE_PATH, "hasWords": False,
                          "body": urlencode({"keeper": MORTY.id, "id": item.id, "action": action, "words": words}),
                          "reply": {"status": 409, "body": json.dumps({"reason": "Retry " + action})}}
                _ = self.studio_evaluate(f"localStorage.setItem('console-refused:{action}',JSON.stringify({json.dumps(record)}))")
            self.reload_studio()
            for item, action, _words in cases:
                with self.subTest(action=action):
                    self.assertIn("Retry " + action, str(self.studio_evaluate("document.body.innerText")))
                    self.studio_review_check("""
 const action=ACTION,item=row(NUMBER);
 await openRow(item);
 if(action==='remove-tag'){
  item.querySelector('[data-open-tag-editor] [data-value-pill] button').click();
  await until(()=>!item.querySelector('[data-open-tag-editor] [data-tag-pending]:not([hidden])'));
 }else if(action==='start-delay'){
  const input=item.querySelector('[data-open-tag-editor] input');
  input.value='report';
  input.dispatchEvent(new Event('input',{bubbles:true}));
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
  await until(()=>!item.querySelector('[data-open-tag-editor] [data-tag-pending]:not([hidden])'));
  check(recordDetails(row(NUMBER)).innerText.includes('Retry start-delay'),'A tag save removed the Sequence reason.');
  const choice=recordDetails(row(NUMBER)).querySelector('[data-start-delay-choice]');
  choice.value='24';
  choice.dispatchEvent(new Event('change',{bubbles:true}));
  await until(()=>recordDetails(row(NUMBER)).querySelector('[data-start-delay="24"]'));
 }else{
  item.querySelector('[data-edit-title]').click();
  const form=item.querySelector('[data-title-editor]');
  form.elements.title.value='Read the new plan';
  form.requestSubmit();
  await until(()=>form.hidden);
 }
 await paint();
 if(recordIsOpen(row(NUMBER))) row(NUMBER).querySelector('.list-toggle').click();
 await paint();
 check(!document.body.innerText.includes('Retry '+action),'The saved press kept its old reason.');
""".replace("ACTION", json.dumps(action)).replace("NUMBER", str(item.number)))

    def test_a_refused_tag_returns_to_its_field_without_replacing_newer_text(self) -> None:
        item = self.add("Read the plan")
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("report"), source="nate")
        config = self.root / "config" / "review_links.conf"
        _ = config.write_text(config.read_text().replace("undo_seconds=0", "undo_seconds=10"))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            record = {"path": studio_page.PAGE_PATH,
                      "body": urlencode({"keeper": MORTY.id, "id": item.id, "action": "add-tag", "words": "layout"}),
                      "reply": {"status": 409, "body": '{"reason":"Tag refused."}'}}
            _ = self.studio_evaluate(f"localStorage.setItem('console-refused:tag',JSON.stringify({json.dumps(record)}))")
            self.reload_studio()
            self.studio_review_check("""
 check(document.body.innerText.includes('Tag refused. You wrote: “layout”'),'The collapsed row lost the tag.');
 const item=row(NUMBER),detail=await openRow(item);
 const editor=item.querySelector('[data-open-tag-editor]'),input=editor.querySelector('input');
 check(input.value==='layout' && editor.innerText.includes('Tag refused.'),'The tag field lost the refused text or reason.');
 check(!detail.querySelector('[data-feedback-form]').elements.words.value,'The tag reached the message box.');
 const undo=()=>document.querySelector('[aria-label="Undo removal of report"]');
 editor.querySelector('[data-value-pill="report"] button').click();
 await until(undo);
 check(input.value==='layout' && editor.innerText.includes('Tag refused.'),'Removing another tag cleared the refusal.');
 undo().click();
 await until(()=>!undo() && editor.querySelector('[data-value-pill="report"]'));
 check(input.value==='layout' && editor.innerText.includes('Tag refused.'),'Undo cleared the refusal.');
 input.value='newer';
 input.dispatchEvent(new Event('input',{bubbles:true}));
 localStorage.setItem('console-refused:another',JSON.stringify(RECORD));
 dispatchEvent(new Event('console-refusal-ready'));
 check(input.value==='newer' && editor.innerText.includes('Tag refused. You wrote: “layout”'),'The later text must stay.');
 input.value='layout';
 input.dispatchEvent(new Event('input',{bubbles:true}));
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
 await until(()=>!editor.querySelector('[data-tag-pending]:not([hidden])'));
 check(editor.querySelector('[data-value-pill="layout"]') && !input.value,'The tag did not save.');
 item.querySelector('.list-toggle').click();
 await paint();
 check(!document.body.innerText.includes('Tag refused.'),'The old tag reason stays.');
""".replace("NUMBER", str(item.number)).replace("RECORD", json.dumps(record)))

    def test_a_collapsed_item_keeps_a_picture_deletion_refusal(self) -> None:
        item = self.add("Check the picture")
        hold = "b" * 24
        record = {"path": studio_page.PAGE_PATH, "hold": hold,
                  "body": urlencode({"keeper": MORTY.id, "id": item.id, "action": "delete-picture", "words": "layout"}),
                  "reply": {"status": 409, "body": '{"reason":"The picture changed."}'}}
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            _ = self.studio_evaluate(f"localStorage.setItem('console-refused:{hold}',JSON.stringify({json.dumps(record)}))")
            with patch.object(serve.StudioSendHolds, "picture_deletes", return_value={"layout": {"hold": hold, "seconds": 0}}):
                self.reload_studio()
            self.studio_wait("document.body.innerText.includes('The picture changed.')")
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertIn("The picture changed.", str(self.studio_evaluate(
                f"""recordDetails(document.querySelector('[data-number="{item.number}"]')).innerText""")))

    def test_sending_returned_words_ends_the_old_reason_in_each_form(self) -> None:
        tell = self.add("Read the plan")
        source = self.add("Read the link")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (tell.number,)}, source="morty")
        start = list_records.ScheduledRun(datetime(2099, 11, 27, 21, tzinfo=UTC), "Original instruction.")
        scheduled = the_list.add(MORTY.id, "Check the time", owner=OWNER.id, source="nate",
                                 changes={"state": list_records.ItemState.SCHEDULED, "schedule": start})
        cases = (("tell", tell), ("top", self.add("Start first")), ("remove", self.add("Close this")), ("schedule", scheduled))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            for action, item in cases:
                fields = {"keeper": MORTY.id, "id": item.id, "action": action,
                          "schedule_words" if action == "schedule" else "words": "Check the dates."}
                record = {"path": studio_page.PAGE_PATH, "body": urlencode(fields),
                          "reply": {"status": 409, "body": json.dumps({"reason": "Old reason for " + action})}}
                _ = self.studio_evaluate(f"localStorage.setItem('console-refused:{action}',JSON.stringify({json.dumps(record)}))")
            sent = [[f"{MORTY.id}/{scheduled.id}", {"words": "Check the dates.", "requestId": "schedule"}, "schedule"]]
            _ = self.studio_evaluate("addEventListener('pagehide',()=>sessionStorage.setItem('studio-words:'+location.pathname,"
                                     + "JSON.stringify({sent:" + json.dumps(sent) + "})))")
            self.reload_studio()
            self.studio_wait("document.body.innerText.includes('Old reason for tell')")
            self.assertIsNone(self.studio_evaluate("localStorage.getItem('console-refused:tell')"))
            self.reload_studio()
            self.studio_review_check("""
 const read=window.fetch;
 window.fetch=(url,options)=>{
  const action=new URLSearchParams(options?.body).get('action');
  if(action==='tell') return Promise.resolve(Response.json({saved:true}));
  if(['remove','schedule','top'].includes(action))
   return Promise.resolve(Response.json({reason:'Disk full for '+action},{status:400}));
  return read(url,options);
 };
""")
            for action, item in cases:
                with self.subTest(action=action):
                    self.assertIn("Old reason for " + action, str(self.studio_evaluate("document.body.innerText")))
                    self.studio_review_check("""
 const action=ACTION,detail=await openRow(row(NUMBER));
 let form=detail.querySelector('[data-feedback-form]');
 if(action==='tell'){
  (await openRow(row(SOURCE))).querySelector('[data-list-linked-card]').click();
  await until(()=>dialog.querySelector('[data-feedback-form]'));
  form=dialog.querySelector('[data-feedback-form]');
 }
 if(action==='schedule') form.querySelector('[data-later-toggle]').click();
 const box=action==='schedule' ? form.querySelector('[data-schedule-words]') : form.elements.words;
 check(box.value==='Check the dates.','The form has the returned words.');
 form.querySelector('button[value="'+(action==='schedule' ? 'park' : action)+'"]').click();
 await paint();
 check(!document.body.innerText.includes('Old reason for '+action),'The old reason stays on the page.');
 check(!detail.textContent.includes('Old reason for '+action),'The row keeps the old reason.');
 if(action==='tell'){
  await until(()=>!form.dataset.sending);
  // The dialog clears its own form. The list refresh replaces the collapsed row and its old form.
  const previous=row(NUMBER),fetchPage=window.fetch,refresh=Promise.withResolvers();
  window.fetch=(url,options)=>url===location.pathname && options?.method!=='POST'
   ? refresh.promise.then(()=>fetchPage(url,options)) : fetchPage(url,options);
  if(dialog.open) close();
  await paint();
  window.fetch=fetchPage;
  refresh.resolve();
  await until(()=>row(NUMBER) && row(NUMBER)!==previous);
  const current=(await openRow(row(NUMBER))).querySelector('[data-feedback-form]');
  check(!current.elements.words.value && !document.body.innerText.includes('Old reason for tell'),'The saved Tell returned.');
 }else await until(()=>document.body.innerText.includes('Disk full for '+action));
""".replace("ACTION", json.dumps(action)).replace("NUMBER", str(item.number)).replace("SOURCE", str(source.number)))

    def test_an_unreadable_refusal_returns_the_words(self) -> None:
        item = self.add("Read the plan")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            record = {"path": studio_page.PAGE_PATH, "reply": {"status": 403, "body": "<html>Denied</html>"},
                      "body": urlencode({"keeper": MORTY.id, "id": item.id, "action": "tell", "words": "Check the dates."})}
            _ = self.studio_evaluate("localStorage.setItem('console-refused:tell',JSON.stringify(" + json.dumps(record) + "))")
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.assertIn(page_frame.UNREADABLE_SAVE, str(self.studio_evaluate("document.body.innerText")))
            self.assertEqual(self.studio_evaluate("document.querySelector('[data-feedback-form] textarea[name=words]').value"),
                             "Check the dates.")

        # A failed approval must leave the later Tell for the next page.
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        plan = self.add("Prepare the build", list_records.ItemState.NEW, item_type=list_records.ItemType.PLAN)
        path = self.root / "plan.md"
        _ = path.write_text("### Item 3 — Draft\n**After:** none\n", encoding="utf-8")
        _ = plan_document.save_document(MORTY.id, plan.id, path, "draft")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check("""
 const detail=await openRow(row(NUMBER)),form=detail.querySelector('[data-feedback-form]');
 const read=window.fetch,approval=Promise.withResolvers();
 window.fetch=async(url,options)=>{
  const fields=new URLSearchParams(options?.body);
  if(fields.get('action')==='approve-plan') return approval.promise;
  if(fields.get('action')==='tell'){
   sessionStorage.tellId=new Headers(options.headers).get('X-Undo-Request');
   return Response.json({hold:sessionStorage.tellId,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  if(sessionStorage.tellId && String(url).endsWith('/'+sessionStorage.tellId)) return new Promise(()=>{});
  return read(url,options);
 };
 form.elements.words.value='Check the dates.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 detail.querySelector('[data-choice="Add to queue"]').click();
 form.querySelector('[value="tell"]').click();
 window.refusePlan=()=>approval.resolve(Response.json({reason:'The plan changed.'},{status:400}));
""".replace("NUMBER", str(plan.number)))
            self.studio_wait("sessionStorage.tellId && JSON.parse(localStorage.getItem('console-save:'+sessionStorage.tellId))?.hold")
            _ = self.studio_evaluate("refusePlan()")
            self.studio_wait("!document.querySelector('[data-plan-running]')")
            self.assertIs(self.studio_evaluate("""
 Boolean(JSON.parse(localStorage.getItem('console-save:'+sessionStorage.tellId)).refusalRead)"""), False)

    def test_two_items_keep_the_same_reason_until_each_page_receives_it(self) -> None:
        items = [self.add(title) for title in ("Read the plan", "Check the dates")]
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check("""
 const read=window.fetch;
 window.fetch=(url,options)=>{
  if(url===location.pathname && options?.method==='POST') return Promise.resolve(Response.json({reason:'The item changed.'},{status:409}));
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  return read(url,options);
 };
 for(const fields of ITEMS){
  const reply=await heldFetch(location.pathname,{method:'POST',body:new URLSearchParams(fields),allowUndo:false});
  const result=await reply.json();
  if(fields.action==='read') document.body.append(result.reason);
 }
 await paint();
""".replace("ITEMS", json.dumps([{"action": action, "id": item.id, "keeper": MORTY.id}
                                  for action, item in zip(("top", "read"), items, strict=True)])))
            _ = self.studio_evaluate("localStorage.setItem('studio-view','org-chart')")
            browser = self.chrome()
            added = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
const setPageTimer=window.setTimeout;
window.setTimeout=(run,ms,...args)=>setPageTimer(run,ms===5000 ? 0 : ms,...args);
"""}, browser.session)
            try:
                self.reload_studio()
                self.assertEqual(self.studio_evaluate("document.body.dataset.studioActiveView"), "org-chart")
                self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-refused:'))")
                _ = self.studio_evaluate("""document.querySelector('[data-studio-view-button="list"]').click()""")
                for item in items:
                    self.assertIn(f"Item {item.number}: The item changed.", str(self.studio_evaluate("document.body.innerText")))
                self.reload_studio()
                self.assertNotIn("The item changed.", str(self.studio_evaluate("document.body.innerText")))
            finally:
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": added["identifier"]}, browser.session)

    def test_a_reload_before_display_keeps_the_refusal_on_the_item(self) -> None:
        item = self.add("Check the change")
        for path, fields in (
                (go_ledger.GO_PATH, {"keeper": MORTY.id, "id": item.id, "ask": "A1", "token": "expired", "words": "Check the dates."}),
                (go_ledger.GO_PATH, {"delivery-mode": "retry", "keeper": MORTY.id, "id": item.id,
                                     "ask": "A1", "token": "test", "words": "Check the dates."}),
                (studio_page.PAGE_PATH, {"action": "retry-words", "keeper": MORTY.id, "id": item.id}),
                (studio_page.PAGE_PATH, {"action": "not works", "keeper": MORTY.id, "id": item.id}),
                (review_page.PAGE_PATH, {"outcome": "read", "list_item": f"{MORTY.id}/{item.id}", "row": "C1"})):
            with self.subTest(fields=fields), self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "#show=all")
                self.studio_review_check("""
 const path=PATH,body=new URLSearchParams(FIELDS),read=window.fetch;
 if(body.has('ask')){
  const original=new URLSearchParams(body);
  original.delete('delivery-mode');
  localStorage.setItem('studio-go-words/'+body.get('keeper')+'/'+body.get('id')+'/A1\\n\\nCheck the dates.',original);
 }
 window.fetch=(url,options)=>{
  if(url===path && options?.method==='POST') return Promise.resolve(Response.json({reason:'The item changed.'},{status:400}));
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  return read(url,options);
 };
 const response=await heldFetch(path,{method:'POST',body,allowUndo:false});
 await response.json();
 await paint();
""".replace("PATH", json.dumps(path)).replace("FIELDS", json.dumps(fields)))
                self.reload_studio()
                self.studio_review_check(f"""
 const item=row({item.number}),reason='The item changed.';
 const checkClosed={json.dumps(fields.get("action") == "retry-words")};
 const above=document.querySelector('[data-hidden-action-status]');
 const onceAbove=()=>!above.hidden && above.innerText.split(reason).length===2;
 if(checkClosed) check(onceAbove(),'Show the reason once above the rows before opening.');
 const detail=await openRow(item);
 const lines='[data-feedback-form],[data-send-status],.go-failure';
 await until(()=>[...detail.querySelectorAll(lines)].some(line=>line.checkVisibility() && line.innerText.includes(reason)));
 check(document.body.innerText.split(reason).length===2,'Show the reason only once when the item opens.');
 if(checkClosed){{
  item.querySelector('.list-toggle').click();
  check(onceAbove(),'Show the reason once above the rows after closing.');
 }}
""")

    def test_a_failed_read_of_the_current_detail_restores_the_refusal_above_the_rows(self) -> None:
        item = self.add("Check the change")
        page = self.root / "cached.html"
        _ = page.write_bytes(self.render_card_fixture(self.root / "reviews", include_counts=False))
        record = {"path": studio_page.PAGE_PATH,
                  "body": urlencode({"keeper": MORTY.id, "id": item.id, "action": "retry-words"}),
                  "reply": {"status": 400, "body": json.dumps({"reason": "Retry refused."})}}
        self.chrome().navigate(page.as_uri() + "#show=all")
        _ = self.studio_evaluate(f"localStorage.setItem('console-refused:retry',JSON.stringify({json.dumps(record)}))")
        self.reload_studio()
        self.studio_review_check(f"""
 const item=row({item.number}),read=window.fetch,current=Promise.withResolvers();
 const above=document.querySelector('[data-hidden-action-status]'),reason='Retry refused.';
 recordDetails(item).firstElementChild.dataset.oldDetail='cached';
 window.fetch=(url,options)=>new URL(url,location.href).searchParams.has('detail') ? current.promise : read(url,options);
 item.querySelector('.list-toggle').click();
 const detail=recordDetails(item);
 check(detail.innerText.includes(reason) && above.hidden,'Show the reason in the cached detail.');
 current.resolve(new Response(null,{{status:404}}));
 await until(()=>detail.querySelector('[data-list-loading]')?.innerText.includes('The item is unavailable.'));
 check(above.checkVisibility() && above.innerText.includes(reason),'Restore the reason after the failed read.');
""")

    def test_a_refusal_stays_above_the_rows_until_the_question_card_loads(self) -> None:
        item = self.studio_team_question()
        exchange, = the_list.displayed_exchanges(item)
        record = {"path": review_page.PAGE_PATH,
                  "body": urlencode({"outcome": "answer", "list_item": f"{MORTY.id}/{item.id}", "row": exchange.source_key}),
                  "reply": {"status": 400, "body": json.dumps({"reason": "Answer refused."})}}
        root = self.root / "reviews"
        page = self.root / "question.html"
        _ = page.write_bytes(self.render_card_fixture(root, include_counts=False))
        fields: dict[str, list[str]] = {"keeper": [MORTY.id], "id": [item.id], "words": ["The message was Answer refused."]}
        _ = unapplied_saves.keep(root, fields, "old", "Tell", "The item changed.", datetime.now(UTC))
        note = unapplied_saves.note_html(MORTY.id, item.id)
        card = review_page.build_snapshot(root).body(exchange.source_key, view=review_page.ReviewBodyView.STUDIO_INLINE,
                                                     studio_item=f"{MORTY.id}/{item.id}")
        self.chrome().navigate(page.as_uri() + "#show=all")
        for switch in (False, True):
            with self.subTest(switch=switch):
                _ = self.studio_evaluate(f"localStorage.setItem('console-refused:answer',JSON.stringify({json.dumps(record)}))")
                self.reload_studio()
                self.studio_review_check(f"""
 const read=window.fetch,release=Promise.withResolvers(),requested=Promise.withResolvers();
 window.fetch=(url,options)=>{{
  const target=new URL(url,location.href);
  if(target.pathname==={json.dumps(list_page.STUDIO_CARD_PATH)} &&
     target.searchParams.get('body')==={json.dumps(exchange.source_key)}){{
   requested.resolve();
   return release.promise;
  }}
  return read(url,options);
 }};
 const detail=await openRow(row({item.number}));
 await requested.promise;
 const reason='Answer refused.',once=()=>document.body.innerText.split(reason).length===2;
 const above=document.querySelector('[data-hidden-action-status]');
 check(above.checkVisibility() && above.innerText.includes(reason) && once(),'Show the reason once while the question loads.');
 detail.insertAdjacentHTML('beforeend',{json.dumps(note)});
 await paint();
 check(detail.querySelector('.unapplied-save')?.innerText.includes(reason),'Show the earlier words in the note.');
 check(above.checkVisibility() && above.innerText.includes(reason),'Keep the refusal above the rows despite the quote.');
 detail.querySelector('.unapplied-save').remove();
 const switchView={json.dumps(switch)};
 if(switchView) document.querySelector('[data-studio-view-button="org-chart"]').click();
 release.resolve(new Response({json.dumps(complete_studio_detail(card.decode()))}));
 await until(()=>detail.querySelector('[data-studio-question-card] [data-review-form]'));
 if(switchView) document.querySelector('[data-studio-view-button="list"]').click();
 const line=detail.querySelector('[data-studio-question-card] [data-send-status]');
 check(line.checkVisibility() && line.innerText.includes(reason) && once(),'Show the reason once in the question.');
 if(!switchView) row({item.number}).querySelector('.list-toggle').click();
""")

    def test_an_item_with_no_composer_says_that_a_change_is_not_saved(self) -> None:
        for kind in (list_records.ItemType.BUG, list_records.ItemType.TASK):
            with self.subTest(kind=kind):
                item = self.add("Read the plan", item_type=kind)
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("layout"), source="nate")
                with self.lost_answers(item) as origin:
                    self.open_studio_review_fixture(origin, "#show=all")
                    _ = self.studio_evaluate("localStorage.setItem('test-answers','fail')")
                    self.studio_review_check(f"await openRow(row({item.number}));"
                                             + "document.querySelector('[data-open-tag-editor] [data-value-pill] button').click();")
                    self.studio_wait(f"{self.saved_line(item)}==={json.dumps(not_saved('other', 'action'))}")
                    # A different session closes the item while the change is not saved.
                    _ = the_list.close(MORTY.id, item.id, "The test is complete.", source="nate")
                    self.open_studio_review_fixture(origin, "?show=closed")
                    self.studio_wait(f"document.querySelector('[data-list-item][data-number=\"{item.number}\"]')")
                    _ = self.studio_evaluate(f"document.querySelector('[data-list-item][data-number=\"{item.number}\"] .list-toggle').click()")
                    self.studio_wait(f"{self.saved_line(item)}==={json.dumps(not_saved('other', 'action'))}")

    def test_a_verdict_on_a_linked_change_says_that_it_is_not_saved(self) -> None:
        item, _, _ = self.linked_change_records()
        text = json.dumps(not_saved("other", "action"))
        with self.lost_answers(item) as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','fail')")
            self.studio_review_check(f"""
 const detail=await openRow(row({item.number}));
 await until(()=>detail.querySelector('[data-studio-change="sdlc/C1"]'));
 const change=detail.querySelector('[data-studio-change="sdlc/C1"]');
 if(!change.querySelector('details').open) change.querySelector('summary').click();
 await until(()=>change.querySelector('[data-change-verdict="works"]'));
 change.querySelector('[data-change-verdict="works"]').click();
""")
            self.studio_wait(f"{self.saved_line(item)}==={text}")
            self.reload_studio()
            self.studio_review_check(f"await openRow(row({item.number}));")
            self.studio_wait(f"{self.saved_line(item)}==={text}")

    def test_a_change_of_the_item_says_that_it_is_not_saved(self) -> None:
        """The item shows the text for a press that gives no answer. The text goes when the server has the change."""
        press_top = "detail.querySelector('[data-feedback-form] [name=\"action\"][value=\"top\"]').click();"
        remove_tag = "item.querySelector('[data-open-tag-editor] [data-value-pill] button').click();"
        edit_title = """
 item.querySelector('[data-edit-title]').click();
 const form=item.querySelector('[data-title-editor]');
 form.elements.title.value='Read the long plan';
 form.requestSubmit();
"""
        action, words = not_saved("other", "action"), words_not_saved("other")
        for name, press, text in (("top", press_top, action), ("tag", remove_tag, action),
                                  ("title", edit_title, words)):
            with self.subTest(name=name):
                item = self.add("Read the plan")
                _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("layout"), source="nate")
                line = self.saved_line(item)
                with (self.lost_answers(item) as origin,
                      patch.object(the_list, "make_top_priority", return_value=item) as top):
                    self.open_studio_review_fixture(origin, "#show=all")
                    _ = self.studio_evaluate("localStorage.setItem('test-answers','fail')")
                    self.studio_review_check(f"const item=row({item.number}),detail=await openRow(item);" + press)
                    self.studio_wait(f"{line}==={json.dumps(text)}")
                    self.reload_studio()
                    self.studio_review_check(f"await openRow(row({item.number}));")
                    self.studio_wait(f"{line}==={json.dumps(text)}")
                    _ = self.studio_evaluate("localStorage.removeItem('test-answers');dispatchEvent(new Event('online'))")
                    self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                    self.studio_wait(f"!{line}")
                    current = list_records.load(MORTY.id, item.id)
                    self.assertEqual({"top": top.called, "tag": not current.tags,
                                      "title": current.title == "Read the long plan"},
                                     {"top": name == "top", "tag": name == "tag", "title": name == "title"})

    def test_no_window_keeps_the_failure_text_after_the_save_succeeds(self) -> None:
        item, _ = self.ask("Publish the change", list_records.AskKind.GO)
        button = "document.querySelector('[data-stops-now] .stop-row:not([data-saved-answer]) .stop-controls button')"

        def wait_for_text(session: str, text: str) -> None:
            _ = browser.command("Page.bringToFront", {}, session)
            with patch.object(browser, "session", session):
                self.studio_wait("[...document.querySelectorAll('.stop-row[data-saved-answer] [data-saved-text]')]"
                                 + f".map(line=>line.textContent).join()==={json.dumps(text)}")

        with self.lost_answers(item) as origin:
            browser, first = self.chrome(), self.chrome().session
            self.open_studio_review_fixture(origin, "#show=needs-me")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','wait')")
            self.studio_wait(f"{button}?.getClientRects().length")
            self.studio_click(button)
            self.studio_wait("Object.values(localStorage).some(value=>value.includes('pressedAt'))")
            self.reload_studio()
            wait_for_text(first, self.waiting_text("Go"))
            # The first window reads its next result only after both windows show the failure.
            _ = self.studio_evaluate("""(()=>{
 const read=window.fetch;
 window.fetch=async(path,options)=>{
  while(String(path).startsWith('/send-hold/') && localStorage.getItem('test-first-waits')) await new Promise(done=>setTimeout(done,20));
  return read(path,options);
 };
 localStorage.setItem('test-first-waits','1');
})()""")

            browser.open_fixture_tab()
            _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": LOSE_ANSWERS}, browser.session)
            self.open_studio_review_fixture(origin, "#show=needs-me")
            wait_for_text(browser.session, self.waiting_text("Go"))
            # The second window reads the failure one time. Its next read gets no reply.
            _ = self.studio_evaluate("""(()=>{
 const read=window.fetch;
 let reads=0;
 window.fetch=(path,options)=>!String(path).startsWith('/send-hold/') ? read(path,options)
  : reads++ ? new Promise(()=>{})
  : Promise.resolve(Response.json({pending:true,save_failed:true},{status:202,headers:{'X-Send-Hold':'pending'}}));
})()""")
            for text in (NOT_SAVED, self.waiting_text("Go")):
                for session in (first, browser.session):
                    wait_for_text(session, text)
                _ = self.studio_evaluate("localStorage.removeItem('test-first-waits')")
            # End the press before the cleanup closes the item.
            _ = browser.command("Page.bringToFront", {}, first)
            with patch.object(browser, "session", first):
                _ = self.studio_evaluate("localStorage.removeItem('test-answers');dispatchEvent(new Event('online'))")
                self.studio_wait("![...document.querySelectorAll('.stop-row')].some(row=>row.getClientRects().length)")

    def check_result(self, kind: list_records.AskKind, place: str, *, refused: bool) -> None:
        item, _ = self.ask("Publish the change", kind)
        with self.lost_answers(item) as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            _ = self.studio_evaluate("localStorage.setItem('test-answers','silent')")
            button = json.dumps(place + " .stop-row:not([data-saved-answer]) .stop-controls button")
            self.studio_wait(f"document.querySelector({button})?.getClientRects().length")
            self.studio_click(f"document.querySelector({button})")
            self.studio_wait("Object.values(localStorage).some(value=>value.includes('pressedAt'))")
            # The page of the press takes the row away and shows no saved answer.
            self.studio_wait(f"!document.querySelector({button})?.getClientRects().length")
            self.assertEqual(self.shown()["saved"], [])

            _ = self.studio_evaluate("localStorage.setItem('test-answers','block')")
            self.reload_studio()
            self.studio_wait("document.querySelector('.stop-row[data-saved-answer] [data-saved-text]')")
            shown = self.shown()
            self.assertEqual((shown["buttons"], shown["open"], shown["chip"]), ([], 0, "0"))

            if refused:
                _ = self.studio_evaluate("localStorage.setItem('test-answers','refuse');dispatchEvent(new Event('online'))")
                self.studio_wait(f"document.querySelector({button})?.getClientRects().length")
                self.assertEqual(self.shown()["saved"], [])
                return
            _ = self.studio_evaluate(f"""(()=>{{
 window.testButtonShown=false;
 const look=()=>{{window.testButtonShown ||= Boolean(document.querySelector({button})?.getClientRects().length);requestAnimationFrame(look);}};
 look();localStorage.removeItem('test-answers');dispatchEvent(new Event('online'));
}})()""")
            self.studio_wait("![...document.querySelectorAll('.stop-row')].some(row=>row.getClientRects().length)")
            self.assertIs(self.studio_evaluate("window.testButtonShown"), False)
            self.assertFalse(any(ask.is_open for ask in list_records.load(MORTY.id, item.id).asks))


if __name__ == "__main__":
    _ = unittest.main()

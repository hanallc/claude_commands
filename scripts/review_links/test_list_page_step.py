"""Check the step beside the Working pill on the List page."""

import json
import shutil
import unittest
from datetime import timedelta

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, list_settings, the_list
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, StepStarted, WorkStep
from scripts.production.test_workflow import with_words
from scripts.review_links import change_page, list_page, list_question_delivery
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, load_tests as load_tests


def row_html(page: str, item: ListItem) -> str:
    return page.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split("</tbody>", 1)[0]


def state_cell(row: str) -> str:
    return row.split('data-label="State">', 1)[1].split("</td>", 1)[0]


def record_step(item: ListItem, step: WorkStep) -> ListItem:
    event = StepStarted(step.value, item.working_count, "tool", "worker", step, NOW)
    return the_list.record_step(MORTY.id, item.id, event, source="sdlc")


class ListPageStepTests(ListPageFixture):
    def reviewing_item(self) -> ListItem:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        return record_step(self.add("Repair the page", item_type=ItemType.BUG), WorkStep.REVIEWING)

    def test_step_follows_only_the_working_pill(self) -> None:
        legacy = self.add("Earlier work", item_type=ItemType.BUG)
        reviewing = self.reviewing_item()
        task = self.add("Read the page")
        blocked = self.add("Repair the width", item_type=ItemType.BUG, marks=frozenset({ItemMark.BLOCKED}))
        paused = self.add("Repair the color", item_type=ItemType.BUG, marks=frozenset({ItemMark.PAUSED}))
        queued = self.add("Repair the height", ItemState.QUEUED, item_type=ItemType.BUG)
        question = self.add("Repair the margin", item_type=ItemType.BUG)
        paused_review = record_step(self.add("Resume the review", item_type=ItemType.BUG,
                                           marks=frozenset({ItemMark.PAUSED})), WorkStep.REVIEWING)
        asking = record_step(self.add("Check the margin", item_type=ItemType.BUG), WorkStep.REVIEWING)
        root = self.root / "reviews"
        request = list_records.PageRequest("ask", "question", "Which margin?")
        _ = list_question_delivery.ask_question(MORTY.id, question.id, request, change_page.DeliveryStatus(root))
        followup = list_records.PageRequest("ask-review", "question", "Which side?")
        _ = list_question_delivery.ask_question(MORTY.id, asking.id, followup, change_page.DeliveryStatus(root))
        page = list_page.render(root, include_counts=False).decode()
        for item, pill, step in (
            (reviewing, "Working", "Reviewing"),
            (legacy, "Working", ""),
            (task, "Working", ""),
            (blocked, "Blocked", ""),
            (paused, "Paused", ""),
            (queued, "Queued", ""),
            (question, "Answering", ""),
            (paused_review, "Paused", ""),
            (asking, "Answering", ""),
        ):
            with self.subTest(item=item.title):
                row = row_html(page, item)
                attributes = row.split(">", 1)[0]
                if item in (reviewing, paused_review, asking):
                    self.assertIn('data-step="Reviewing"', attributes)
                elif item in (blocked, paused, question):
                    self.assertIn('data-step="Writing"', attributes)
                else:
                    self.assertNotIn("data-step=", attributes)
                cell = state_cell(row)
                self.assertIn(f">{pill}</span>", cell)
                self.assertEqual(row.count("data-item-step"), int(bool(step)))
                if step:
                    self.assertIn(f'>{pill}</span><span class="list-step" data-item-step>{step}</span>', cell)

    def test_published_step_and_row_version_follow_the_latest_event(self) -> None:
        item = self.reviewing_item()

        def build(source: list_page.StudioRows) -> str:
            page = list_page.render(self.root / "reviews", include_counts=False, rows_from=source).decode()
            return row_html(page, item)

        def version(row: str) -> str:
            return row.split('data-list-card-version="', 1)[1].split('"', 1)[0]

        original = build(list_page.StudioRows.PUBLISHED)
        self.assertIn("data-item-step>Reviewing</span>", state_cell(original))
        self.assertEqual(state_cell(original), state_cell(build(list_page.StudioRows.RECORDS)))
        _ = record_step(item, WorkStep.TESTING)
        _ = the_list.refresh_list_projections()
        updated = build(list_page.StudioRows.PUBLISHED)
        self.assertIn("data-item-step>Testing</span>", state_cell(updated))
        self.assertNotEqual(version(updated), version(original))

    def test_step_uses_the_private_word(self) -> None:
        item = self.reviewing_item()
        path = conf.path("workflow")
        text = with_words(path.read_text(encoding="utf-8"), {"steps.reviewing": "Review & check"})
        _ = path.write_text(text, encoding="utf-8")
        page = list_page.render(self.root / "reviews", include_counts=False).decode()
        self.assertIn("data-item-step>Review &amp; check</span>", state_cell(row_html(page, item)))

    def test_old_model_omits_the_step_and_its_style(self) -> None:
        item = self.reviewing_item()
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        page = list_page.render(self.root / "reviews", include_counts=False).decode()
        self.assertNotIn("data-item-step", row_html(page, item))
        self.assertNotIn(".list-step", page)
        self.assertNotIn("data-step=", row_html(page, item).split(">", 1)[0])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_undo_restores_the_step_after_working(self) -> None:
        item = self.reviewing_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        self.browser_action_sequence(UNDO_ACTION_SCRIPT + r"""
 const {until,undo}=fixtureUndo();
 const cell=row.querySelector('.list-row [data-label="State"]');
 const pill=()=>cell.querySelector('.list-state');
 const step=()=>cell.querySelector('[data-item-step]');
 const reviewing=()=>pill()?.textContent==='Working' && pill().nextElementSibling===step()
  && step()?.textContent==='Reviewing' && !step().hidden;
 check(reviewing(),'Reviewing must follow Working.');
 form.elements.words.value='Check the width.';
 form.elements.words.dispatchEvent(new Event('input'));
 form.requestSubmit(form.querySelector('[value="tell"]'));
 await until(()=>pill()?.textContent==='Answering','Tell did not change the pill.');
 check(!step(),'Answering must remove the step.');
 await undo('Sent to morty.');
 await until(reviewing,'Undo did not restore Reviewing after Working.');
""", add_item=False, open_number=item.number)

    def test_action_reply_uses_the_current_working_count_only_in_the_new_model(self) -> None:
        item = self.reviewing_item()
        status = change_page.DeliveryStatus(self.root / "reviews")
        delivered = the_list.update(MORTY.id, item.id, {"state": ItemState.DELIVERED}, source="sdlc")
        self.assertEqual(list_page.action_state(MORTY.id, delivered, status=status).get("step"), "")
        resumed = the_list.update(MORTY.id, item.id, {"state": ItemState.WORKING}, source="sdlc")
        self.assertEqual(list_page.action_state(MORTY.id, resumed, status=status).get("step"), "Writing")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        self.assertNotIn("step", list_page.action_state(MORTY.id, resumed, status=status))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_open_linked_dialog_refreshes_when_only_the_step_changes(self) -> None:
        target = self.reviewing_item()
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 const item=await openLinked(2);
 check(item.querySelector('.list-row [data-item-step]')?.textContent==='Reviewing','The dialog starts at Reviewing.');
""")
            _ = record_step(target, WorkStep.TESTING)
            _ = the_list.refresh_list_projections()
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>dialog.open && dialog.querySelector('.list-row [data-item-step]')?.textContent==='Testing',
             'Testing in the open dialog');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_unpause_and_unpark_restore_the_step_before_the_next_check(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        paused = record_step(self.add("Resume the review", item_type=ItemType.BUG,
                                      marks=frozenset({ItemMark.PAUSED})), WorkStep.REVIEWING)
        parked = record_step(self.add("Check the review", item_type=ItemType.BUG,
                                      next_check=NOW + timedelta(hours=1)), WorkStep.REVIEWING)
        _ = the_list.park(MORTY.id, parked.id, NOW + timedelta(days=2), source="nate")
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        status = change_page.DeliveryStatus(root)
        resumed = the_list.unpause_item(MORTY.id, paused.id, "resume")
        unpaused = list_page.action_state(MORTY.id, resumed, status=status)
        _ = the_list.unpark(MORTY.id, parked.id, source="nate")
        unparked = list_page.saved_action_state(MORTY.id, parked.id, status=status)
        replies = json.dumps([unpaused, {**unparked, "unpark_outcome": "cleared"}])
        self.browser_action_sequence("const replies=" + replies + ";" + r"""
 const state=item=>item.querySelector('.list-row [data-label="State"]');
 const reviewing=item=>{
  const pill=state(item).querySelector('.list-state'),step=pill?.nextElementSibling;
  return pill?.textContent==='Working' && step?.matches('[data-item-step]:not([hidden])') &&
   step.textContent==='Reviewing';
 };
 check(state(row).querySelector('.list-state').textContent==='Paused','The first row starts Paused.');
 submit('unpause');
 finishPost(replies[0]);
 await flush();
 check(reviewing(row),'Unpause must restore Reviewing after Working before refresh.');
 show('parked');
 const parked=document.querySelector('[data-list-item][data-number="2"]');
 parked.querySelector('.list-toggle').click();
 await flush();
 submit('unpark',recordDetails(parked).querySelector('[data-feedback-form]'));
 finishPost(replies[1]);
 await flush();
 const step=state(parked).querySelector('[data-item-step]');
 check(reviewing(parked) && step.nextElementSibling?.matches('[data-list-check]'),
       'Unpark must show Working, Reviewing and the next check in order.');
""", add_item=False, markup=markup, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_a_refresh_keeps_the_after_line_below_the_step_and_the_plan_count(self) -> None:
        item = self.reviewing_item()
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = markup.replace("function refreshQueuedWork(item,snapshot){",
                                "window.fixtureRefreshWork=refreshQueuedWork; function refreshQueuedWork(item,snapshot){", 1)
        self.browser_action_sequence(r"""
 const state=item=>item.querySelector('.list-row [data-label="State"]');
 state(row).querySelector('[data-item-step]').insertAdjacentHTML('afterend','<small data-plan-count>1 of 2 closed</small>');
 const snapshot=row.cloneNode(true);
 state(snapshot).querySelector('[data-plan-count]').insertAdjacentHTML('afterend','<small data-list-waits>After item 2</small>');
 window.fixtureRefreshWork(row,snapshot);
 check(state(row).querySelector('[data-plan-count]').nextElementSibling?.matches('[data-list-waits]'),
       'The After line must stay below the step and the count.');
""", add_item=False, open_number=item.number, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_step_alignment_and_new_answer_after_the_last_mark(self) -> None:
        item = self.reviewing_item()
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = markup.replace("function syncNewAnswer(item){",
                                "window.fixtureSyncAnswer=syncNewAnswer; function syncNewAnswer(item){", 1)
        self.browser_action_sequence(r"""
 const cell=row.querySelector('.list-row [data-label="State"]');
 const pill=cell.querySelector('.list-state'),step=cell.querySelector('[data-item-step]');
 frameElement.style.width='1440px';
 frameElement.style.height='900px';
 await flush();
 for(const wraps of [true,false]){
  row.closest('[data-list]').style.setProperty('--list-state-width',wraps ? '120px' : '180px');
  const badge=pill.getBoundingClientRect(),word=step.getBoundingClientRect(),shown=JSON.stringify({badge,word});
  if(wraps) check(word.top>=badge.bottom && Math.abs(word.left-badge.left)<1,
                  'In a narrow column the step must align with Working on the next line. '+shown);
  else check(word.top<badge.bottom && word.bottom>badge.top && Math.abs(word.left-badge.right-7)<1,
             'In a wide column the step must follow Working on the same line with a 7 px gap. '+shown);
 }
 const late=document.createElement('span');
 late.className='list-state state-blocked';
 late.textContent='Late';
 step.after(late);
 row.dataset.replyChip='answered';
 window.fixtureSyncAnswer(row);
 check(late.nextElementSibling?.matches('[data-new-answer]'),'New answer must follow Late.');
""", add_item=False, markup=markup, open_number=item.number, in_frame=True, reduced_motion=True)

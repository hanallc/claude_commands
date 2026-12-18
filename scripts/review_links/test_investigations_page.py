"""Test investigation cards with private staff records and state folders."""
from __future__ import annotations
from scripts.lib.socket_test_support import browser_socket_environment
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import write_config_fixture

import html
import io
import json
import os
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.review_links.browser_test_support import assert_status_states, newer_script_reload_results
from scripts.review_links.test_staff_names import without_role_colors
from scripts.production import investigation, staff
from scripts.production.list_destination import ListDestination
from scripts.review_links import console, console_paths, investigations_page, page_frame, review_actions

RUNNER = staff.StaffRow(staff.StaffId("a0882376-677b-4da5-adbb-f11db9146021"), "showrunner", "Alpha", staff.StaffRoot(),
                        current_session=staff.StaffId("a0882376-677b-4da5-adbb-f11db9146021"))
UNIT = staff.StaffRow(staff.StaffId("bf6915e1-6391-45a2-9cc0-8151d4157270"), "unit", "Builder", staff.ReportsTo(RUNNER.id),
                      current_session=staff.StaffId("bf6915e1-6391-45a2-9cc0-8151d4157270"), unit_type=staff.UnitDetails("direct"))
ORPHAN = staff.StaffId("f5636030-6745-4ff4-aeda-4c2773d18da8")


class InvestigationsPageTests(unittest.TestCase):
    root: Path = Path()

    def test_staff_sources_have_separate_role_colors_and_missing_sources_stay_plain(self) -> None:
        _ = self.file(UNIT.id, "Known source", "2026-11-16T12:00:00+00:00")
        _ = self.file(ORPHAN, "Missing source", "2026-11-16T12:01:00+00:00")
        body = investigations_page.render(self.root / "reviews").decode()
        self.assertRegex(body, r'data-color-text="role.showrunner"[^>]*>Alpha</span>')
        self.assertRegex(body, r'data-color-text="role.unit-director"[^>]*>Builder</span>')
        self.assertIn('<dd>' + ORPHAN + '</dd>', body)

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="investigations-page-test-")))
        config = self.root / "config"
        config.mkdir()
        for name in ("console", "change_review"):
            _ = write_config_fixture(config / f"{name}.conf")
        _ = write_config_fixture(config / "review_links.conf", "page_refresh_seconds=15\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "STAFF_FILE": str(self.root / "staff.json"), "USER_ZONE": "America/New_York",
            "REVIEW_LINKS_ROOT": str(self.root / "reviews")})))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [RUNNER.to_json(), UNIT.to_json()]}))

    def file(self, owner: staff.StaffId, title: str, moment: str) -> investigation.Investigation:
        with patch.object(investigation, "_now", return_value=moment):
            return investigation.write_record(owner, title, "Read the report.\n\n1. Check the first result.\n2. Check the second result.", waiting_why='The owner must complete the investigation.')

    def test_review_question_returns_the_answer_and_feedback_keeps_each_exchange(self) -> None:
        for legacy in (False, True):
            with self.subTest(finding="F019", legacy=legacy):
                record = self.file(UNIT.id,'Check both cases','2026-11-16T13:05:00+00:00')
                _ = investigation.answer(UNIT.id,record.id,'The first case passes.')
                if legacy:
                    path = investigation.folder(UNIT.id) / (record.id+'.md')
                    _ = path.write_text(''.join(line for line in path.read_text().splitlines(keepends=True)
                                              if not line.startswith('review_log: ')))
                waiting = investigation.review_action(UNIT.id,record.id,'question','Check the second case.')
                self.assertEqual(waiting.state,investigation.InvestigationState.OPEN)
                returned = investigation.answer(UNIT.id,record.id,'The second case passes.')
                self.assertEqual(returned.state,investigation.InvestigationState.ANSWER_READY)
                done = investigation.review_action(UNIT.id,record.id,'feedback','Keep both checks.')
                self.assertEqual(done.state,investigation.InvestigationState.READ)
                self.assertEqual([entry.words for entry in done.log],['Answer: The first case passes.',
                    'question: Check the second case.','Answer: The second case passes.','feedback sent: Keep both checks.'])

        with self.subTest(finding='F019', legacy='Later before question'):
            first_time = '2026-11-16T13:10:00+00:00'
            legacy_record = self.file(UNIT.id,'Keep the earlier answer','2026-11-16T13:05:00+00:00')
            with patch.object(investigation,'_now',return_value=first_time):
                _ = investigation.answer(UNIT.id,legacy_record.id,'Legacy answer A.')
            path = investigation.folder(UNIT.id) / (legacy_record.id+'.md')
            _ = path.write_text(''.join(line for line in path.read_text().splitlines(keepends=True)
                                      if not line.startswith('review_log: ')))
            investigation.record_review_log(UNIT.id,legacy_record.id,'Later until tomorrow')
            _ = investigation.review_action(UNIT.id,legacy_record.id,'question','Check answer B.')
            returned = investigation.answer(UNIT.id,legacy_record.id,'Answer B.')
            self.assertEqual([entry.words for entry in returned.log],['Answer: Legacy answer A.',
                'Later until tomorrow','question: Check answer B.','Answer: Answer B.'])
            self.assertEqual(returned.log[0].time.isoformat(),first_time,'F019: keep the original answer time')

    def test_cards_show_the_state_text_footer_and_owner_filters(self) -> None:
        ready = self.file(UNIT.id, "Find the cause <now>", "2026-11-16T13:05:00+00:00")
        _ = investigation.answer(UNIT.id, ready.id, "The cause is known.\nThe repair is ready.")
        _ = self.file(RUNNER.id, "Find the next cause", "2026-11-16T14:00:00+00:00")
        read = self.file(ORPHAN, "Read answer", "2026-11-16T12:00:00+00:00")
        _ = investigation.answer(ORPHAN, read.id, "An answer.")
        _ = investigation.mark_read(ORPHAN, read.id)
        body = without_role_colors(investigations_page.render(self.root / "reviews").decode())
        self.assertIn('</h1><p class="page-status"', body)
        self.assertLess(body.index('data-page-status '), body.index('<div data-investigations'))
        self.assertEqual(body.count("<article "), 3)
        self.assertEqual(body.count(">Mark read</button>"), 1)
        self.assertEqual(body.count(page_frame.BUTTON_STATES), 1)
        for part in ('Find the cause &lt;now&gt;', '<h3>Answer</h3>', '<ol>', 'Waiting for an answer',
                     '<dt>source:</dt><dd>Alpha · Builder</dd>', '<dt>date:</dt><dd>2026-11-16</dd>',
                     '<dt>time:</dt><dd>08:05</dd>', f'<dt>source:</dt><dd>{ORPHAN}</dd>'):
            with self.subTest(part=part):
                self.assertIn(part, body)
        for value, label in (("not-read", "Not read"), ("answer ready", "Answer ready"), ("open", "Waiting"),
                             ("read", "Read"), ("all", "All")):
            self.assertIn(f'<option value="{value}">{label}</option>', body)
        self.assertLess(body.index(f'<option value="{RUNNER.id}"'), body.index(f'<option value="{UNIT.id}"'))
        self.assertIn(f'<option value="{UNIT.id}">Builder</option>', body)
        self.assertIn(f'<option value="{ORPHAN}">{ORPHAN}</option>', body)

    def test_waiting_card_asks_the_owner_on_its_list_item_or_studio_card(self) -> None:
        record = self.file(UNIT.id, "Find the cause", "2026-11-16T13:05:00+00:00")
        card = review_actions.studio_card_place(investigation.investigation_record_key(record))
        body = investigations_page.render(self.root / "reviews").decode()
        self.assertIn(f'<a href="{html.escape(card, quote=True)}" target="_top">Ask question</a>', body)
        filed = replace(record, list_destination=ListDestination(RUNNER.id, 595))
        self.assertEqual(investigations_page.ask_href(filed), console_paths.console_place_url(
            "studio", page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(RUNNER.id, 595)))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_investigations_loader(self) -> None:
        ready = self.file(UNIT.id, "Find the cause <now>", "2026-11-16T13:05:00+00:00")
        _ = investigation.answer(UNIT.id, ready.id, "The cause is known.\nThe repair is ready.")
        _ = self.file(RUNNER.id, "Find the next cause", "2026-11-16T14:00:00+00:00")
        read = self.file(ORPHAN, "Read answer", "2026-11-16T12:00:00+00:00")
        _ = investigation.answer(ORPHAN, read.id, "An answer.")
        _ = investigation.mark_read(ORPHAN, read.id)
        body = investigations_page.render(self.root / "reviews").decode()
        assert_status_states(self, body, 15)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mark_read_shows_only_a_failure(self) -> None:
        ready = self.file(UNIT.id, "Check the result", "2026-11-16T13:05:00+00:00")
        _ = investigation.answer(UNIT.id, ready.id, "The result is ready.")
        page = investigations_page.render(self.root / "reviews").decode()
        setup = '''<script>
let refused=true;
window.fetch=async(_path,options)=>{
 if(options?.method!=='POST') return new Promise(()=>{});
 return {ok:!refused,json:async()=>({reason:'The answer changed.'})};
};
</script>'''
        probe = '''<script>
(async()=>{
 const card=document.querySelector('article'),form=card.querySelector('form');
 const status=form.querySelector('[data-save-status]');
 const button=form.querySelector('button');
 const flush=()=>new Promise(resolve=>setTimeout(resolve,0));
 form.requestSubmit(button);
 await flush();
 const failure=card.dataset.state==='answer ready' && !card.hidden && !button.disabled &&
  !status.hidden && status.textContent==='Not saved: The answer changed.';
 refused=false;
 form.requestSubmit(button);
 await flush();
 const success=card.dataset.state==='read' && card.hidden && !form.isConnected &&
  status.hidden && !status.textContent && !document.querySelector('[data-empty]').hidden;
 const result=document.createElement('p');result.id='probe-result';
 result.textContent=failure && success ? 'PASS' : 'FAIL';document.body.append(result);
})();
</script>'''
        fixture = self.root / "mark-read.html"
        _ = fixture.write_text(page.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>'))
        with browser_socket_environment() as browser_env:
            result = subprocess.run(['google-chrome', '--headless', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
                '--user-data-dir=' + str(self.root / 'chrome'), '--virtual-time-budget=1000',
                '--dump-dom', fixture.as_uri()], capture_output=True, text=True, timeout=20, env=browser_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<p id="probe-result">PASS</p>', result.stdout)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        _ = write_config_fixture(self.root / "config" / "review_links.conf",
                                 "page_refresh_seconds=15\npage_request_timeout_seconds=5\n")
        for hour in range(10, 15):
            _ = self.file(UNIT.id, f"Find cause {hour}", f"2026-11-16T{hour}:00:00+00:00")
        ready = self.file(UNIT.id, "Find the ready cause", "2026-11-16T15:00:00+00:00")
        _ = investigation.answer(UNIT.id, ready.id, "The cause is known.")
        body = investigations_page.render(self.root / "reviews").decode()
        self.assertEqual(body.count(f'data-script-version="{investigations_page.SCRIPT_VERSION}"'), 1)
        newer = "(url,options)=>options?.cache==='no-store' ? Promise.resolve({ok:true,text:async()=>NEWER_PAGE}) : undefined"
        newer = newer.replace("NEWER_PAGE", json.dumps(body.replace(investigations_page.SCRIPT_VERSION, "newer-script"))
                              .replace("</", "<\\/"))
        # The page has no text field of its own, so the probe adds one, as on Accounts.
        place = ("location.hash='owner=&show=all';await new Promise(resolve=>setTimeout(resolve,50));"
                 + "document.querySelector('[data-cards]').before(document.createElement('textarea'));"
                 + "scrollTo({top:120,behavior:'instant'});")
        placed = "document.querySelector('#investigation-show').value==='all'"
        draft = "type(document.querySelector('textarea'),'typed words');"
        with self.subTest(hold="a visible draft"):
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, start=draft,
                end="type(document.querySelector('textarea'),'');"), [[]])
        with self.subTest(hold="none, for a hidden draft"):
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, holds=False,
                start=draft + "document.querySelector('textarea').hidden=true;"), [[]])
        with self.subTest(hold="a Mark read save that never answers"):
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, saves=True,
                start="document.querySelector('[data-read-form]').requestSubmit();"), [[]])

    def test_order_uses_answer_time_then_filed_time_then_read_time(self) -> None:
        items: list[investigation.Investigation] = []
        for title, filed, answered, read in (
                ("Open new", "2026-11-16T13:00:00+00:00", "", ""),
                ("Open old", "2026-11-16T12:00:00+00:00", "", ""),
                ("Ready old", "2026-11-16T11:00:00+00:00", "2026-11-16T14:00:00+00:00", ""),
                ("Ready new", "2026-11-16T10:00:00+00:00", "2026-11-16T15:00:00+00:00", ""),
                ("Read old", "2026-11-16T09:00:00+00:00", "2026-11-16T14:00:00+00:00", "2026-11-16T16:00:00+00:00"),
                ("Read new", "2026-11-16T08:00:00+00:00", "2026-11-16T14:00:00+00:00", "2026-11-16T17:00:00+00:00")):
            item = self.file(RUNNER.id, title, filed)
            if answered:
                with patch.object(investigation, "_now", return_value=answered):
                    item = investigation.answer(RUNNER.id, item.id, "Found it.")
            if read:
                with patch.object(investigation, "_now", return_value=read):
                    item = investigation.mark_read(RUNNER.id, item.id)
            items.append(item)
        expected = ["Ready new", "Ready old", "Open old", "Open new", "Read new", "Read old"]
        self.assertEqual([item.title for item in investigations_page.records()], expected)
        body = investigations_page.render(self.root / "reviews").decode()
        positions = [body.index(f'<h2>{title}</h2>') for title in expected]
        self.assertEqual(positions, sorted(positions))

    def test_signed_mark_read_refuses_bad_forms_and_accepts_a_repeat(self) -> None:
        root = self.root / "reviews"
        item = self.file(ORPHAN, "Orphan answer", "2026-11-16T12:00:00+00:00")
        fields = {"owner": ORPHAN, "id": item.id, "token": investigations_page.request_token(root, ORPHAN, item.id)}
        for body in (urlencode(fields), urlencode({**fields, "token": "bad"}), urlencode({**fields, "id": "I2"}),
                     urlencode({**fields, "extra": "bad"}), urlencode(fields) + '&id=I2'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                investigations_page.submit(root, body)
        _ = investigation.answer(ORPHAN, item.id, "Found it.")
        investigations_page.submit(root, urlencode(fields))
        investigations_page.submit(root, urlencode(fields))
        self.assertEqual(investigation.load(ORPHAN, item.id).state, investigation.InvestigationState.READ)

    def test_a_bad_time_does_not_stop_valid_cards_or_news(self) -> None:
        ready = self.file(UNIT.id, "Valid answer", "2026-11-16T12:00:00+00:00")
        ready = investigation.answer(UNIT.id, ready.id, "Found it.")
        bad = self.file(UNIT.id, "Invalid time", "2026-11-16T13:00:00+00:00")
        path = investigation.folder(UNIT.id) / f"{bad.id}.md"
        _ = path.write_text(path.read_text().replace(f'filed: {json.dumps(bad.filed)}', 'filed: "bad"'))
        root = self.root / "reviews"
        errors = io.StringIO()
        with redirect_stderr(errors):
            body = investigations_page.render(root).decode()
            news = investigations_page.waiting_investigations(console.NewsRequest(root))
        self.assertEqual(body.count("<article "), 1)
        self.assertIn("<h2>Valid answer</h2>", body)
        self.assertNotIn("<h2>Invalid time</h2>", body)
        self.assertEqual(news, frozenset({f"{UNIT.id}/{ready.id}/{ready.answered}"}))
        self.assertEqual(len(errors.getvalue().splitlines()), 2)
        for line in errors.getvalue().splitlines():
            self.assertTrue(line.startswith(f"investigation: {path}: {bad.id}: invalid investigation:"))


if __name__ == "__main__":
    _ = unittest.main()

"""Test refresh and recovery on the For you page."""
from __future__ import annotations

import json
import os
import re
import subprocess
import shutil
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from errno import EACCES, EAGAIN
from http.client import HTTPConnection, HTTPResponse
from pathlib import Path
from unittest.mock import patch
from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.production.question_test_support import legacy_question_store
from scripts.production import list_records
from scripts.agents.remote import local_machine
from scripts.for_you.action import ActionListItem, ActionStore, WordDecision
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import producer_map, record_store, refused_actions, staff, the_list, update_registration
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import (
    answer_sources, change_page, for_you, for_you_page, item_links, list_page, page_frame, review_submissions,
    send_hold, staff_names,
)
from scripts.review_links.for_you_rows import AWS_PRICE_CARD, RebuildRequest, Requesters
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER
from scripts.review_links.test_page_frame import window_probe_results
from scripts.statusline import rebuild_row


class ForYouPageTests(unittest.TestCase):
    def test_requester_chain_prefers_the_units_producer(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        unit_producer = staff.StaffRow(staff.StaffId("unit-producer"), "producer", "Unit producer",
                                      staff.StaffRoot(), current_session=staff.StaffId("unit-producer-session"))
        lead_producer = staff.StaffRow(staff.StaffId("lead-producer"), "producer", "Lead producer",
                                      staff.StaffRoot(), current_session=staff.StaffId("lead-producer-session"))
        lead = staff.StaffRow(staff.StaffId("lead"), "showrunner", "Release", staff.StaffRoot(),
                              current_session=staff.StaffId("lead-session"))
        unit = staff.StaffRow(staff.StaffId("unit"), "unit", "Console", staff.ReportsTo(lead.id),
                              current_session=staff.StaffId("unit-session"))
        members = staff.StaffSnapshot((unit, lead, unit_producer, lead_producer))
        _ = write_config_fixture(settings / "producer_map.conf",
                                 f"{unit.id}={unit_producer.id}\n{lead.id}={lead_producer.id}\n")
        with patch.dict(os.environ, {"CONF_DIR": str(settings)}):
            self.assertEqual([entry.id for entry in for_you.requester_chain(unit, members)],
                             [unit.id, lead.id, unit_producer.id])
            self.assertEqual([entry.id for entry in for_you.requester_chain(lead, members)],
                             [lead.id, lead_producer.id])

    def test_unavailable_colors_keep_cards_and_names(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        unit = staff.StaffRow(staff.StaffId("owner"), "unit", "Console & Studio", staff.StaffRoot(),
                              current_session=staff.StaffId("owner-session"))
        row = for_you.ForYouRow("action/fixture", "action", "Confirm the layout", "Go", "natedev", "",
                               unit.id, "The card is ready.", "", "", "open", "manual", "")
        other = replace(row, key="action/other", title="Check the new link")
        snapshot = for_you.ForYouSnapshot((row, other), (), members=staff.StaffSnapshot((unit,)))
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=snapshot),
              patch.object(producer_map, "read_rows", wraps=producer_map.read_rows) as read_rows,
              patch("scripts.accounts.account_colors.role_colors", side_effect=conf.Unusable("Cannot read colors."))):
            markup = for_you_page.render().decode()
        read_rows.assert_called_once_with()
        self.assertIn('data-count="2" data-count-confirmed', markup)
        self.assertIn("<h2>Check the new link</h2>", markup)
        self.assertIn("<h2>Confirm the layout</h2>", markup)
        self.assertIn("<dt>Unit</dt><dd>Console &amp; Studio</dd>", markup)
        self.assertIn('<p data-for-you-sources role="status" hidden>', markup)
        self.assertNotIn('Unavailable sources · staff colors.', markup)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_escape_restores_focus_to_the_refreshed_item_link_or_card(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        row = for_you.ForYouRow("action/fixture", "action", "Confirm the layout", "Go", "natedev", "",
                               "fixture", "The card is ready.", "", "", "open", "manual", "",
                               item=ActionListItem(2403))
        target = item_links.ItemLinkTarget("fixture", 2403, "Confirm the layout", closed=False)
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console") as read,
              patch("scripts.review_links.for_you_page._item_targets") as targets):
            read.return_value = for_you.ForYouSnapshot((row,), ())
            targets.return_value = {2403: target}
            initial = for_you_page.render()
            read.return_value = for_you.ForYouSnapshot((replace(row, reason="The card changed."),), ())
            with_link = for_you_page.render()
            targets.return_value = {}
            without_link = for_you_page.render()

        probe = br"""<script>
(async()=>{
 const errors=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const until=async(test,message)=>{
  const end=performance.now()+5000;
  while(!test()){
   check(performance.now()<end,message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 const findCard=()=>document.querySelector('[data-action="action/fixture"]');
 const dialog=document.getElementById('review-bug-dialog'), frame=dialog.querySelector('iframe');
 const realFetch=window.fetch.bind(window);
 let fresh=location.pathname;
 window.fetch=(url,options)=>realFetch(url===location.pathname ? fresh : url,options);
 try{
  for(const keepLink of [true,false]){
   const card=findCard(), link=card.querySelector('[data-review-item-link]');
   link.focus();
   link.click();
   await until(()=>dialog.open && frame.contentDocument?.querySelector('h1'),'The item dialog did not open.');
   fresh=keepLink ? '/with-link' : '/without-link';
   document.dispatchEvent(new Event('visibilitychange'));
   await until(()=>findCard()!==card,'The page did not replace the card.');
   check(dialog.open && !link.isConnected,'Refresh must keep the dialog open.');
   frame.contentDocument.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));
   const replacement=findCard();
   const target=keepLink ? replacement.querySelector('[data-review-item-link]') : replacement;
   await until(()=>!dialog.open && document.activeElement===target,'Escape did not restore focus.');
  }
 }catch(error){errors.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();
</script>"""
        page = initial.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({
            for_you_page.PAGE_PATH: page, "/with-link": with_link, "/without-link": without_link,
            page_frame.STUDIO_PAGE_PATH: b"<!doctype html><h1>Item 2403</h1>",
        }, for_you_page.PAGE_PATH, "firefox"), [[]])

    def test_refusal_cards_link_to_their_source(self) -> None:
        row = for_you.ForYouRow("question/fixture", "action", "How should the unit proceed?", "", "", "",
                               "fixture", "The permission check refused the action.", "", "", "open", "automatic", "")
        for key, href, label in (("question/fixture", "/console/studio.html#item=fixture%2FL1", "Open question"),
                                 ("list-go/fixture/L1/A1", "/console/list.html#item=L1", "Open Go ask")):
            with self.subTest(key=key):
                markup = for_you_page.card(replace(row, key=key, command=href, question_href=href))
                self.assertIn(f'class="for-you-card" data-action="{key}"', markup)
                self.assertIn(f'href="/console/studio.html#item=fixture%2FL1&amp;key=fixture%2FL1">{label}</a>', markup)
                self.assertIn('data-review-item-link="" aria-haspopup="dialog"', markup)
                self.assertNotIn('target=', markup)
                self.assertNotIn('/console/review.html', markup)
                self.assertNotIn("data-clear-id", markup)
                self.assertNotIn("data-for-you-clear", markup)
                self.assertNotIn("data-copy-code", markup)

    def test_refusal_cards_render_the_question_body(self) -> None:
        reason = ("The permission check refused this command.\n\n    mv draft.md archive/\n\n"
                  "The move needs approval.\n\nWhy the unit ran the command\n\n"
                  "The archive needs the draft.\n\nAnswers\n\n"
                  "- **Approve the move**. The draft moves to the archive.\n"
                  "- **Keep the draft**. The draft stays in its current folder.")
        row = for_you.ForYouRow("question/fixture", "action", "Build validation is stopped", "", "", "",
                               "fixture", reason, "", "", "open", "automatic", "")

        markup = for_you_page.card(row)

        self.assertIn('<pre><code>mv draft.md archive/</code></pre>', markup)
        self.assertIn('<h3>Why the unit ran the command</h3>', markup)
        self.assertIn('<h3>Answers</h3>', markup)
        self.assertIn('<ul><li><strong>Approve the move</strong>. The draft moves to the archive.</li>'
                      + '<li><strong>Keep the draft</strong>. The draft stays in its current folder.</li></ul>', markup)

    def test_refusal_cards_copy_a_command_in_a_long_fence(self) -> None:
        command = "cat > example.md <<'END'\n```\nAnswers\n<example> & text\n```\nEND"
        for length in (4, 6):
            with self.subTest(length=length):
                fence = "`" * length
                reason = (f"The permission check refused this command.\n\n{fence}sh\n{command}\n{fence}\n\n"
                          + "Why the unit ran the command\n\nThe example needs an update.\n\nAnswers\n\n"
                          + "- **Approve**. Write the example.\n- **Keep**. Leave the example as it is.")
                row = for_you.ForYouRow("question/fixture", "action", "Update the example", "", "", "",
                                       "fixture", reason, "", "", "open", "automatic", "")

                markup = for_you_page.card(row)

                self.assertIn(page_frame.copy_code_block(command), markup)
                self.assertEqual(markup.count("data-copy-code"), 1)
                self.assertEqual(markup.count("<h3>Answers</h3>"), 1)
                self.assertIn("<h3>Why the unit ran the command</h3>", markup)

    def test_refusal_does_not_open_a_block_at_an_inline_triple_backtick_span(self) -> None:
        reason = "```example``` remains in the text.\n\nAnswers\n\n```\nKeep the draft.\n```"
        row = for_you.ForYouRow("question/fixture", "action", "Check the example", "", "", "",
                               "fixture", reason, "", "", "open", "automatic", "")

        markup = for_you_page.card(row)

        self.assertIn("<h3>Answers</h3>", markup)
        self.assertIn(page_frame.copy_code_block("Keep the draft."), markup)
        self.assertEqual(markup.count('data-copy-code'), 1)

    def test_each_kind_shows_its_close_line_next_to_clear(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Restore GitHub access", "github-warmup", "mac", "",
                               "fixture", "GitHub access expired on the Mac.", "", "", "open", "manual", "")
        zone = ZoneInfo("America/New_York")
        auto = for_you_page.card(replace(row, created_at="2026-11-19T01:00:00+00:00",
                                        card_kind=for_you.GITHUB_ACCESS_CARD), zone=zone)
        store = ActionStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        word = store.add(title="Hana waits for your word", command="yes (type in the hana tab)",
                         machine="natedev", cwd="/fixture/repo", requested_by="fixture",
                         reason="The user must answer.", waits="Release", concerns="hana",
                         dedupe_key="hana-word-release")
        legacy = for_you_page.card(for_you.action_row(word, "fixture"), zone=zone)
        manual = for_you_page.card(replace(row, title="Release waits for your Go", command="Go", tab="Release"))
        for markup, message in ((auto, "Closes by itself when GitHub access works on the Mac."),
                                (legacy, "You clear this card when it is done."),
                                (manual, "You clear this card when it is done.")):
            self.assertIn(f"{message}</span><button", markup)
            self.assertIn("data-for-you-clear>Clear</button>", markup)
        self.assertIn("Type this in the Release tab.", manual)
        self.assertIn("<p>GitHub access expired on the Mac.</p>", manual)
        self.assertIn("Type in the hana tab.", legacy)
        self.assertIn('<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 20:00 EST</time>', auto)

    def test_requested_time_turns_gold_at_24_hours(self) -> None:
        row = for_you.ForYouRow("action/valid", "action", "Confirm the layout", "Go", "natedev", "",
                               "Alice", "The card is ready.", "", "2026-11-19T01:00:00+00:00", "open", "manual", "")
        zone = ZoneInfo("America/New_York")
        boundary = datetime.fromisoformat("2026-11-20T01:00:00+00:00").timestamp()
        with patch("time.time", return_value=boundary - 60):
            recent = for_you_page.card(row, zone=zone)
        with patch("time.time", return_value=boundary):
            old = for_you_page.card(row, zone=zone)
        with patch("time.time", return_value=boundary + 60):
            self.assertEqual(old, for_you_page.card(row, zone=zone))
        stamp = '<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 20:00 EST</time>'
        self.assertIn(f"<dt>Requested</dt><dd>{stamp}</dd>", recent)
        self.assertIn(f'<dt>Requested</dt><dd><span class="old-request">{stamp}</span></dd>', old)

    def test_invalid_request_time_keeps_both_cards_on_the_page(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf")
        _ = write_config_fixture(settings / "console.conf")
        _ = write_config_fixture(settings / "user_zone.conf", "zone=America/New_York\n")
        valid = for_you.ForYouRow("action/valid", "action", "Confirm the layout", "Go", "natedev", "",
                                 "Alice", "The card is ready.", "", "2026-11-19T01:00:00+00:00", "open", "manual", "")
        for key, created_at in (
            ("action/bad", "invalid"),
            ("question/bad", "2026-02-30T09:00"),
            ("action/bad", "9999-12-31T23:59:59-23:59"),
        ):
            with self.subTest(key=key, created_at=created_at):
                bad = replace(valid, key=key, title="Check the report", created_at=created_at)
                snapshot = for_you.ForYouSnapshot((bad, valid), ())
                with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": ""}),
                      patch.object(for_you, "read_for_console", return_value=snapshot)):
                    markup = for_you_page.render().decode()

                self.assertEqual(markup.count('class="for-you-card"'), 2)
                self.assertIn("Check the report", markup)
                self.assertIn("Confirm the layout", markup)
                self.assertEqual(markup.count("<dt>Requested</dt><dd>Not recorded</dd>"), 1)
                self.assertIn('<time datetime="2026-11-19T01:00:00+00:00">Nov 18, 2026, 20:00 EST</time>', markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_word_card_shows_the_decision_and_only_the_words_to_type(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        row = for_you.ForYouRow("action/fixture", "action", "The image <fix> needs your go",
                               "go: finish <image> & run the checks", "natedev", "/fixture/repo",
                               "fixture", "This old reason must stay hidden.", "", "", "open", "manual", "",
                               decision=WordDecision("The team can replace <image>.",
                                                     "The team runs the checks & publishes the image.",
                                                     "The <image> change waits."),
                               tab="fusion & images")
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((row,), ()))):
            page = for_you_page.render()

        probe = br"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 try{
  frameElement.style.width='1440px';
  document.documentElement.dataset.theme='dark';
  await new Promise(resolve=>requestAnimationFrame(resolve));
  check(innerWidth===1440,'The card uses a 1440px viewport.');
  const card=document.querySelector('article[data-action="action/fixture"]');
  const [left,right]=card.children;
  const words=left.innerText.replace(/\s+/g,' ').trim();
  check(words==='The image <fix> needs your go You approve: The team can replace <image>. '+
        'After you say go: The team runs the checks & publishes the image. '+
        'If you do nothing: The <image> change waits. You clear this card when it is done. Clear',
        'The card shows the title, three decision lines, and Clear in order.');
  check(!card.innerText.includes('This old reason must stay hidden.'),'The old reason is absent.');
  const direction=right.firstElementChild;
  const command=right.querySelector('code');
  check(direction.innerText==='Type this in the fusion & images tab.','The direction names the tab.');
  check(command.innerText==='go: finish <image> & run the checks','The box contains only the command.');
  check(direction.getBoundingClientRect().bottom<=command.getBoundingClientRect().top,
        'The direction is above the command.');
  check(left.getBoundingClientRect().right<=right.getBoundingClientRect().left,'The card has two columns.');
  check([card,left,right,command.closest('pre')].every(element=>element.scrollWidth<=element.clientWidth),
        'The card and command fit the page.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: page},
                                             for_you_page.PAGE_PATH, "chrome"), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_all_cards_have_one_width_and_one_inner_space(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        answers = (update_registration.RefusalAnswer("Allow", "The worker runs the command."),
                   update_registration.RefusalAnswer("Refuse", "The worker stops this step."))
        refusal = update_registration.RefusalCard("The worker runs the tests.", "The check refused the command.", "Bash",
                                                  "cargo test", 0, answers)
        rows = (for_you.ForYouRow("question/fixture/L7.md", "action", "Allow the tests?", "", "", "", "fixture",
                                  "Allow the tests?", "", "", "open", "automatic", "", refusal=refusal),
                for_you.ForYouRow("action/fixture", "action", "Restore access", "github-warmup", "natedev", "",
                                  "fixture", "The login requires the user.", "", "", "open", "manual", ""))
        source = for_you.UnavailableSource("Studio: List item L7 could not be read: no exchange id", "", partial=True)
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(refused_actions, "retry_minutes", return_value=1),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot(rows, (source,)))):
            page = for_you_page.render()
        probe = br"""<script>
(async()=>{
 const failures=[];
 try{
  frameElement.style.width='1440px';
  await new Promise(resolve=>requestAnimationFrame(resolve));
  const cards=[...document.querySelectorAll('article[data-action]')];
  const column=document.querySelector('[data-for-you-cards]').getBoundingClientRect();
  if(cards.length!==2) failures.push('The page shows '+cards.length+' cards.');
  for(const card of cards){
   const box=card.getBoundingClientRect();
   if(box.left!==column.left||box.width!==column.width) failures.push('The card does not fill the page column.');
   if(getComputedStyle(card).padding!=='24px') failures.push('The card has a different inner space.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: page},
                                             for_you_page.PAGE_PATH, "chrome"), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_recovered_frame_uses_the_configured_status_age_limit(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), ()))):
            recovered = for_you_page.render()

        setup = br"""<script>
const realFetch=window.fetch.bind(window);
let cut=false;
window.fetch=(url,options)=>realFetch(url===location.pathname ? (cut ? '/cut' : '/fresh') : url,options);
const realNow=Date.now.bind(Date),realInterval=window.setInterval.bind(window);
let elapsed=0,tick;
Date.now=()=>realNow()+elapsed;
window.setInterval=(fn,delay)=>delay===1000 ? (tick=fn,0) : realInterval(fn,delay);
</script>"""
        probe = br"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const status=document.querySelector('[data-page-status]');
 try{
  check(status.dataset.state==='Failed','The frame starts with a read failure.');
  document.querySelector('[data-for-you-retry]').click();
  const end=performance.now()+5000;
  while(status.dataset.state!=='Live'){
   check(performance.now()<end,'The frame did not recover.');
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
  elapsed=46000;
  tick();
  check(status.dataset.state==='Live','The recovered frame must still be Live at 46 seconds.');
  elapsed=121000;
  tick();
  check(status.dataset.state==='Late','The recovered frame must be Late after 120 seconds.');
  const cards=document.querySelector('[data-for-you-cards]');
  cut=true;
  document.querySelector('[data-for-you-retry]').click();
  const cutEnd=performance.now()+5000;
  while(status.dataset.state!=='Failed'){
   check(performance.now()<cutEnd,'The frame accepted a cut response.');
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
  check(cards.isConnected && !cards.querySelector('[data-test-cut]'),'The frame keeps its cards after a cut response.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        failed = for_you_page.unavailable().replace(b"</head>", setup + b"</head>", 1)
        failed = failed.replace(b"</body>", probe + b"</body>", 1)
        cut = recovered.replace(b'<div data-for-you-cards', b'<div data-for-you-cards data-test-cut', 1)[:-1]
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: failed, "/fresh": recovered, "/cut": cut},
                                              for_you_page.PAGE_PATH, "chrome"), [[]])


class ForYouStudioTests(ListPageFixture):
    def file_familyplan_refusal(self) -> update_registration.QuestionRecord:
        production = self.root / "production.md"
        _ = subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.root)], check=True)
        _ = production.write_text("# Familyplan\n\n## Production Context\n- **Merge branch:** main\n")
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), production))
        unit = staff.StaffRow(staff.StaffId(fixture_runtime_id("familyplan-unit")), "unit", "familyplan",
                              staff.ReportsTo(owner.id), current_session=staff.StaffId(fixture_runtime_id("familyplan-session")),
                              unit_type=staff.UnitDetails("direct"))
        members = tuple(owner if row.id == owner.id else row for row in staff.snapshot().rows) + (unit,)
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in members]}))
        draft = update_registration.RefusalQuestion(
            f"{unit.id}/{unit.current_session}/held-merges", "The unit tried to release the merge hold.",
            "python3 - <<'PY'\n\nWhy the unit ran the command\n\nPY",
            "The permission check blocked the request to release the hold.",
            "The queued merges wait for the hold.",
            (update_registration.RefusalAnswer("Release the hold", "The queued merges can continue."),
             update_registration.RefusalAnswer("Keep the hold", "The queued merges stay paused.")),
            "Release the merge hold?", tool="Bash")
        return update_registration.file_refusal_question(unit, NOW, draft)

    def test_sender_and_item_on_each_card(self) -> None:
        unit = replace(OTHER, kind="unit", name="Workshop", parent=staff.ReportsTo(OWNER.id))
        names = staff_names.StaffNames(staff.StaffSnapshot((unit, OWNER, MORTY)), read_colors=False)
        _ = write_config_fixture(conf.path("producer_map"), f"{OWNER.id}={MORTY.id}\n")
        requesters = Requesters(names.members)
        item = self.add("Check the report", number=3184)
        href = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(MORTY.id, item.number, only_item=True)
        question = for_you.ForYouRow("question/fixture/L3184.md", "action", "Check the report?", "", "", "",
                                     unit.name, "Check the totals.", "", "", "open", "automatic", "", question_href=href)
        refusal = update_registration.RefusalCard("Check the report.", "Permission denied.", "Bash", "cat report", 0, ())
        action = replace(question, key="action/check", question_href="", item=ActionListItem(item.number))
        target = item_links.ItemLinkTarget(MORTY.id, item.number, item.title, closed=False)
        ask = list_records.Ask("A1", list_records.AskKind.GO, "Check the report", "Check totals.", unit.id, False, NOW)
        go = list_page.GoCard(list_page.ListRecord(MORTY.id, item), ask, False)
        for kind, row in (
            ("manual", action),
            ("GitHub", replace(action, card_kind=for_you.GITHUB_ACCESS_CARD)),
            ("word", replace(action, tab="Release", command="Go")),
            ("legacy", question),
            ("pending", replace(question, question_href="", refusal=refusal)),
            ("refusal", replace(question, refusal=refusal)),
            ("Go", list_page.go_request_row(go, requesters)),
        ):
            with self.subTest(kind=kind):
                card = for_you_page.card(row, names=names, requesters=requesters, targets={3184: target})
                for role, member in (("Unit", unit), ("Showrunner", OWNER), ("Producer", MORTY)):
                    self.assertIn(f"<dt>{role}</dt><dd>{member.name}</dd>", card)
                self.assertEqual(card.count("<dt>Item</dt>"), 1)
                self.assertEqual(card.count('class="for-you-requesters"'), 1)
                self.assertIn(">#3184</a>", card)
                self.assertIn(href.replace("&", "&amp;"), card)
        with self.subTest(kind="AWS"):
            service = replace(action, card_kind=AWS_PRICE_CARD, requested_by="price-service")
            self.assertIn("<dt>Requester</dt><dd>price-service</dd>", for_you_page.card(service, names=names))
        with self.subTest(kind="rebuild"):
            request = RebuildRequest("mac", "", unit.name, "", "", "", unit.id)
            other = replace(request, requested_by=MORTY.name, requester_reference=MORTY.id)
            rebuild = for_you.ForYouRow("rebuild/mac", "rebuild", "Rebuild", "rebuild", "mac", "", "", "", "",
                                       "", "open", "automatic", "", requests=(request, request, other))
            comparison = replace(rebuild, requests=())
            self.assertIn("<dt>Requester</dt><dd>Found by the system check</dd>", for_you_page.card(comparison))
            card = for_you_page.card(rebuild, names=names, requesters=requesters)
            self.assertEqual(card.count("<dt>Unit</dt><dd>Workshop</dd>"), 1)
            self.assertIn(f"<dt>Showrunner</dt><dd>{OWNER.name}</dd>", card)
            self.assertEqual(card.count(f"<dt>Producer</dt><dd>{MORTY.name}</dd>"), 2)
        with self.subTest(kind="Studio Go"):
            markup = list_page.go_box([go], "fixture", names, NOW)
            self.assertIn(f"Producer {MORTY.name}", markup)
            self.assertIn("Item 3184", markup)

    def test_filed_refusal_shows_plain_sentences_and_keeps_the_command_in_a_closed_detail(self) -> None:
        record = self.file_familyplan_refusal()
        saved = update_registration.read_question_record(record.path, record.owner).item.get("question", "")
        self.assertIn("python3 - <<'PY'", saved)
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(review_submissions, "move_reply_proofs"),
              self.studio_review_server() as origin,
              closing(HTTPConnection(urlsplit(origin).netloc, timeout=15)) as connection):
            connection.request("GET", for_you_page.PAGE_PATH)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            markup = response.read().decode()

        self.assertIn("<h2>Release the merge hold?</h2>", markup)
        self.assertIn("<p>The queued merges wait for the hold. The unit tried to release the merge hold.</p>", markup)
        self.assertIn(">Release the hold</button><p>The queued merges can continue.</p>", markup)
        self.assertIn(">Keep the hold</button><p>The queued merges stay paused.</p>", markup)
        start = markup.index('<details class="refusal-command"><summary>Refused command</summary>')
        end = markup.index("</details>", start) + len("</details>")
        detail, outside = markup[start:end], markup[:start] + markup[end:]
        self.assertNotIn('<details class="refusal-command" open', markup)
        self.assertIn("python3 -", detail)
        self.assertIn("Why the unit ran the command", detail)
        self.assertIn('<div class="refusal-tool">Bash</div>', detail)
        # The raw permission check reason is not card content.
        self.assertIn("The permission check blocked the request to release the hold.", detail)
        self.assertNotIn("The permission check blocked", outside)
        self.assertNotIn("python3 -", outside)
        self.assertNotIn("Why the unit ran the command", outside)

    def test_clear_accepts_the_card_with_an_unknown_creation_time(self) -> None:
        store = ActionStore(self.root / "actions")
        action = store.add(title="Check the report", command="Go", machine="natedev", cwd="/fixture",
                           requested_by=OWNER.id, reason="Only you can give the Go.",
                           waits="Release", concerns="console", dedupe_key="report")
        path = store.folder / f"{action.key.removeprefix('action/')}.json"
        _ = path.write_text(json.dumps({**action.record_fields(), "created_at": None}), encoding="utf-8")
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(store.folder),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              self.studio_review_server() as origin,
              closing(HTTPConnection(urlsplit(origin).netloc, timeout=15)) as connection):
            connection.request("GET", for_you_page.PAGE_PATH)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            markup = response.read().decode()
            self.assertIn("<dt>Requested</dt><dd>Not recorded</dd>", markup)
            token = re.search(r'data-clear-token="([^"]+)"', markup)
            card = re.search(r'data-clear-id="(action/[^"]+)"', markup)
            assert token is not None and card is not None
            fields = {"token": token[1], "card": card[1]}
            headers = {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"}
            for _ in range(2):
                connection.request("POST", for_you_page.CLEAR_PATH, urlencode(fields), headers)
                response = connection.getresponse()
                self.assertEqual(response.status, 200, response.read())
            connection.request("GET", for_you_page.PAGE_PATH)
            self.assertNotIn("Check the report", connection.getresponse().read().decode())
        saved = store.get(action.key)
        self.assertEqual((saved.status, saved.created_at, saved.evidence), ("done", "", "Cleared in For you."))

    def refusal_card_fixture(self, *, filed: bool) -> update_registration.QuestionRecord:
        folder = record_store.default_question_folder(OWNER.id)
        record = update_registration.QuestionRecord(folder / f"question-{OWNER.id}-refusal-{uuid4().hex}.md",
            OWNER.id, OWNER.id, update_registration.OutstandingItem(
                since=NOW.astimezone(user_zone()).strftime("%Y-%m-%dT%H:%M"),
                text="Confirm the file move", asked_by=OWNER.id,
                question="The permission check refused the move.\n\n    mv draft.md archive/\n\n"
                         + "The archive needs the draft. May the unit move it?", permission_refusals=["fixture"]), "open")
        update_registration.write_question_record(record)
        if filed:
            answer_sources.file_saved_question(record, staff.snapshot(), required=True)
        return record

    def test_close_item_saves_the_refusal_and_its_studio_item_once(self) -> None:
        for filed in (False, True):
            with self.subTest(filed=filed):
                record = self.refusal_card_fixture(filed=filed)
                with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                              "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
                      patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
                      self.studio_review_server() as origin,
                      closing(HTTPConnection(urlsplit(origin).netloc, timeout=15)) as connection):
                    connection.request("GET", for_you_page.PAGE_PATH)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    markup = response.read().decode()
                    token = re.search(r'data-clear-token="([^"]+)"', markup)
                    card = re.search(r'data-clear-id="(close-refusal/[^"]+)"', markup)
                    self.assertIn("data-for-you-close>Close item</button>", markup)
                    self.assertNotIn("Until delivered", markup)
                    assert token is not None and card is not None
                    fields = {"token": token[1], "card": card[1]}
                    headers = {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"}
                    for _ in range(2):
                        connection.request("POST", for_you_page.CLEAR_PATH, urlencode(fields), headers)
                        response = connection.getresponse()
                        body = response.read()
                        self.assertEqual(response.status, 200, body)
                    connection.request("GET", for_you_page.PAGE_PATH)
                    self.assertNotIn(card[1], connection.getresponse().read().decode())
                closed = update_registration.read_question_record(record.path, record.owner)
                self.assertEqual(closed.status, "closed")
                self.assertEqual(closed.item.get("review_log", "").count("Closed in Studio."), 1)
                route = the_list.exchange_reservation(update_registration.staff_question_source_key(record))
                if filed:
                    assert isinstance(route, the_list.ExchangeDestination)
                    row = list_records.load(route.destination.keeper, f"L{route.destination.number}")
                    self.assertIs(row.state, list_records.ItemState.CLOSED)
                    self.assertEqual(row.closing_words, "Closed in For you.")

    def refusal_draft(self) -> tuple[staff.StaffRow, update_registration.RefusalQuestion]:
        production = self.root / "production.md"
        _ = subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.root)], check=True)
        _ = production.write_text("# Build validation\n\n## Production Context\n- **Merge branch:** main\n")
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), production))
        unit = staff.StaffRow(staff.StaffId(fixture_runtime_id("overlay-unit")), "unit", "Build validation",
                              staff.ReportsTo(owner.id), current_session=staff.StaffId(fixture_runtime_id("overlay-session")),
                              unit_type=staff.UnitDetails("direct"))
        members = staff.StaffSnapshot(tuple(owner if row.id == owner.id else row for row in staff.snapshot().rows) + (unit,))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in members.rows]}))
        return unit, update_registration.RefusalQuestion(
            f"{unit.id}/{unit.current_session}/refusal", "The unit tried to move it.", "mv old new",
            "The permission check refused the command.", "The archive needs the file.",
            (update_registration.RefusalAnswer("Move it", "The archive gets the file."),
             update_registration.RefusalAnswer("Keep it", "The file stays here.")), "Move the file?")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the delivery status test.")
    def test_sending_answer_loads_from_the_server_before_delivery_finishes(self) -> None:
        unit, draft = self.refusal_draft()
        question = update_registration.file_refusal_question(unit, NOW, draft)
        started, release = threading.Event(), threading.Event()

        def send(*_args: object, **_kwargs: object) -> str:
            started.set()
            if not release.wait(8):
                raise AssertionError("The browser waited for delivery.")
            return "sent"

        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", side_effect=send),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            try:
                with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                    browser.wait_for_load(url)
                    probe = r"""
const done=arguments[0], fetchPage=window.fetch.bind(window);
const timer=setTimeout(()=>done(null),3000);
window.fetch=async(url,options)=>{
 const response=await fetchPage(url,options);
 if(options?.method==='POST'){
  clearTimeout(timer);done((await response.clone().json()).words_saved);
 }
 return response;
};
document.querySelector('[data-refusal-answer="Keep it"]').click();
"""
                    result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                    {"args": [], "script": probe}))
                    self.assertIs(result["value"], True)
                    self.assertTrue(started.wait(2))
                    self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, "closed")
                    with cast(HTTPResponse, urlopen(url, timeout=2)) as response:
                        page = response.read()
                    self.assertIn(b'data-refusal-status role="status">Sending answer.</p>', page)
                    self.assertIn(b'data-refusal-answer="Keep it" disabled', page)
                    self.assertIn(b'data-count="1"', page)
            finally:
                release.set()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the answer test.")
    def test_answer_hides_the_card_at_the_press_and_a_failure_shows_it_again(self) -> None:
        unit, draft = self.refusal_draft()
        _ = update_registration.file_refusal_question(unit, NOW, draft)
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=60\n")
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                probe = r"""
const done=arguments[0], cards=document.querySelector('[data-for-you-cards]');
const card=cards.querySelector('.for-you-refusal'), fetchPage=window.fetch.bind(window);
let release;
const answer=new Promise(resolve=>release=resolve);
window.fetch=async(url,options)=>{
 if(typeof url==='string' && url.includes('view=studio-inline')){
  await answer;
  return new Response('',{status:404});
 }
 return fetchPage(url,options);
};
const choice=card.querySelector('[data-refusal-answer="Keep it"]');
choice.focus();
choice.click();
const press={hidden:card.hidden,hiddenCount:cards.dataset.hiddenCount};
const timer=setTimeout(finish,5000);
const observer=new MutationObserver(()=>{if(!card.hidden) finish();});
observer.observe(card,{attributeFilter:['hidden']});
release();
function finish(){
 clearTimeout(timer);observer.disconnect();
 const status=card.querySelector('[data-refusal-status]');
 done({press,hidden:card.hidden,status:status.hidden ? null : status.textContent,
  enabled:!choice.disabled,title:card.querySelector('h2').textContent,hiddenCount:cards.dataset.hiddenCount});
}
"""
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                {"args": [], "script": probe}))
                self.assertEqual(result["value"], {
                    "press": {"hidden": True, "hiddenCount": "1"}, "hidden": False,
                    "status": "This question is no longer available.", "enabled": True,
                    "title": "Move the file?", "hiddenCount": "0",
                })

    def watch_answer_delivery(self) -> threading.Event:
        delivered = threading.Event()
        deliver = change_page.deliver_with_outcome

        def deliver_answer(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                           status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
            outcome = deliver(delivery, status)
            if isinstance(outcome, change_page.DeliveryConfirmed):
                delivered.set()
            return outcome

        _ = self.enterContext(patch.object(change_page, "deliver_with_outcome", deliver_answer))
        return delivered

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the delivery status test.")
    def test_answer_with_undo_shows_confirmed_delivery(self) -> None:
        unit, draft = self.refusal_draft()
        _ = update_registration.file_refusal_question(unit, NOW, draft)
        # Keep the automatic refresh outside the probe.
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\npage_refresh_seconds=60\n")
        delivered = self.watch_answer_delivery()
        read_hold = send_hold.Holds.result

        def read_completed_hold(holds: send_hold.Holds, hold_id: str, *,
                                wait: float) -> send_hold.HeldResponse | send_hold.HoldState:
            result = read_hold(holds, hold_id, wait=wait)
            if isinstance(result, send_hold.HeldResponse) and result.status == 200:
                # Start the refresh after the delivery completes.
                self.assertTrue(delivered.wait(5), "The answer delivery did not complete.")
            return result

        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", return_value="sent") as send,
              patch.object(send_hold.Holds, "result", read_completed_hold),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                probe = r"""
const done=arguments[0], cards=document.querySelector('[data-for-you-cards]');
const currentCard=()=>cards.querySelector('.for-you-refusal');
const status=document.querySelector('[data-for-you-answer-sent]');
const fetchPage=window.fetch.bind(window);
const partialToken='fixture-partial-read';
let held=false,partial=false,kept=false,wordsSaved=false,cardBeforePartial;
window.fetch=async(url,options)=>{
 const response=await fetchPage(url,options);
 if(options?.method==='POST' && response.headers.get('X-Send-Hold')==='held') held=true;
 if(typeof url==='string' && url.startsWith('/send-hold/') && response.ok &&
    response.headers.get('X-Send-Hold')!=='pending'){
  wordsSaved=(await response.clone().json()).words_saved===true;
 }
 if(wordsSaved && !partial && url===location.pathname && response.ok){
  const page=await response.clone().text();
  const card=currentCard();
  if(!partial && card?.hasAttribute('data-refusal-delivery') &&
     page.includes(' data-refusal-read-complete') && !page.includes('class="for-you-refusal"')){
   cardBeforePartial=card;
   return new Response(page.replace(' data-refusal-read-complete','')
    .replace(/data-clear-token="[^"]*"/,'data-clear-token="'+partialToken+'"'));
  }
 }
 return response;
};
const observer=new MutationObserver(()=>{
 // The page copies the token after it applies the partial response.
 if(!partial && cards.dataset.clearToken===partialToken){
  partial=true;
  kept=currentCard()===cardBeforePartial && status.hidden;
  document.dispatchEvent(new Event('visibilitychange'));
 }
 if(!status.hidden) finish();
});
const timer=setTimeout(finish,19000);
function finish(){
 clearTimeout(timer);observer.disconnect();
 done({held,partial,kept,wordsSaved,removed:!currentCard(),status:status.hidden ? null : status.textContent});
}
observer.observe(cards,{attributeFilter:['data-clear-token']});
observer.observe(status,{attributeFilter:['hidden']});
currentCard().querySelector('[data-refusal-answer="Keep it"]').click();
"""
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                {"args": [], "script": probe}))
                self.assertEqual(result["value"], {
                    "held": True, "partial": True, "kept": True, "wordsSaved": True, "removed": True,
                    "status": "Answer sent.",
                })
        send.assert_called_once()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the delivery status test.")
    def test_saved_answer_warning_stays_visible_until_delivery_retry_succeeds(self) -> None:
        unit, draft = self.refusal_draft()
        question = update_registration.file_refusal_question(unit, NOW, draft)
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=5\n")
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")) as send,
              patch.object(change_page, "defer_studio_review", wraps=change_page.defer_studio_review) as defer,
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                probe = r"""
const send=arguments[0],done=arguments[1],cards=document.querySelector('[data-for-you-cards]');
const snapshot=()=>{
 const card=cards.querySelector('[data-action^="question/"]');
 return {status:card?.querySelector('[data-refusal-status]')?.textContent,
  disabled:card?.querySelector('[data-refusal-answer="Keep it"]').disabled,count:cards.dataset.count};
};
const timer=setTimeout(finish,10000);
const observer=new MutationObserver(check);
function check(){if(snapshot().status?.includes('Delivery failed:')) finish();}
function finish(){clearTimeout(timer);observer.disconnect();done(snapshot());}
observer.observe(cards,{attributes:true,childList:true,subtree:true});
if(send) cards.querySelector('[data-refusal-answer="Keep it"]').click();
check();
"""
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                {"args": [True], "script": probe}))
                self.assertEqual(result["value"], {
                    "status": "Answer saved. Delivery failed: The owner is offline.",
                    "disabled": True, "count": "1",
                })
                _ = browser.command("WebDriver:Navigate", {"url": url})
                browser.wait_for_load(url)
                reloaded = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                  {"args": [False], "script": probe}))
                self.assertEqual(reloaded["value"], result["value"])
                send.side_effect = None
                send.return_value = "sent"
                change_page.recover_deferred_studio_notices(cast(change_page.DeliveryStatus, defer.call_args.args[0]))
                after_retry = r"""
const done=arguments[0], cards=document.querySelector('[data-for-you-cards]');
const removed=()=>!cards.querySelector('[data-action^="question/"]');
const observer=new MutationObserver(()=>{if(removed()) finish();});
const timer=setTimeout(finish,5000);
function finish(){clearTimeout(timer);observer.disconnect();done(removed());}
observer.observe(cards,{childList:true,subtree:true});
document.dispatchEvent(new Event('visibilitychange'));
"""
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                {"args": [], "script": after_retry}))
                self.assertIs(result["value"], True)
        closed = update_registration.read_question_record(question.path, question.owner)
        self.assertEqual(closed.status, "closed")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the Studio fault test.")
    @legacy_question_store()
    def test_studio_filing_fault_shows_the_latest_reason_until_retry(self) -> None:
        unit, draft = self.refusal_draft()
        notifier = self.root / "notifier/refused-actions"
        notifier.mkdir(parents=True)
        _ = (notifier / "state").write_text("ENABLED=1\n")
        _ = (notifier / "conf").write_text("EVERY=1\n")
        path = self.root / "private-list.md"
        locked = BlockingIOError(EAGAIN, "The lock is busy", str(self.root / "question-numbers.lock"))
        permission = PermissionError(EACCES, "Permission denied", str(path))
        unreadable = list_records.IncompleteListScan(str(permission))
        unreadable.__cause__ = permission
        for error, reason in ((locked, "Another process holds a lock."),
                              (unreadable, "The List file could not be read.")):
            with (patch.object(list_records, "scan_list_records", side_effect=error),
                  self.assertRaises(OSError) as raised):
                _ = update_registration.file_refusal_question(unit, NOW, draft)
            self.assertIs(raised.exception, error)
            saved, = update_registration.question_records_for_owner(OWNER.id, strict=True)
            self.assertEqual(saved.item.get("studio_filing_error"), reason)
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs"),
                                      "NOTIFIER_STATE_DIR": str(notifier.parent)}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(refused_actions, "retry_minutes", return_value=1),
              patch.object(review_submissions, "move_reply_proofs"),
              self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            probe = r"""
const card=document.querySelector('[data-action^="question/"]');
return {
 fault:card.querySelector('[role="status"]')?.textContent ?? '',
 links:[...card.querySelectorAll('a')].map(link=>[link.textContent,new URL(link.href).pathname]),
};
"""
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                self.assertEqual(browser.script(probe, []), {
                    "fault": ("Studio could not add this question. The List file could not be read. "
                              "It is tried again each minute."),
                    "links": [],
                })
                question = update_registration.file_refusal_question(unit, NOW, draft)
                self.assertNotIn("studio_filing_error", question.item)
                _ = browser.command("WebDriver:Navigate", {"url": url})
                browser.wait_for_load(url)
                self.assertEqual(browser.script(probe, []), {
                    "fault": "", "links": [["Ask question", page_frame.STUDIO_PAGE_PATH],
                                           ["Later", page_frame.STUDIO_PAGE_PATH],
                                           ["#1", page_frame.STUDIO_PAGE_PATH]],
                })

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the Studio overlay test.")
    def test_escape_returns_from_the_studio_item_to_for_you(self) -> None:
        unit, draft = self.refusal_draft()
        question = update_registration.file_refusal_question(unit, NOW, draft)
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=5\n")
        snapshot = for_you.read(self.root / "config/statusline.conf", include_running_revision=False)
        row, = [row for row in snapshot.open_rows if row.is_question_card]
        self.assertTrue(row.question_href)
        delivered = self.watch_answer_delivery()
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", return_value="sent"),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + for_you_page.PAGE_PATH
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)

                def run(script: str) -> object:
                    response = cast(dict[str, object], browser.command(
                        "WebDriver:ExecuteAsyncScript", {"args": [], "script": script}))
                    return response["value"]

                opening = r"""
const done=arguments[0], link=document.querySelector('[data-review-item-link]');
const dialog=document.querySelector('#review-bug-dialog'), frame=dialog.querySelector('iframe');
const timer=setTimeout(()=>done({
 path:frame.contentWindow.location.href,text:frame.contentDocument.body?.innerText
}),10000);
function loaded(){
 const child=frame.contentDocument;
 if(new URL(child.URL).pathname !== new URL(link.href).pathname) return;
 const observer=new MutationObserver(check);
 function check(){
  const form=child.querySelector('[data-studio-question-card] [data-review-form]');
  if(!form || !form.querySelector('[value="answer"]') || form.querySelector('[data-refusal-editor]')?.hidden!==false) return;
  clearTimeout(timer);observer.disconnect();frame.removeEventListener('load',loaded);
  done({open:dialog.open,path:frame.contentWindow.location.pathname,item:new URLSearchParams(
   new URL(frame.src).hash.slice(1)).get('item'),editor:!!form.querySelector('textarea')});
 }
 observer.observe(child.body,{subtree:true,childList:true,attributes:true});check();
}
frame.addEventListener('load',loaded);
link.focus();
link.click();
"""
                result = run(opening)
                expected = parse_qs(urlsplit(row.question_href).fragment)["item"][0]
                self.assertEqual(result, {"open": True, "path": page_frame.STUDIO_PAGE_PATH, "item": expected, "editor": True})
                escape = r"""
const done=arguments[0], dialog=document.querySelector('#review-bug-dialog');
const link=document.querySelector('[data-review-item-link]'), frame=dialog.querySelector('iframe');
const editor=frame.contentDocument.querySelector('[data-review-form] textarea');
let closed;
function unloaded(){
 if(!closed || frame.contentWindow.location.href!=='about:blank') return;
 frame.removeEventListener('load',unloaded);
 done(closed);
}
frame.addEventListener('load',unloaded);
dialog.addEventListener('close',()=>{
 closed={closed:!dialog.open,focus:document.activeElement===link,location:location.href};
 unloaded();
},{once:true});
editor.focus();
editor.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
"""
                result = run(escape)
                self.assertEqual(result, {"closed": True, "focus": True, "location": url})
                result = run(opening)
                self.assertEqual(result, {"open": True, "path": page_frame.STUDIO_PAGE_PATH, "item": expected, "editor": True})
                submit = r"""
const done=arguments[0], frame=document.querySelector('#review-bug-dialog iframe');
const form=frame.contentDocument.querySelector('[data-studio-question-card] [data-review-form]');
const fetchPage=frame.contentWindow.fetch.bind(frame.contentWindow);
const timer=setTimeout(()=>done(-1),10000);
frame.contentWindow.fetch=async(url,options)=>{
 const result=await fetchPage(url,options);
 if(options?.method==='POST' && new URL(url,frame.contentWindow.location.href).pathname==='/console/studio/card'){
  clearTimeout(timer);done(result.status);
 }
 return result;
};
form.querySelector('[data-refusal-answer="Keep it"]').click();
"""
                self.assertEqual(run(submit), 200)
                # The server can confirm the save before it delivers the answer.
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS), "The answer delivery did not complete.")
                removed = r"""
const done=arguments[0], cards=document.querySelector('[data-for-you-cards]');
const observer=new MutationObserver(check);
const timer=setTimeout(()=>{observer.disconnect();done(JSON.stringify({
 count:cards.dataset.count, actions:[...cards.querySelectorAll('[data-action]')].map(card=>card.dataset.action),
 requests:performance.getEntriesByType('resource').filter(entry=>entry.name.includes('/console/')).slice(-8)
  .map(entry=>({path:new URL(entry.name).pathname,status:entry.responseStatus,
   start:Math.round(entry.startTime),ms:Math.round(entry.duration)})),
 now:Math.round(performance.now())}));},10000);
function check(){
 if(cards.querySelector('[data-action^="question/"]') || cards.dataset.count!=='0') return;
 clearTimeout(timer);observer.disconnect();done(true);
}
observer.observe(cards,{childList:true,attributes:true});
document.dispatchEvent(new Event('visibilitychange'));
check();
"""
                result = run(removed)
                if result is not True:
                    self.fail(f"For You card stays: {result}")
        closed = update_registration.read_question_record(question.path, question.owner)
        self.assertEqual(closed.status, "closed")
        self.assertIn("Keep it", closed.item.get("review_log", ""))

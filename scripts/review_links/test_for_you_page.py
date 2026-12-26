"""Test refresh and recovery on the For you page."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import shutil
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta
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
from scripts.for_you.action import ActionListItem, ActionStore, NoActionListItem, WordDecision
from scripts.lib import conf
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import producer_map, record_store, refused_actions, staff, the_list, update_registration
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import (
    answer_sources, change_page, for_you, for_you_page, item_links, list_page, page_frame, review_submissions,
    send_hold, staff_names, unapplied_saves,
)
from scripts.review_links.for_you_rows import AWS_PRICE_CARD, RebuildRequest, Requesters, requester_chain
from scripts.review_links.browser_test_support import MarionetteFirefox
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER
from scripts.review_links.test_page_question import question_outcome
from scripts.statusline import rebuild_row


def wait_for_stop_rows(browser: MarionetteFirefox) -> None:
    """Wait until the Studio shows the rows that stop work now."""
    script = ("const done=arguments[0],end=performance.now()+10000;(function check(){"
              + "const row=document.querySelector('[data-stops-now] [data-action]');"
              + "if(row || performance.now()>end) done(Boolean(row));else setTimeout(check,25);})();")
    result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"args": [], "script": script}))
    assert result["value"] is True, "The Studio shows no row that stops work."


def chain_of(card: str) -> str:
    """Return the sender chain of a Needs me row."""
    found = re.search(r'<p class="stop-chain">(.*?)</p>', card)
    assert found is not None
    return found[1]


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
            self.assertEqual([entry.id for entry in requester_chain(unit, members)],
                             [unit.id, lead.id, unit_producer.id])
            self.assertEqual([entry.id for entry in requester_chain(lead, members)],
                             [lead.id, lead_producer.id])

    def test_unavailable_colors_keep_cards_and_names(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        unit = staff.StaffRow(staff.StaffId("owner"), "unit", "Console & Studio", staff.StaffRoot(),
                              current_session=staff.StaffId("owner-session"))
        row = for_you.ForYouRow("action/fixture", "action", "Confirm the layout", "Go", "natedev", "",
                               unit.id, "The card is ready.", "", "", "open", "manual")
        other = replace(row, key="action/other", title="Check the new link")
        snapshot = for_you.ForYouSnapshot((row, other), (), members=staff.StaffSnapshot((unit,)))
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=snapshot),
              patch.object(producer_map, "read_rows", wraps=producer_map.read_rows) as read_rows,
              patch("scripts.accounts.account_colors.role_colors", side_effect=conf.Unusable("Cannot read colors."))):
            markup = for_you_page.render().decode()
        read_rows.assert_called_once_with()
        self.assertIn('data-count="2"', markup)
        self.assertIn("<h2>Check the new link</h2>", markup)
        self.assertIn("<h2>Confirm the layout</h2>", markup)
        self.assertIn("Console &amp; Studio", markup)
        self.assertIn('<p data-for-you-sources hidden>', markup)
        self.assertNotIn('staff colors:', markup)

    def test_refusal_cards_link_to_their_source(self) -> None:
        row = for_you.ForYouRow("question/fixture", "action", "How should the unit proceed?", "", "", "",
                               "fixture", "The permission check refused the action.", "", "", "open", "automatic")
        for key, href, label in (("question/fixture", "/console/studio.html#item=fixture%2FL1", "Open question"),
                                 ("list-go/fixture/L1/A1", "/console/list.html#item=L1", "Open Go ask")):
            with self.subTest(key=key):
                markup = for_you_page.card(replace(row, key=key, command=href, question_href=href))
                self.assertIn(f'class="stop-row" data-action="{key}"', markup)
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
                               "fixture", reason, "", "", "open", "automatic")

        markup = for_you_page.card(row)

        before = markup.index("The permission check refused this command.")
        after = markup.index("The move needs approval.")
        controls = markup.index('<div class="stop-controls">')
        detail = markup.index('<details class="refusal-command"><summary>Refused command</summary>')
        self.assertLess(before, after)
        self.assertLess(after, markup.index('<h3>Answers</h3>'))
        self.assertLess(markup.index("The draft stays in its current folder."), controls)
        self.assertLess(controls, detail)
        self.assertIn('<pre><code>mv draft.md archive/</code></pre>', markup[detail:markup.index("</details>", detail)])
        self.assertIn('<h3>Why the unit ran the command</h3>', markup)
        self.assertIn('<h3>Answers</h3>', markup)
        self.assertIn('<ul><li><strong>Approve the move</strong>. The draft moves to the archive.</li>'
                      + '<li><strong>Keep the draft</strong>. The draft stays in its current folder.</li></ul>', markup)

    def test_question_card_shows_the_picture_of_its_words(self) -> None:
        for reason, words, picture in (("Image:", "", '<span class="saved-pictures">Picture</span>'),
                                       (f"Which side?\nImage: /old/pasted/{'0' * 20}.png", "Which side?", "Picture not found")):
            for key in ("question/fixture", "action/fixture"):
                with self.subTest(reason=reason, key=key):
                    markup = for_you_page.card(for_you.ForYouRow(key, "action", "Choose the side", "", "", "",
                                                                "fixture", reason, "", "", "open", "automatic"))
                    self.assertIn(picture, markup)
                    self.assertIn(words, markup)
                    self.assertNotIn("Image:", markup)
                    self.assertNotIn("/pasted/", markup)

    def test_refusal_cards_copy_a_command_in_a_long_fence(self) -> None:
        command = "cat > example.md <<'END'\n```\nAnswers\n<example> & text\n```\nEND"
        for length in (4, 6):
            with self.subTest(length=length):
                fence = "`" * length
                reason = (f"The permission check refused this command.\n\n{fence}sh\n{command}\n{fence}\n\n"
                          + "Why the unit ran the command\n\nThe example needs an update.\n\nAnswers\n\n"
                          + "- **Approve**. Write the example.\n- **Keep**. Leave the example as it is.")
                row = for_you.ForYouRow("question/fixture", "action", "Update the example", "", "", "",
                                       "fixture", reason, "", "", "open", "automatic")

                markup = for_you_page.card(row)

                self.assertIn(page_frame.copy_code_block(command), markup)
                self.assertEqual(markup.count("data-copy-code"), 1)
                self.assertEqual(markup.count("<h3>Answers</h3>"), 1)
                self.assertIn("<h3>Why the unit ran the command</h3>", markup)

    def test_refusal_does_not_open_a_block_at_an_inline_triple_backtick_span(self) -> None:
        reason = "```example``` remains in the text.\n\nAnswers\n\n```\nKeep the draft.\n```"
        row = for_you.ForYouRow("question/fixture", "action", "Check the example", "", "", "",
                               "fixture", reason, "", "", "open", "automatic")

        markup = for_you_page.card(row)

        self.assertIn("<h3>Answers</h3>", markup)
        self.assertIn(page_frame.copy_code_block("Keep the draft."), markup)
        self.assertEqual(markup.count('data-copy-code'), 1)

    def test_each_kind_shows_its_close_line_in_the_facts_after_clear(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Restore GitHub access", "github-warmup", "mac", "",
                               "fixture", "GitHub access expired on the Mac.", "", "", "open", "manual")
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
        cleanup = for_you_page.card(replace(row, title="End the guest", completion="automatic",
                                            command="end-guest", reason="See https://example.org/report\n\n```\ncheck-guest\n```"))
        self.assertIn('<a href="https://example.org/report" target="_top">', cleanup)
        self.assertIn(page_frame.copy_code_block("check-guest"), cleanup)
        for markup, message in ((cleanup, "Automatic"),
                                (auto, "Closes by itself when GitHub access works on the Mac."),
                                (legacy, "You clear this card when it is done."),
                                (manual, "You clear this card when it is done.")):
            self.assertIn(f"<dt>Then</dt><dd>{message}</dd>", markup)
            self.assertNotIn("<dt>Completion</dt>", markup)
            self.assertLess(markup.index("data-for-you-clear"), markup.index(message))
            self.assertIn("data-for-you-clear>Clear</button>", markup)
        self.assertIn("Type this in the Release tab.", manual)
        self.assertIn("<p>GitHub access expired on the Mac.</p>", manual)
        self.assertIn("Type in the hana tab.", legacy)
        self.assertIn("<dt>Machine</dt><dd>natedev</dd>", legacy)
        self.assertIn("<dt>Working directory</dt><dd>/fixture/repo</dd>", legacy)
        self.assertIn("Nov 18, 2026, 20:00 EST</time>", auto)
        self.assertIn('data-stop-at="1795050000.0"', auto)
        self.assertIn('<span class="stop-pill stop-command">Command for you</span>', auto)

    def test_wait_time_turns_gold_at_24_hours(self) -> None:
        row = for_you.ForYouRow("action/valid", "action", "Confirm the layout", "Go", "natedev", "",
                               "Alice", "The card is ready.", "", "2026-11-19T01:00:00+00:00", "open", "manual")
        zone = ZoneInfo("America/New_York")
        boundary = datetime.fromisoformat("2026-11-20T01:00:00+00:00")
        recent = for_you_page.card(row, zone=zone, today=boundary - timedelta(minutes=1))
        old = for_you_page.card(row, zone=zone, today=boundary)
        self.assertIn('<span class="stop-waits">23 h</span>', recent)
        self.assertIn('<span class="stop-waits old-request">24 h</span>', old)

    def test_invalid_request_time_keeps_both_cards_on_the_page(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf")
        _ = write_config_fixture(settings / "console.conf")
        _ = write_config_fixture(settings / "user_zone.conf", "zone=America/New_York\n")
        valid = for_you.ForYouRow("action/valid", "action", "Confirm the layout", "Go", "natedev", "",
                                 "Alice", "The card is ready.", "", "2026-11-19T01:00:00+00:00", "open", "manual")
        for key, created_at, wait in (
            ("action/bad", "invalid", "Not recorded"),
            ("question/bad", "2026-02-30T09:00", "Not recorded"),
            ("action/bad", "9999-12-31T23:59:59-23:59", '<span class="stop-waits">0 min</span>'),
        ):
            with self.subTest(key=key, created_at=created_at):
                bad = replace(valid, key=key, title="Check the report", created_at=created_at)
                snapshot = for_you.ForYouSnapshot((bad, valid), ())
                with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": ""}),
                      patch.object(for_you, "read_for_console", return_value=snapshot)):
                    markup = for_you_page.render().decode()

                self.assertEqual(markup.count('class="stop-row"'), 2)
                # The earlier request precedes both future requests and requests without a time.
                self.assertLess(markup.index("Confirm the layout"), markup.index("Check the report"))
                self.assertIn(f"<dt>Waits</dt><dd>{wait}</dd>", markup[markup.index("Check the report"):])
                self.assertIn('data-stop-at="1795050000.0"', markup)

    def test_word_row_shows_the_decision_and_only_the_words_to_type(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "The image <fix> needs your go",
                               "go: finish <image> & run the checks", "natedev", "/fixture/repo",
                               "fixture", "This old reason must stay hidden.", "", "", "open", "manual",
                               decision=WordDecision("The team can replace <image>.",
                                                     "The team runs the checks & publishes the image.",
                                                     "The <image> change waits."),
                               tab="fusion & images")

        markup = for_you_page.card(row)

        main, facts = markup.split('<dl class="stop-facts">')
        item = main[:main.index('<p class="for-you-instruction">')]
        next_step = main[len(item):]
        self.assertIn("<dt>Then</dt><dd>You clear this card when it is done.</dd>", facts)
        self.assertIn("<h2>The image &lt;fix&gt; needs your go</h2>", item)
        for label, sentence in (("You approve:", "The team can replace &lt;image&gt;."),
                                ("After you say go:", "The team runs the checks &amp; publishes the image."),
                                ("If you do nothing:", "The &lt;image&gt; change waits.")):
            self.assertIn(f"<p><strong>{label}</strong> {sentence}</p>", item)
        self.assertNotIn("This old reason must stay hidden.", markup)
        self.assertIn('<p class="for-you-instruction">Type this in the fusion &amp; images tab.</p>', next_step)
        self.assertIn(page_frame.copy_code_block("go: finish <image> & run the checks"), next_step)
        self.assertLess(next_step.index("for-you-instruction"), next_step.index("data-copy-code"))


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
                                     unit.name, "Check the totals.", "", "", "open", "automatic", question_href=href)
        refusal = update_registration.RefusalCard("Check the report.", "Permission denied.", "Bash", "cat report", 0, ())
        action = replace(question, key="action/check", question_href="", item=ActionListItem(item.number))
        target = item_links.ItemLinkTarget(MORTY.id, item.number, item.title, closed=False)
        links = item_links.LinkTargets({3184: target}, frozenset())
        ask = list_records.Ask("A2", list_records.AskKind.GO, "Check the report", "Check totals.", unit.id, False, NOW)
        go = list_page.go_request_row(list_page.ListRecord(MORTY.id, item), ask, requesters)
        for kind, row in (
            ("manual", action),
            ("GitHub", replace(action, card_kind=for_you.GITHUB_ACCESS_CARD)),
            ("word", replace(action, tab="Release", command="Go")),
            ("legacy", question),
            ("pending", replace(question, question_href="", refusal=refusal)),
            ("refusal", replace(question, refusal=refusal)),
            ("Go", go),
        ):
            with self.subTest(kind=kind):
                card = for_you_page.card(row, names=names, requesters=requesters, targets=links)
                chain = chain_of(card)
                for role, member in (("Unit", unit), ("Showrunner", OWNER), ("Producer", MORTY)):
                    self.assertIn(f"{role} ", chain)
                    self.assertIn(member.name, chain)
                facts = card.split('<dl class="stop-facts">')[1]
                self.assertIn(f'<dt>Asked by</dt><dd><span class="stop-owner">{names.html(unit.id, unit.name)}</span>', facts)
                self.assertIn(f"Producer {names.html(MORTY.id, MORTY.name)}", chain)
                self.assertEqual(card.count('class="stop-chain"'), 1)
                self.assertIn(">#3184</a>", facts)
                if kind in ("manual", "GitHub", "word"):
                    self.assertIn("data-action-roles", card)
                if kind == "refusal":
                    self.assertIn("<dt>Then</dt><dd>Workshop continues its work</dd>", facts)
                self.assertIn(href.replace("&", "&amp;"), card)
        tagged = replace(links, tags=frozenset({"gpuhana"}))
        words = "See #3184 and #gpuhana, not #other."
        linked = item_links.link_html(words, tagged, item_links.ItemLinkLocation.REVIEW_DIALOG)
        self.assertEqual(linked.count("<a "), 2)
        decision = WordDecision(words, words, words)
        request = RebuildRequest("mac", words, unit.name, "2026-11-19T01:00:00+00:00", "", unit.id)
        effect = update_registration.RefusalAnswer("Keep #3184", words)
        for kind, row, fields, texts in (
            ("manual", action, "", 3),
            ("word", replace(action, tab="Release", decision=decision), "", 5),
            ("decision fences", replace(action, decision=WordDecision("First ```", words, "Last ```")), "", 3),
            ("rebuild", replace(action, key="rebuild/mac", kind="rebuild", requests=(request,)), "", 4),
            ("legacy", question, "", 3),
            ("refusal", replace(question, refusal=replace(refusal, context=words, answers=(effect,))), "", 4),
            ("Go", go, "<input>", 3),
        ):
            with self.subTest(kind=kind, check="links"):
                named = replace(row, title=words, reason=words, waits=words, command="echo #3184 #gpuhana")
                card = for_you_page.card(named, names=names, requesters=requesters, targets=tagged, go_fields=fields)
                self.assertEqual(card.count(linked), texts)
                self.assertEqual(card.count("#gpuhana</a>"), texts)
                if kind in ("manual", "word", "rebuild"):
                    self.assertIn("echo #3184 #gpuhana</code>", card)
        _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("gpuhana"), source="morty")
        second = self.add("The other report", number=3185)
        pair = replace(question, refusal=replace(refusal, context=f"**#{item.number}/#{second.number}**"))
        snapshot = for_you.ForYouSnapshot((pair,), (), members=names.members)
        shown = for_you_page.render(snapshot=snapshot).decode()
        self.assertRegex(shown, r"<strong><a [^>]+>#3184</a>/<a [^>]+>#3185</a></strong>")
        plain = (action.title, action.waits)
        for (title, waits), reasons, reads, numbers, tags in (
            (plain, (words,) * 4, 1, 4, 4),
            (plain, ("See #3184.",) * 4, 0, 4, 0),
            (plain, ("Open fence ``` text", words, "Other ``` text", "Check the totals."), 1, 1, 1),
            (("Open fence ``` text", words), (*("Other ``` text",) * 3, "Check the totals."), 1, 3, 3),
            (plain, ("The key is ` here.\n\nSee #3184 and #gpuhana.\n\nPress ` again.", *("Check the totals.",) * 3), 1, 1, 1),
            (plain, (*("Check the totals.",) * 3, "The key is ` here. Press ` then see #3184 and #gpuhana or press ` again."), 1, 1, 1),
        ):
            with (self.subTest(title=title, reasons=reasons), patch.object(the_list, "known_tags", wraps=the_list.known_tags) as read_tags,
                  patch.object(the_list, "display_list_references", wraps=the_list.display_list_references) as read_items):
                rows = tuple(replace(action, key=f"action/{index}", title=title, waits=waits, reason=reason, item=NoActionListItem.ABSENT)
                             for index, reason in enumerate(reasons[:3]))
                markup = for_you_page.render(snapshot=for_you.ForYouSnapshot(rows, (), members=names.members),
                                             go_rows=(for_you_page.GoRow(replace(go, reason=reasons[3]), "<input>"),)).decode()
                self.assertEqual((read_tags.call_count, read_items.call_count), (reads, 1))
                # The Item field of the Go row has one more link.
                self.assertEqual(markup.count(">#3184</a>"), numbers + 1)
                self.assertEqual(markup.count("#gpuhana</a>"), tags)
        with self.subTest(check="a second page read"):
            _ = the_list.refresh_list_projections()
            with patch.object(the_list, "_load", side_effect=AssertionError("read an unchanged record")):
                for _ in range(2):
                    markup = for_you_page.render(snapshot=for_you.ForYouSnapshot((action,), (), members=names.members), go_rows=()).decode()
                    self.assertIn(">#3184</a>", markup)
        with self.subTest(kind="Go controls"):
            def go_card() -> str:
                return for_you_page.card(go, names=names, requesters=requesters, targets=links,
                                         go_fields='<input type="hidden" name="ask" value="A2">')

            card = go_card()
            self.assertIn('<span class="stop-pill stop-go">Waiting for your Go</span>', card)
            main, facts = card.split('<dl class="stop-facts">')
            item_text, controls = main.split('<div class="stop-controls">')
            self.assertIn("<dt>If Go</dt><dd>Workshop makes the change</dd>", facts)
            self.assertIn('data-go-box-form="go"', controls)
            self.assertIn('data-go-box-form="no"', controls)
            self.assertIn("<p>Check totals.</p>", item_text)
            self.assertIn("Ask a question", controls)
            fields = {"keeper": [str(MORTY.id)], "id": [item.id], "ask": ["A1"], "words": ["Check A & B."]}
            root = self.root / "reviews"
            _ = unapplied_saves.keep(root, fields, uuid4().hex, "Go", "", NOW)
            updated = go_card()
            self.assertEqual(updated.count("Check A &amp; B."), 1)
            self.assertLess(updated.index("Check totals."), updated.index("Your Go at"))
            self.assertLess(updated.index("Check A &amp; B."), updated.index('<div class="stop-controls">'))
            self.assertTrue(updated.endswith(controls + '<dl class="stop-facts">' + facts))
            self.assertNotEqual(re.findall('data-card-revision="([^"]+)"', updated),
                                re.findall('data-card-revision="([^"]+)"', card))
            unapplied_saves.clear(root, MORTY.id, item.id, "A1")
            self.assertEqual(go_card(), card)
        with self.subTest(kind="no item"):
            service = replace(action, item=NoActionListItem.ABSENT, card_kind=AWS_PRICE_CARD, requested_by="price-service")
            card = for_you_page.card(service, names=names)
            self.assertIn('<span class="stop-owner">price-service</span>', card)
            self.assertIn('<dt>Item</dt><dd class="stop-number">No List item</dd>', card)
            self.assertEqual(card.casefold().count("no list item"), 1)
        with self.subTest(kind="rebuild"):
            request = RebuildRequest("mac", "Install <tools>.", unit.name, "2026-11-19T01:00:00+00:00", "", unit.id)
            other = replace(request, requested_by=MORTY.name, requester_reference=MORTY.id,
                            reason="", created_at="2026-11-19T02:15:00+00:00")
            rebuild = for_you.ForYouRow("rebuild/mac", "rebuild", "Rebuild", "rebuild", "mac", "", "", "", "",
                                       "", "open", "automatic", requests=(request, request, other))
            rebuild = replace(rebuild, reason="Two changes since the last rebuild.", created_at=request.created_at)
            comparison = replace(rebuild, requests=(), reason="", running_revision="abc")
            self.assertIn("Found by the system check", chain_of(for_you_page.card(comparison)))
            system = for_you_page.card(comparison)
            self.assertIn("<dt>Working directory</dt><dd>Not recorded</dd>", system)
            self.assertIn("Changes not read yet", system)
            self.assertNotIn("The running revision is unknown.", system)
            card = for_you_page.card(rebuild, names=names, requesters=requesters, zone=ZoneInfo("America/New_York"))
            history = card.split("<h3>Why</h3>")[1].split("</section>")[0]
            self.assertEqual(history.count("Install &lt;tools&gt;."), 2)
            for entry, who, reason, when in zip(history.split("<li>")[1:], (unit, unit, MORTY),
                                               ("Install &lt;tools&gt;.", "Install &lt;tools&gt;.", "No reason given"),
                                               ("20:00", "20:00", "21:15"), strict=True):
                self.assertIn(reason, entry)
                self.assertIn(names.html(who.id, who.name), entry)
                self.assertIn(f"Nov 18, {when} EST</time>", entry)
            self.assertIn("Two changes since the last rebuild.", history)
            self.assertIn("The running revision is unknown.", card)
            self.assertIn('href="/console/?page=rebuilds" target="_top">Rebuild details</a>', card)
            self.assertNotIn("<dt>Completion</dt>", card)
            chain = chain_of(card)
            self.assertEqual(chain.count("Workshop"), 1)
            self.assertIn(OWNER.name, chain)
            self.assertEqual(chain.count(MORTY.name), 2)
            self.assertIn("<dt>Then</dt><dd>The row closes by itself</dd>", card)
            self.assertIn('<span class="stop-pill stop-rebuild">Rebuild</span>', card)
            for stamp in ("", "9999-12-31T23:59:59-23:59"):
                with self.subTest(created_at=stamp):
                    unnamed = replace(request, requested_by="", requester_reference="", created_at=stamp)
                    mixed = replace(rebuild, requests=(unnamed, other), requested_by=MORTY.name)
                    card = for_you_page.card(mixed, names=names, requesters=requesters, zone=ZoneInfo("America/New_York"))
                    self.assertIn(f'<span class="stop-owner">{names.html(MORTY.id, MORTY.name)}</span>', card)
                    first, second = card.split("<li>")[1:]
                    self.assertIn("Not recorded · Not recorded</small>", first)
                    self.assertIn("Nov 18, 21:15 EST</time>", second)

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
        reason, controls = markup.split('<div class="stop-controls">')
        for label, effect in (("Release the hold", "The queued merges can continue."),
                              ("Keep the hold", "The queued merges stay paused.")):
            self.assertIn(f"<p>{label}: {effect}</p>", reason)
            self.assertIn(f'data-refusal-answer="{label}">{label}</button>', controls)
        self.assertIn('class="primary" data-refusal-answer="Release the hold"', controls)
        self.assertLess(controls.index("Ask a question"), controls.index("Later"))
        self.assertLess(controls.index("Later"), controls.index("Close item"))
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

    def test_studio_total_counts_a_refusal_question_once(self) -> None:
        """The refusal question is a row that stops work now and a List row. The total counts it once."""
        unit, draft = self.refusal_draft()
        draft = replace(draft, answers=(
            replace(draft.answers[0], label="Move the file to the archive"),
            replace(draft.answers[1], label="Keep the file in this folder"),
        ))
        _ = update_registration.file_refusal_question(unit, NOW, draft)
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
                script = ("const done=arguments[0],end=performance.now()+10000;(function check(){"
                          + "const text=document.querySelector('[data-list-count]')?.textContent ?? '';"
                          + "if(text.endsWith(' · 1 stop work now') || performance.now()>end) done(text);"
                          + "else setTimeout(check,25);})();")
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"args": [], "script": script}))
            with browser.single_origin_page(url, 390, 1400, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
                layout = browser.script("""
const row = document.querySelector('[data-stops-now] [data-stop-refusal]');
const answers = [...row.querySelectorAll('[data-refusal-answer]')];
const [first, second] = answers.map(button => button.getBoundingClientRect());
return [first.top === second.top, first.right <= second.left, row.scrollWidth <= row.clientWidth,
        answers.every(button => button.scrollWidth <= button.clientWidth && button.clientWidth >= 120)];
""", [])
                self.assertEqual(layout, [True, True, True, True])
        self.assertEqual(result["value"], "1 thing needs you · 1 stop work now")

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
            self.assertNotIn("data-stop-at=", markup)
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_close_item_shows_a_refusal_after_reload(self) -> None:
        _ = self.refusal_card_fixture(filed=True)
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_wait("document.querySelector('[data-for-you-close]')")
            self.studio_review_check("""
 const read=window.fetch;
 window.fetch=(url,options)=>url===document.querySelector('[data-stops-now]').dataset.clearPath ?
  Promise.resolve(Response.json({reason:'Try again.'},{status:500})) : read(url,options);
 document.querySelector('[data-for-you-close]').click();
""")
            self.studio_wait("saveOutbox.lastPress()")
            self.studio_wait("document.querySelector('[data-saved-answers] [data-saved-text]')?.getClientRects().length")
            self.assertEqual(str(self.studio_evaluate("document.body.innerText")).count("Your action is not saved yet"), 1)
            browser = self.chrome()
            added = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": """
const readCloseRequest=window.fetch;
window.fetch=(url,options)=>url===CLEAR_PATH ?
 Promise.resolve(Response.json({reason:'The question changed.'},{status:400})) : readCloseRequest(url,options);
""".replace("CLEAR_PATH", json.dumps(for_you_page.CLEAR_PATH))}, browser.session)
            try:
                self.reload_studio()
                self.studio_wait("document.body.innerText.split('The question changed.').length===2")
            finally:
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": added["identifier"]}, browser.session)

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
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            try:
                with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                    browser.wait_for_load(url)
                    wait_for_stop_rows(browser)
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
                    with cast(HTTPResponse, urlopen(origin + for_you_page.PAGE_PATH, timeout=2)) as response:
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
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
                probe = r"""
const done=arguments[0], cards=document.querySelector('[data-for-you-cards]');
const card=cards.querySelector('[data-stop-refusal]'), fetchPage=window.fetch.bind(window);
let release,reads=0;
const answer=new Promise(resolve=>release=resolve);
window.fetch=async(url,options)=>{
 if(typeof url==='string' && url.startsWith('/console/studio/card?')){
   if(++reads===1) return Response.json({code:'starting'},{status:503});
  await answer;
  return new Response('',{status:404});
 }
 return fetchPage(url,options);
};
const choice=card.querySelector('[data-refusal-answer="Keep it"]');
choice.focus();
choice.click();
const press={hidden:card.hidden,count:document.querySelector('[data-list-count]').textContent,
 chip:document.getElementById('filter-show-needs-me').dataset.filterCount};
const timer=setTimeout(finish,5000);
const observer=new MutationObserver(()=>{if(!card.hidden) finish();});
observer.observe(card,{attributeFilter:['hidden']});
release();
function finish(){
 clearTimeout(timer);observer.disconnect();
 const status=card.querySelector('[data-refusal-status]');
 done({reads,press,hidden:card.hidden,status:status.hidden ? null : status.textContent,
  enabled:!choice.disabled,title:card.querySelector('h2').textContent});
}
"""
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                {"args": [], "script": probe}))
                self.assertEqual(result["value"], {
                    "reads": 2, "press": {"hidden": True, "count": "0 things need you", "chip": "0"}, "hidden": False,
                    "status": "This question is no longer available.", "enabled": True,
                    "title": "Move the file?",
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
        # The highest page limit keeps the read of the result open while the delivery runs.
        _ = write_config_fixture(conf.path("review_links"),
                                 "undo_seconds=10\npage_refresh_seconds=60\npage_request_timeout_seconds=300\n")
        delivered = self.watch_answer_delivery()
        read_hold = send_hold.Holds.result

        def read_completed_hold(holds: send_hold.Holds, hold_id: str, *,
                                wait: float) -> send_hold.HeldResponse | send_hold.HoldState:
            result = read_hold(holds, hold_id, wait=wait)
            if isinstance(result, send_hold.HeldResponse) and result.status == 200:
                # Start the refresh after the delivery completes. The delivery syncs many files, so a busy disk slows it.
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS), "The answer delivery did not complete.")
            return result

        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", return_value="sent") as send,
              patch.object(send_hold.Holds, "result", read_completed_hold),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
                probe = r"""
const cards=document.querySelector('[data-for-you-cards]');
const currentCard=()=>cards.querySelector('[data-stop-refusal]');
const rowsPath=document.querySelector('[data-stops-now]').dataset.stopsPath;
const status=document.querySelector('[data-for-you-answer-sent]');
const fetchPage=window.fetch.bind(window);
const partialToken='fixture-partial-read';
let held=false,partial=false,kept=false,wordsSaved=false,cardBeforePartial,itemLink;
const studio_url='/console/studio.html#item=keeper%2FL37';
window.fetch=async(url,options)=>{
 const response=await fetchPage(url,options);
 if(options?.method==='POST' && response.headers.get('X-Send-Hold')==='held') held=true;
 if(options?.method!=='POST' && typeof url==='string' && url.startsWith('/send-hold/') && response.ok &&
    response.headers.get('X-Send-Hold')!=='pending'){
  const result=await response.clone().json();
  wordsSaved=result.words_saved===true;
  return Response.json({...result,studio_url},{status:response.status,
   headers:{'X-Send-Hold-Outcome':response.headers.get('X-Send-Hold-Outcome')}});
 }
 if(wordsSaved && !partial && url===rowsPath && response.ok){
  const link=document.querySelector('[data-report-receipt] a');
  if(link) itemLink=[link.textContent,new URL(link.href).searchParams.get('at.studio')];
  const page=await response.clone().text();
  const card=currentCard();
  if(!partial && card?.hasAttribute('data-refusal-delivery') &&
     page.includes(' data-refusal-read-complete') && !page.includes(' data-stop-refusal')){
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
let showResult;
const shown=new Promise(resolve=>{showResult=resolve;});
function finish(){
 observer.disconnect();
 showResult({held,partial,kept,wordsSaved,itemLink,removed:!currentCard(),status:status.hidden ? null : status.textContent});
}
window.answerResult=()=>{setTimeout(finish,19000);return shown;};
observer.observe(cards,{attributeFilter:['data-clear-token']});
observer.observe(status,{attributeFilter:['hidden']});
currentCard().querySelector('[data-refusal-answer="Keep it"]').click();
"""
                _ = browser.script(probe, [])
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS), "The answer delivery did not complete.")
                # The time limit of the page starts after the delivery.
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {
                    "args": [], "script": "window.answerResult().then(arguments[0]);"}))
                self.assertEqual(result["value"], {
                    "held": True, "partial": True, "kept": True, "wordsSaved": True, "removed": True,
                    "itemLink": ["37", "/console/studio.html#item=keeper%2FL37"],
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
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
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
                # The same address with a hash does not load the page again, so refresh it.
                browser.refresh(url)
                wait_for_stop_rows(browser)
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
                with (patch.object(ActionStore, "list", side_effect=OSError("Action folder unavailable.")),
                      redirect_stderr(io.StringIO()) as log):
                    result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript",
                                                                    {"args": [], "script": after_retry}))
                    self.assertIs(result["value"], True)
                    self.assertIn("Action folder unavailable.", log.getvalue())
                    self.assertIn("At least one record could not be read.", str(browser.script(
                        "return document.querySelector('[data-for-you-sources]').textContent;", [])))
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
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            probe = r"""
const card=document.querySelector('[data-stops-now] [data-action^="question/"]');
return {
 fault:card.querySelector('[role="status"]')?.textContent ?? '',
 links:[...card.querySelectorAll('a')].map(link=>[link.textContent,new URL(link.href).pathname]),
};
"""
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)
                self.assertEqual(browser.script(probe, []), {
                    "fault": ("Studio could not add this question. The List file could not be read. "
                              "It is tried again each minute."),
                    "links": [],
                })
                question = update_registration.file_refusal_question(unit, NOW, draft)
                self.assertNotIn("studio_filing_error", question.item)
                # The same address with a hash does not load the page again, so refresh it.
                browser.refresh(url)
                wait_for_stop_rows(browser)
                self.assertEqual(browser.script(probe, []), {
                    "fault": "", "links": [["Ask a question", page_frame.STUDIO_PAGE_PATH],
                                           ["Later", page_frame.STUDIO_PAGE_PATH],
                                           ["#1", page_frame.STUDIO_PAGE_PATH]],
                })

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the row style test.")
    def test_each_page_with_the_rows_shows_them_in_the_studio_style(self) -> None:
        # List 5905: an old console tab opened the row data as a page with no style.
        item = self.add("Merge the needsme unit", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge needsme to main.",
                             why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        with (patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(list_page, "counts_strip", return_value=""), self.studio_review_server() as origin):
            browser = self.firefox()
            for path in (for_you_page.PAGE_PATH, page_frame.STUDIO_PAGE_PATH + "#show=needs-me",
                         page_frame.STUDIO_PAGE_PATH + "#go-requests"):
                with self.subTest(path=path), browser.single_origin_page(origin + path, 1440, 900, dark=True,
                                                                         reduced_motion=True):
                    browser.wait_for_load(origin + page_frame.STUDIO_PAGE_PATH)
                    wait_for_stop_rows(browser)
                    self.assertEqual(browser.script("""
const row=document.querySelector('[data-stops-now] .stop-row');
const [go,no]=['go','no'].map(kind=>row.querySelector('[data-go-box-form="'+kind+'"] button').getBoundingClientRect());
return [location.pathname,new URLSearchParams(location.hash.slice(1)).get('show'),getComputedStyle(row).display,Math.abs(go.top-no.top)<2 && go.right<no.left];
""", []), [page_frame.STUDIO_PAGE_PATH, "needs-me", "grid", True])

                    if path == page_frame.STUDIO_PAGE_PATH + "#show=needs-me":
                        fields = {"keeper": [str(MORTY.id)], "id": [item.id], "ask": ["A1"], "words": ["Check first."]}
                        note = unapplied_saves.keep(self.root / "reviews", fields, uuid4().hex, "Go", "", NOW)
                        result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {
                            "args": [note.reply()], "script": """
const [reply,done]=arguments, original=window.fetch;
const section=document.querySelector('[data-stops-now]');
const observer=new MutationObserver(()=>{
 const note=section.querySelector('.unapplied-save');
 if(!note) return;
 observer.disconnect();
 window.fetch=original;
 done([note.innerText.includes('Check first.'),!!note.getClientRects().length,
       section.querySelector('[data-stops-count]').textContent]);
});
observer.observe(section,{subtree:true,childList:true});
window.fetch=(url,options)=>options?.method==='POST' ? Promise.resolve(Response.json(reply)) : original(url,options);
section.querySelector('[data-go-box-form="go"] button').click();
"""}))
                        self.assertEqual(result["value"], [True, True, "1"])
                        unapplied_saves.clear(self.root / "reviews", MORTY.id, item.id, "A1")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the row of a question.")
    def test_a_question_keeps_its_go_row_away_until_a_complete_read(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        self.enterContext(patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions")}))
        _ = self.enterContext(fsync_skipped())
        item = self.add("Start the report", number=1)

        def ask_nate(kind: list_records.AskKind) -> None:
            _ = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what="Start the report.",
                                 why="The meeting needs it.", config=False, requester=MORTY.id, source=MORTY.name)

        with patch.object(the_list, "now", return_value=NOW - timedelta(days=1)):
            ask_nate(list_records.AskKind.GO)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_review_check(r"""
 window.goRow=()=>document.querySelector('[data-stops-now] article:has([data-go-box-form])');
 window.shown=node=>Boolean(node?.getClientRects().length);
 window.words=()=>dialog.querySelector('textarea:is([name=words],[name=feedback])');
 window.partial=true;window.partialReads=0;
 const send=window.fetch,rows=document.querySelector('[data-stops-now]').dataset.stopsPath;
 window.fetch=async(url,options)=>{
  const response=await send(url,options);
  if(url!==rows || !partial) return response;
  // This read has no Go rows, because their source failed.
  let page=(await response.text()).replace('<div data-for-you-cards','<div data-for-you-cards data-keep-rows="list-go"');
  // After the save, a different source has a new request of the same item.
  if(window.savedAt!==undefined) page=page.replace(/<div data-for-you-cards[^>]*>/,cards=>cards+
   '<article data-action="question/new" data-card-revision="new" data-list-key="'+goRow().dataset.listKey+'">Which date?</article>');
  partialReads++;
  return new Response(page);
 };
""")
            self.studio_wait("shown(goRow())")
            self.studio_review_check(r"""
 [...goRow().querySelectorAll('a')].find(link=>link.textContent==='Ask a question').click();
""")
            self.studio_wait("dialog.open && shown(words())".replace("dialog", "document.querySelector('[data-list-review-dialog]')"))
            self.studio_review_check(r"""
 words().value='Which totals?';words().dispatchEvent(new Event('input',{bubbles:true}));
 [...dialog.querySelectorAll('button')].find(button=>shown(button) && button.textContent==='Ask question').click();
 check(!shown(goRow()),'The press takes the row away.');
""")
            self.studio_wait("!document.sendActive()")
            self.studio_review_check("window.savedAt=partialReads;setInterval(()=>dispatchEvent(new Event('focus')),200);")
            # The third read starts after the page applied a read that has the saved question.
            self.studio_wait("partialReads>=savedAt+3")
            self.assertEqual(self.studio_evaluate("[Boolean(goRow()),shown(goRow()),"
                                                  + "shown(document.querySelector('[data-stops-now] [data-action=\"question/new\"]'))]"),
                             [True, False, True])
            self.studio_review_check("window.partial=false;")
            self.studio_wait("!goRow()")
            ask_nate(list_records.AskKind.APPROVAL)
            self.studio_wait("shown(goRow())")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the Studio overlay test.")
    def test_escape_returns_from_the_item_to_the_needs_me_row(self) -> None:
        unit, draft = self.refusal_draft()
        question = update_registration.file_refusal_question(unit, NOW, draft)
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=5\n")
        snapshot = for_you.read(self.root / "config/statusline.conf", include_card_details=False)
        row, = [row for row in snapshot.open_rows if row.is_question_card]
        self.assertTrue(row.question_href)
        delivered = self.watch_answer_delivery()
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
                                      "REBUILD_NEEDS_DIR": str(self.root / "needs")}),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=())),
              patch.object(change_page, "send_to_staff", return_value="sent"),
              patch.object(review_submissions, "move_reply_proofs"), self.studio_review_server() as origin):
            browser = self.firefox()
            url = origin + page_frame.STUDIO_PAGE_PATH + "#show=needs-me"
            with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
                browser.wait_for_load(url)
                wait_for_stop_rows(browser)

                def run(script: str) -> object:
                    response = cast(dict[str, object], browser.command(
                        "WebDriver:ExecuteAsyncScript", {"args": [], "script": script}))
                    return response["value"]

                opening = r"""
const originalFetch=window.fetch;
let starting=true;
window.fetch=async(url,options)=>{
 if(starting && String(url).includes('/studio/card?') && String(url).includes('body=')){
  starting=false;
  return Response.json({code:'starting'},{status:503});
 }
 return originalFetch(url,options);
};
const done=arguments[0], link=document.querySelector('[data-stops-now] .stop-number a');
const dialog=document.querySelector('[data-list-review-dialog]');
const overlay=dialog.querySelector('[data-list-linked-overlay]');
const timer=setTimeout(()=>{observer.disconnect();done({open:dialog.open,text:overlay.innerText.slice(0,200)});},10000);
const observer=new MutationObserver(check);
function check(){
 const form=overlay.querySelector('[data-studio-question-card] [data-review-form]');
 if(!dialog.open || !form?.querySelector('[data-refusal-answer="Keep it"]')) return;
 clearTimeout(timer);observer.disconnect();
 window.fetch=originalFetch;
 done({retried:!starting,open:dialog.open,item:overlay.querySelector('[data-list-item]')?.dataset.key ?? ''});
}
observer.observe(dialog,{subtree:true,childList:true,attributes:true});
link.focus();
link.click();
check();
"""
                expected = parse_qs(urlsplit(row.question_href).fragment)["item"][0]
                self.assertEqual(run(opening), {"retried": True, "open": True, "item": expected})
                escape = r"""
const done=arguments[0], dialog=document.querySelector('[data-list-review-dialog]');
const link=document.querySelector('[data-stops-now] .stop-number a');
dialog.addEventListener('close',()=>requestAnimationFrame(()=>done({
 closed:!dialog.open,focus:document.activeElement===link,
 location:location.pathname,show:new URLSearchParams(location.hash.slice(1)).get('show')})),{once:true});
document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
"""
                self.assertEqual(run(escape), {"closed": True, "focus": True,
                                               "location": page_frame.STUDIO_PAGE_PATH, "show": "needs-me"})
                self.assertEqual(run(opening), {"retried": True, "open": True, "item": expected})
                submit = r"""
const done=arguments[0], dialog=document.querySelector('[data-list-review-dialog]');
const form=dialog.querySelector('[data-studio-question-card] [data-review-form]');
const fetchPage=window.fetch.bind(window);
const timer=setTimeout(()=>done(-1),10000);
window.fetch=async(url,options)=>{
 const result=await fetchPage(url,options);
 if(options?.method==='POST' && new URL(url,location.href).pathname==='/console/studio/card'){
  clearTimeout(timer);window.fetch=fetchPage;done(result.status);
 }
 return result;
};
form.querySelector('[data-refusal-answer="Keep it"]').click();
"""
                self.assertEqual(run(submit), 200)
                # The server can confirm the save before it delivers the answer.
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS), "The answer delivery did not complete.")
                removed = r"""
const done=arguments[0], cards=document.querySelector('[data-stops-now] [data-for-you-cards]');
const observer=new MutationObserver(check);
const timer=setTimeout(()=>{observer.disconnect();done(JSON.stringify({
 count:cards.dataset.count, actions:[...cards.querySelectorAll('[data-action]')].map(card=>card.dataset.action)}));},10000);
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
                    self.fail(f"The Needs me row stays: {result}")
        closed = update_registration.read_question_record(question.path, question.owner)
        self.assertEqual(closed.status, "closed")
        self.assertIn("Keep it", closed.item.get("review_log", ""))

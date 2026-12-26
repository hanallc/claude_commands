"""Test page publication, HTTP forms, verdict calls and checkpoint routing."""
from __future__ import annotations

from scripts.production import list_records
from scripts.console_text.test_support import ConsoleEditingReviewer, accepting_console_text, rewriting_reader, using_console_reviewer
from scripts.console_text import check as console_text
from scripts.notify import review
from scripts.production.change_review_test_support import fixture_image, fixture_row_image, pictured_changes, registered_fixture_image

import fcntl
import hashlib
import html
import os
import re
import json
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
from inspect import signature
from io import StringIO
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Literal, TextIO, cast, override
from collections.abc import Callable, Generator
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from uuid import uuid4

from scripts.review_links.browser_test_support import (
    UNDO_ACTION_SCRIPT, source_retry_results, assert_status_states, firefox_probe_results, firefox_until_complete, newer_script_reload_results,
    outage_view_script,
)
from scripts.review_links.test_for_you import comparison_cache_details
from scripts.review_links.test_staff_names import without_role_colors
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import atomic_file, conf, file_lock, limit_stops, scratch, showrunner_state, urgency
from scripts.message import review_hold, roster, send, send_result, session_send, sessions
from scripts.message.courier_result_test_support import SAVED, SUBMITTED
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.production import change_routing, change_review, delivery_state, duty_alert, footer_counts, list_exchange, new_item_answer, next_item, record_store, showrunners, staff, the_list, unrouted_alert, update_registration
from scripts.production.cli_fixture import invoke_cli, process_boundary, process_boundary_for_case
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, production_staff_record
from scripts.feature_log import feature_log
from scripts.review_links import change_browser, change_page, serve, image_store, page_frame, review_events, review_link
from scripts.review_links import answer_sources, list_page, staff_names
from scripts.review_links import new_item_dialog, question_path, question_record, review_actions, review_items, review_page, review_submissions, send_hold
from scripts.review_links.change_answer_test_support import calling_as
from scripts.review_links.old_reply_test_support import save_old_proof
from scripts.review_links.server_test_support import started_review_server
from scripts.rebuild import need
from scripts.statusline import rebuild_row
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.production.production_doc import read_production

REAL_REVIEW_SEND = change_page.send_message


@dataclass(frozen=True)
class Reply:
    status: int
    body: str
    location: str


class SavedAnswerForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}
        self.validation_requests: dict[str, dict[str, str]] = {}
        self.feedback: dict[str, str] = {}
        self.selected_outcomes: dict[str, str] = {}
        self.textarea_row: str = ""
        self.textarea_text: str = ""

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form":
            self.fields = {}
        attributes = dict(attrs)
        name, value = attributes.get("name"), attributes.get("value")
        if tag in ("input", "button") and name is not None and value is not None:
            self.fields[name] = value
        if tag == "textarea" and name == "feedback":
            self.textarea_row = self.fields["row"]
            self.textarea_text = ""
        if tag == "button" and attributes.get("aria-pressed") == "true" and value is not None:
            self.selected_outcomes[self.fields["row"]] = value
        if tag == "button" and value == "validate":
            self.validation_requests[self.fields["row"]] = dict(self.fields)

    @override
    def handle_data(self, data: str) -> None:
        if self.textarea_row:
            self.textarea_text += data

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea" and self.textarea_row:
            # HTML removes the first newline after a textarea's opening tag.
            self.feedback[self.textarea_row] = self.textarea_text.removeprefix("\n")
            self.textarea_row = ""


class BrowserForms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[str, dict[str, str]] = {}
        self.tabs: dict[str, str] = {}
        self.save_urls: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self.question_counts: dict[str, int] = {}
        self.kind: str = "changes"
        self.pending: dict[str, bool] = {}
        self.outcomes: dict[str, list[str]] = {}
        self.current: str = ""
        self.orders: dict[str, list[str]] = {}
        self.reading_orders: bool = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script" and "data-change-orders" in values:
            self.reading_orders = True
        if tag == "div" and values.get("data-kind"):
            self.kind = values["data-kind"] or ""
        if tag == "section" and values.get("data-key"):
            self.current = values["data-key"] or ""
            self.rows[self.current] = {}
            self.tabs[self.current] = values.get("data-tab") or ""
            self.pending[self.current] = values.get("data-pending") == "true"
            self.outcomes[self.current] = []
        if tag in ("input", "textarea") and self.current and values.get("name"):
            self.rows[self.current][values["name"] or ""] = values.get("value") or ""
        if tag == "form" and self.current and values.get("method") == "post":
            self.save_urls[self.current] = values.get("action") or ""
        if tag == "button" and self.current and values.get("name") == "outcome":
            self.outcomes[self.current].append(values.get("value") or "")
        if tag == "option" and values.get("data-showrunner"):
            counts = self.question_counts if self.kind == "questions" else self.counts
            counts[values["data-showrunner"] or ""] = int(values.get("data-count") or "0")

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.reading_orders = False
        if tag == "section":
            self.current = ""

    @override
    def handle_data(self, data: str) -> None:
        if self.reading_orders:
            self.orders = cast(dict[str, list[str]], json.loads(data))


SEND_MESSAGE = change_page.send_message


# The Memory bar record predates structured question parts.
MEMORY_BAR_ASK = "Memory bar on the Builds page: what name should the new block have?"
MEMORY_BAR_REVIEWED = MEMORY_BAR_ASK + """

The cap mark is the memory limit for builds that the build queue runs. The block holds:
- sccache, the compiler cache: 2.2 GiB now, nearly all of the block.
- rust-analyzer, the editor's Rust checker: 0 GiB now.
- Other build programs: 0.1 GiB now.

The resources unit named the block 'Build tools'. Nobody approved that name.

'Compiler cache' (recommended): the block shows this name. It fits because nearly all of the block is sccache.

'Build tools': the block keeps the name it has now.

Your own name: the resources unit puts your name on the block."""
MEMORY_BAR_RAW = (MEMORY_BAR_ASK + " The cap mark is the memory limit for builds that the build queue runs. "
    + "The resources unit named the block 'Build tools'. Nobody approved that name. "
    + "Choices: 'Compiler cache': nearly all of the block is sccache. 'Build tools': keep the current name. "
    + "Your own name: the resources unit puts your name on the block. Recommended: 'Compiler cache', because it names the contents.")


@cache
def repository_seed() -> Path:
    """Copy private Git files from one merged fixture repository."""
    temporary = tempfile.TemporaryDirectory(prefix="change-page-seed-")
    unittest.addModuleCleanup(repository_seed.cache_clear)
    unittest.addModuleCleanup(temporary.cleanup)
    repo = Path(temporary.name)
    item = change_review.Visible("Numbered moves", "Run moves list", "Each group starts at 1")
    commands = [
        ["init", "-b", "main"],
        ["config", "user.name", "Review test"],
        ["config", "user.email", "review@example.invalid"],
        ["commit", "--allow-empty", "-m", "initial"],
        ["checkout", "-b", "feature"],
        ["commit", "--allow-empty", "-m",
         f"checkpoint(feature): numbered moves\n\nChange-Review: {item.change} | {item.check} | {item.see} | image 012345abcdef"],
        ["checkout", "main"],
        ["merge", "--no-ff", "feature", "-m", "merge numbered moves"],
    ]
    for arguments in commands:
        _ = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=True)
    return repo


class ReviewTextTests(unittest.TestCase):
    def test_question_and_answer_show_list_runs_and_text_blocks(self) -> None:
        question = change_page.AnsweredQuestion("q1", "\n  Steps\n continue\n\n  - First\n- Second\n1. Third\n2. Fourth\n\n Done\n", "- Yes\n- No")
        self.assertEqual(change_page.question_html(question),
            '<h2>Question</h2><p>Steps\ncontinue</p><ul><li>First</li><li>Second</li></ul>'
            + '<ol><li>Third</li><li>Fourth</li></ol><p>Done</p><h2>Answer</h2><ul><li>Yes</li><li>No</li></ul>')

    def test_review_text_escapes_text_blocks_and_each_list_item(self) -> None:
        text = '<script>& "text"\n\n- <a href="x"> & **bold**\n1. `code` | <img>'
        self.assertEqual(change_page.review_text_html(text),
                         '<p>&lt;script&gt;&amp; &quot;text&quot;</p>'
                         + '<ul><li>&lt;a href=&quot;x&quot;&gt; &amp; **bold**</li></ul>'
                         + '<ol><li>`code` | &lt;img&gt;</li></ol>')

    def test_question_text_links_addresses_and_leaves_punctuation_outside(self) -> None:
        link = '<a href="http://h:1/x?a=b&amp;c=d" target="_top">http://h:1/x?a=b&amp;c=d</a>'
        self.assertEqual(change_page.review_text_html("See http://h:1/x?a=b&c=d.\n- <b> https://e.invalid/p)", inline=True),
                         f'<p>See {link}.</p><ul><li>&lt;b&gt; <a href="https://e.invalid/p" target="_top">'
                         + 'https://e.invalid/p</a>)</li></ul>')
        self.assertEqual(change_page.review_text_html("See http://h:1/x"), "<p>See http://h:1/x</p>")

    def test_question_text_shows_backtick_spans_as_code(self) -> None:
        self.assertEqual(change_page.inline_html("Run `a <b>` then see http://h:1/x and `http://h:1/y`"),
                         'Run <code>a &lt;b&gt;</code> then see <a href="http://h:1/x" target="_top">http://h:1/x</a>'
                         + ' and <code>http://h:1/y</code>')
        self.assertEqual(change_browser.item_list([" `deploy.py up --x <y>` ", "Run `ls` now", "`a` and `b`"]),
                         '<h2>Items</h2><ol class="question-items"><li><div class="code-block">'
                         + '<pre><code>deploy.py up --x &lt;y&gt;</code></pre>' + page_frame.COPY_BUTTON + '</div></li>'
                         + '<li>Run <code>ls</code> now</li><li><code>a</code> and <code>b</code></li></ol>')
        # A showrunner reply or answer shows a command line as a code block; a span inside a sentence stays inline.
        for text, expected in (
            ("Run this:\n`git push origin --delete a <b>`\nThen check.",
             '<p>Run this:</p><div class="code-block"><pre><code>git push origin --delete a &lt;b&gt;</code></pre>'
             + page_frame.COPY_BUTTON + '</div><p>Then check.</p>'),
            ("Run `ls` now.", '<p>Run <code>ls</code> now.</p>'),
        ):
            with self.subTest(text=text):
                self.assertEqual(change_browser.answer_html(text), expected)

        command = "git log --grep='Choices: <subject>'"
        command_line = f"On natedev:\n`{command}`"
        block = ('<div class="code-block"><pre><code>' + html.escape(command)
                 + '</code></pre>' + page_frame.COPY_BUTTON + '</div>')
        for section, question in (
            ("lead", command_line),
            ("after items", "1. Read the title.\n2. Check the log.\n\n" + command_line),
            ("choices", "Choices: " + command_line + "\nOr read the log."),
        ):
            with self.subTest(section=section):
                item = update_registration.OutstandingItem(
                    since="now", text="What does the log show?", question="What does the log show?\n\n" + question)
                body, _ = change_browser.question_parts(item)
                self.assertIn(block, body)
        title = "What does the log show?"
        item = update_registration.OutstandingItem(since="now", text=title,
            parts=update_registration.QuestionParts(ask=title, context=command_line, items=[], choices=[], recommend=""))
        self.assertEqual(change_browser.question_parts(item), ('<h2>Context</h2><p>On natedev:</p>' + block, ""))
        self.assertIn(block, change_page.review_text_html(command_line, inline=True))

    def test_shared_inline_markdown_renders_bold_headings_and_lists(self) -> None:
        text = '## Heading\n**Field:** <script> & ready\n- **Owner:** morty\n1. **Next:** `run`'
        expected = ('<h2>Heading</h2><p><strong>Field:</strong> &lt;script&gt; &amp; ready</p>'
                    + '<ul><li><strong>Owner:</strong> morty</li></ul>'
                    + '<ol><li><strong>Next:</strong> <code>run</code></li></ol>')
        self.assertEqual(change_page.review_text_html(text, inline=True), expected)
        self.assertEqual(change_browser.question_paragraphs(text), expected)
        self.assertEqual(change_page.review_text_html('## **Title** ###', inline=True), '<h2><strong>Title</strong></h2>')
        self.assertEqual(change_page.inline_html('**Use `a <b>` now** and `**literal**`'),
                         '<strong>Use <code>a &lt;b&gt;</code> now</strong> and <code>**literal**</code>')
        self.assertEqual(change_page.inline_html('**One** and **Two**'), '<strong>One</strong> and <strong>Two</strong>')
        self.assertEqual(change_page.inline_html('**a `**` b**'), '<strong>a <code>**</code> b</strong>')
        self.assertEqual(change_page.inline_html('** ** and unmatched **word'), '** ** and unmatched **word')

    def test_shared_inline_markdown_preserves_literal_urls_and_paths(self) -> None:
        for text, expected in (
            ('https://example.org/a**b**c',
             '<a href="https://example.org/a**b**c" target="_top">https://example.org/a**b**c</a>'),
            ('src/**/test/**/file.py', 'src/**/test/**/file.py'),
            ('**word** and **Field:** ready', '<strong>word</strong> and <strong>Field:</strong> ready'),
        ):
            with self.subTest(text=text):
                self.assertEqual(change_page.inline_html(text), expected)
                self.assertEqual(change_browser.question_paragraphs(text), '<p>' + expected + '</p>')

    def test_shared_inline_markdown_uses_bold_boundaries_and_code_before_urls(self) -> None:
        for text, expected in (
            ('Use **read/write** mode.', '<p>Use <strong>read/write</strong> mode.</p>'),
            ('## **Read/write**', '<h2><strong>Read/write</strong></h2>'),
            ('https://example.org/`id`',
             '<p><a href="https://example.org/" target="_top">https://example.org/</a><code>id</code></p>'),
            ('(**read/write**).', '<p>(<strong>read/write</strong>).</p>'),
            ('word**bold** and **bold**word', '<p>word**bold** and **bold**word</p>'),
            ('** word** and **word **', '<p>** word** and **word **</p>'),
            ('**Use src/**/test/**/file.py now**', '<p><strong>Use src/**/test/**/file.py now</strong></p>'),
        ):
            with self.subTest(text=text):
                self.assertEqual(change_page.review_text_html(text, inline=True), expected)
                self.assertEqual(change_browser.question_paragraphs(text), expected)

    def test_shared_inline_markdown_requires_content_and_keeps_url_endings(self) -> None:
        for text, expected in (
            ('src/{**/test/**,other}/file.py', 'src/{**/test/**,other}/file.py'),
            ('**https://example.org**',
             '<strong><a href="https://example.org" target="_top">https://example.org</a></strong>'),
            ('Mask: ****', 'Mask: ****'),
            ('https://example.org/a`tail',
             '<a href="https://example.org/a`tail" target="_top">https://example.org/a`tail</a>'),
        ):
            with self.subTest(text=text):
                self.assertEqual(change_page.inline_html(text), expected)
                self.assertEqual(change_browser.question_paragraphs(text), '<p>' + expected + '</p>')

    def test_code_copy_markup_keeps_code_text_separate_from_the_control(self) -> None:
        code = '  first <tag> & value\tsecond  '
        rendered = change_browser.item_html('`' + code + '`')
        self.assertIn('<pre><code>' + html.escape(code) + '</code></pre>' + page_frame.COPY_BUTTON, rendered)
        self.assertEqual(rendered.count(page_frame.COPY_BUTTON), 1)
        self.assertIn('type="button" data-copy-code aria-label="Copy code" title="Copy"', rendered)
        inline = change_page.document(change_page.inline_html('Run `sudo systemctl start session.mount`.')).decode()
        self.assertNotIn(page_frame.COPY_BUTTON, inline)
        self.assertIn('<code>sudo systemctl start session.mount</code>', inline)
        plain = change_page.review_html('Keep this proof text.')
        self.assertEqual(plain, '<p>Keep this proof text.</p>')
        self.assertIn(plain, change_page.document(plain).decode())
        self.assertNotIn(page_frame.COPY_BUTTON, change_page.document(plain).decode())

    def test_question_commands_stay_inside_the_item_that_ends_with_a_colon(self) -> None:
        for block, code in (("```sh\nprintf '<check>'\n```", "printf '<check>'"),
                            ("`printf '<check>'`", "printf '<check>'")):
            for form in ("parts continuation", "parts entry", "one text"):
                with self.subTest(block=block, form=form):
                    item = update_registration.OutstandingItem(since="now", text="Check the steps?")
                    if form.startswith("parts"):
                        items = (["Read the title.", "Run this:\n\n" + block, "Read the result."]
                                 if form == "parts continuation" else
                                 ["Read the title.", "Run this:", block, "Read the result."])
                        item["parts"] = update_registration.QuestionParts(ask="Check the steps?", context="",
                            items=items, recommend="", choices=[])
                    else:
                        item["question"] = "Check the steps?\n\n1. Read the title.\n2. Run this:\n\n" + block + "\n3. Read the result."
                    body, _ = change_browser.question_parts(item)
                    entries = [match.group(1) for match in re.finditer(r"<li>(.*?)</li>", body, re.DOTALL)]
                    self.assertEqual(len(entries), 3)
                    self.assertEqual(entries[0], "Read the title.")
                    self.assertEqual(entries[2], "Read the result.")
                    self.assertTrue(entries[1].startswith('Run this:<div class="code-block"><pre><code>'))
                    self.assertIn("<pre><code>" + html.escape(code) + "</code></pre>", entries[1])
                    self.assertEqual(entries[1].count(page_frame.COPY_BUTTON), 1)
                    self.assertNotIn("```", body)

    def test_question_item_numbers_and_blank_lines_inside_code_do_not_split_the_list(self) -> None:
        for block in ("```text\n1. code line\n\n2. code line\n```", "`1. code line 2. code line`"):
            for final in (False, True):
                with self.subTest(block=block, final=final):
                    text = ("1. Read the title.\n2. Run this:\n\n" + block
                            + ("\n\nContext after the list." if final else "\n3. Read the result."))
                    lead, items, trailing = change_browser.numbered_run(text)
                    self.assertEqual(lead, "")
                    self.assertEqual(len(items), 2 if final else 3)
                    self.assertEqual(items[1], "Run this:\n\n" + block)
                    self.assertEqual(trailing, "Context after the list." if final else "")
                    body, _ = change_browser.text_sections(text)
                    self.assertEqual(body.count("<li>"), 2 if final else 3)
                    self.assertEqual(body.count(page_frame.COPY_BUTTON), 1)

    def test_reviewed_question_without_a_question_mark_uses_its_first_sentence_as_the_title(self) -> None:
        item = update_registration.OutstandingItem(since="now", text="Stored summary",
            reviewed="Check the title. Keep this context once.\n\nCan the later paragraph stay in the body?")
        title, context = change_browser.question_text(item)
        self.assertEqual(title, "Check the title.")
        self.assertEqual(context, "Keep this context once.\n\nCan the later paragraph stay in the body?")
        body, _ = change_browser.question_parts(item)
        self.assertNotIn(title, body)
        self.assertEqual(body.count("Keep this context once."), 1)
        self.assertEqual(body.count("Can the later paragraph stay in the body?"), 1)
        for reviewed in ("Check the title. keep this context once.", "Check the title! keep this context once."):
            item["reviewed"] = reviewed
            self.assertEqual(change_browser.question_text(item), (reviewed, ""))
        for reviewed in ("Check the title. Keep this context once.", "Check the title! Keep this context once."):
            item["reviewed"] = reviewed
            self.assertEqual(change_browser.question_text(item), (reviewed[:16], "Keep this context once."))
        item["reviewed"] = "Keep this question? Keep the present title rule.\n\nContext."
        self.assertEqual(change_browser.question_text(item),
                         ("Keep this question? Keep the present title rule.", "Context."))

    def test_question_parts_show_as_sections_with_choice_buttons(self) -> None:
        parts = update_registration.QuestionParts(
            ask="Approve both page changes to land?", context="Two changes wait.",
            items=["AWS filter\nAfter: http://h:1/i", "Memory <bar>"], recommend="go for both",
            choices=["go for both", 'no "yet"'])
        item = update_registration.OutstandingItem(
            since="2026-11-15T08:00", text="Approve both?", question="joined", parts=parts)
        body, choices = change_browser.question_parts(item)
        self.assertEqual(body, '<p class="question-ask">Approve both page changes to land?</p>'
                         + '<h2>Context</h2><p>Two changes wait.</p><h2>Items</h2><ol class="question-items">'
                         + '<li>AWS filter<br>After: <a href="http://h:1/i" target="_top">http://h:1/i</a></li>'
                         + '<li>Memory &lt;bar&gt;</li></ol><h2>Recommended</h2><p>go for both</p>')
        self.assertEqual(choices, '<fieldset class="question-choices"><legend>Choices</legend>'
                         + '<label><input type="radio" name="choice" value="go for both"><span>go for both</span></label>'
                         + '<label><input type="radio" name="choice" value="no &quot;yet&quot;"><span>no &quot;yet&quot;</span></label>'
                         + '</fieldset>')
        parts["ask"] = "approve both"
        parts["context"] = parts["recommend"] = ""
        parts["items"] = parts["choices"] = []
        self.assertEqual(change_browser.question_parts(item), ("", ""))
        del item["parts"]
        self.assertEqual(change_browser.question_parts(item), ("", ""))

    def test_open_question_forms_use_short_titles_and_separate_context(self) -> None:
        parts = update_registration.QuestionParts(ask="Keep the name?", context="First paragraph.\n\nSecond paragraph.",
            items=["First item", "Second item"], recommend="Keep it", choices=["Keep it", "Change it"])
        cases: tuple[tuple[str, update_registration.OutstandingItem, str, int], ...] = (
            ("parts", update_registration.OutstandingItem(since="2026-11-15T20:05", text="Keep the name?", parts=parts), "Keep the name?", 2),
            ("reviewed only", update_registration.OutstandingItem(since="2026-11-15T20:05", text=MEMORY_BAR_RAW,
                reviewed=MEMORY_BAR_REVIEWED), MEMORY_BAR_ASK, 3),
            ("raw one line", update_registration.OutstandingItem(since="2026-11-15T20:05", text="Stored summary",
                question="Keep the name? First paragraph. Second paragraph."), "Keep the name?", 0),
            ("raw choices", update_registration.OutstandingItem(since="2026-11-15T20:05", text=MEMORY_BAR_RAW,
                question=MEMORY_BAR_RAW), MEMORY_BAR_ASK, 3),
        )
        owner = staff.StaffId("owner")
        for name, item, title, choices in cases:
            with self.subTest(form=name):
                record = update_registration.QuestionRecord(Path("/unused/question.md"), owner, owner, item, "open")
                question = change_browser.WaitingQuestion("q1", "owner", record, Path("/unused/production.md"), owner, "asker")
                section = change_browser.question_section(question, change_page.ReviewBrowser("private"), 4)
                self.assertEqual(section.count(title), 1)
                self.assertIn(f'<h1>{title}</h1>', section)
                self.assertEqual(section.count('name="choice"'), choices)
                self.assertNotIn("Asked by", section)
                self.assertIn('<dl class="change-details"><dt>source:</dt><dd>asker</dd>'
                              + '<dt>date:</dt><dd>2026-11-15</dd><dt>time:</dt><dd>20:05</dd></dl>', section)
                if name in ("parts", "raw one line"):
                    self.assertIn('<p>First paragraph.</p><p>Second paragraph.</p>', section)
                if name == "raw choices":
                    self.assertIn('<h2>Recommended</h2><p>&#x27;Compiler cache&#x27;, because it names the contents.</p>', section)
                    self.assertIn('Your own name: the resources unit puts your name on the block.', section)

    def test_reviewed_presence_and_ambiguous_choices_do_not_restore_raw_text_or_invent_buttons(self) -> None:
        item = update_registration.OutstandingItem(since="now", text="Stored summary",
            question="Do not show this raw question? Raw text.", reviewed="Reviewed question?\n\nOne paragraph.\n\nAnother paragraph.")
        self.assertEqual(change_browser.question_parts(item), ('<p>One paragraph.</p><p>Another paragraph.</p>', ""))
        item["reviewed"] = ""
        self.assertEqual(change_browser.question_parts(item), ("", ""))
        _ = item.pop("reviewed")
        item["question"] = "Keep it? Choices: yes = keep; no = drop. Recommended: yes"
        self.assertEqual(change_browser.question_parts(item),
            ('<h2>Choices</h2><ul><li>yes = keep</li><li>no = drop.</li></ul><h2>Recommended</h2><p>yes</p>', ""))

    def test_title_uses_the_first_question_sentence_and_context_keeps_earlier_sentences(self) -> None:
        item = update_registration.OutstandingItem(since="now", text="Stored summary",
            question="A change waits. Keep it? use this name. Is that clear?")
        self.assertEqual(change_browser.question_text(item), ("Keep it?", "A change waits.\n\nuse this name. Is that clear?"))


    def test_one_text_question_shows_items_choices_and_recommendation_as_sections(self) -> None:
        body, choices = change_browser.text_sections(
            "Check two things. 1) A <b> shows; 2) One click works. It takes a minute. "
            + "Choices: (a) ready: launch now; (b) later: name a time. Recommended: ready, see http://h:1/i")
        self.assertEqual(body, '<p>Check two things.</p><h2>Items</h2><ol class="question-items">'
                         + '<li>A &lt;b&gt; shows</li><li>One click works.</li></ol><p>It takes a minute.</p>'
                         + '<h2>Recommended</h2><p>ready, see <a href="http://h:1/i" target="_top">http://h:1/i</a></p>')
        self.assertEqual(choices, '<fieldset class="question-choices"><legend>Choices</legend>'
                         + '<label><input type="radio" name="choice" value="ready: launch now"><span>ready: launch now</span></label>'
                         + '<label><input type="radio" name="choice" value="later: name a time."><span>later: name a time.</span></label>'
                         + '</fieldset>')
        with self.subTest("choices without numbers show as text"):
            self.assertEqual(change_browser.text_sections("Keep it? Choices: yes = keep; no = drop. Recommended: yes"),
                             ('<p>Keep it?</p><h2>Choices</h2><ul><li>yes = keep</li><li>no = drop.</li></ul>'
                              + '<h2>Recommended</h2><p>yes</p>', ""))
        with self.subTest("numbers out of order are not items"):
            self.assertEqual(change_browser.text_sections("Phase 2. Then 1) only one item."),
                             ("<p>Phase 2.</p><p>Then 1) only one item.</p>", ""))
        with self.subTest("lines: a blank line ends the last item"):
            self.assertEqual(change_browser.text_sections("Pick one.\n\nChoices:\n1. Add it. Then measure.\n2. Keep it.\n\nMeanwhile I port."),
                             ('<p>Pick one.</p><p>Meanwhile I port.</p>',
                              '<fieldset class="question-choices"><legend>Choices</legend>'
                              + '<label><input type="radio" name="choice" value="Add it. Then measure."><span>Add it. Then measure.</span></label>'
                              + '<label><input type="radio" name="choice" value="Keep it."><span>Keep it.</span></label></fieldset>'))
        with self.subTest("1. items"):
            self.assertEqual(change_browser.text_sections("Steps: 1. open 2. close")[0],
                             '<p>Steps:</p><h2>Items</h2><ol class="question-items"><li>open</li><li>close</li></ol>')

class ChangePageTests(unittest.TestCase):
    def test_change_pages_use_the_test_showrunner_kind_in_feedback(self) -> None:
        self.set_up_review(changes=1)
        record = staff.snapshot()
        owner = record.by_id(self.showrunner_id)
        assert owner is not None
        members = replace(record, rows=tuple(replace(row, kind="test_showrunner") if row == owner else row
                                             for row in record.rows))
        route = change_routing.ShowrunnerOwnChange(owner.id, owner.name)
        page = change_page.AssignedReviewPage(self.review_list, self.production, ("C1",), "test-form", route)
        status = change_page.DeliveryStatus(self.root)
        row = change_page.answer_row(page, "C1")
        question = change_page.CompletedFeedback("test-feedback", "Check the result.", "Check passed.")
        with status.locked():
            slots = replace(status.slots(page, "C1"), question=question)
            status.write_slots(page, "C1", slots)
        with patch.object(staff, "snapshot", return_value=members):
            standalone_page = change_page.ReviewPage(self.review_list, self.production, ("C1",), "test-form")
            standalone = change_page.render(standalone_page, status).decode()
            browser = change_browser.section(change_browser.WaitingChange("test/C1", owner.name, page, row, slots),
                                             2, names=staff_names.StaffNames(members))
        for body in (standalone, browser):
            self.assertIn("test_showrunner: Check passed.", body)
            self.assertNotIn("Showrunner: Check passed.", body)

    def test_legacy_question_sources_have_role_colors_and_free_names_stay_plain(self) -> None:
        key = self.file_user_question("Read this result?", asker=self.unit)
        body = self.browser("questions")[2]
        self.assertIn(key, body)
        self.assertIn('<label for="review-showrunner"><span class="staff-name" data-color-text="role.showrunner"'
                      + ' style="color:#a379fd">Showrunner:</span></label>', body)
        self.assertRegex(body, r'data-color-text="role.showrunner"[^>]*>page-owner</span>')
        self.assertRegex(body, r'data-color-text="role.unit-director"[^>]*>builder-unit</span>')
        self.assertNotRegex(body, r'class="staff-name"[^>]*>nate</span>')
        browser = change_page.ReviewBrowser('private', kind='questions')
        question = next(item for item in change_browser.prepare(browser, change_page.DeliveryStatus(self.root)).questions
                        if item.key == key)
        unknown = replace(question, asker='nate', record=replace(question.record, asker=staff.StaffId('nate')))
        self.assertIn('<dt>source:</dt><dd>nate</dd>', change_browser.question_section(unknown, browser, 2))

    temporary: Path = Path()
    root: Path = Path()
    repo: Path = Path()
    production: Path = Path()
    review_list: Path = Path()
    page_path: str = ""
    page: change_page.ReviewPage = change_page.ReviewPage(Path(), Path(), (), "")
    port: int = 0
    unit: staff.StaffRow
    showrunner_id: staff.StaffId = staff.StaffId("")
    raw_messages: list[tuple[str, str, str]]
    messages: list[tuple[str, str, str]] = []
    delivery_done: threading.Event = threading.Event()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.raw_messages = []
        self.unit = staff.StaffRow(staff.StaffId(""), "unit", "", staff.StaffRoot(), current_session=staff.StaffId(""), unit_type=staff.UnitDetails("direct"))

    def command(self, module: ModuleType, main: Callable[[list[str]], int],
                arguments: list[str], *, in_process: bool = False) -> subprocess.CompletedProcess[str]:
        # A boundary test can run a call in the test process when a real process call proves the same behavior.
        if process_boundary_for_case(self) and not in_process:
            return subprocess.run([str(Path(__file__).resolve().parents[1] / "lib/py"),
                                   "-m", "scripts.console_text.test_support", str(module.__file__), *arguments],
                                  capture_output=True, text=True, check=False)
        return invoke_cli(module, lambda: main(arguments), arguments, dict(os.environ), Path.cwd())

    def test_both_pages_show_lists_in_the_question_answer_and_check(self) -> None:
        item = change_review.Visible('Numbered moves', 'Steps\n- Click <one>\n- Click two\n\nFinish', 'Result')
        _ = change_review.edit_row(self.review_list, 'C1', item, date(2026, 11, 5), self.production, image=fixture_row_image(self.review_list, 'C1'))
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, 'C1', 'Which steps?\n1. First\n2. Second')
        assert isinstance(question, change_page.QuestionDelivery)
        self.assertTrue(status.answer_question(self.page, 'C1', question.question_id, 'Use these:\n- One\n- Two'))
        for content in (change_page.render(self.page, status).decode(),
                        change_browser.render(change_page.ReviewBrowser('token'), status).decode()):
            with self.subTest(page=content[:80]):
                self.assertIn('<p>Steps</p>', content)
                self.assertIn('<ul><li>Click &lt;one&gt;</li><li>Click two</li></ul>', content)
                self.assertIn('<p>Finish. You see: Result</p>', content)
                self.assertIn('<h2>Question</h2><p>Which steps?</p><ol><li>First</li><li>Second</li></ol>', content)
                self.assertIn('<h2>Answer</h2><p>Use these:</p><ul><li>One</li><li>Two</li></ul>', content)

    def test_both_pages_copy_question_feedback_and_answer_code_without_boxing_plain_text(self) -> None:
        code = '{\n  "layout": "compact"\n}'
        fenced = 'Check this example.\n\n```json\n' + code + '\n```\n\nRead the result.'
        status = change_page.DeliveryStatus(self.root)
        for feedback in (False, True):
            for answer in (fenced, 'First line\nSecond line'):
                with self.subTest(feedback=feedback, answer=answer):
                    row_id = 'C3' if feedback else 'C1'
                    question = status.ask(self.page, row_id, fenced, kind='feedback' if feedback else 'question')
                    assert isinstance(question, change_page.QuestionDelivery)
                    self.assertTrue(status.answer_question(self.page, row_id, question.question_id, answer))
                    selected = change_page.render(replace(self.page, rows=(row_id,)), status).decode()
                    browser = self.browser()[2]
                    for page in (selected, browser):
                        self.assertEqual(page.count(page_frame.BUTTON_STATES), 1)
                    section = re.search(r'<section\b[^>]*data-key="page-owner/' + row_id
                                        + r'"[^>]*>(.*?)</section>', browser, re.DOTALL)
                    assert section is not None
                    for body in (selected, section[1]):
                        blocks = [html.unescape(match[1]) for match in re.finditer(r'<pre><code>(.*?)</code></pre>', body, re.DOTALL)]
                        self.assertEqual(blocks, [code, code] if answer == fenced else [code])
                        self.assertEqual(body.count(page_frame.COPY_BUTTON), len(blocks))
                        self.assertEqual(body.count('<pre>'), len(blocks))
                        if answer != fenced:
                            prefix = ('<span class="staff-name" data-color-text="role.showrunner" style="color:#a379fd">'
                                      'Showrunner:</span> ') if feedback else ''
                            self.assertIn('<p>' + prefix + answer + '</p>', body)
                    status.write_slots(self.page, row_id, change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery()))

    def test_both_pages_keep_a_plain_two_line_check_in_one_paragraph(self) -> None:
        item = change_review.Visible('Numbered moves', 'First line\nSecond line', 'Result')
        _ = change_review.edit_row(self.review_list, 'C1', item, date(2026, 11, 5), self.production, image=fixture_row_image(self.review_list, 'C1'))
        row = change_page.answer_row(self.page, 'C1')
        selected = change_page.render(self.page, change_page.DeliveryStatus(self.root)).decode()
        change = change_browser.WaitingChange('page-owner/C1', 'page-owner',
                                             change_routing.UnavailableProduction(self.review_list), row)
        for body in (selected, change_browser.section(change, 5)):
            self.assertIn('<p>First line\nSecond line. You see: Result</p>', body)
            self.assertNotIn('<pre>', body)
        self.assertIn('p{white-space:pre-wrap;', selected)

    def test_answer_question_saves_a_failed_draft_in_its_simple_form(self) -> None:
        """List 2495: an answer to a question of nate is never refused; it saves at the first call."""
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "What happens next?")
        assert isinstance(question, change_page.QuestionDelivery)
        arguments = ["answer-question", "--production", "page-owner", "--list", str(self.review_list),
                     "--row", "C1", "--question", question.question_id, "--text"]
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.temporary / "notify")}),
              calling_as(self.showrunner_id), rewriting_reader("The window stays open.")):
            self.assertEqual(change_page.main([*arguments, "Read /tmp/report.txt."]), 0)
            saved = status.slots(self.page, "C1").question
            self.assertEqual(saved, change_page.AnsweredQuestion(
                question.question_id, question.text, "The window stays open."))
            # A repeat with the same original words is a success with no second save.
            self.assertEqual(change_page.main([*arguments, "Read /tmp/report.txt."]), 0)
            self.assertEqual(status.slots(self.page, "C1").question, saved)

    def test_a_refused_reply_behind_an_ssh_exit_of_zero_is_not_saved(self) -> None:
        arguments = ["answer-question", "--item", new_item_dialog.KEY_PREFIX + "fixture", "--question", "fixture",
                     "--machine", "mac", "--text", "The window stays open."]
        unknown = ("change page: mac gave no exit code. The result is not known. "
                   + "Read the item before you send the answer again. Your words were:\nThe window stays open.\n"
                   + "The agent that has the item answers with:\n"
                   + change_page.reply_command(new_item_dialog.KEY_PREFIX + "fixture", "fixture", "mac") + "\n")
        self.assertIn(" --machine mac ", unknown)
        for ssh_status, output, errors, expected in (
                (0, "\nrc=1\n", "change page: The question changed.\n", (1, "", "change page: The question changed.\n")),
                (0, "Answered\n\nrc=0\n", "", (0, "Answered\n", "")),
                (0, "Answered\n", "", (1, "", unknown)), (0, "Answered\n\nrc=x\n", "", (1, "", unknown)),
                (255, "", "ssh: No route\n", (255, "", "ssh: No route\n" + unknown))):
            reply = subprocess.CompletedProcess(["ssh"], ssh_status, output, errors)
            shown, failed = StringIO(), StringIO()
            with (self.subTest(ssh_status=ssh_status, output=output), patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "machine_alias", return_value=remote.MachineAlias("mac")),
                  patch.object(remote, "this_machine", return_value="natedev"),
                  patch.object(subprocess, "run", return_value=reply) as run,
                  redirect_stdout(shown), redirect_stderr(failed)):
                code = change_page.main(arguments)
            self.assertEqual((code, shown.getvalue(), failed.getvalue()), expected)
            run.assert_called_once()
            # The Mac needs the code to know which wait the command is for.
            self.assertIn("--question=fixture", cast(list[str], run.call_args.args[0])[-1])

    def test_a_refusal_before_the_forward_keeps_the_machine_of_the_command(self) -> None:
        key = new_item_dialog.KEY_PREFIX + "bug/owner/I1/request"
        words = "I made a new item."
        for name, alias, reason, sent in (
                ("no item number", remote.MachineAlias("mac"), new_item_answer.REFUSAL, words),
                ("no route", remote.MachineNameRefused("The Mac has no route."), "The Mac has no route.", "The window stays open.")):
            with (self.subTest(name=name), patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(remote, "machine_alias", return_value=alias),
                  patch.object(remote, "this_machine", return_value="natedev"),
                  patch.object(subprocess, "run") as run, redirect_stderr(StringIO()) as errors):
                self.assertEqual(change_page.main(["answer-question", "--item", key, "--question", "I1", "--machine", "mac",
                                                   "--text", sent]), 1)
            run.assert_not_called()
            self.assertEqual(errors.getvalue(), f"change page: {reason}\nThe answer is not saved. Your words were:\n{sent}\n"
                             + "The agent that has the item answers with:\n~/.claude/scripts/lib/py "
                             + "~/.claude/scripts/review_links/change_page.py answer-question --item " + key
                             + " --question I1 --machine mac --text '<your answer>'\n")

    def test_reply_reader_runs_before_the_delivery_lock_and_fits_the_ssh_timeout(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "What happens next?")
        assert isinstance(question, change_page.QuestionDelivery)
        words = "The window stays open."
        with (patch.object(status, "locked", wraps=status.locked) as locked,
              patch.object(review, "review_question") as reader):
            def replace_question(*_args: object, **_kwargs: object) -> review.QuestionAccepted:
                locked.assert_not_called()
                slots = status.slots(self.page, "C1")
                assert isinstance(slots.question, change_page.OpenQuestion)
                replacement = replace(slots.question, question_id="new-question")
                with status.locked():
                    status.write_slots(self.page, "C1", replace(slots, question=replacement))
                return review.QuestionAccepted(words)

            reader.side_effect = replace_question
            with self.assertRaisesRegex(question_record.AnswerRefused, "does not match"):
                _ = status.answer_question(self.page, "C1", question.question_id, words)
            saved = status.slots(self.page, "C1").question
            assert isinstance(saved, change_page.OpenQuestion)
            self.assertEqual(saved.question_id, "new-question")

        _ = write_config_fixture(conf.path("notify"), "review_timeout_seconds=113\n")
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "machine_alias", return_value=remote.MachineAlias("mac")),
              patch.object(remote, "this_machine", return_value="natedev"),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "\nrc=0\n", "")) as ssh):
            self.assertEqual(change_page.main([
                "answer-question", "--machine", "mac", "--item", "submission/question/owner/item/request",
                "--question", question.question_id, "--text", words,
            ]), 0)
        self.assertEqual(ssh.call_args.kwargs["timeout"], 143)

    def test_answer_question_saves_the_words_when_the_reader_gives_no_rewrite(self) -> None:
        """List 2495: a model refusal with no rewrite saves the words as given, at the first call."""
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "What happens next?")
        assert isinstance(question, change_page.QuestionDelivery)
        arguments = ["answer-question", "--production", "page-owner", "--list", str(self.review_list),
                     "--row", "C1", "--question", question.question_id, "--text"]
        first = "The page changes."
        with (calling_as(self.showrunner_id),
              patch.object(review, "review_question", return_value=review.QuestionReviewFailed(first, ("Name the change.",)))):
            self.assertEqual(change_page.main([*arguments, first]), 0)
        self.assertEqual(status.slots(self.page, "C1").question,
                         change_page.AnsweredQuestion(question.question_id, question.text, first))

    def test_an_answer_on_a_change_has_the_name_of_the_agent_that_ran_the_command(self) -> None:
        outsider = fixture_member("producer", name="outsider")
        status = change_page.DeliveryStatus(self.root)
        words = "The wide layout fits."
        for row, target in (("C1", ["--item", "page-owner/C1"]),
                            ("C2", ["--production", "page-owner", "--list", str(self.review_list), "--row", "C2"])):
            with self.subTest(row=row):
                question = status.ask(self.page, row, "Which layout fits?")
                assert isinstance(question, change_page.QuestionDelivery)
                command = ["answer-question", *target, "--question", question.question_id, "--text", words]
                waiting, table = status.slots(self.page, row).question, self.review_list.read_bytes()
                for session, reason in ((outsider.current_session, "can answer this change."),
                                        ("", "The current session has no staff row.")):
                    errors = StringIO()
                    with (patch.dict(os.environ, {"CODEX_THREAD_ID": session, "CLAUDE_CODE_SESSION_ID": ""}),
                          redirect_stderr(errors)):
                        self.assertEqual(change_page.main(command), 1)
                    self.assertIn(reason, errors.getvalue())
                    self.assertIn(words, errors.getvalue())
                    self.assertEqual((status.slots(self.page, row).question, self.review_list.read_bytes()), (waiting, table))
                with calling_as(self.unit.id):
                    self.assertEqual(change_page.main(command), 0)
                cells = next(cells for cells in change_review.review_rows(self.review_list) if cells["#"] == row)
                event = review_events.decode(cells["Review log"])[-1]
                self.assertEqual((event.who, event.words), (self.unit.id, "Answer: " + words))
                saved = next(item for item in review_items.read(self.root) if item.key == f"page-owner/{row}")
                assert isinstance(saved.source, review_items.ChangeSource)
                self.assertEqual(saved.source.answered_by, self.unit.id)

    def test_an_unreadable_review_item_does_not_stop_an_answer_on_a_change(self) -> None:
        question = change_page.DeliveryStatus(self.root).ask(self.page, "C2", "Which layout fits?")
        assert isinstance(question, change_page.QuestionDelivery)
        words = "The wide layout fits."
        command = ["answer-question", "--production", "page-owner", "--list", str(self.review_list), "--row", "C2",
                   "--question", question.question_id, "--text", words]
        table = self.review_list.read_bytes()
        for caller, code in ((fixture_member("producer", name="outsider").id, 1), (self.unit.id, 0)):
            errors = StringIO()
            with (self.subTest(code=code), calling_as(caller), redirect_stderr(errors),
                  patch.object(change_page, "_change_answer_item", side_effect=ValueError("damaged item"))):
                self.assertEqual(change_page.main(command), code)
                self.assertIn("The Review item cannot be read: damaged item", errors.getvalue())
                if code:
                    self.assertIn("can answer this change.", errors.getvalue())
                    self.assertIn(words, errors.getvalue())
                    self.assertEqual(self.review_list.read_bytes(), table)
        cells = next(cells for cells in change_review.review_rows(self.review_list) if cells["#"] == "C2")
        self.assertEqual(review_events.decode(cells["Review log"])[-1].who, self.unit.id)

    def test_native_review_replies_release_the_delivery_lock_and_recheck_the_question(self) -> None:
        from scripts.production import investigation

        report = investigation.write_record(self.unit.id, "Why did it stop?", "Find the cause.",
                                    waiting_why="The owner must find the cause.")
        keys = (self.file_user_question(), f"investigation/{report.owner}/{report.id}")
        status = change_page.DeliveryStatus(self.root)
        words = "The new layout is ready."
        for key in keys:
            with self.subTest(key=key):
                item = next(item for item in review_items.read(self.root) if item.key == key)
                followup = "Check the new layout."
                if isinstance(item.source, review_items.QuestionSource):
                    delivery, _ = review_actions.question_action(item, "question", followup, status)
                else:
                    delivery, _ = review_actions.investigation_action(item, "question", followup, status)
                assert isinstance(delivery, change_page.MessageDelivery)
                delivery = review_actions.track_question(delivery, key, followup, status)
                change_page.deliver(delivery, status)
                page, row = delivery.page, delivery.row
                slots = status.slots(page, row)
                assert isinstance(slots.question, change_page.OpenQuestion)
                original = slots.question
                source = page.review_list
                before = source.read_bytes()

                def read_draft(*_args: object, **_kwargs: object) -> review.QuestionAccepted:
                    with (self.root / ".review-link-delivery.lock").open("r") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with status.locked():
                        replacement = replace(original, question_id="replacement")
                        status.write_slots(page, row, replace(slots, question=replacement))
                        path = status.path(page, row)
                        fields = delivery_state.read_fields(path)
                        _ = fields.pop("earlier_questions", None)
                        _ = path.write_text(json.dumps(fields))
                    return review.QuestionAccepted(words)

                with patch.object(review, "review_question", side_effect=read_draft) as reader:
                    with self.assertRaisesRegex(question_record.AnswerRefused, "does not match"):
                        _ = change_page.answer_item(key, words, original.question_id, status)
                reader.assert_called_once()
                self.assertEqual(source.read_bytes(), before)
                self.assertEqual(status.slots(page, row).question, replace(original, question_id="replacement"))

                with status.locked():
                    status.write_slots(page, row, slots)
                with patch.object(review, "review_question", return_value=review.QuestionAccepted(words)) as reader:
                    self.assertTrue(change_page.answer_item(key, words, original.question_id, status))
                    self.assertFalse(change_page.answer_item(key, words, original.question_id, status))
                reader.assert_called_once()
                self.assertIn(words, source.read_text())
                self.assertEqual(status.slots(page, row).question,
                                 change_page.AnsweredQuestion(original.question_id, original.text, words))

    def log_sent_question(self, delivery: change_page.MessageDelivery, message: str, *, reference: str = "") -> None:
        path = self.temporary / "state/message/log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        key = change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt)
        entry = {"from": change_page.SENDER, "outcome": "sent", "key": key, "text": message,
                 "time": datetime.now().astimezone().isoformat()}
        if reference:
            entry["review_ask"] = reference
        # send.py adds a Review Ask to the Ask log once the first read has made that log.
        for log_path in (path, path.with_name(review_hold.REVIEW_ASK_LOG)):
            if log_path == path or log_path.exists() and review_hold.is_review_ask(message):
                with log_path.open("a", encoding="utf-8") as log:
                    _ = log.write(json.dumps(entry) + "\n")

    def test_answer_question_saves_three_replies_when_the_first_arrives_last(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        prompts = ("For: the narrow screen\n\nWhich layout is ready?", "Where is its preview?", "Who checked it?")
        answers = ("The wide layout is ready.\n\nIt has room for all controls.", "The preview is attached.", "Bob checked it.")
        members = staff.snapshot()

        def question_item() -> review_items.ReviewItem:
            item, = review_items.read(self.root, members=members, reply_target=key)
            return review_items.read_current(self.root, item, members)

        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        answer_sources.file_saved_question(item.source.record, members)
        target = review_actions.studio_question_target(question_item())
        list_id = f"L{target.number}"

        def ask(prompt: str) -> str:
            item = question_item()
            assert isinstance(item.source, review_items.QuestionSource)
            record = item.source.record
            route = change_browser.question_route(record, members)
            delivery, _ = review_actions.studio_question_action(
                item, record, "question", prompt, status, route, target, verify_revision=question_item)
            change_page.deliver(delivery, status)
            page = review_actions.delivery_page(item, status)
            current = status.slots(page, page.rows[0]).question
            assert isinstance(current, change_page.OpenQuestion)
            self.log_sent_question(delivery, delivery.message)
            return current.question_id

        first, second = ask(prompts[0]), ask(prompts[1])
        page = review_actions.delivery_page(question_item(), status)
        row, = page.rows
        path = status.path(page, row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))
        third = ""

        def ask_while_reviewing(*_args: object, **_kwargs: object) -> review.QuestionAccepted:
            nonlocal third
            third = ask(prompts[2])
            return review.QuestionAccepted(answers[1])

        with patch.object(review, "review_question", side_effect=ask_while_reviewing) as review_reply:
            self.assertTrue(change_page.answer_item(key, answers[1], second, status))
        review_reply.assert_called_once()
        self.assertEqual(status.slots(page, row).question, change_page.OpenQuestion(third, prompts[2], change_page.NoDelivery()))
        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        pending = item.source.record.item.get("followup")
        assert pending is not None
        self.assertEqual(pending["text"], prompts[2])
        _ = change_page.console_folder(self.root)
        waiting_card = review_page.build_snapshot(self.root).body(key, view=review_page.ReviewBodyView.STUDIO_QUESTION)
        self.assertIn(f'"waitingWhy": "{prompts[2]}"', html.unescape(waiting_card.decode()))
        self.assertIn(f'"state": "{review_items.ReviewState.WAITING}"', html.unescape(waiting_card.decode()))
        with self.assertRaisesRegex(question_record.AnswerRefused, "does not match"):
            _ = change_page.answer_item(key, answers[0], "unknown", status)
        self.assertTrue(change_page.answer_item(key, answers[2], third, status))

        command = ["answer-question", "--item", key, "--question", first, "--text", answers[0]]
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            self.assertEqual(change_page.main(command), 0)
        before_retry = list_records.load(target.keeper, list_id)
        self.assertEqual(len(before_retry.filed_exchanges), 3)
        with patch.object(review, "review_question") as review_reply:
            self.assertFalse(change_page.answer_item(key, answers[0], first, status))
        review_reply.assert_not_called()

        stored = list_records.load(target.keeper, list_id)
        filed = [(exchange.question, exchange.answer.text) for exchange in stored.filed_exchanges
                 if isinstance(exchange.answer, list_exchange.ExchangeAnswer)]
        self.assertEqual(filed, [(prompts[i], answers[i]) for i in (1, 2, 0)])
        detail = list_page.render_item_detail(self.root, list_page.ListRecord(target.keeper, stored), status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        for answer in answers:
            for paragraph in answer.split("\n\n"):
                self.assertIn(paragraph, detail)

    def ask_for_reply_recovery(self, key: str, status: change_page.DeliveryStatus, words: str, *,
                               record_reference: bool = False,
                               from_review_page: bool = False) -> tuple[str, change_page.MessageDelivery]:
        if from_review_page:
            browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(self.root)))
            body = urlencode({"row": key, "token": change_browser.row_token(browser, key),
                              "outcome": "question", "feedback": words})
            delivery = review_page.submit(self.root, body, status).delivery
            assert isinstance(delivery, change_page.MessageDelivery)
        else:
            item, = review_items.read(self.root, reply_target=key)
            delivery, _ = review_actions.question_action(item, "question", words, status)
        question = status.slots(delivery.page, delivery.row).question
        assert isinstance(question, change_page.OpenQuestion)
        self.assertEqual(question.text, words)
        owner, = delivery.recipients
        member = staff.snapshot().by_id(owner)
        assert member is not None
        events = review_events.decode(update_registration.read_question_record(delivery.page.review_list).item.get("review_log", ""))
        reference = f"{question.question_id}:{len(events) - 1}"
        self.write_delivery_config()
        for name in ("send", "send_repeat_guard"):
            _ = write_config_fixture(self.temporary / "config" / f"{name}.conf")

        def deliver_in_fixture(recipient: str, sender: str, message: str, *options: str
                               ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            index = options.index("--review-ask")
            self.assertEqual(options[index + 1], reference)
            if not record_reference:
                options = options[:index] + options[index + 2:]
            self.assertTrue(message.endswith(change_page.reply_command(key, question.question_id)))
            result = send.send(send.parse(["--here", "--timeout", "1", "--to", recipient,
                                           "--from", sender, "--text", message, *options]))
            self.assertIn(result.outcome, ("sent", "queued", "kept"), result.detail)
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(result.outcome, result.detail, "")), result.detail

        address = str(member.current_session)
        route = send.QueuedStaffRecipient(str(owner), member.name, address)
        mailbox = send.StaffClaudeRecipient(owner, send.ConversationRecipient(send.machine(), address))
        state = self.temporary / "state/message"
        with (patch.object(send, "STATE", state),
              patch.object(send, "resolve_recipient", return_value=route),
              patch.object(send, "relay_plan", return_value=send.SessionIdWithoutLiveRecipient(mailbox)),
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "live_sessions", return_value=[]),
              patch.object(review_hold, "start_kept_delivery"),
              patch.object(unrouted_alert, "message_outcome", side_effect=deliver_in_fixture) as sender,
              patch.object(change_page, "send_message", REAL_REVIEW_SEND)):
            change_page.deliver(delivery, status)
        sender.assert_called_once()
        logged = cast(dict[str, object], json.loads((state / "log.jsonl").read_text().splitlines()[-1]))
        self.assertEqual(logged.get("review_ask", ""), reference if record_reference else "")
        return question.question_id, delivery

    def test_tracked_reply_reaches_the_second_imported_followup(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        members = staff.snapshot()
        first, delivery = self.ask_for_reply_recovery(key, status, "Which layout fits?", record_reference=True)
        path = delivery.page.review_list
        record = update_registration.read_question_record(path)
        update_registration.record_followup_reply(record.item, "The wide layout.", str(record.owner))
        assert "followups" in record.item
        record.item["followups"][-1]["question_id"] = first
        update_registration.write_question_record(record)
        answer_sources.file_saved_question(record, members)
        second, _ = self.ask_for_reply_recovery(key, status, "Who checked it?", record_reference=True)
        current = update_registration.read_question_record(path)
        source = answer_sources.conversation_source(current, members)
        assert source is not None
        keeper = source.destination.keeper
        item_id = f"L{source.destination.number}"
        saved = the_list.save_message(keeper, item_id, sender=list_exchange.Nate.USER,
                                      action=list_exchange.ConversationAction.ASK, words="Where is the preview?",
                                      request="local", recipient=current.owner, source=source.exchanges)
        assert saved is not None
        self.assertTrue(change_page.answer_item(key, "Bob checked it.", second, status))
        self.assertFalse(change_page.answer_item(key, "Bob checked it.", second, status))
        conversation = list_records.load(keeper, item_id).conversation
        assert conversation is not None
        replies = conversation.replies()
        self.assertCountEqual([(ask.words, replies[ask.id].words) for ask in conversation.messages if ask.id in replies],
                         [("Which layout fits?", "The wide layout."), ("Who checked it?", "Bob checked it.")])
        self.assertEqual(update_registration.read_question_record(path).item, current.item)

    def test_an_answer_reads_the_ask_log_and_not_the_whole_message_log(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        members = staff.snapshot()

        def question_item() -> review_items.ReviewItem:
            item, = review_items.read(self.root, members=members, reply_target=key)
            return review_items.read_current(self.root, item, members)

        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        answer_sources.file_saved_question(item.source.record, members)
        target = review_actions.studio_question_target(question_item())

        def ask(prompt: str) -> str:
            item = question_item()
            assert isinstance(item.source, review_items.QuestionSource)
            record = item.source.record
            route = change_browser.question_route(record, members)
            delivery, _ = review_actions.studio_question_action(
                item, record, "question", prompt, status, route, target, verify_revision=question_item)
            change_page.deliver(delivery, status)
            page = review_actions.delivery_page(item, status)
            current = status.slots(page, page.rows[0]).question
            assert isinstance(current, change_page.OpenQuestion)
            self.log_sent_question(delivery, delivery.message)
            return current.question_id

        state = self.temporary / "state/message"
        first = ask("Which layout is ready?")
        with patch.object(review, "review_question", return_value=review.QuestionAccepted("The wide layout.")):
            self.assertTrue(change_page.answer_item(key, "The wide layout.", first, status))
        self.assertTrue((state / review_hold.REVIEW_ASK_LOG).exists())

        second = ask("Who checked it?")
        log = state / "log.jsonl"
        read = Path.open

        def forbid_log(path: Path, *args: object, **kwargs: object) -> object:
            self.assertNotEqual(path, log, "the answer opened the whole message log")
            return cast(Callable[..., object], read)(path, *args, **kwargs)

        with (patch.object(Path, "open", forbid_log),
              patch.object(review, "review_question", return_value=review.QuestionAccepted("Bob checked it."))):
            self.assertTrue(change_page.answer_item(key, "Bob checked it.", second, status))
        page = review_actions.delivery_page(question_item(), status)
        self.assertEqual(status.slots(page, page.rows[0]).question,
                         change_page.AnsweredQuestion(second, "Who checked it?", "Bob checked it."))

    def test_review_late_reply_preserves_the_ask_line_that_starts_with_for(self) -> None:
        owner = staff.snapshot().by_id(self.showrunner_id)
        assert owner is not None
        key = self.file_user_question(asker=owner)
        status = change_page.DeliveryStatus(self.root)
        words = "For: phones\n\nWhich layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True, from_review_page=True)
        latest, delivery = self.ask_for_reply_recovery(key, status, "Which layout fits?", record_reference=True)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        fields["earlier_questions"] = {first: "Which layout fits?"}
        _ = path.write_text(json.dumps(fields))

        answer = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, answer, first, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(first, words, answer)])
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, "Which layout fits?", change_page.NoDelivery()))

    def test_review_card_puts_a_late_reply_under_its_ask(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True)
        _ = self.ask_for_reply_recovery(key, status, words, record_reference=True)
        self.assertTrue(change_page.answer_item(key, "The wide layout fits.", first, status))

        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        log = snapshot.records[key].log
        first_ask, = (index for index, event in enumerate(log) if event.feedback_request_id == first)
        late_answer, = (index for index, event in enumerate(log)
                        if event.feedback_request_id == question_path.answer_log_id(first))
        newest_ask = max(index for index, event in enumerate(log) if event.words == "question: " + words)
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertLess(indices.index(newest_ask), indices.index(first_ask))
        self.assertEqual(indices.index(late_answer), indices.index(first_ask) + 1)

    def test_review_card_keeps_the_base_layout_for_on_time_answers(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        for words, answer in (("Which layout fits?", "The wide layout fits."),
                              ("Who reviewed it?", "The owner reviewed it.")):
            identifier, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True)
            with patch.object(answer_sources, "file_saved_question"):
                self.assertTrue(change_page.answer_item(key, answer, identifier, status))

        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        card = snapshot.body(key)
        # The base card renders all log rows in reverse order.
        with patch.object(review_page, "question_log_replies", return_value={}):
            base_card = snapshot.body(key)
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', base_card)]
        self.assertEqual(indices, list(reversed(range(len(snapshot.records[key].log)))))
        self.assertEqual(card, base_card)

    def test_queue_asks_with_the_same_words_keep_their_own_replies(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        words = "Which layout fits?"
        body = urlencode({"row": key, "token": change_browser.row_token(browser, key),
                          "outcome": "question", "feedback": words})
        ask_ids: list[str] = []
        for answer in ("The wide layout fits.", "The compact layout fits."):
            delivery, _ = change_browser.submit(browser, body, status, require_question_revision=False)
            assert isinstance(delivery, change_page.MessageDelivery)
            page = delivery.page
            assert isinstance(page, change_page.UserQuestionPage)
            with patch.object(change_page, "send_to_staff", return_value=None) as sender:
                change_page.deliver(delivery, status)
            sender.assert_called_once()
            reference = cast(str, sender.call_args.kwargs["review_ask"])
            self.log_sent_question(delivery, delivery.message, reference=reference)
            identity = page.saved.get("question_id", "")
            self.assertTrue(identity)
            self.assertTrue(change_page.answer_item(key, answer, identity, status))
            ask_ids.append(identity)

        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        log = snapshot.records[key].log
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        shown = [log[index].feedback_request_id for index in indices if log[index].feedback_request_id]
        older, newer = ask_ids
        self.assertEqual(shown, [question_path.answer_log_id(newer), newer,
                                 question_path.answer_log_id(older), older])

    def test_review_card_pairs_an_old_late_reply_from_the_saved_exchange(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True)
        newest = "Who reviewed it?"
        _, delivery = self.ask_for_reply_recovery(key, status, newest, record_reference=True)
        answer = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, answer, first, status))

        record = update_registration.read_question_record(delivery.page.review_list)
        events = review_events.decode(record.item.get("review_log", ""))
        record.item["review_log"] = review_events.encode(tuple(replace(event, feedback_request_id="") for event in events))
        update_registration.write_question_record(record)
        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        log = snapshot.records[key].log
        first_ask, = (index for index, event in enumerate(log) if event.words == "question: " + words)
        newest_ask, = (index for index, event in enumerate(log) if event.words == "question: " + newest)
        late_answer, = (index for index, event in enumerate(log) if event.words == "Answer: " + answer)
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertLess(indices.index(newest_ask), indices.index(first_ask))
        self.assertEqual(indices.index(late_answer), indices.index(first_ask) + 1)

        _ = record.item.pop("reply_log_positions")
        _ = record.item.get("followups", [])[0].pop("question_id")
        update_registration.write_question_record(record)
        snapshot = review_page.build_snapshot(self.root)
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertEqual(indices, sorted(indices, reverse=True))

    def test_recorded_ask_id_wins_over_a_truncated_slot_that_matches_an_earlier_ask(self) -> None:
        owner = staff.snapshot().by_id(self.showrunner_id)
        assert owner is not None
        key = self.file_user_question(asker=owner)
        status = change_page.DeliveryStatus(self.root)
        words = "For: phones\n\nWhich layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True, from_review_page=True)
        short_words = "Which layout fits?"
        _ = self.ask_for_reply_recovery(key, status, short_words, record_reference=True)
        latest_words = "Who reviewed it?"
        latest, delivery = self.ask_for_reply_recovery(key, status, latest_words, record_reference=True)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        fields["earlier_questions"] = {first: short_words}
        _ = path.write_text(json.dumps(fields))

        answer = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, answer, first, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(first, words, answer)])
        events = review_events.decode(record.item.get("review_log", ""))
        self.assertEqual([event.words for event in events if event.feedback_request_id == first],
                         ["question: " + words])
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, latest_words, change_page.NoDelivery()))

    def test_review_card_groups_an_old_reply_with_an_id_but_no_position(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, words, record_reference=True)
        newest = "Who reviewed it?"
        _, delivery = self.ask_for_reply_recovery(key, status, newest, record_reference=True)
        answer = "The wide layout fits."
        with patch.object(answer_sources, "file_saved_question"):
            self.assertTrue(change_page.answer_item(key, answer, first, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        _ = record.item.pop("reply_log_positions")
        events = review_events.decode(record.item.get("review_log", ""))
        saved = replace(events[-1], feedback_request_id="")
        other = replace(saved, words="Answer: The wide layout has enough space.",
                        feedback_request_id=question_path.answer_log_id(first))
        for case in ("old log line", "display copy"):
            with self.subTest(case=case):
                record.item["review_log"] = review_events.encode(
                    (*events[:-1], other, saved) if case == "old log line" else events[:-1])
                update_registration.write_question_record(record)
                _ = change_page.console_folder(self.root)
                snapshot = review_page.build_snapshot(self.root)
                item = snapshot.records[key]
                first_ask, = (index for index, event in enumerate(item.log) if event.words == "question: " + words)
                late_answer, = (index for index, event in enumerate(item.log) if event.words in (answer, saved.words))
                indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
                start = indices.index(first_ask)
                expected = [first_ask]
                expected.extend(index for index, event in enumerate(item.log) if event.words == other.words)
                expected.append(late_answer)
                self.assertEqual(indices[start:start + len(expected)], expected)

    def test_earlier_ask_saves_even_when_a_newer_ask_has_identical_words(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        prompt, answer = "Which layout fits?", "The wide layout fits."

        earlier, _ = self.ask_for_reply_recovery(key, status, prompt, record_reference=True)
        newer, _ = self.ask_for_reply_recovery(key, status, prompt, record_reference=True)
        self.assertTrue(change_page.answer_item(key, answer, newer, status))
        latest, delivery = self.ask_for_reply_recovery(key, status, prompt)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))

        self.assertTrue(change_page.answer_item(key, answer, earlier, status))
        self.assertFalse(change_page.answer_item(key, answer, earlier, status))
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, prompt, change_page.NoDelivery()))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["reply"]) for pair in record.item.get("followups", [])],
                         [(newer, answer), (earlier, answer)])

    def test_legacy_reply_retry_keeps_the_original_answer_when_a_later_ask_repeats_the_text(self) -> None:
        prompt, answer = "Which layout fits?", "The wide layout fits."
        for repeated in (False, True):
            with self.subTest(repeated=repeated):
                key = self.file_user_question(f"Choose the layout for retry {repeated}.")
                status = change_page.DeliveryStatus(self.root)
                first, delivery = self.ask_for_reply_recovery(key, status, prompt)
                self.assertTrue(change_page.answer_item(key, answer, first, status))
                path = delivery.page.review_list
                record = update_registration.read_question_record(path)
                _ = record.item.get("followups", [])[0].pop("question_id")
                events = review_events.decode(record.item.get("review_log", ""))
                record.item["review_log"] = review_events.encode(
                    tuple(replace(event, feedback_request_id="") for event in events))
                update_registration.write_question_record(record)
                if repeated:
                    _ = self.ask_for_reply_recovery(key, status, prompt)
                _ = self.ask_for_reply_recovery(key, status, "Who checked the layout?")

                before = path.read_bytes()
                with patch.object(review, "review_question") as review_reply:
                    if repeated:
                        with self.assertRaisesRegex(question_record.AnswerRefused, "matches more than one saved Ask"):
                            _ = change_page.answer_item(key, answer, first, status)
                    else:
                        self.assertFalse(change_page.answer_item(key, answer, first, status))
                review_reply.assert_not_called()
                self.assertEqual(path.read_bytes(), before)

    def test_legacy_reply_matches_the_full_question_with_a_for_line(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        prompt = "For: the wide screen\n\nWhich layout fits?"
        _ = self.ask_for_reply_recovery(key, status, "Which layout fits?")
        target, _ = self.ask_for_reply_recovery(key, status, prompt)
        latest_words = "Who checked the layout?"
        latest, delivery = self.ask_for_reply_recovery(key, status, latest_words)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))

        answer = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, answer, target, status))
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, latest_words, change_page.NoDelivery()))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(target, prompt, answer)])

    def test_legacy_reply_recovers_the_ask_after_the_unit_retires(self) -> None:
        self.check_legacy_reply_after_unit_change("retired")

    def test_legacy_reply_prefers_the_complete_ask_when_the_unit_retired_before_send(self) -> None:
        members = staff.snapshot()
        owner = members.by_id(self.showrunner_id)
        assert owner is not None
        key = self.file_user_question(asker=owner)
        status = change_page.DeliveryStatus(self.root)
        retired = replace(members, rows=tuple(row for row in members.rows if row.id != self.unit.id))
        words = "For: phones\n\nWhich layout fits?"
        target, sent = self.ask_for_reply_recovery(key, status, words, from_review_page=True)
        self.assertIn("\n" + words + "\n", sent.message)
        self.assertNotIn(f"\nFor: {self.unit.name}\n", sent.message)
        _ = self.ask_for_reply_recovery(key, status, "Which layout fits?")
        _, delivery = self.ask_for_reply_recovery(key, status, "Who reviewed it?")
        record = update_registration.read_question_record(delivery.page.review_list)
        # Use the saved message without a routing line for the retired unit.
        record.item["asked_by"] = self.unit.id
        update_registration.write_question_record(replace(record, asker=self.unit.id))
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))
        answer = "The wide layout fits."
        with patch.object(staff, "snapshot", return_value=retired):
            self.assertTrue(change_page.answer_item(key, answer, target, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(target, words, answer)])

    def test_review_sends_the_complete_ask_and_its_id_after_the_unit_retires(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        members = staff.snapshot()
        retired = replace(members, rows=tuple(row for row in members.rows if row.id != self.unit.id))
        words = "For: phones\n\nWhich layout fits?"
        with patch.object(staff, "snapshot", return_value=retired):
            identifier, delivery = self.ask_for_reply_recovery(key, status, words, record_reference=True,
                                                               from_review_page=True)
        self.assertIn("\n" + words + "\n", delivery.message)
        self.assertNotIn(f"\nFor: {self.unit.name}\n", delivery.message)
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(identifier, words, change_page.NoDelivery()))

    def test_legacy_reply_recovers_the_ask_after_the_unit_is_renamed(self) -> None:
        self.check_legacy_reply_after_unit_change("renamed")

    def test_review_save_keeps_the_ask_reference_when_the_unit_is_renamed(self) -> None:
        for delivery in ("direct", "retry", "restart"):
            with self.subTest(delivery=delivery):
                self.check_review_ask_saved_during_rename(delivery)

    def check_review_ask_saved_during_rename(self, mode: Literal["direct", "retry", "restart"]) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        _ = change_page.console_folder(self.root)
        page_snapshot = review_page.build_snapshot(self.root)
        revision = re.search(rb'name="revision" value="([^"]+)"', page_snapshot.body(key))
        assert revision is not None
        words = "For: phones\n\nWhich layout fits?"
        body = urlencode({"row": key, "token": change_browser.row_token(page_snapshot.browser, key),
                          "outcome": "question", "feedback": words, "revision": revision[1].decode()})
        members = staff.snapshot()
        renamed = replace(members, rows=tuple(replace(member, name="renamed-unit") if member.id == self.unit.id
                                             else member for member in members.rows))
        format_message = change_browser.question_message
        write_slots = status.write_slots

        def write(page: change_page.ReviewPage, row: str, slots: change_page.DeliverySlots) -> None:
            if mode != "direct" and isinstance(page, change_page.UserQuestionPage) and page.saved["saved"]:
                raise OSError("fixture saved mark failed")
            write_slots(page, row, slots)

        with patch.object(staff, "snapshot", return_value=members) as snapshot:
            def format_before_rename(outcome: change_page.QuestionOutcome, production: str, title: str,
                                     unit: str, text: str, item: str = "") -> str:
                message = format_message(outcome, production, title, unit, text, item)
                snapshot.return_value = renamed
                return message

            with (patch.object(change_browser, "question_message", new=format_before_rename),
                  patch.object(status, "write_slots", new=write)):
                delivery = review_page.submit(self.root, body, status, snapshot=page_snapshot).delivery
            assert isinstance(delivery, change_page.MessageDelivery)
            page = status.metadata_page(delivery.page)
            assert isinstance(page, change_page.UserQuestionPage)
            asks = change_page.native_asks(review_events.decode(
                update_registration.read_question_record(page.review_list).item.get("review_log", "")))
            position, = asks
            identifier = page.saved.get("question_id", "")
            self.assertTrue(identifier)
            reference = f"{identifier}:{position}"
            self.assertIn(f"\nFor: {self.unit.name}\n{words}\n", delivery.message)
            if mode != "direct":
                slots = status.slots(page, delivery.row)
                self.assertEqual(slots.question,
                                 change_page.OpenQuestion(identifier, f"For: {self.unit.name}\n{words}", change_page.NoDelivery()))
                self.assertEqual(status.read_review_save_receipt(page, delivery.row, slots.verdict), (True, reference))
            else:
                self.assertEqual(page.saved.get("review_ask"), reference)
            with patch.object(change_page, "send_to_staff", return_value=None) as sender:
                if mode == "restart":
                    with patch.object(change_page, "alert_delivery_failures") as alert:
                        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
                        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
                    alert.assert_not_called()
                else:
                    change_page.deliver(delivery, status)
                sender.assert_called_once()
                self.assertEqual(sender.call_args.kwargs.get("review_ask"), reference)
            page = status.metadata_page(delivery.page)
            assert isinstance(page, change_page.UserQuestionPage)
            self.assertEqual(page.saved.get("review_ask"), reference)
            self.assertEqual(status.slots(page, delivery.row).question,
                             change_page.OpenQuestion(identifier, words, change_page.NoDelivery()))
            self.assertFalse(status.review_save_receipt(page, delivery.row).exists())

    def check_legacy_reply_after_unit_change(self, change: Literal["retired", "renamed"]) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        prompt, answer = "Which layout fits?", "The wide layout fits."
        target, first = self.ask_for_reply_recovery(key, status, prompt)
        self.assertIn(f"\nFor: {self.unit.name}\n", first.message)
        latest_words = "Who checked the layout?"
        latest, delivery = self.ask_for_reply_recovery(key, status, latest_words)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))
        members = staff.snapshot()
        other_rows = tuple(row for row in members.rows if row.id != self.unit.id)
        if change == "renamed":
            other_rows += (replace(self.unit, name="unit-with-new-name"),)
        changed = replace(members, rows=other_rows)
        with patch.object(staff, "snapshot", return_value=changed):
            self.assertTrue(change_page.answer_item(key, answer, target, status))
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, latest_words, change_page.NoDelivery()))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(target, prompt, answer)])

    def test_legacy_reply_refuses_two_unanswered_asks_with_identical_words(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        prompt = "Which layout fits?"
        first, _ = self.ask_for_reply_recovery(key, status, prompt)
        latest, delivery = self.ask_for_reply_recovery(key, status, prompt)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))

        before = delivery.page.review_list.read_bytes()
        with self.assertRaisesRegex(question_record.AnswerRefused, "matches more than one saved Ask"):
            _ = change_page.answer_item(key, "The wide layout fits.", first, status)
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, prompt, change_page.NoDelivery()))
        self.assertEqual(delivery.page.review_list.read_bytes(), before)

    def test_legacy_reply_uses_the_earlier_slot_when_two_asks_have_the_same_words(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words, answer = "Which layout fits?", "The wide layout fits."
        earlier, _ = self.ask_for_reply_recovery(key, status, words)
        latest, delivery = self.ask_for_reply_recovery(key, status, words)
        slots = status.slots(delivery.page, delivery.row)
        self.assertEqual(slots.earlier_questions[earlier], words)

        self.assertTrue(change_page.answer_item(key, answer, earlier, status))
        self.assertFalse(change_page.answer_item(key, answer, earlier, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["reply"]) for pair in record.item.get("followups", [])],
                         [(earlier, answer)])
        events = review_events.decode(record.item.get("review_log", ""))
        self.assertEqual([events[index].feedback_request_id for index in change_page.native_asks(events)], [earlier, ""])
        self.assertEqual(events[-1].feedback_request_id, question_path.answer_log_id(earlier))
        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        log = snapshot.records[key].log
        old_ask, = (index for index, event in enumerate(log) if event.feedback_request_id == earlier)
        new_ask = max(change_page.native_asks(log))
        reply, = (index for index, event in enumerate(log) if event.feedback_request_id == question_path.answer_log_id(earlier))
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertLess(indices.index(new_ask), indices.index(old_ask))
        self.assertEqual(indices.index(reply), indices.index(old_ask) + 1)
        self.assertIn("followup", record.item)
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, words, change_page.NoDelivery()))

        current_answer = "The compact layout fits."
        arguments = shlex.split(delivery.message.splitlines()[-1])[2:]
        self.assertEqual(arguments[arguments.index("--question") + 1], latest)
        arguments[arguments.index("--text") + 1] = current_answer
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}):
            self.assertEqual(change_page.main(arguments), 0)
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["reply"]) for pair in record.item.get("followups", [])],
                         [(earlier, answer), (latest, current_answer)])
        self.assertNotIn("followup", record.item)
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.AnsweredQuestion(latest, words, current_answer))
        snapshot = review_page.build_snapshot(self.root)
        log = snapshot.records[key].log
        ask_ids = {earlier, latest, question_path.answer_log_id(earlier), question_path.answer_log_id(latest)}
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertEqual([log[index].feedback_request_id for index in indices if log[index].feedback_request_id in ask_ids],
                         [question_path.answer_log_id(latest), latest, earlier, question_path.answer_log_id(earlier)])

    def test_legacy_reply_uses_the_current_command_when_two_asks_have_the_same_words(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        _ = self.ask_for_reply_recovery(key, status, words)
        latest, delivery = self.ask_for_reply_recovery(key, status, words)
        answer = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, answer, latest, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        events = review_events.decode(record.item.get("review_log", ""))
        asks = [event for event in events if event.words == "question: " + words]
        self.assertEqual([event.feedback_request_id for event in asks], ["", latest])
        self.assertNotIn("followup", record.item)
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.AnsweredQuestion(latest, words, answer))

    def test_legacy_replies_keep_their_asks_when_the_latest_reply_arrives_first(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        earlier, _ = self.ask_for_reply_recovery(key, status, words)
        latest, delivery = self.ask_for_reply_recovery(key, status, words)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        metadata = status.metadata_page(delivery.page)
        assert isinstance(metadata, change_page.UserQuestionPage)
        saved = metadata.saved.copy()
        _ = saved.pop("review_ask")
        fields["user_answer"] = saved
        _ = path.write_text(json.dumps(fields))

        latest_reply = "The compact layout fits."
        earlier_reply = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, latest_reply, latest, status))
        self.assertTrue(change_page.answer_item(key, earlier_reply, earlier, status))
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.AnsweredQuestion(latest, words, latest_reply))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["reply"]) for pair in record.item.get("followups", [])],
                         [(latest, latest_reply), (earlier, earlier_reply)])
        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        item = snapshot.records[key]
        ask_ids = {earlier, latest, question_path.answer_log_id(earlier), question_path.answer_log_id(latest)}
        indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
        self.assertEqual([item.log[index].feedback_request_id for index in indices
                          if item.log[index].feedback_request_id in ask_ids],
                         [question_path.answer_log_id(latest), latest, earlier, question_path.answer_log_id(earlier)])

    def test_late_reply_keeps_its_ask_id_after_an_interrupted_save(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words, answer = "Which layout fits?", "The wide layout fits."
        earlier, _ = self.ask_for_reply_recovery(key, status, words)
        latest, delivery = self.ask_for_reply_recovery(key, status, words)
        path = status.path(delivery.page, delivery.row)
        fields = delivery_state.read_fields(path)
        fields["earlier_questions"] = {earlier: words, "interrupted": words}
        _ = path.write_text(json.dumps(fields))

        interrupted_reply = "Use the full width."
        self.assertTrue(change_page.answer_item(key, interrupted_reply, "interrupted", status))
        self.assertFalse(change_page.answer_item(key, interrupted_reply, "interrupted", status))
        self.assertTrue(change_page.answer_item(key, answer, earlier, status))
        record = update_registration.read_question_record(delivery.page.review_list)
        self.assertEqual([(pair.get("question_id"), pair["reply"]) for pair in record.item.get("followups", [])],
                         [("interrupted", interrupted_reply), (earlier, answer)])
        events = review_events.decode(record.item.get("review_log", ""))
        self.assertEqual([events[index].feedback_request_id for index in change_page.native_asks(events)], [earlier, ""])
        self.assertEqual(events[-1].feedback_request_id, question_path.answer_log_id(earlier))
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, words, change_page.NoDelivery()))

    def test_legacy_reply_saves_after_an_older_ask_received_an_untracked_reply(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        first, delivery = self.ask_for_reply_recovery(key, status, words)
        path = delivery.page.review_list
        old_reply = "The compact layout fits."
        record = update_registration.read_question_record(path)
        update_registration.record_followup_reply(record.item, old_reply, str(record.owner))
        update_registration.write_question_record(record)
        earlier, _ = self.ask_for_reply_recovery(key, status, words)
        latest_words = "Who reviewed it?"
        latest, delivery = self.ask_for_reply_recovery(key, status, latest_words)
        slots = status.slots(delivery.page, delivery.row)
        self.assertEqual(slots.earlier_questions, {first: words, earlier: words})

        reply = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, reply, earlier, status))
        self.assertFalse(change_page.answer_item(key, reply, earlier, status))
        record = update_registration.read_question_record(path)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])],
                         [(None, words, old_reply), (earlier, words, reply)])
        events = review_events.decode(record.item.get("review_log", ""))
        self.assertEqual([events[index].feedback_request_id for index in change_page.native_asks(events)], ["", "", ""])
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, latest_words, change_page.NoDelivery()))

    def test_legacy_reply_saves_from_the_earlier_slot_without_an_ask_log(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)
        words = "Which layout fits?"
        earlier, delivery = self.ask_for_reply_recovery(key, status, words)
        (self.temporary / "state/message/log.jsonl").unlink()
        path = delivery.page.review_list
        record = update_registration.read_question_record(path)
        events = review_events.decode(record.item.get("review_log", ""))
        record.item["review_log"] = review_events.encode(tuple(event for event in events if event.words != "question: " + words))
        update_registration.write_question_record(record)
        latest_words = "Who reviewed it?"
        latest, delivery = self.ask_for_reply_recovery(key, status, latest_words)

        reply = "The wide layout fits."
        self.assertTrue(change_page.answer_item(key, reply, earlier, status))
        self.assertFalse(change_page.answer_item(key, reply, earlier, status))
        record = update_registration.read_question_record(path)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in record.item.get("followups", [])], [(earlier, words, reply)])
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.OpenQuestion(latest, latest_words, change_page.NoDelivery()))

    def test_studio_recovers_earlier_replies_from_the_sender_log(self) -> None:
        self.write_delivery_config()
        for name in ("send", "send_repeat_guard"):
            _ = write_config_fixture(self.temporary / "config" / f"{name}.conf")
        for scenario in ("queued", "kept", "delayed", "delayed route change", "legacy", "legacy route",
                         "legacy delayed notice", "legacy delayed reply", "same words"):
            with self.subTest(scenario=scenario):
                self.check_studio_earlier_reply_delivery(scenario)

    def check_studio_earlier_reply_delivery(self, scenario: str) -> None:
        key = self.file_user_question("Choose the layout for " + scenario)
        status = change_page.DeliveryStatus(self.root)
        members = staff.snapshot()
        first_words = "Which layout fits?"
        next_words = first_words if scenario.endswith("same words") else "Who checked the layout?"
        if scenario == "legacy route":
            next_words = f"For: {self.unit.name}\n{first_words}"
        answer = "The wide layout fits."

        def question_item() -> review_items.ReviewItem:
            item, = review_items.read(self.root, members=members, reply_target=key)
            return review_items.read_current(self.root, item, members)

        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        answer_sources.file_saved_question(item.source.record, members)
        target = review_actions.studio_question_target(question_item())
        delayed = scenario.startswith("delayed")
        historical_delay = scenario == "legacy delayed notice"
        delayed_without_id = scenario == "legacy delayed reply"

        def ask(words: str) -> change_page.MessageDelivery:
            item = question_item()
            assert isinstance(item.source, review_items.QuestionSource)
            record = item.source.record
            route = change_browser.question_route(record, members)
            delivery, _ = review_actions.studio_question_action(
                item, record, "question", words, status, route, target, verify_revision=question_item)
            return delivery

        first = ask(first_words)
        saved_first = status.metadata_page(first.page)
        assert isinstance(saved_first, change_page.UserQuestionPage)
        first_id = saved_first.saved.get("question_id", "")
        self.assertTrue(first_id)
        page = review_actions.delivery_page(question_item(), status)
        row, = page.rows
        earlier = status.slots(page, row).question
        assert isinstance(earlier, change_page.OpenQuestion)
        if delayed or historical_delay or delayed_without_id:
            current_words = ("Why did I see this notice?" + change_page.SUPERSEDED_ASK_NOTICE + next_words
                             if scenario == "legacy delayed notice" else next_words)
            _ = ask(current_words)
            earlier = status.slots(page, row).question
            assert isinstance(earlier, change_page.OpenQuestion)

        state = self.temporary / "state/message"
        target_row = members.by_id(target.owner)
        assert target_row is not None
        paused = replace(target_row, paused=staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance"))
        sender_members = replace(members, rows=tuple(paused if row.id == target.owner else row for row in members.rows))
        if scenario != "kept":
            sender_members = members

        def deliver_in_fixture(recipient: str, sender: str, words: str, *options: str
                               ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            if scenario.startswith("legacy") or scenario == "same words":
                _ = ask(next_words)
            if historical_delay:
                original = first.message.rpartition(change_page.ASK_REPLY_HEADING)[0]
                words = change_page.legacy_superseded_ask_message(original, earlier.text, command)
            if scenario == "delayed route change":
                route_line = f"\nFor: {self.unit.name}\n"
                self.assertIn(route_line, words)
                words = words.replace(route_line, "\nFor: previous unit\n", 1)
            arguments = ["--here", "--timeout", "1", "--to", recipient, "--from", sender, "--text", words, *options]
            if scenario.startswith("legacy") and "--review-ask" in arguments:
                index = arguments.index("--review-ask")
                del arguments[index:index + 2]
            route = send.QueuedStaffRecipient(recipient, target_row.name, str(target_row.current_session))
            conversation = send.ConversationRecipient(send.machine(), str(target_row.current_session))
            mailbox = send.StaffClaudeRecipient(target.owner, conversation)
            with (patch.object(send, "resolve_recipient", return_value=route),
                  patch.object(send, "relay_plan", return_value=send.SessionIdWithoutLiveRecipient(mailbox)),
                  patch.object(staff, "snapshot", return_value=sender_members),
                  patch.object(staff, "authority_snapshot", return_value=sender_members),
                  patch.object(send, "now", return_value=send.now() + timedelta(minutes=1))):
                result = send.send(send.parse(arguments))
            expected = "kept" if scenario == "kept" else "queued"
            self.assertEqual(result.outcome, expected, result.detail)
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(result.outcome, result.detail, "")), result.detail

        transport_key = change_page.review_delivery_key(first.page.review_list, first.row, first.attempt)
        reply_id, reply_words = (first_id, first_words) if delayed or delayed_without_id else (earlier.question_id, earlier.text)
        command = change_page.reply_command(key, first_id if delayed or delayed_without_id else earlier.question_id)
        with (patch.object(send, "STATE", state), patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "live_sessions", return_value=[]),
              patch.object(review_hold, "start_kept_delivery"),
              patch.object(unrouted_alert, "message_outcome", side_effect=deliver_in_fixture) as sender,
              patch.object(change_page, "send_message", REAL_REVIEW_SEND),
              patch.object(status, "send_pending_alerts")):
            change_page.deliver(first, status)
            sender.assert_called_once()
            if scenario == "kept":
                hold = review_hold.director_pause(paused, directory=state)
                assert isinstance(hold, review_hold.DirectorPauseHold)
                self.assertIn(command, hold.path.read_text())
            else:
                self.assertIn(command, send.pending(f"staff:{target.owner}"))

        entries = [cast(dict[str, object], json.loads(line)) for line in (state / "log.jsonl").read_text().splitlines()]
        entry, *events_for_send = [entry for entry in entries if entry.get("key") == transport_key]
        self.assertNotIn("kept_event", entry)
        self.assertEqual([event.get("kept_event") for event in events_for_send],
                         [] if scenario == "kept" else ["delivered"])
        self.assertEqual(entry.get("outcome"), "kept" if scenario == "kept" else "queued")
        if delayed:
            self.assertNotEqual(earlier.question_id, first_id)
            self.assertTrue(str(entry.get("text")).endswith(command))
            self.assertNotIn(earlier.text, str(entry.get("text")))
        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        if scenario.startswith("legacy"):
            self.assertNotIn("review_ask", entry)
            if scenario == "legacy route":
                self.assertIn(f"\nFor: {self.unit.name}\n{first_words}\n", str(entry.get("text")))
            if scenario == "legacy delayed notice":
                self.assertEqual(str(entry.get("text")).count(change_page.SUPERSEDED_ASK_NOTICE), 2)
        else:
            events = review_events.decode(item.source.record.item.get("review_log", ""))
            positions = [index for index, event in enumerate(events)
                         if event.who == "nate" and event.words == "question: " + first_words]
            self.assertEqual(entry.get("review_ask"), f"{first_id}:{positions[0]}")
            self.assertEqual(entry.get("review_ask"), saved_first.saved.get("review_ask"))

        if delayed or scenario in ("queued", "kept", "legacy route", "legacy delayed notice"):
            _ = ask("Is the preview ready?")
        latest = status.slots(page, row).question
        assert isinstance(latest, change_page.OpenQuestion)
        self.assertNotEqual(latest.question_id, earlier.question_id)
        path = status.path(page, row)
        fields = delivery_state.read_fields(path)
        _ = fields.pop("earlier_questions")
        _ = path.write_text(json.dumps(fields))
        self.assertTrue(change_page.answer_item(key, answer, reply_id, status))
        self.assertFalse(change_page.answer_item(key, answer, reply_id, status))
        if delayed:
            with self.assertRaisesRegex(question_record.AnswerRefused, "does not match"):
                _ = change_page.answer_item(key, answer, earlier.question_id, status)
        self.assertEqual(status.slots(page, row).question, latest)
        item = question_item()
        assert isinstance(item.source, review_items.QuestionSource)
        self.assertEqual([(pair.get("question_id"), pair["followup"], pair["reply"])
                          for pair in item.source.record.item.get("followups", [])],
                         [(reply_id, reply_words, answer)])
        stored = list_records.load(target.keeper, f"L{target.number}")
        self.assertEqual([(exchange.question, exchange.answer.text) for exchange in stored.filed_exchanges
                          if isinstance(exchange.answer, list_exchange.ExchangeAnswer)], [(reply_words, answer)])
        detail = list_page.render_item_detail(self.root, list_page.ListRecord(target.keeper, stored), status=status,
                                             review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn(answer, detail)

    def test_latest_question_reply_saves_when_an_earlier_reply_finishes_during_review(self) -> None:
        key = self.file_user_question()
        status = change_page.DeliveryStatus(self.root)

        def ask(words: str) -> str:
            item, = review_items.read(self.root, reply_target=key)
            delivery, _ = review_actions.question_action(item, "question", words, status)
            change_page.deliver(delivery, status)
            current = status.slots(delivery.page, delivery.row).question
            assert isinstance(current, change_page.OpenQuestion)
            return current.question_id

        first, latest = ask("Which layout fits?"), ask("Who reviewed it?")
        earlier_reply, latest_reply = "The wide layout fits.", "Bob reviewed it."

        def review_reply(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionAccepted:
            if words == latest_reply:
                self.assertTrue(change_page.answer_item(key, earlier_reply, first, status))
            return review.QuestionAccepted(words)

        with patch.object(review, "review_question", side_effect=review_reply):
            self.assertTrue(change_page.answer_item(key, latest_reply, latest, status))
        item, = review_items.read(self.root, reply_target=key)
        assert isinstance(item.source, review_items.QuestionSource)
        self.assertNotIn("followup", item.source.record.item)
        self.assertEqual([pair["reply"] for pair in item.source.record.item.get("followups", [])], [earlier_reply, latest_reply])

    def test_answer_question_saves_without_reading_a_bad_unrelated_question(self) -> None:
        key = self.file_user_question()
        unrelated = self.file_user_question("Which other layout works?")
        item = next(item for item in review_items.read(self.root) if item.key == key)
        other = next(item for item in review_items.read(self.root) if item.key == unrelated)
        assert isinstance(item.source, review_items.QuestionSource)
        assert isinstance(other.source, review_items.QuestionSource)
        path = other.source.record.path

        status = change_page.DeliveryStatus(self.root)
        question = "Which layout is ready?"
        delivery, _ = review_actions.question_action(item, "question", question, status)
        assert isinstance(delivery, change_page.MessageDelivery)
        delivery = review_actions.track_question(delivery, key, question, status)
        change_page.deliver(delivery, status)
        slots = status.slots(delivery.page, delivery.row)
        assert isinstance(slots.question, change_page.OpenQuestion)
        broken = b"---\n\xff\n"
        _ = path.write_bytes(broken)
        answer = "The wide layout is ready."
        with (patch.object(review, "review_question", return_value=review.QuestionAccepted(answer)),
              self.assertNoLogs(review_items.__name__, level="WARNING")):
            self.assertEqual(change_page.main([
                "answer-question", "--item", key, "--question", slots.question.question_id, "--text", answer,
            ]), 0)
        self.assertIn(answer, item.source.record.path.read_text())
        self.assertEqual(status.slots(delivery.page, delivery.row).question,
                         change_page.AnsweredQuestion(slots.question.question_id, question, answer))
        self.assertEqual(path.read_bytes(), broken)

    def test_answer_question_skips_a_bad_change_row_in_the_same_list(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        request = status.ask(self.page, "C1", "Which check passed?")
        assert isinstance(request, change_page.QuestionDelivery)
        original = self.review_list.read_text()
        other = next(line for line in original.splitlines() if line.startswith("| C2 |"))
        broken = "| C2 | Too few cells |"
        _ = self.review_list.write_text(original.replace(other, broken))

        _ = change_page.console_folder(self.root)
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn("page-owner/C1", snapshot.records)
        self.assertNotIn("page-owner/C2", snapshot.records)
        self.assertTrue(any("C2" in notice for notice in snapshot.notices))
        reply = "The first check passed."
        with patch.object(review, "review_question", return_value=review.QuestionAccepted(reply)):
            with calling_as(self.showrunner_id):
                self.assertTrue(change_page.answer_item("page-owner/C1", reply, request.question_id, status))
        self.assertIn(reply, self.review_list.read_text())
        self.assertIn(broken, self.review_list.read_text())

    def test_legacy_question_reply_saves_when_a_neighbor_hides_its_number(self) -> None:
        key = self.file_user_question()
        sibling = self.file_user_question("Which other layout works?")
        items = {item.key: item for item in review_items.read(self.root)}
        selected, other = items[key].source, items[sibling].source
        assert isinstance(selected, review_items.QuestionSource)
        assert isinstance(other, review_items.QuestionSource)
        record = selected.record
        record.item["followup"] = update_registration.PendingFollowup(
            text="Which layout is ready?", sent="2026-11-12T12:01")
        update_registration.write_question_record(record)
        _ = other.record.path.write_bytes(b"---\n\xff\n")
        answer = "The wide layout is ready."
        with patch.object(review, "review_question", return_value=review.QuestionAccepted(answer)):
            self.assertEqual(change_page.main(["answer-question", "--item", key, "--text", answer]), 0)
        saved = update_registration.read_question_record(record.path, record.owner)
        self.assertNotIn("review_id", saved.item)
        self.assertNotIn("followup", saved.item)
        self.assertEqual(saved.item.get("followups"), [{"followup": "Which layout is ready?", "reply": answer}])

    def test_a_reply_written_before_a_join_finds_the_moved_row(self) -> None:
        from scripts.lib.user_zone import user_zone
        from scripts.production.issues import Issue, frontmatter

        path = self.temporary / "proposal.md"
        _ = path.write_text("---\nstatus: open\nstage: backlog\nreview_state: waiting\n---\nThe layout.\n")
        owner = self.showrunner_id
        moved = review_items.proposal_item("proposal", Issue(path, frontmatter(path)), owner, owner,
                                           "The layout", datetime.now(user_zone()), staff.snapshot())

        class Reached(Exception):
            pass

        status = change_page.DeliveryStatus(self.root)
        with (patch.object(review_items, "read", side_effect=[[], [moved]]),
              patch.object(change_review, "joined_key", return_value=moved.key) as joined,
              patch.object(change_page.DeliveryStatus, "slots", side_effect=Reached)):
            with self.assertRaises(Reached):
                _ = change_page.answer_item("before/C1", "Use the new layout.", "Q1", status)
        joined.assert_called_once_with("before/C1")

    def test_native_decision_replies_refuse_a_record_closed_during_review(self) -> None:
        from scripts.lib.user_zone import user_zone
        from scripts.production import proposal_issue
        from scripts.production.issues import Issue, frontmatter
        from scripts.review_links import efficiency_reviews

        members = staff.snapshot()
        owner = self.showrunner_id
        filed = datetime.now(user_zone())
        path = self.temporary / "proposal.md"
        _ = path.write_text("---\nstatus: open\nstage: backlog\nreview_state: waiting\n---\nThe layout.\n")
        proposal = review_items.proposal_item("proposal", Issue(path, frontmatter(path)), owner, owner,
                                              "The layout", filed, members)
        ledger = self.temporary / "efficiency.md"
        line = "- 2026-11-25 The layout — proposed"
        _ = ledger.write_text(line + "\n")
        efficiency = review_items.efficiency_item(ledger, 0, line, efficiency_reviews.EfficiencyReview(
            mark=review_events.ReviewMark.WAITING), owner, members, user_zone())
        marks = efficiency_reviews.path(ledger)
        _ = marks.write_text('{"E1":{"log":[],"mark":"waiting"}}')
        status = change_page.DeliveryStatus(self.root)
        answer = "Use the new layout."
        for item, target, row in ((proposal, path, path.stem), (efficiency, marks, "E1")):
            with self.subTest(kind=item.type):
                page = change_page.ReviewPage(target, target.parent, (row,), "")
                slots = change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery(),
                                                  change_page.OpenQuestion("Q1", "Which layout?", change_page.NoDelivery()))
                with status.locked():
                    status.write_slots(page, row, slots)

                def read_draft(*_args: object, **_options: object) -> review.QuestionAccepted:
                    if item == proposal:
                        with proposal_issue.issue_lock(path):
                            _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
                    else:
                        with efficiency_reviews.ledger_lock(ledger):
                            _ = ledger.write_text(line.replace("proposed", "accepted") + "\n")
                    return review.QuestionAccepted(answer)

                with (patch.object(review_items, "read", return_value=[item]),
                      patch.object(review, "review_question", side_effect=read_draft) as reader,
                      self.assertRaisesRegex(question_record.AnswerRefused, "The item is not Waiting")):
                    _ = change_page.answer_item(item.key, answer, "Q1", status)
                reader.assert_called_once()
                self.assertNotIn(answer, target.read_text())
                self.assertEqual(status.slots(page, row), slots)

    def test_native_decision_replies_refuse_a_waiting_record_replaced_during_review(self) -> None:
        from scripts.lib.user_zone import user_zone
        from scripts.production import proposal_issue
        from scripts.production.issues import Issue, frontmatter
        from scripts.review_links import efficiency_reviews

        members = staff.snapshot()
        owner = self.showrunner_id
        path = self.temporary / "proposal.md"
        original = "---\nproposal_id: P1\nstatus: open\nstage: backlog\nreview_state: waiting\n---\nUse the layout.\n"
        _ = path.write_text(original)
        proposal = review_items.proposal_item("proposal", Issue(path, frontmatter(path)), owner, owner,
                                              "The layout", datetime.now(user_zone()), members)
        ledger = self.temporary / "efficiency.md"
        line = "- 2026-11-25 Use the layout — proposed"
        _ = ledger.write_text(line + "\n")
        efficiency = review_items.efficiency_item(ledger, 0, line, efficiency_reviews.EfficiencyReview(
            mark=review_events.ReviewMark.WAITING), owner, members, user_zone())
        marks = efficiency_reviews.path(ledger)
        _ = marks.write_text('{"E1":{"log":[],"mark":"waiting"}}')
        status = change_page.DeliveryStatus(self.root)
        answer = "Use the new layout."
        for item, target, row in ((proposal, path, path.stem), (efficiency, marks, "E1")):
            with self.subTest(kind=item.type):
                page = change_page.ReviewPage(target, target.parent, (row,), "")
                slots = change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery(),
                                                  change_page.OpenQuestion("Q1", "Which layout?", change_page.NoDelivery()))
                with status.locked():
                    status.write_slots(page, row, slots)

                def read_draft(*_args: object, **_options: object) -> review.QuestionAccepted:
                    if item == proposal:
                        with proposal_issue.issue_lock(path):
                            _ = path.write_text(original.replace("P1", "P2"))
                    else:
                        with efficiency_reviews.ledger_lock(ledger):
                            _ = ledger.write_text(line.replace("layout", "menu") + "\n")
                    return review.QuestionAccepted(answer)

                with (patch.object(review_items, "read", return_value=[item]),
                      patch.object(review, "review_question", side_effect=read_draft) as reader,
                      self.assertRaisesRegex(question_record.AnswerRefused, "The selected item changed")):
                    _ = change_page.answer_item(item.key, answer, "Q1", status)
                reader.assert_called_once()
                self.assertNotIn(answer, target.read_text())
                self.assertEqual(status.slots(page, row), slots)

    def test_native_reply_refuses_an_unnumbered_proposal_changed_during_review(self) -> None:
        from scripts.lib.user_zone import user_zone
        from scripts.production import proposal_issue
        from scripts.production.issues import Issue, frontmatter

        members = staff.snapshot()
        owner = self.showrunner_id
        path = self.temporary / "proposal.md"
        header = b"---\nstatus: open\nstage: backlog\nreview_state: waiting\n---\n"
        original = header + b"Use the layout.\n"
        replacement = header + b"Use the menu.\n"
        _ = path.write_bytes(original)
        proposal = review_items.proposal_item("proposal", Issue(path, frontmatter(path)), owner, owner,
                                              "The layout", datetime.now(user_zone()), members)
        row = path.stem
        page = change_page.ReviewPage(path, path.parent, (row,), "")
        status = change_page.DeliveryStatus(self.root)
        slots = change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery(),
                                          change_page.OpenQuestion("Q1", "Which layout?", change_page.NoDelivery()))
        with status.locked():
            status.write_slots(page, row, slots)
        answer = "Use the new layout."

        def read_draft(*_args: object, **_options: object) -> review.QuestionAccepted:
            with proposal_issue.issue_lock(path):
                _ = path.write_bytes(replacement)
            return review.QuestionAccepted(answer)

        with (patch.object(review_items, "read", return_value=[proposal]),
              patch.object(review, "review_question", side_effect=read_draft) as reader,
              self.assertRaisesRegex(question_record.AnswerRefused, "The selected item changed")):
            _ = change_page.answer_item(proposal.key, answer, "Q1", status)
        reader.assert_called_once()
        self.assertEqual(path.read_bytes(), replacement)
        self.assertEqual(status.slots(page, row), slots)

        _ = path.write_bytes(original)
        with (patch.object(review_items, "read", return_value=[proposal]),
              patch.object(review, "review_question", return_value=review.QuestionAccepted(answer)) as reader):
            self.assertTrue(change_page.answer_item(proposal.key, answer, "Q1", status))
        reader.assert_called_once()
        self.assertIn(answer.encode(), path.read_bytes())
        self.assertEqual(status.slots(page, row).question,
                         change_page.AnsweredQuestion("Q1", "Which layout?", answer))

    def test_change_answer_saves_a_checked_rewrite_with_crlf_and_outer_whitespace(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Which check passed?")
        assert isinstance(question, change_page.QuestionDelivery)
        body = "The report is ready.\nThe layout check passed."
        rewrite = "\r\n" + body.replace("\n", "\r\n") + "\r\n "
        runner = ConsoleEditingReviewer((
            {"title": "", "text": rewrite},
            {"verdict": "send", "title": "", "action": None, "body": rewrite, "questions": [],
             "failed_rules": [], "preserves_original": True},
        ))
        with using_console_reviewer(runner, self.temporary):
            self.assertTrue(status.answer_question(self.page, "C1", question.question_id, "Read /tmp/report.txt."))
            self.assertFalse(status.answer_question(self.page, "C1", question.question_id, f"  {body}\n"))
        self.assertEqual(len(runner.prompts), 2)
        self.assertEqual(status.slots(self.page, "C1").question,
                         change_page.AnsweredQuestion(question.question_id, question.text, body))

    def test_answer_question_keeps_internal_line_breaks_and_an_identical_rerun_changes_nothing(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, 'C1', 'Which steps?')
        assert isinstance(question, change_page.QuestionDelivery)
        answer = '  \n1. First\n\n2.  Second | <result>\n  '
        arguments = ['answer-question', '--production', 'page-owner', '--list', str(self.review_list),
                     '--row', 'C1', '--question', question.question_id, '--text', answer]
        with calling_as(self.showrunner_id):
            self.assertEqual(change_page.main(arguments), 0)
        saved = status.slots(self.page, 'C1').question
        self.assertEqual(saved, change_page.AnsweredQuestion(question.question_id, question.text, answer.strip()))
        record = status.path(self.page, 'C1')
        before, modified = record.read_bytes(), record.stat().st_mtime_ns
        with calling_as(self.showrunner_id):
            self.assertEqual(change_page.main(arguments), 0)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), (before, modified))
        self.assertIn('<h2>Answer</h2><ol><li>First</li></ol><ol start="2"><li> Second | &lt;result&gt;</li></ol>',
                      change_page.render(self.page, status).decode())

    def test_a_row_without_a_production_document_shows_proof_lists(self) -> None:
        row = change_page.answer_row(self.page, 'C1') | {change_review.CHECK: 'Read\n- First\n- Second'}
        change = change_browser.WaitingChange('orphan/C1', 'orphan',
            change_routing.UnavailableProduction(self.review_list), row)
        self.assertIn('<h2>Proof</h2><p>Read</p><ul><li>First</li><li>Second</li></ul>',
                      change_browser.section(change, 5))

    def test_publications_keep_the_html_and_manifest_under_one_configured_root(self) -> None:
        settings = Path(os.environ["CONF_DIR"]) / "change_review.conf"
        real_write = atomic_file.write_bytes_atomic
        publications: list[tuple[Callable[[], str], str]] = [
            (lambda: change_page.publish(self.production, self.review_list, ["C1"]), change_page.MANIFEST),
        ]
        for index, (publish, manifest) in enumerate(publications):
            first = self.temporary / f"first-{index}"
            second = self.temporary / f"second-{index}"
            _ = write_config_fixture(settings, f"review_links_directory={first}\n")

            def write(path: Path, content: bytes, *, mode: int = 0o600) -> None:
                real_write(path, content, mode=mode)
                if path.name == change_page.PAGE_NAME:
                    _ = write_config_fixture(settings, f"review_links_directory={second}\n")

            with (self.subTest(manifest=manifest), patch.dict(os.environ),
                  patch.object(atomic_file, "write_bytes_atomic", side_effect=write)):
                _ = os.environ.pop("REVIEW_LINKS_ROOT", None)
                url = publish()
                folder = first / urlsplit(url).path.split("/")[1]
                self.assertTrue((folder / change_page.PAGE_NAME).is_file())
                self.assertTrue((folder / manifest).is_file())
                self.assertFalse(second.exists())
                self.assertEqual(review_link.review_root(), second)

    def test_bare_command_prints_the_console_link_and_old_changes_address_redirects(self) -> None:
        configuration = self.temporary / "config"
        _ = write_config_fixture(configuration / "console.conf",
            "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
        _ = (configuration / "memory_feed.conf").write_text(f"output_folder={self.root / 'builds'}\n")
        result = self.command(change_page, change_page.main, [])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        url = urlsplit(result.stdout.strip())
        self.assertEqual((url.scheme, url.path, url.query), ("http", "/console/", ""))
        self.assertEqual(self.command(change_page, change_page.main, []).stdout, result.stdout)
        console = self.request(url.path, {})
        self.assertEqual(console.status, 200)
        self.assertNotIn('data-page="review"', console.body)
        self.assertIn('data-url="/console/rebuilds.html" data-title="Rebuilds needed"', console.body)
        manifest = self.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST
        token = manifest.read_bytes()
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        redirect = self.http_request("/console/changes.html", {})
        self.assertEqual((redirect.status, redirect.location), (303, "/console/review.html"))
        changes = self.legacy_browser_reply("/console/changes.html")
        self.assertIn("if(parent!==window) parent.postMessage('console-place',location.origin);", changes.body)
        self.assertIn("const hidden=()=>document.visibilityState!=='visible' || window.frameElement?.hidden===true;", changes.body)
        self.assertIn("event.data==='console-shown')", changes.body)
        self.assertIn("restart();void refresh(true);", changes.body)
        self.assertIn("createPageRefresh(refreshPage,()=>content.dataset.refreshSeconds,()=>", changes.body)
        self.assertEqual(self.request("/console/rebuilds.html", {}).status, 200)
        self.assertEqual(change_page.page_url(), "/console/changes.html")
        self.assertEqual(manifest.read_bytes(), token)
        self.assertEqual(sorted(path.name for path in manifest.parent.iterdir()), [change_page.BROWSER_MANIFEST])

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *arguments],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_an_open_owner_cell_uses_the_current_staff_production_without_a_list_write(self) -> None:
        doc = self.temporary / "destination.md"
        _ = doc.write_text("# Destination\n")
        owner = fixture_member("showrunner", name="destination", doc=staff.LiveDoc(local_machine(), doc))
        before = self.review_list.read_bytes()
        row = change_review.pending(self.review_list)[0]
        _ = staff.move(self.unit.id, staff.ReportsTo(owner.id))
        self.assertEqual(change_page.row_production(self.page, row), doc)
        self.assertEqual(self.review_list.read_bytes(), before)

    @override
    def setUp(self) -> None:
        self.set_up_review(changes=3, legacy_links=True)

    def set_up_review(self, *, changes: int, legacy_links: bool = False, list_keeper: bool = True) -> None:
        self.temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="change-page-test-")))
        self.enterContext(accepting_console_text())
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.temporary), "NOTIFY_STATE_DIR": str(self.temporary / "notify")}))
        if legacy_links:
            cache_home = self.temporary / "cache"
            seed_interpreter_cache(cache_home)
            self.enterContext(patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_home), "CLAUDE_PYTHON": ""}))
        self.root = self.temporary / "snapshots"
        configuration = self.temporary / "config"
        configuration.mkdir()
        for stem in ("change_review", "models", "nix_env", "notify", "send", "the_list"):
            _ = write_config_fixture(configuration / f'{stem}.conf')
        _ = write_config_fixture(configuration / "statusline.conf",
                                 f'role.showrunner=#a379fd\nrebuild.cache={self.temporary / "rebuild-cache"}\n')
        self.write_delivery_config()
        _ = self.enterContext(patch.object(unrouted_alert, "send_message"))
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)}))
        self.repo = self.temporary / "repo"
        if legacy_links:
            _ = shutil.copytree(repository_seed(), self.repo)
        else:
            _ = subprocess.run(["git", "init", "-q", "--initial-branch=main", str(self.repo)],
                               check=True, capture_output=True)
        self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "NEXT_STATE_DIR": str(self.temporary / "next"),
            "SCRATCH_ROOT": str(self.temporary / "scratch"),
            "SCRATCH_HOLDS": str(self.temporary / "holds.json"),
            "FEATURE_LOG_VAULT": str(self.temporary / "vault"),
            "XDG_STATE_HOME": str(self.temporary / "state"),
            "STAFF_FILE": str(self.temporary / "staff.json"),
            "SHOWRUNNER_STATE_DIR": str(self.temporary / "showrunner-state"),
            "REBUILD_NEEDS_DIR": str(self.temporary / "rebuild-needs"),
            "FOR_YOU_ACTIONS_DIR": str(self.temporary / "for-you-actions"),
            "USER_ZONE": "America/New_York",
        }))
        _ = self.enterContext(patch.object(showrunners, "NOTIFIER_STATE_DIR", self.temporary / "notifier"))
        _ = self.enterContext(patch.object(change_review, "lists_directory", return_value=self.temporary))
        if legacy_links:
            _ = fixture_member("showrunner", name="demo")
        if changes:
            _ = registered_fixture_image(self.root, "012345abcdef")
        item = change_review.Visible("Numbered moves", "Run moves list", "Each group starts at 1")
        merged = self.git("rev-parse", "HEAD") if legacy_links else ""
        # A production file is configuration: neither a recipient nor a checkout
        # comes from the submitted form.
        self.production = self.repo / "demo.md"
        self.review_list = self.temporary / "change-review - page-owner.md"
        _ = self.production.write_text(f"""# Demo
## Production Context
- **Showrunner session:** fallback-owner
- **Change review:** `{self.review_list}`
""", encoding="utf-8")
        machine = local_machine()
        document = staff.LiveDoc(machine, self.production)
        worktree = staff.PresentWorktree(machine, Path("/unused/feature"))
        if legacy_links:
            runner = fixture_member("showrunner", name="page-owner", doc=document)
            self.unit = fixture_member("unit", name="builder-unit", parent=runner.id, worktree=worktree)
        else:
            runner_id = staff.StaffId(fixture_runtime_id("showrunner::page-owner"))
            unit_id = staff.StaffId(fixture_runtime_id(f"unit:{runner_id}:builder-unit"))
            runner = staff.StaffRow(runner_id, "showrunner", "page-owner", staff.StaffRoot(),
                                    doc=document, showrunner_log=staff.ShowrunnerLog(Path("progress.log")),
                                    current_session=runner_id)
            self.unit = staff.StaffRow(unit_id, "unit", "builder-unit", staff.ReportsTo(runner_id),
                                       worktree=worktree, current_session=unit_id, unit_type=staff.UnitDetails("direct"))
            _ = staff.record_path().write_text(staff.StaffSnapshot((runner, self.unit)).encode())
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, runner.id)
        self.showrunner_id = runner.id
        if list_keeper:
            keeper = fixture_member("producer", name="morty")
            _ = write_config_fixture(configuration / "console.conf", f"page.list.owner={keeper.id}\n")
        rows = [item, item, change_review.Visible(
            "Internal comments clarified", "Read the diff", "The old and new comments agree with the tests")][:changes]
        if rows:
            # The fixture list is outside the fixture repository.
            with patch.object(change_review, "_commit"):
                _ = change_review.append_rows(self.review_list, pictured_changes(rows), date(2026, 11, 1), merged,
                    self.production, producers=[self.unit.id] * changes, record=staff.snapshot())
                for row, kind in (("C1", "See in action"), ("C2", "See in action"), ("C3", "Read only"))[:changes]:
                    _ = change_review.set_row_kind(self.review_list, row, kind, self.production)
        if legacy_links:
            self.page_path = urlsplit(change_page.publish(self.production, self.review_list, ["C1", "C3"])).path
            self.page = change_page.page_at(self.root, self.page_path)
        self.messages = []
        self.raw_messages = []
        self.delivery_done = threading.Event()
        deliver = change_page.deliver_with_outcome

        def finish_delivery(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                            status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
            try:
                return deliver(delivery, status)
            finally:
                self.delivery_done.set()

        # A save that waited for an earlier save calls this function directly. All other saves reach it through deliver.
        _ = self.enterContext(patch.object(change_page, "deliver_with_outcome", side_effect=finish_delivery))
        _ = self.enterContext(patch.object(change_page, "send_message", side_effect=self.capture_message))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        if legacy_links:
            self.start_review_server()

    def start_review_server(self) -> None:
        # Restart tests enable legacy recovery after they create the records.
        with (patch.object(change_page, "recover_pending"),
              patch.object(serve, "loaded_module_stamps", return_value={})):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root))
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)

    def write_delivery_config(self) -> None:
        _ = write_config_fixture(self.temporary / "config/review_links.conf",
                                 "feedback_rows=5\n"
                                 + "changes_first_root=natedev\nunrouted_alert_retry_seconds=60\npage_refresh_seconds=15\n"
                                 # Undo is off, so each send saves at once; test_send_hold and test_serve check the wait.
                                 + "undo_seconds=0\n")

    def fail_all_but_alerts(self, calls: list[str]) -> Callable[[str, str, str], None]:
        def send(recipient: str, sender: str, message: str, **_options: str) -> None:
            calls.append(message)
            if "delivery needs attention" not in message:
                raise RuntimeError("socket unavailable")
            self.capture_message(recipient, sender, message)
        return send

    def assert_record_cleared(self, row: str = "C1") -> None:
        self.assertFalse(change_page.DeliveryStatus(self.root).path(self.page, row).exists())

    def assert_no_delivery_controls(self, content: str) -> None:
        for removed in ("Message needs attention:", "The message may not have sent",
                        "Saved, but the message did not send", "The question message did not send",
                        "The validation message did not send", "Send saved answer again",
                        "Send question again", "Send validation request again", "data-resend", 'value="retry"'):
            self.assertNotIn(removed, content)

    def test_recovery_does_not_erase_a_live_request_before_its_verdict_saves(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        began, release = threading.Event(), threading.Event()
        begin = status.begin
        def pause_begin(page: change_page.ReviewPage, row: str, kind: Literal["verdict", "validation"],
                        feedback: str = "", *, recipients: tuple[staff.StaffId, ...] = (), user_verdict: bool = False) -> str:
            attempt = begin(page, row, kind, feedback, recipients=recipients, user_verdict=user_verdict)
            began.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("test did not release the save")
            return attempt
        def save() -> None:
            delivery = change_page.submit(self.page, urlencode(self.answer()), status)
            change_page.deliver(delivery, status)
        with patch.object(status, "begin", side_effect=pause_begin), ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(save)
            try:
                self.assertTrue(began.wait(TEST_HANG_GUARD_SECS))
                before = status.path(self.page, "C1").read_bytes()
                change_page.recover_pending(status)
                self.assertEqual(status.path(self.page, "C1").read_bytes(), before)
                self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.DeliveryIntent)
            finally:
                release.set()
            result.result(TEST_HANG_GUARD_SECS)
        self.assertEqual(len(self.messages), 1)
        self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.NoDelivery)
        self.assertEqual(change_page.answer_row(self.page, "C1")["Verdict"], "works")

    def test_a_live_request_and_recovery_send_the_same_row_once_per_recipient(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="not works")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        started, release = threading.Event(), threading.Event()
        recipients: list[staff.StaffId] = []

        def send(target: staff.StaffId, sender: str, message: str, **_options: str) -> None:
            del sender, message
            recipients.append(target)
            started.set()
            if not release.wait(10):
                raise RuntimeError("test did not release the send")

        with patch.object(change_page, "send_to_staff", side_effect=send), ThreadPoolExecutor(max_workers=1) as executor:
            sent = executor.submit(change_page.deliver, delivery, status)
            try:
                self.assertTrue(started.wait(10))
                change_page.recover_pending(status)
                self.assertEqual(recipients, [delivery.recipients[0]])
            finally:
                release.set()
            sent.result(10)
        self.assertCountEqual(recipients, delivery.recipients)
        self.assertEqual(len(recipients), 2)
        self.assertNotIn(delivery.attempt, status.request_attempts)
        self.assert_record_cleared()

    def test_a_live_request_and_recovery_send_different_rows_once_each(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="not works")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        previous = change_page.DeliveryStatus(self.root)
        recovered = previous.begin(self.page, "C3", "validation", "Check C3", recipients=delivery.alert_recipients)
        started, release = threading.Event(), threading.Event()
        messages: list[tuple[staff.StaffId, str]] = []

        def send(target: staff.StaffId, sender: str, message: str, **_options: str) -> None:
            del sender
            messages.append((target, message))
            if "Change: Numbered moves" in message:
                started.set()
                if not release.wait(10):
                    raise RuntimeError("test did not release the send")

        with patch.object(change_page, "send_to_staff", side_effect=send), ThreadPoolExecutor(max_workers=1) as executor:
            sent = executor.submit(change_page.deliver, delivery, status)
            try:
                self.assertTrue(started.wait(10))
                change_page.recover_pending(status)
                self.assertEqual([target for target, message in messages if "Change: Internal comments clarified" in message],
                                 list(delivery.alert_recipients))
            finally:
                release.set()
            sent.result(10)
        self.assertCountEqual([target for target, message in messages if "Change: Numbered moves" in message],
                              delivery.recipients)
        self.assertIsInstance(status.slots(self.page, "C3").validation, change_page.ValidationRequested)
        self.assertNotIn(delivery.attempt, status.request_attempts)
        self.assertNotIn(recovered, status.request_attempts)

    def test_concurrent_recovery_claims_every_intent_before_routing_and_sends_each_once(self) -> None:
        self.root = self.root / "ownership"
        previous = change_page.DeliveryStatus(self.root)
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        question = previous.ask(self.page, "C1", "Which groups?", recipients=(runner.id,))
        assert isinstance(question, change_page.QuestionDelivery)
        validation = previous.begin(self.page, "C1", "validation", "Check C1", recipients=(runner.id,))
        status = change_page.DeliveryStatus(self.root)
        started, release = threading.Event(), threading.Event()
        assign = change_routing.StaffRouting.owner_and_production

        def pause_assignment(router: change_routing.StaffRouting, listing: Path,
                             row: dict[str, str]) -> change_routing.ChangeAssignment:
            started.set()
            if not release.wait(10):
                raise RuntimeError("test did not release routing")
            return assign(router, listing, row)

        with (patch.object(change_routing.StaffRouting, "owner_and_production", autospec=True,
                           side_effect=pause_assignment) as routed, ThreadPoolExecutor(max_workers=1) as executor,
              patch.object(change_page, "alert_delivery_failures") as alert):
            first = executor.submit(change_page.recover_pending, status)
            try:
                self.assertTrue(started.wait(10))
                for attempt in (validation, question.attempt):
                    self.assertIn(attempt, status.request_attempts)
                    self.assertEqual(status.request_attempts[attempt].state, "claimed")
                change_page.recover_pending(status)
                self.assertEqual(routed.call_count, 1)
                self.assertEqual(self.messages, [])
            finally:
                release.set()
            first.result(10)
        alert.assert_not_called()
        self.assertEqual(len(self.messages), 2)
        for words in ("the user asks you to validate this", "Which groups?"):
            self.assertEqual(sum(words in message for _, _, message in self.messages), 1)
        self.assertEqual(status.request_attempts, {})

    def test_duplicate_deliver_calls_send_once_with_or_without_a_request_claim(self) -> None:
        self.root = self.root / "ownership"
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        for claimed in (True, False):
            with self.subTest(claimed=claimed):
                previous = change_page.DeliveryStatus(self.root)
                attempt = previous.begin(self.page, "C1", "verdict", recipients=(runner.id,))
                status = previous if claimed else change_page.DeliveryStatus(self.root)
                delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt)
                started, release = threading.Event(), threading.Event()
                recipients: list[staff.StaffId] = []

                def send(target: staff.StaffId, sender: str, message: str, **_options: str) -> None:
                    del sender, message
                    recipients.append(target)
                    started.set()
                    if not release.wait(10):
                        raise RuntimeError("test did not release the send")

                with patch.object(change_page, "send_to_staff", side_effect=send), ThreadPoolExecutor(max_workers=1) as executor:
                    first = executor.submit(change_page.deliver, delivery, status)
                    try:
                        self.assertTrue(started.wait(10))
                        change_page.deliver(delivery, status)
                        self.assertEqual(recipients, [runner.id])
                    finally:
                        release.set()
                    first.result(10)
                    change_page.deliver(delivery, status)
                self.assertEqual(recipients, [runner.id])
                self.assertNotIn(attempt, status.request_attempts)
                self.assert_record_cleared()

    def test_completed_and_cleared_attempts_release_the_owner_for_a_new_send(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        for index in range(2):
            attempt = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
            delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt)
            change_page.deliver(delivery, status)
            self.assertNotIn(attempt, status.request_attempts)
            self.assertEqual(len(self.messages), index + 1)
        recorded = status.begin(self.page, "C1", "verdict")
        status.record(change_page.MessageDelivery(self.page, "C1", (), "", recorded))
        self.assertNotIn(recorded, status.request_attempts)
        cleared = status.begin(self.page, "C1", "verdict")
        status.clear(self.page, "C1", "verdict")
        self.assertNotIn(cleared, status.request_attempts)
        question = status.ask(self.page, "C3", "Which groups?")
        assert isinstance(question, change_page.QuestionDelivery)
        with status.locked():
            status.clear_locked(self.page, "C3", status.slots(self.page, "C3"), "question")
        self.assertNotIn(question.attempt, status.request_attempts)
        self.assertEqual(status.request_attempts, {})
        self.assert_record_cleared()

    def test_deliver_releases_a_stale_claim_when_the_saved_intent_is_gone(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        attempt = status.begin(self.page, "C1", "verdict")
        status.path(self.page, "C1").unlink()
        change_page.deliver(change_page.MessageDelivery(self.page, "C1", (), "", attempt), status)
        self.assertNotIn(attempt, status.request_attempts)
        self.assertEqual(self.messages, [])

    def test_duplicate_delivery_keeps_the_sending_owner_when_the_record_disappears(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        attempt = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
        delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt)
        started, release = threading.Event(), threading.Event()
        with patch.object(change_page, "send_to_staff") as sender, ThreadPoolExecutor(max_workers=1) as executor:
            def send(target: staff.StaffId, name: str, message: str, **_options: str) -> None:
                del target, name, message
                started.set()
                if not release.wait(10):
                    raise RuntimeError("test did not release the send")
            sender.side_effect = send
            first = executor.submit(change_page.deliver, delivery, status)
            try:
                self.assertTrue(started.wait(10))
                status.path(self.page, "C1").unlink()
                change_page.deliver(delivery, status)
                self.assertIn(attempt, status.request_attempts)
                self.assertEqual(status.request_attempts[attempt].state, "sending")
                self.assertEqual(sender.call_count, 1)
            finally:
                release.set()
            first.result(10)
        self.assertNotIn(attempt, status.request_attempts)
        self.assertEqual(sender.call_count, 1)

    def test_replacing_then_clearing_a_verdict_releases_all_claims_and_allows_recovery(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        _ = status.begin(self.page, "C1", "verdict")
        _ = status.begin(self.page, "C1", "verdict")
        status.clear(self.page, "C1", "verdict")
        self.assertEqual(status.request_attempts, {})
        previous = change_page.DeliveryStatus(self.root)
        pending = previous.begin(self.page, "C1", "validation", "Check this", recipients=(self.showrunner_id,))
        change_page.recover_pending(status)
        change_page.recover_pending(status)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(status.slots(self.page, "C1").validation, change_page.ValidationRequested(pending, "Check this"))
        self.assertEqual(status.request_attempts, {})

    def test_a_visible_replacement_releases_old_claims_when_directory_sync_fails(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        old = status.begin(self.page, "C1", "validation", "Old")
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("directory sync failed")):
            with self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed):
                _ = status.begin(self.page, "C1", "validation", "New", recipients=(self.showrunner_id,))
        self.assertNotIn(old, status.request_attempts)
        self.assertEqual(status.request_attempts, {})
        current = status.slots(self.page, "C1").validation
        assert isinstance(current, change_page.DeliveryIntent)
        self.assertEqual(current.feedback, "New")
        change_page.recover_pending(status)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(status.slots(self.page, "C1").validation, change_page.ValidationRequested(current.attempt, "New"))

    def test_answering_an_undelivered_question_releases_its_claim_and_allows_recovery(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Which groups?")
        assert isinstance(question, change_page.QuestionDelivery)
        assert isinstance(question, change_page.QuestionDelivery)
        self.assertTrue(status.answer_question(self.page, "C1", question.question_id, "All groups"))
        self.assertNotIn(question.attempt, status.request_attempts)
        previous = change_page.DeliveryStatus(self.root)
        pending = previous.begin(self.page, "C1", "validation", "Check this", recipients=(self.showrunner_id,))
        change_page.recover_pending(status)
        change_page.recover_pending(status)
        self.assertEqual(len(self.messages), 1)
        slots = status.slots(self.page, "C1")
        self.assertEqual(slots.validation, change_page.ValidationRequested(pending, "Check this"))
        self.assertEqual(slots.question, change_page.AnsweredQuestion(question.question_id, "Which groups?", "All groups"))
        self.assertEqual(status.request_attempts, {})

    def test_a_replaced_live_send_preserves_the_new_attempt_until_it_delivers_once(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        old = status.begin(self.page, "C1", "validation", "Old", recipients=(runner.id,))
        started, release = threading.Event(), threading.Event()
        messages: list[str] = []

        def send(target: staff.StaffId, sender: str, message: str, **_options: str) -> None:
            del target, sender
            messages.append(message)
            if message == "Old":
                started.set()
                if not release.wait(10):
                    raise RuntimeError("test did not release the old send")

        with patch.object(change_page, "send_to_staff", side_effect=send), ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(change_page.deliver,
                change_page.MessageDelivery(self.page, "C1", (runner.id,), "Old", old), status)
            try:
                self.assertTrue(started.wait(10))
                new = status.begin(self.page, "C1", "validation", "New", recipients=(runner.id,))
                self.assertNotIn(old, status.request_attempts)
                self.assertEqual(status.request_attempts[new].state, "claimed")
            finally:
                release.set()
            first.result(10)
            self.assertEqual(status.request_attempts[new].state, "claimed")
            current = change_page.MessageDelivery(self.page, "C1", (runner.id,), "New", new)
            change_page.deliver(current, status)
            change_page.deliver(current, status)
        self.assertEqual(messages, ["Old", "New"])
        self.assertEqual(status.slots(self.page, "C1").validation, change_page.ValidationRequested(new, "New"))
        self.assertEqual(status.request_attempts, {})

    def test_recovery_reads_no_staff_or_documents_for_a_completed_question(self) -> None:
        self.root = self.root / "ownership"
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Which groups?")
        assert isinstance(question, change_page.QuestionDelivery)
        self.assertTrue(status.answer_question(self.page, "C1", question.question_id, "All groups"))
        with patch.object(change_page, "list_routing") as routing, patch.object(staff, "snapshot") as snapshot:
            change_page.recover_pending(status)
        routing.assert_not_called()
        snapshot.assert_not_called()
        self.assertEqual(self.messages, [])

    def test_an_unrouted_row_with_a_missing_alert_setting_still_renders(self) -> None:
        _ = self.enterContext(production_staff_record())
        _ = self.enterContext(patch.object(change_routing, "configured_lists_directory", return_value=self.temporary))
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Conflict", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", self.production, producers=[staff.StaffId("missing-producer")], record=staff.snapshot())
        config = self.temporary / "config/review_links.conf"
        _ = config.write_text("\n".join(line for line in config.read_text().splitlines()
                                       if line.partition("=")[0].strip() != "unrouted_alert_retry_seconds") + "\n")
        path = change_page.page_url()
        with redirect_stderr(StringIO()) as errors:
            reply = self.legacy_browser_reply(path)
        forms = BrowserForms()
        forms.feed(reply.body)
        self.assertEqual(reply.status, 200)
        self.assertEqual(forms.tabs["page-owner/C4"], "unrouted")
        self.assertIn("review-links unrouted alert:", errors.getvalue())

        key = self.file_user_question("Route an unknown owner")
        browser = change_page.ReviewBrowser("private-owner", kind="questions")
        status = change_page.DeliveryStatus(self.root)
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        _ = self.production.write_text(self.production.read_text() + f"- **Proposals:** `{question.record.path.parent}`\n")
        record = staff.snapshot()
        without_owner = staff.StaffSnapshot(tuple(row for row in record.rows if row.id != question.owner))
        with patch.object(staff, "snapshot", return_value=without_owner):
            prepared = change_browser.prepare(browser, status)
        self.assertEqual(next(item.tab for item in prepared.questions if item.key == key), "unrouted")

        with self.subTest(owner="absent without Proposals"):
            _ = self.production.write_text("\n".join(line for line in self.production.read_text().splitlines()
                                                    if not line.startswith("- **Proposals:**")) + "\n")
            with patch.object(staff, "snapshot", return_value=without_owner):
                prepared = change_browser.prepare(browser, status)
                body = change_browser.render(browser, status).decode()
                forms = BrowserForms()
                forms.feed(body)
                self.assertIn(key, {item.key for item in prepared.questions})
                self.assertEqual(next(item.tab for item in prepared.questions if item.key == key), "unrouted")
                self.assertEqual(forms.question_counts["unrouted"], 1)
                self.assertIn('Owner unavailable (1)', body)
                self.assertEqual(forms.outcomes[key], [])
                self.assertNotIn(key, forms.save_urls)
                self.assertIn("No showrunner owns this question.", body)
                self.assertIn("Which layout gives each review card enough space for its controls?", body)
                fields = {"row": key, "token": change_browser.row_token(browser, key),
                          "outcome": "answer", "feedback": "Use compact"}
                with self.assertRaisesRegex(change_page.QuestionAnswerRefused, "No showrunner owns"):
                    _ = change_browser.submit(browser, urlencode(fields), status)

    def test_recovery_clears_a_true_orphan_without_saving_or_sending_a_verdict(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        _ = status.begin(self.page, "C1", "verdict")
        before = self.review_list.read_bytes()
        restarted = change_page.DeliveryStatus(self.root)
        change_page.recover_pending(restarted)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])
        self.assertIsInstance(restarted.slots(self.page, "C1").verdict, change_page.NoDelivery)

    def test_a_failed_send_uses_the_second_call_for_the_alert(self) -> None:
        calls: list[str] = []
        def send(recipient: str, sender: str, message: str, **_options: str) -> None:
            calls.append(message)
            if len(calls) == 1:
                raise RuntimeError("socket unavailable")
            self.capture_message(recipient, sender, message)
        with patch.object(change_page, "send_message", side_effect=send):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertEqual(len(calls), 2)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertNotIn("delivery needs attention", calls[0])
        self.assertIn("delivery needs attention", calls[1])
        self.assert_record_cleared()

    def test_a_failed_showrunner_send_keeps_the_saved_row_out_of_the_page_and_footer(self) -> None:
        calls: list[str] = []
        with (patch.object(change_page, "send_message", side_effect=self.fail_all_but_alerts(calls)),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertEqual(len(calls), 2)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertIn("socket unavailable", self.messages[0][2])
        self.assertNotIn("no separate showrunner for the alert", errors.getvalue())
        self.assert_record_cleared()
        path, forms, content = self.browser()
        del path
        self.assertEqual(forms.counts["page-owner"], 2)
        self.assertEqual(footer_counts.changes(self.production), forms.counts["page-owner"])
        self.assert_no_delivery_controls(content)

    def test_works_keeps_the_alert_when_its_only_showrunner_refuses_every_send(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer()), status)
        self.assertIsInstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "send_to_staff", side_effect=change_page.FinalSendFailure("offline")) as send,
              redirect_stderr(StringIO())):
            _ = change_page.deliver_with_outcome(delivery, status)
        self.assertEqual(send.call_count, 2)
        [alert] = status.closeout_fields(self.page, "C1").get("pending_alerts", [])
        assert "recipient" in alert
        self.assertEqual(alert["recipient"], self.showrunner_id)
        self.assertIn("works", alert["message"])
        key = alert.get("key", "")
        self.assertTrue(key)
        self.assert_record_cleared()

        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            change_page.recover_pending(restarted)
            change_page.recover_pending(restarted)
        send.assert_called_once_with(self.showrunner_id, change_page.SENDER, alert["message"], key=key,
                                     purpose="alert")
        self.assertEqual(restarted.closeout_fields(self.page, "C1").get("pending_alerts"), [])

    def test_submission_message_recovery_reuses_the_claim_and_receipt(self) -> None:
        recipient = fixture_member('producer', name='producer')
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        runner = showrunners.owner_for("page-owner")
        kind = new_item_dialog.SubmissionKind.BUG
        request = new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-{kind}-{recipient.id}', kind,
                                                recipient.id, 'Check the build.', new_item_dialog.NoEvidence())
        native = review_submissions.submit(request)
        code = save_old_proof(native)
        status = change_page.DeliveryStatus(self.root)
        first = review_actions.prepare_submission_delivery(native, request.words, status)
        assert isinstance(first, change_page.MessageDelivery)
        with self.assertRaisesRegex(review_actions.SubmissionDeliveryPending, "still sending"):
            _ = review_actions.prepare_submission_delivery(native, request.words, status)
        command = change_page.reply_command(native.key)
        self.assertIn(command, first.message)
        sent_message = first.message.removesuffix(command) + change_page.scoped_reply_message(native.key).text
        self.assertNotIn(code, native.path.read_text(encoding="utf-8"))
        self.assertNotIn(code, status.path(first.page, first.row).read_text(encoding="utf-8"))
        with patch.object(change_page, 'send_once', return_value=[
            change_page.DeliveryFailure(recipient.id, 'The fixture sender is unavailable.')
        ]), patch.object(change_page, 'send_to_staff') as alert:
            change_page.deliver(first, status)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], runner.id)
        self.assertIn('The fixture sender is unavailable.', cast(str, alert.call_args.args[2]))
        retried = review_actions.prepare_submission_delivery(native, request.words, status)
        assert isinstance(retried, change_page.MessageDelivery)
        self.assertEqual(retried.attempt, first.attempt)
        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, 'send_to_staff') as send:
            with patch.object(restarted, 'write_slots', side_effect=OSError('Cannot write the delivery receipt.')):
                change_page.recover_review_messages(restarted)
            change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
            send.assert_called_once_with(recipient.id, change_page.SENDER, sent_message,
                key=change_page.review_delivery_key(first.page.review_list, first.row, first.attempt))
        self.assertNotIn(code, status.path(first.page, first.row).read_text(encoding="utf-8"))
        self.assertNotIn(code, status.closeout_path(first.page, first.row).read_text(encoding="utf-8"))
        self.assertIsInstance(review_actions.prepare_submission_delivery(native, request.words, restarted),
                              change_page.NoMessageDelivery)
        self.assertTrue(review_submissions.answer(native.key, 'The check passed.', native.owner))
        self.assertIsInstance(review_actions.prepare_submission_delivery(
            review_submissions.submit(request), request.words, restarted), change_page.NoMessageDelivery)

    def test_a_draft_sent_two_times_gives_its_owner_one_notice_while_the_sender_keeps_it(self) -> None:
        # List 3052 (I508): the sender kept the notice for a busy owner; each try, repost and restart sent a copy.
        recipient = fixture_member('producer', name='producer')
        kind = new_item_dialog.SubmissionKind.BUG
        request = new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-{kind}-{recipient.id}', kind,
                                                recipient.id, 'Check the build.', new_item_dialog.NoEvidence())
        status = change_page.DeliveryStatus(self.root)
        held = change_page.DeliveryUnconfirmed(needs_staff_receipt=True, held=True, kept=True)
        with (patch.object(change_page, 'send_to_staff', return_value=held) as send,
              patch.object(staff, 'delivery_recorded', return_value=False)):
            for _ in range(2):
                delivery = review_actions.prepare_submission_delivery(review_submissions.submit(request),
                                                                      request.words, status)
                change_page.deliver(delivery, status)
                assert isinstance(delivery, change_page.MessageDelivery)
                saved = status.metadata_page(delivery.page)
                assert isinstance(saved, change_page.ReviewMessagePage)
                self.assertFalse(saved.delivery_confirmed())
            change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
        owner_notices = [call for call in send.call_args_list if call.args[0] == recipient.id]
        self.assertEqual(len(owner_notices), 1)

    def test_delivery_failure_survives_restart_until_the_same_row_succeeds(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        recipient = staff.StaffId('fixture-recipient')
        attempt = status.begin(self.page, 'C1', 'verdict', recipients=(recipient,))
        delivery = change_page.MessageDelivery(self.page, 'C1', (recipient,), 'Saved answer', attempt)
        with patch.object(change_page, 'send_to_staff', side_effect=RuntimeError('owner offline')):
            change_page.deliver(delivery, status)
        expected = change_page.FailedDelivery(attempt, self.page.review_list, 'C1', 'owner offline')
        restarted = change_page.DeliveryStatus(self.root)
        self.assertEqual(restarted.failed_delivery(self.page, 'C1'), expected)
        self.assert_record_cleared()
        # A repeated completion cannot erase the failure from its finished attempt.
        restarted.record(delivery)
        self.assertEqual(restarted.failed_delivery(self.page, 'C1'), expected)
        with patch.object(change_page, 'send_to_staff') as sender:
            restarted.notify_closeout_failure(self.page, 'C1', 'Earlier alert', (recipient,))
            other_attempt = restarted.begin(self.page, 'C3', 'verdict', recipients=(recipient,))
            change_page.deliver(replace(delivery, row='C3', attempt=other_attempt), restarted)
            self.assertEqual(restarted.failed_delivery(self.page, 'C1'), expected)
            retry = restarted.begin(self.page, 'C1', 'verdict', recipients=(recipient,))
            change_page.deliver(replace(delivery, attempt=retry), restarted)
            restarted.notify_closeout_failure(self.page, 'C1', 'Earlier alert', (recipient,))
        self.assertEqual(sender.call_count, 3)
        self.assertIsInstance(change_page.DeliveryStatus(self.root).failed_delivery(self.page, 'C1'),
                              change_page.NoFailedDelivery)
        self.assert_record_cleared()

    def test_a_late_failure_cannot_replace_a_newer_attempts_result(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        old = status.begin(self.page, 'C1', 'verdict')
        current = status.begin(self.page, 'C1', 'verdict')
        delivery = change_page.MessageDelivery(self.page, 'C1', (), 'Saved answer', current)
        failed = change_page.FailedDelivery(current, self.page.review_list, 'C1', 'current error')
        status.record(delivery, failed)
        status.record(replace(delivery, attempt=old),
                      change_page.FailedDelivery(old, self.page.review_list, 'C1', 'old error'))
        self.assertEqual(status.failed_delivery(self.page, 'C1'), failed)

    def test_kept_submission_sends_no_alert_or_second_copy(self) -> None:
        recipient = fixture_member("producer", name="producer")
        kind = new_item_dialog.SubmissionKind.BUG
        request = new_item_dialog.NewItemRequest(f"r1-{uuid4().hex}-{kind}-{recipient.id}", kind,
                                                recipient.id, "Check the build.", new_item_dialog.NoEvidence())
        status = change_page.DeliveryStatus(self.root)
        delivery = review_actions.prepare_submission_delivery(review_submissions.submit(request), request.words, status)
        self.check_kept_review_message(delivery, status)

    def test_recovery_accepts_a_skipped_submission_only_with_proof_of_handoff(self) -> None:
        recipient = fixture_member("producer", name="bob")
        kind = new_item_dialog.SubmissionKind.BUG
        for wait in ("batch", "resume", "queued", ""):
            with self.subTest(wait=wait):
                request = new_item_dialog.NewItemRequest(f"r1-{uuid4().hex}-{kind}-{recipient.id}", kind,
                                                        recipient.id, "Check the build.", new_item_dialog.NoEvidence())
                status = change_page.DeliveryStatus(self.root)
                delivery = review_actions.prepare_submission_delivery(
                    review_submissions.submit(request), request.words, status)
                assert isinstance(delivery, change_page.MessageDelivery)
                output = "SKIPPED: A previous send used this key."
                if wait:
                    output += f"\nSEND_HANDOFF: {wait}"
                skipped = subprocess.CompletedProcess([], 0, output, "")
                sent = subprocess.CompletedProcess([], 0, "SENT: accepted", "")
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(subprocess, "run", side_effect=[skipped, sent]) as run):
                    change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
                    change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
                command = cast(list[str], run.call_args_list[0].args[0])
                self.assertIn(f"staff:{recipient.id}", command)
                failure = status.failed_delivery(delivery.page, delivery.row)
                if wait:
                    self.assertIsInstance(failure, change_page.NoFailedDelivery)
                    run.assert_called_once()
                else:
                    self.assertIsInstance(failure, change_page.FailedDelivery)
                    self.assertEqual(run.call_count, 2)
                    self.assertIn("Change review delivery needs attention", str(run.call_args))

    def test_kept_feedback_sends_no_alert_or_second_copy(self) -> None:
        key = self.file_user_question(asker=fixture_member("producer", name="bob"))
        item, = review_items.read(self.root, members=staff.snapshot(), reply_target=key)
        status = change_page.DeliveryStatus(self.root)
        delivery, _ = review_actions.save_action_feedback(
            item, "feedback", "Feedback", "Check the build.", lambda _delivery: "saved", status, revision="")
        self.check_kept_review_message(delivery, status)

    def check_kept_review_message(self, delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                                  status: change_page.DeliveryStatus) -> None:
        assert isinstance(delivery, change_page.MessageDelivery)
        kept = subprocess.CompletedProcess([], 0, "KEPT: waiting for a batch\nSEND_HANDOFF: batch", "")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=kept) as run):
            outcome = change_page.deliver_with_outcome(delivery, status)
            change_page.deliver(delivery, status)
            change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
        self.assertEqual(outcome, change_page.DeliveryUnconfirmed(held=True, kept=True))
        self.assertIsInstance(status.failed_delivery(delivery.page, delivery.row), change_page.NoFailedDelivery)
        run.assert_called_once()

    def test_question_answer_alerts_only_without_a_handoff(self) -> None:
        from scripts.review_links import delivery_stops

        recipient = fixture_member("producer", name="bob")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("fixture", kind="questions")
        sent = subprocess.CompletedProcess([], 0, "SENT: accepted", "")
        for code, output in ((0, "KEPT: waiting for a batch\nSEND_HANDOFF: batch"), (1, "QUEUED: absent"),
                             (3, "FAILED: offline"), (2, "REFUSED: unavailable"), (5, "PENDING: unknown")):
            with self.subTest(output=output):
                key = self.file_user_question(f"Layout {code}", asker=recipient)
                source = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
                delivery, _ = change_browser.submit_question(source, "answer", "Use the tool clock.", status)
                assert isinstance(delivery, change_page.MessageDelivery)
                result = subprocess.CompletedProcess([], code, output, "")
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(delivery_stops, "record"),
                      patch.object(subprocess, "run", side_effect=[result, sent]) as run):
                    outcome = change_page.deliver_with_outcome(delivery, status)
                    change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
                command = cast(list[str], run.call_args_list[0].args[0])
                self.assertIn(f"staff:{recipient.id}", command)
                if code in (0, 1):
                    self.assertEqual(outcome, change_page.DeliveryUnconfirmed(held=True, kept=True))
                    run.assert_called_once()
                else:
                    self.assertIsInstance(outcome, change_page.FailedDelivery)
                    self.assertEqual(run.call_count, 2)
                    self.assertIn("Change review delivery needs attention", str(run.call_args))

    def test_a_window_skip_with_a_failed_copy_keeps_the_words_unconfirmed(self) -> None:
        output = "SKIPPED: key 'review:test' last sent to person inside its window\nSEND_NOT_ARRIVED: copy limit"
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output, "")):
            outcome, _ = change_page.console_words_outcome("session:fixture", "fixture", "Words", "review:test", "person")
        self.assertIsInstance(outcome, change_page.UnprovedDelivery)

    def test_an_accepted_message_without_proof_is_unconfirmed_and_gets_no_second_send(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        status = change_page.DeliveryStatus(self.root)
        for accepted in (SAVED, SUBMITTED):
            result = subprocess.CompletedProcess([], accepted.exit_code, accepted.text, "")
            with (self.subTest(text=accepted.text), patch.object(change_page, "send_message", new=SEND_MESSAGE),
                  patch.object(subprocess, "run", return_value=result) as run):
                attempt = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
                delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt, (runner.id,))
                self.assertEqual(change_page.deliver_with_outcome(delivery, status),
                                 change_page.DeliveryUnconfirmed(held=True, kept=True))
                run.assert_called_once()
                self.assertIsInstance(status.failed_delivery(self.page, "C1"), change_page.NoFailedDelivery)
            self.assert_record_cleared()

    def test_queued_and_unconfirmed_sends_do_not_confirm_delivery(self) -> None:
        from scripts.review_links import delivery_stops

        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        status = change_page.DeliveryStatus(self.root)
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                  ["send.py"], 0, "SENT: delivered\nSEND_NOT_ARRIVED: the first copy expired", ""))):
            self.assertIsInstance(change_page.send_to_staff(
                runner.id, "fixture", "Saved answer", key="review:replacement"), change_page.DeliveryConfirmed)
        for code, output in ((0, "KEPT: sender holds the message"), (1, "QUEUED: recipient absent"), (5, "PENDING: delivery unconfirmed")):
            with self.subTest(output=output):
                result = subprocess.CompletedProcess([], code, output, "")
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(delivery_stops, "record") as stop,
                      patch.object(subprocess, "run", return_value=result) as run):
                    pending: set[staff.StaffId] = set()
                    self.assertEqual(change_page.send_once(
                        "fixture", (runner.id,), "Saved answer", key="review:fixture", pending_recipients=pending), [])
                    self.assertEqual(pending, {runner.id})
                    run.reset_mock()
                    attempt = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
                    delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt,
                                                          (runner.id,))
                    outcome = change_page.deliver_with_outcome(delivery, status)
                    if code == 5:
                        self.assertIsInstance(outcome, change_page.FailedDelivery)
                        self.assertEqual(run.call_count, 2)
                        self.assertIsInstance(status.failed_delivery(self.page, "C1"), change_page.FailedDelivery)
                    else:
                        self.assertEqual(run.call_count, 1)
                        self.assertIsInstance(outcome, change_page.DeliveryUnconfirmed)
                        self.assertIsInstance(status.failed_delivery(self.page, "C1"), change_page.NoFailedDelivery)
                        stop.assert_not_called()
                self.assert_record_cleared()

        ended = subprocess.CompletedProcess([], 6, "RETRY: waiting\nSEND_NOT_ARRIVED: No receipt.", "")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=ended) as run):
            attempt = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
            delivery = change_page.MessageDelivery(self.page, "C1", (runner.id,), "Saved answer", attempt, (runner.id,))
            self.assertIsInstance(change_page.deliver_with_outcome(delivery, status), change_page.DeliveryUnconfirmed)
            run.assert_called_once()

    def test_console_words_pass_a_review_hold_and_a_kept_send_is_not_delivered(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        headers = (send_result.OutcomeHeader("kept", "page-owner is in a review; held in held.md", ""),
                   send_result.OutcomeHeader("skipped", "The batch already has the words.", "", send_result.HandoffWait.BATCH),
                   send_result.OutcomeHeader("queued", "recipient absent", "", send_result.HandoffWait.QUEUED))
        outcomes: tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, ...] = (
            *(send_result.ConfirmedSendOutcome(header) for header in headers), send_result.UnconfirmedSendOutcome())
        for kept in outcomes:
            with self.subTest(outcome=kept):
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(unrouted_alert, "message_outcome", return_value=(kept, "")) as transport):
                    failures = change_page.send_once("fixture", (runner.id,), "Saved answer",
                                                             key="review:fixture", confirm=True)
                # List 3052: kept, batched, queued or unknown, the sender has the words: one try sends one copy,
                # and the send stays pending.
                self.assertEqual(failures, [change_page.UnconfirmedDelivery(
                    runner.id, "The sender keeps the message for later delivery.", held=True)])
                self.assertEqual(transport.call_count, 1)
                self.assertTrue(all("--urgent" in call.args for call in transport.call_args_list))

    def test_a_refusal_before_transport_stays_a_failure_that_alerts(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        refused = subprocess.CompletedProcess([], 2, "", "send.py: the roster entry cannot receive messages")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=refused)):
            failures = change_page.send_once("fixture", (runner.id,), "Saved answer", key="review:fixture")
        self.assertEqual(failures, [change_page.DeliveryFailure(runner.id, "send.py: the roster entry cannot receive messages")])

    def test_one_failed_send_records_one_delivery_tries_stop(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        refused = subprocess.CompletedProcess([], 2, "", "send.py: the roster entry cannot receive messages")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = f"review:{uuid4().hex}"
        path = state / limit_stops.RECORD_NAME
        sent = subprocess.CompletedProcess([], 0, "SENT: accepted", "")
        unproved = subprocess.CompletedProcess([], 0, "", "")
        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}),
              patch.object(change_page, "send_message", wraps=SEND_MESSAGE) as send,
              patch.object(subprocess, "run", return_value=refused) as transport):
            _ = change_page.send_once("fixture", (runner.id, runner.id), "Saved answer", key=key)
            send.assert_called_once()
            line, = path.read_text(encoding="utf-8").splitlines()
            stop = cast(dict[str, object], json.loads(line))
            self.assertEqual((stop["limit"], stop["value"], stop["work"], stop["count"]),
                             ("review_links.conf delivery_tries", 1, f"Review delivery {key}", 1))
            for delivery_key, recipient, result, count in (
                    (key, runner.id, refused, 1), (key, runner.id, unproved, 1), (key, runner.id, refused, 1),
                    (key, self.unit.id, refused, 2),
                    (key, runner.id, sent, 2), (key, self.unit.id, refused, 2),
                    (key, runner.id, refused, 3), (key + "-other", runner.id, refused, 4)):
                with self.subTest(key=delivery_key, recipient=recipient, result=result.returncode, count=count):
                    transport.return_value = result
                    failures = change_page.send_once("fixture", (recipient,), "Saved answer", key=delivery_key)
                    self.assertEqual(len(failures), int(result is refused))
                    self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), count)

    def test_a_busy_key_or_a_missing_header_alerts_after_the_last_try(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        busy = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("retry", "key has a delivery in progress", ""))
        for outcome in (busy, send_result.UnconfirmedSendOutcome()):
            with (self.subTest(outcome=outcome), patch.object(change_page, "send_message", new=SEND_MESSAGE),
                  patch.object(unrouted_alert, "message_outcome", return_value=(outcome, ""))):
                failures = change_page.send_once("fixture", (runner.id,), "Saved answer",
                                                         key="review:fixture", confirm=True)
                # List 3052: a busy key or a lost header gets no second send.
                self.assertEqual(failures, [change_page.UnconfirmedDelivery(
                    runner.id, "The sender keeps the message for later delivery.", held=True)])
                with patch.object(change_page, "send_to_staff", return_value=None) as alert:
                    self.assertTrue(change_page.alert_delivery_failures(
                        failures, 1, source=self.review_list, row="C1", message="Saved answer",
                        recipients=(staff.StaffId("another-showrunner"),), attempt="fixture"))
                alert.assert_called_once()

    def test_a_closeout_alert_that_stays_pending_is_sent_again(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        recipients = (staff.StaffId("another-showrunner"),)
        with patch.object(change_page, "send_to_staff", side_effect=[change_page.DeliveryUnconfirmed(), None]) as send:
            with self.assertRaises(change_page.UnconfirmedSend):
                status.notify_closeout_failure(self.page, "C1", "The verdict was not delivered.", recipients)
            status.notify_closeout_failure(self.page, "C1", "The verdict was not delivered.", recipients)
            status.notify_closeout_failure(self.page, "C1", "The verdict was not delivered.", recipients)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])

    def test_staff_delivery_receipt_survives_a_family_switch_and_lost_reply(self) -> None:
        _ = write_config_fixture(conf.path("staff"))
        _ = write_config_fixture(conf.path("send"))
        _ = write_config_fixture(conf.path("machines"))
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-producer")
        first = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now().astimezone())
        original = change_page.review_delivery_key(self.review_list, "C1", "fixture-action")
        delivered: list[tuple[str, str]] = []
        calls: list[str] = []

        def accept(options: send.Options, *_args: object, owner: staff.StaffOwner) -> send.Result:
            acceptance = options.acceptance
            assert isinstance(acceptance, send.StaffTransportAcceptance)
            acceptance.start()
            delivered.append((owner.native_address, options.delivery_id))
            acceptance.save_proof("accepted")
            return send.Result("sent", "fixture delivery")

        def wire(recipient: str, sender: str, message: str, *options: str) -> tuple[change_page.ConsoleWordsOutcome, str]:
            self.assertEqual(recipient, f"staff:{member.id}")
            parsed = send.parse(["--to", recipient, "--from", sender, "--text", message, *options])
            self.assertEqual(parsed.key, parsed.delivery_id)
            calls.append(parsed.delivery_id)
            result = send.send_with_membership(parsed)
            if len(calls) == 1:
                return send_result.UnconfirmedSendOutcome(), "Fixture lost the reply."
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(result.outcome, result.detail, "")), ""

        with (patch.object(unrouted_alert, "message_outcome", side_effect=wire),
              patch.object(send, "machine", return_value="natedev"),
              patch.object(send, "STATE", self.temporary / "message"),
              patch("scripts.message.send._send_with_review", side_effect=accept)):
            self.assertEqual(change_page.send_to_staff(member.id, "fixture", "Saved words.", key=original),
                             change_page.DeliveryUnconfirmed(needs_staff_receipt=True, held=True))
            self.assertTrue(staff.delivery_recorded(member.id, original))
            second = staff.publish_owner(first, staff.StaffId(str(uuid4())), "codex", "natedev", started_at=datetime.now().astimezone())
            self.assertEqual(change_page.send_to_staff(member.id, "fixture", "Saved words.", key=original),
                             change_page.DeliveryConfirmed(already_accepted=True))
            next_key = change_page.review_delivery_key(self.review_list, "C1", "next-fixture-action")
            self.assertIsInstance(change_page.send_to_staff(member.id, "fixture", "Next words.", key=next_key),
                                  change_page.DeliveryConfirmed)
        self.assertEqual(calls, [original, original, next_key])
        self.assertEqual(delivered, [(f"session:{first.current_session}", original), (f"codex:{second.current_session}", next_key)])

    def test_change_send_reports_unavailable_test_owners_and_keeps_live_routing(self) -> None:
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-producer")
        ownership = staff.RecordedOwnership(42, "codex", "mac")
        member = replace(member, ownership=ownership)
        for row, reason in (
            (replace(member, ownership=replace(ownership, fenced=True)), "fenced"),
            (replace(member, exited=staff.Exited("fixture", "fixture", "fixture")), "stopped"),
            (replace(member, ownership=staff.LegacyOwnership(), unknown_fields={"owner_generation": 42}), "incomplete owner proof"),
        ):
            members = staff.StaffSnapshot((row,))
            with (self.subTest(reason=reason), staff.supplied_snapshot(members),
                  patch.object(staff, "authority_snapshot", return_value=members),
                  patch.object(staff, "delivery_recorded", return_value=False),
                  patch.object(unrouted_alert, "message_outcome") as wire):
                with self.assertRaisesRegex(change_page.FinalSendFailure, reason) as failure:
                    _ = change_page.send_to_staff(row.id, "fixture", "Saved words.", key="saved-action")
                self.assertNotIn("generation", str(failure.exception))
                wire.assert_not_called()
        live = replace(member, kind="producer", name="live-producer", ownership=replace(ownership, fenced=True))
        with (staff.supplied_snapshot(staff.StaffSnapshot((live,))),
              patch.object(staff, "authority_snapshot", side_effect=OSError("Staff is unavailable.")) as authority,
              patch.object(change_page, "send_message") as wire):
            self.assertIsInstance(change_page.send_to_staff(live.id, "fixture", "Saved words.", key="saved-action"),
                                  change_page.DeliveryConfirmed)
            wire.assert_called_once_with(f"staff:{live.id}", "fixture", "Saved words.",
                                         key="saved-action", recipient_key=live.id)
            authority.assert_not_called()

    def test_change_send_uses_authority_when_the_cached_owner_is_fenced(self) -> None:
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-owner")
        first = replace(member, ownership=staff.RecordedOwnership(1, "claude", "natedev", fenced=True))
        current = replace(member, current_session=staff.StaffId(str(uuid4())),
                          ownership=staff.RecordedOwnership(2, "codex", "mac"))
        accepted = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        with (staff.supplied_snapshot(staff.StaffSnapshot((first,))),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((current,))),
              patch.object(change_page, "console_words_outcome", return_value=(accepted, "")) as transport):
            result = change_page.send_to_staff(member.id, "fixture", "Saved words.", key="saved-action")
        self.assertEqual(result, change_page.DeliveryConfirmed())
        transport.assert_called_once_with(f"staff:{member.id}", "fixture", "Saved words.", "saved-action",
                                          member.id, staff_delivery=True, urgent=True)

    def test_failed_alert_does_not_stop_the_next_alert(self) -> None:
        failures = [change_page.DeliveryFailure(staff.StaffId(name), "offline") for name in ("producer", "owner")]
        outcomes = [change_page.FinalSendFailure(send.RELAY_FAILED), change_page.DeliveryConfirmed()]
        with (patch.object(change_page, "send_to_staff", side_effect=outcomes) as sender,
              redirect_stderr(StringIO()) as journal):
            reached = change_page.alert_delivery_failures(
                failures, 1, source=self.review_list, row="C1", message="Saved answer",
                recipients=(staff.StaffId("another-showrunner"),), attempt="fixture")
        self.assertIn(send.RELAY_FAILED, journal.getvalue())
        self.assertEqual(sender.call_count, 2)
        for attempt, failure in zip(sender.call_args_list, failures, strict=True):
            self.assertIn(f"Recipient: {failure.recipient}", cast(str, attempt.args[2]))
        self.assertTrue(reached)

    def test_an_alert_that_stays_pending_has_not_reached_anyone(self) -> None:
        failure = change_page.DeliveryFailure(staff.StaffId("page-owner"), "recipient is offline")
        for result, reached in ((change_page.DeliveryUnconfirmed(), False), (change_page.DeliveryConfirmed(), True)):
            with self.subTest(result=result), patch.object(change_page, "send_to_staff", return_value=result):
                self.assertEqual(change_page.alert_delivery_failures(
                    [failure], 1, source=self.review_list, row="C1", message="Saved answer",
                    recipients=(staff.StaffId("another-showrunner"),), attempt="fixture"), reached)

    def test_server_start_delivers_a_legacy_pending_verdict_without_page_context(self) -> None:
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        status = change_page.DeliveryStatus(self.root)
        _ = status.path(self.page, "C1").write_text(json.dumps({
            "attempt": "legacy", "state": "pending", "kind": "verdict"}))
        self.messages.clear()
        self.delivery_done.clear()
        with started_review_server(("127.0.0.1", 0), self.root):
            self.assertTrue(self.delivery_done.is_set())
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertIn("Change review: works", self.messages[0][2])
        self.assert_record_cleared()

    def test_restart_finds_pending_records_without_page_context_and_reads_each_list_once(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        for row in ("C1", "C3"):
            _ = status.begin(self.page, row, "validation", "Check this change", recipients=(self.showrunner_id,))
            fields = cast(dict[str, object], json.loads(status.path(self.page, row).read_text()))
            self.assertNotIn("page", fields)
        with patch.object(change_review, "review_snapshot", wraps=change_review.review_snapshot) as read:
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args, (self.review_list,))
        self.assertEqual(len(self.messages), 2)
        for row in ("C1", "C3"):
            self.assertEqual(sum({"C1": "Change: Numbered moves", "C3": "Change: Internal comments clarified"}[row] in message for _, _, message in self.messages), 1)
            self.assertIsInstance(status.slots(self.page, row).validation, change_page.ValidationRequested)
        before = self.review_list.read_bytes()
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_restart_ignores_a_legacy_records_stored_page_context(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        _ = status.begin(self.page, "C1", "validation", "Keep these words", recipients=(self.showrunner_id,))
        path = status.path(self.page, "C1")
        fields = cast(dict[str, object], json.loads(path.read_text()))
        fields["page"] = {"review_list": "/missing-list", "production": "/wrong-production", "row": "C999"}
        _ = path.write_text(json.dumps(fields))
        before = self.review_list.read_bytes()
        restarted = change_page.DeliveryStatus(self.root)
        change_page.recover_pending(restarted)
        change_page.recover_pending(restarted)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Change review: the user asks you to validate this", self.messages[0][2])
        self.assertIn(f"List: {self.review_list}", self.messages[0][2])
        self.assertIn("Production: page-owner", self.messages[0][2])
        self.assertIn("User feedback: Keep these words", self.messages[0][2])
        self.assertNotIn("/wrong-production", self.messages[0][2])
        self.assertNotIn("page", cast(dict[str, object], json.loads(path.read_text())))
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertIsInstance(status.slots(self.page, "C1").validation, change_page.ValidationRequested)

    def test_recovered_messages_use_the_same_owner_production_as_live_messages(self) -> None:
        doc = self.production_copy("current-owner")
        runner = fixture_member("showrunner", name="current-owner", doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer()), status)
        change_page.deliver(delivery, status)
        self.assertEqual(len(self.messages), 1)
        _ = status.begin(self.page, "C1", "verdict", recipients=(runner.id,))
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(len(self.messages), 2)
        production_lines = [next(line for line in message.splitlines() if line.startswith("Production:"))
                            for _, _, message in self.messages]
        self.assertEqual(production_lines, ["Production: current-owner"] * 2)
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["current-owner"] * 2)
        self.assert_record_cleared()

    def test_browser_and_recovery_use_the_same_owner_and_production_function(self) -> None:
        doc = self.temporary / "current-owner-production.md"
        _ = doc.write_text(self.production.read_text())
        runner = fixture_member("showrunner", name="current-owner", doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        assignments: list[change_routing.ChangeAssignment] = []
        resolve = change_routing.StaffRouting.owner_and_production

        def capture(routing: change_routing.StaffRouting, listing: Path, row: dict[str, str]) -> change_routing.ChangeAssignment:
            assignment = resolve(routing, listing, row)
            if listing == self.review_list and row["#"] == "C1":
                assignments.append(assignment)
            return assignment

        status = change_page.DeliveryStatus(self.root)
        _ = status.begin(self.page, "C1", "validation", "Check the proof", recipients=(runner.id,))
        with patch.object(change_routing.StaffRouting, "owner_and_production", autospec=True, side_effect=capture):
            prepared = change_browser.prepare(change_page.ReviewBrowser("token"), status)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        change = next(item for item in prepared.changes if item.key == "page-owner/C1")
        self.assertIsInstance(change.page, change_page.AssignedReviewPage)
        assert isinstance(change.page, change_page.AssignedReviewPage)
        self.assertEqual(assignments, [change_routing.ChangeAssignment(change.page.owner, change.page.production)] * 2)
        self.assertEqual(change.page.owner.showrunner_recipients, (runner.id,))
        self.assertEqual(change.page.production, doc)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Production: current-owner", self.messages[0][2])

    def test_a_row_without_a_staff_unit_uses_its_list_showrunner_and_production(self) -> None:
        row = change_page.answer_row(self.page, "C1") | {"Producer": "", "Merged": "", "Production": "another-production"}
        routing = change_page.list_routing({self.review_list: change_review.review_snapshot(self.review_list)})
        assignment = routing.owner_and_production(self.review_list, row)
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        self.assertEqual(assignment.owner, change_routing.ShowrunnerOwnChange(runner.id, "page-owner"))
        self.assertEqual(assignment.production, self.production)

    def test_two_orphan_answers_save_and_reach_the_root_after_the_first_stamps_its_document(self) -> None:
        listing = self.temporary / "change-review - orphan.md"
        missing = self.temporary / "wrapped-production.md"
        _ = listing.write_text("\n".join((
            "---", "productions:", f'  - "{missing}"', "---", "## To review", "",
            "| # | Change | Merged | How to check |",
            "| --- | --- | --- | --- |",
            "| C1 | First orphan | | Read the first change |",
            "| C2 | Second orphan | | Read the second change |", "")))
        settings = Path(os.environ["CONF_DIR"]) / "review_links.conf"
        _ = write_config_fixture(settings, "unrouted_alert_recipient=unrouted-alerts\n")
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        browser = change_page.ReviewBrowser("orphan-token")
        status = change_page.DeliveryStatus(self.root)
        for number in (1, 2):
            with self.subTest(row=number):
                prepared = change_browser.prepare(browser, status)
                change = next(item for item in prepared.changes if item.key == f"orphan/C{number}")
                page = change.page
                self.assertIsInstance(page, change_page.AssignedReviewPage)
                assert isinstance(page, change_page.AssignedReviewPage)
                self.assertEqual(page.owner, change_routing.ShowrunnerOwnChange(runner.id, runner.name))
                self.assertEqual(change.tab, runner.name)
                self.assertEqual(page.production, self.production)
                self.assertEqual(page.owner.showrunner_recipients, (runner.id,))
                delivery = change_page.submit(page, urlencode({"row": f"C{number}", "token": page.token,
                    "outcome": "works", "feedback": ""}), status)
                self.assertIsInstance(delivery, change_page.MessageDelivery)
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertEqual(delivery.recipients, (runner.id,))
                change_page.deliver(delivery, status)
                self.assertEqual(change_review.review_snapshot(listing).reviewed[-1]["Verdict"], "works")
                self.assertIn(self.production, change_routing.list_documents(listing.read_text()))
                self.assertEqual([recipient for recipient, _, _ in self.messages], [runner.name] * number)
                self.assertIn("Change review: works", self.messages[-1][2])
        self.assertEqual({row["#"]: row["Verdict"] for row in change_review.review_snapshot(listing).reviewed},
                         {"C1": "works", "C2": "works"})

    def test_new_delivery_records_never_store_page_context(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        verdict = status.begin(self.page, "C1", "verdict")
        validation = status.begin(self.page, "C2", "validation", "Keep this feedback")
        question = status.ask(self.page, "C3", "Which comments?")
        assert isinstance(question, change_page.QuestionDelivery)
        for row, attempt in (("C1", verdict), ("C2", validation), ("C3", question.attempt)):
            with self.subTest(row=row):
                fields = cast(dict[str, object], json.loads(status.path(self.page, row).read_text()))
                self.assertNotIn("page", fields)
                self.assertEqual(status.slots(self.page, row).intents()[0].attempt, attempt)
        status.record(change_page.MessageDelivery(self.page, "C2", (), "", validation))
        self.assertIsInstance(status.slots(self.page, "C2").validation, change_page.ValidationRequested)
        self.assertNotIn("page", cast(dict[str, object], json.loads(status.path(self.page, "C2").read_text())))
        self.assertTrue(status.answer_question(self.page, "C3", question.question_id, "The comments below the change"))
        self.assertEqual(status.slots(self.page, "C3").question,
                         change_page.AnsweredQuestion(question.question_id, question.text, "The comments below the change"))
        self.assertNotIn("page", cast(dict[str, object], json.loads(status.path(self.page, "C3").read_text())))

    def test_delivery_sends_once_before_the_alert(self) -> None:
        calls: list[str] = []
        with patch.object(change_page, "send_message", side_effect=self.fail_all_but_alerts(calls)):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        first, alert = calls
        self.assertIn("Change review: works", first)
        self.assertIn("delivery needs attention", alert)
        self.assertEqual(self.messages, [("page-owner", change_page.SENDER, alert)])

    def test_pending_and_legacy_failed_records_have_no_delivery_controls_on_either_page(self) -> None:
        path, forms, body = self.browser()
        del forms, body
        status = change_page.DeliveryStatus(self.root)
        _ = change_review.record_verdict(self.review_list, "C1", "works", date(2026, 11, 2), self.production)
        for state in ("pending", "failed"):
            with self.subTest(state=state):
                _ = status.path(self.page, "C1").write_text(json.dumps({"verdict": {"attempt": "old", "state": state}}))
                self.assert_no_delivery_controls(self.legacy_browser_reply(path).body)
                content = self.request(self.page_path, {}).body
                self.assertIn("verdict:</dt><dd>works", content)
                self.assert_no_delivery_controls(content)

    def test_every_message_kind_goes_to_the_staff_member_after_a_session_change(self) -> None:
        previous_session = staff.native_id(fixture_runtime_id("resources-previous"))
        new_session = staff.native_id(fixture_runtime_id("resources"))
        runner = fixture_member("showrunner", name="resources-unit", runtime_id=str(previous_session))
        owner = change_routing.StaffRoutedChange(self.unit.id, runner.id, runner.name)
        status = change_page.DeliveryStatus(self.root)
        for row, outcome, feedback in (("C1", "not works", ""), ("C2", "validate", "Check"), ("C3", "question", "Why?")):
            with self.subTest(outcome=outcome):
                current = staff.snapshot().by_id(runner.id)
                assert current is not None
                _ = staff.update_current_session(current.current_session, previous_session)
                page = change_page.AssignedReviewPage(self.review_list, self.production, (row,), self.page.token, owner)
                delivery = change_page.submit(page, urlencode(self.answer(row, outcome, feedback)), status)
                _ = staff.update_current_session(previous_session, new_session)
                change_page.deliver(delivery, status)
        self.assertEqual(sum(recipient == f"staff:{runner.id}" for recipient, _, _ in self.raw_messages), 3)
        for detail in ("not works", "validate this", "user asks a question"):
            self.assertEqual(sum(detail in message for target, _, message in self.raw_messages
                                 if target == f"staff:{runner.id}"), 1)
        self.assertTrue(all(target != "resources-unit" and target != "session:resources-unit"
                            for target, _, _ in self.raw_messages))

    def recipient_name(self, recipient: str) -> str:
        if recipient.startswith("staff:"):
            member = staff.snapshot().by_id(staff.StaffId(recipient.removeprefix("staff:")))
            if member is None:
                raise AssertionError("the recipient must name a staff member")
            return member.name
        return recipient

    def capture_message(self, recipient: str, sender: str, message: str, **_options: str) -> None:
        self.raw_messages.append((recipient, sender, message))
        self.messages.append((self.recipient_name(recipient), sender, message))

    def request(self, path: str, fields: dict[str, str]) -> Reply:
        self.delivery_done.clear()
        reply = self.http_request(path, fields)
        if fields and reply.status == 303 and fields.get("outcome") != "next":
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS), "message delivery did not finish")
        return reply

    def http_request(self, path: str, fields: dict[str, str], request: str = "") -> Reply:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            if fields:
                connection.request("POST", path, urlencode(fields),
                                   {"Content-Type": "application/x-www-form-urlencoded",
                                    **({send_hold.REQUEST_HEADER: request} if request else {})})
            else:
                connection.request("GET", path)
            response = connection.getresponse()
            return Reply(response.status, response.read().decode("utf-8"), response.getheader("Location") or "")
        finally:
            connection.close()

    def answer(self, row: str = "C1", outcome: str = "works", feedback: str = "") -> dict[str, str]:
        return {"row": row, "outcome": outcome, "feedback": feedback, "token": self.page.token}

    def test_change_image_markup_is_shared_by_both_pages_and_absent_without_an_image(self) -> None:
        # Model an existing legacy list before the image rule.
        text, reviewed = self.review_list.read_text().split(change_review.REVIEWED, 1)
        header = next(line for line in text.splitlines() if line.startswith("| # |"))
        image_column = header.split("|").index(f" {change_review.IMAGE} ")
        legacy: list[str] = []
        for line in text.splitlines(keepends=True):
            if line.startswith("|"):
                cells = line.split("|")
                del cells[image_column]
                line = "|".join(cells)
            legacy.append(line)
        _ = self.review_list.write_text("".join(legacy) + change_review.REVIEWED + reviewed)
        _, _, before = self.browser()
        self.assertNotIn('class="change-image"', before)
        shot = self.temporary / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        text, reviewed = self.review_list.read_text().split(change_review.REVIEWED, 1)
        lines = text.splitlines(keepends=True)
        for index, line in enumerate(lines):
            if line.startswith("| # |"):
                lines[index] = line.rstrip() + f" {change_review.IMAGE} |\n"
            elif line.startswith("| ---"):
                lines[index] = line.rstrip() + " --- |\n"
            elif line.startswith("| C"):
                lines[index] = line.rstrip() + (f" {identity} |\n" if line.startswith("| C1 |") else "  |\n")
        _ = self.review_list.write_text("".join(lines) + change_review.REVIEWED + reviewed)
        _, _, browser = self.browser()
        page = change_page.render(self.page, change_page.DeliveryStatus(self.root)).decode()
        self.assertEqual(browser.count(page_frame.MOTION_SCRIPT), 1)
        self.assertIn("prefers-reduced-motion: reduce", browser)
        for body in (browser, page):
            self.assertEqual(body.count(page_frame.ZOOM_STYLE), 1)
            self.assertEqual(body.count(page_frame.ZOOM_SCRIPT), 1)
            self.assertIn('data-image-zoom class="change-image"', body)
            self.assertIn(f'href="/change-images/{identity}/image.png" target="_blank" rel="noopener"', body)
            self.assertIn('alt="Screenshot: Numbered moves"', body)
            self.assertIn('class="change-text"', body)
            self.assertEqual(body.count('class="change-image"'), 1)
        with patch.object(change_review, "end_row_scratch", return_value=[]):
            _ = change_page.submit(self.page, urlencode({"token": self.page.token, "row": "C1", "outcome": "works", "feedback": ""}),
                                   change_page.DeliveryStatus(self.root))
        self.assertFalse((self.root / image_store.CHANGE_FOLDER / identity).exists())

    def test_code_copy_controls_reach_command_items_and_shared_assets_reach_both_changes_pages(self) -> None:
        _ = self.file_user_question('Copy the command?', question='Copy the command?\n1. In a terminal:\n2. `git -C /etc/nixos diff`')
        question = self.browser('questions')[2]
        changes = self.browser()[2]
        selected = change_page.render(self.page, change_page.DeliveryStatus(self.root)).decode()
        self.assertIn('<pre><code>git -C /etc/nixos diff</code></pre>' + page_frame.COPY_BUTTON, question)
        self.assertEqual(question.count(page_frame.COPY_BUTTON), 1)
        for page in (changes, selected):
            self.assertIn('<p>Run moves list. You see: Each group starts at 1</p>', page)
            self.assertNotIn(page_frame.COPY_BUTTON, page)
        for page in (question, changes, selected):
            with self.subTest(title=page.split('<title>')[1].split('</title>')[0]):
                self.assertEqual(page.count(page_frame.COPY_SCRIPT), 1)
                self.assertLess(page.index(page_frame.COPY_SCRIPT), page.index("</head>"))
                self.assertEqual(page.count(page_frame.COPY_STYLE), 1)
                self.assertEqual(page.count(page_frame.COPY_BUTTON), page.count('<pre><code>'))

    def test_change_code_blocks_from_the_add_command_copy_exact_text_on_both_pages(self) -> None:
        code = '  printf \'%s\\n\' "copy check $HOME <tag> & value"\n\techo done | cat\n'
        before = 'Before:\n- Read the label.\n\n'
        after = '\n\nAfter:\n- Read the result.'
        for kind in ('See in action', 'Read only'):
            for name, block, expected in (
                ('fenced', '```sh\n' + code + '\n```', [code]),
                ('backtick line', '`echo "$HOME"`', ['echo "$HOME"']),
                ('plain', 'Run `echo` without a code block.', []),
            ):
                with self.subTest(kind=kind, block=name):
                    title = f'{kind}: {name}'
                    with patch.object(console_text, "require"):
                        result = self.command(change_review, change_review.main, [
                            'add', '--repo', str(self.repo), '--production', 'page-owner',
                            '--list', str(self.review_list), '--change', title,
                            '--check', before + block + after, '--see', 'The command stays exact', '--image', fixture_image(),
                        ])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    row = next(row for row in change_review.pending(self.review_list) if row['Change'] == title)
                    self.assertEqual(row[change_review.CHECK], before + block + after + ' You see: The command stays exact')
                    _ = change_review.set_row_kind(self.review_list, row['#'], kind, self.production)
                    selected = change_page.render(replace(self.page, rows=(row['#'],)), change_page.DeliveryStatus(self.root)).decode()
                    browser = self.browser()[2]
                    section = re.search(r'<section\b[^>]*data-key="page-owner/' + row['#']
                                        + r'"[^>]*>(.*?)</section>', browser, re.DOTALL)
                    assert section is not None
                    for body in (section[1], selected):
                        blocks = [html.unescape(match[1]) for match in re.finditer(r'<pre><code>(.*?)</code></pre>', body, re.DOTALL)]
                        self.assertEqual(blocks, expected)
                        self.assertEqual(body.count(page_frame.COPY_BUTTON), len(expected))
                        self.assertIn(change_page.review_text_html(before.rstrip()), body)
                        self.assertIn(change_page.review_text_html(after.lstrip() + ' You see: The command stays exact'), body)
                        if not expected:
                            self.assertIn(change_page.review_text_html(row[change_review.CHECK]), body)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser behavior')
    def test_code_copy_handles_results_repeated_clicks_and_new_blocks_inside_an_iframe(self) -> None:
        text = '  first <tag> & value\n\tsecond\n'
        content = change_page.document('<input id="answer" value="keep this">'
                                       + change_browser.item_html('`placeholder`').replace('placeholder', html.escape(text))
                                       + '<p>Keep <code>inline</code> unchanged.</p>').decode()
        probe = r'''<script>
(async()=>{
 const failures=[], copied=[], turns=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 const check=(value,text)=>{if(!value) failures.push(text);};
 const button=document.querySelector('[data-copy-code]'),code=document.querySelector('pre code');
 Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{copied.push(text);}}});
 button.click();await turns(0);
 check(copied[0]===code.textContent,'The clipboard receives the exact code text.');
 check(button.title==='Copy' && button.getAttribute('aria-label')==='Copy code','The labels keep the name of the action.');
 check(getComputedStyle(button.querySelector('[data-copy-icon]')).display==='none'
  && getComputedStyle(button.querySelector('[data-copied-icon]')).display!=='none','Success shows the check icon.');
 await turns(1200);button.click();await turns(1000);
 check(!button.querySelector('[data-copied-icon]').hasAttribute('hidden'),'A second click restarts the check icon timer.');
 await turns(1100);
 check(button.querySelector('[data-copied-icon]').hasAttribute('hidden'),'The check icon clears after the timer ends.');
 navigator.clipboard.writeText=async()=>{throw new Error('Denied');};
 button.click();await turns(0);
 check(button.title==='Copy failed' && getComputedStyle(button.querySelector('[data-copy-icon]')).display!=='none','A failed write keeps the copy icon.');
 await turns(2100);check(button.title==='Copy','A failure returns to Copy.');
 Object.defineProperty(navigator,'clipboard',{configurable:true,value:undefined});
 const field=document.getElementById('answer');field.focus();field.setSelectionRange(1,4);
 document.execCommand=command=>{copied.push(document.querySelector('textarea').value);return command==='copy';};
 button.click();await turns(0);
 check(copied.at(-1)===code.textContent,'The fallback receives the exact code text.');
 check(!button.querySelector('[data-copied-icon]').hasAttribute('hidden') && document.activeElement===field && field.selectionStart===1 && field.selectionEnd===4,'The fallback restores focus and the field selection.');
 check(!document.querySelector('textarea'),'The fallback removes its textarea.');
 const fresh=document.querySelector('.code-block').cloneNode(true);document.body.append(fresh);
 fresh.querySelector('code').textContent='new block\n';fresh.querySelector('button').click();await turns(0);
 check(copied.at(-1)==='new block\n','A new block works without another listener.');
 document.execCommand=()=>false;button.click();await turns(0);
 check(button.title==='Copy failed','A failed fallback reports failure.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>'''
        content = content.replace('</body>', probe + '</body>')
        complete = threading.Event()
        results: list[list[str]] = []

        class CopyProbe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == '/complete':
                    if not complete.wait(20):
                        self.send_error(504)
                        return
                    self.send_response(204)
                    self.end_headers()
                    return
                body = (content if self.path == '/frame' else
                        '<iframe src="/frame"></iframe><img src="/complete" hidden alt="">')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                _ = self.wfile.write(body.encode())

            def do_POST(self) -> None:
                # The shared Firefox closes the tab after the check; a post after the result is not a result.
                if not complete.is_set():
                    results.append(cast(list[str], json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                    complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), CopyProbe) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                firefox_until_complete(f'http://127.0.0.1:{server.server_port}/', complete, timeout=30)
            finally:
                complete.set()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
        self.assertEqual(results, [[]])

    def legacy_browser_reply(self, path: str) -> Reply:
        """Render retained forms from a page that was open before the migration."""
        if not path.startswith("/console/"):
            return self.request(path, {})
        browser = change_browser.page_at(self.root, path)
        body = change_browser.render(browser, change_page.DeliveryStatus(self.root)).decode()
        return Reply(200, body, "")

    def browser(self, kind: change_page.ReviewKind = "changes") -> tuple[str, BrowserForms, str]:
        path = change_page.page_url()
        browser = change_browser.page_at(self.root, path + ("?type=questions" if kind == "questions" else ""))
        body = change_browser.render(browser, change_page.DeliveryStatus(self.root)).decode()
        forms = BrowserForms()
        forms.feed(body)
        return path, forms, body

    def browser_fields(self, forms: BrowserForms, key: str, outcome: str = "works", feedback: str = "") -> dict[str, str]:
        return forms.rows[key] | {"row": key, "outcome": outcome, "feedback": feedback}

    def answer_question(self, text: str, row: str = "C1", *, question_id: str = "",
                        in_process: bool = False,
                        caller: staff.StaffId | None = None) -> subprocess.CompletedProcess[str]:
        if not question_id:
            question = change_page.DeliveryStatus(self.root).slots(self.page, row).question
            question_id = question.question_id if not isinstance(question, change_page.NoQuestion) else "unknown"
        with calling_as(caller or self.showrunner_id):
            return self.command(change_page, change_page.main,
                                ["answer-question", "--production", "page-owner", "--list", str(self.review_list),
                                 "--row", row, "--question", question_id, "--text", text], in_process=in_process)

    def file_user_question(self, text: str = "Choose the layout", *, asker: staff.StaffRow | None = None,
                           question: str = "Which layout gives each review card enough space for its controls?\n"
                           + "1. Compact <layout>\n2. Wide layout") -> str:
        """Write a legacy Question fixture without allocating an ID."""
        document = self.production.read_text()
        if "- **Merge branch:**" not in document:
            _ = self.production.write_text(document + "- **Merge branch:** main\n")
        record = staff.snapshot()
        identities = update_registration.QuestionStaff.for_record(record)
        owner = next(row for row in record.rows if row.name == "page-owner")
        folder = update_registration.question_folder(self.production, identities)
        assert isinstance(folder, update_registration.QuestionFolder)
        asker = asker or self.unit
        digest = hashlib.sha256(f"{owner.id}:{asker.id}:{text}".encode()).hexdigest()[:16]
        path = folder.path / f"question-{asker.id}-{digest}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        item = update_registration.OutstandingItem(since="2026-11-12T12:00", text=text, question=question,
                                                   asked_by=asker.id)
        update_registration.write_question_record(update_registration.QuestionRecord(path, owner.id, asker.id, item, "open"))
        return "question/" + owner.id + "/" + path.name

    def test_f075_open_shows_a_legacy_question_when_another_source_is_unreadable(self) -> None:
        key = self.file_user_question()
        other_key = self.file_user_question("Read the numbered Question?")
        folder = update_registration.question_folder(self.production, update_registration.QuestionStaff.read())
        assert isinstance(folder, update_registration.QuestionFolder)
        path = folder.path / key.rsplit("/", 1)[-1]
        numbered = folder.path / other_key.rsplit("/", 1)[-1]
        _ = numbered.write_text(numbered.read_text().replace('registration: {', 'registration: {"review_id": "Q8", ', 1))
        before = {record: record.read_bytes() for record in (path, numbered)}
        blocked = record_store.default_question_folder(staff.StaffId("other-owner")) / "question-undecodable.md"
        blocked.parent.mkdir(parents=True)
        _ = blocked.write_bytes(b"---\n\xff\n")
        items = review_items.read(self.root, show="open", kinds=(review_items.ReviewType.QUESTION,))
        self.assertEqual({item.key: item.id for item in items}, {key: "page-owner/"+path.stem, other_key: "page-owner/Q8"})
        self.assertEqual({record: record.read_bytes() for record in before}, before)
        self.assertFalse((record_store.state_root() / "record-ids" / "question.water").exists())

    def test_questions_page_renders_the_reviewed_memory_bar_record_without_changing_it(self) -> None:
        key = self.file_user_question(MEMORY_BAR_ASK, question=MEMORY_BAR_RAW)
        browser = change_page.ReviewBrowser("private", kind="questions")
        question = next(item for item in change_browser.prepare(browser, change_page.DeliveryStatus(self.root)).questions
                        if item.key == key)
        update_registration.write_question_record(replace(question.record,
            item={**question.record.item, "reviewed": MEMORY_BAR_REVIEWED}))
        before = question.record.path.read_bytes()
        _, forms, body = self.browser("questions")
        self.assertIn(key, forms.rows)
        self.assertIn(f'<h1>{MEMORY_BAR_ASK}</h1>', body)
        self.assertEqual(body.count(MEMORY_BAR_ASK), 1)
        self.assertEqual(body.count('name="choice"'), 3)
        self.assertIn('<ul><li>sccache, the compiler cache: 2.2 GiB now, nearly all of the block.</li>', body)
        self.assertNotIn('<h2>Recommended</h2>', body)
        self.assertNotIn('because it names the contents', body)
        self.assertEqual(question.record.path.read_bytes(), before)

    def test_question_footers_show_current_sources_and_user_zone_times(self) -> None:
        runner = next(row for row in staff.snapshot().rows if row.name == "page-owner")
        producer = fixture_member("producer", name="question-producer")
        browser = change_page.ReviewBrowser("private", kind="questions")
        for asker, source in ((self.unit, "page-owner · builder-unit"), (runner, "page-owner"),
                              (producer, "question-producer")):
            with self.subTest(asker=asker.kind):
                key = self.file_user_question(f"Question from {asker.name}?", asker=asker)
                question = next(item for item in change_browser.prepare(browser, change_page.DeliveryStatus(self.root)).questions
                                if item.key == key)
                record = replace(question.record, item={**question.record.item, "since": "2026-11-15T20:05"})
                update_registration.write_question_record(record)
                footer = ('<dl class="change-details">' + f'<dt>source:</dt><dd>{source}</dd>'
                          + '<dt>date:</dt><dd>2026-11-15</dd><dt>time:</dt><dd>20:05</dd></dl>')
                body = self.browser("questions")[2]
                section = next(part for part in body.split('<section ') if f'data-key="{key}"' in part)
                section = section.split('</section>', 1)[0]
                self.assertIn(footer, without_role_colors(section))
                self.assertNotIn("Asked by", section)
                self.assertLess(without_role_colors(section).index('</form>'), without_role_colors(section).index(footer))
                unrouted = replace(question, tab="unrouted", record=record)
                section = change_browser.question_section(unrouted, browser, 4)
                self.assertNotIn('<form', section)
                self.assertIn(footer, without_role_colors(section))
                self.assertLess(without_role_colors(section).index('No showrunner owns this question.'), without_role_colors(section).index(footer))

    def production_copy(self, name: str) -> Path:
        document = self.repo / f"{name}-production.md"
        _ = shutil.copyfile(self.production, document)
        return document

    def file_other_change(self) -> Path:
        other = self.temporary / "change-review - another.md"
        document = self.production_copy("another")
        owner = fixture_member("showrunner", name="another", doc=staff.LiveDoc(local_machine(), document))
        _ = change_review.append_rows(other, pictured_changes([change_review.Visible("Other change", "Read the proof", "It agrees")]),
                                      date(2026, 11, 2), "", document, producers=[owner.id], record=staff.snapshot())
        return other

    def test_all_lists_load_once_and_the_browser_contains_the_whole_waiting_queue(self) -> None:
        other = self.file_other_change()
        path = change_page.page_url()
        with patch.object(change_review, "read", wraps=change_review.read) as reads:
            reply = self.legacy_browser_reply(path)
        self.assertEqual(reply.status, 200)
        for review_list in (self.review_list, other):
            self.assertEqual(sum(call.args == (review_list,) for call in reads.call_args_list), 1)
        forms = BrowserForms()
        forms.feed(reply.body)
        self.assertEqual(set(forms.rows), {"page-owner/C1", "page-owner/C2", "page-owner/C3", "another/C1"})
        self.assertIn('another (1)', reply.body)
        self.assertIn('page-owner (3)', reply.body)
        self.assertIn("Read only", reply.body)
        self.assertIn("The old and new comments agree with the tests", reply.body)
        self.assertNotIn('value="next"', reply.body)

        question = self.file_user_question()
        _, forms, body = self.browser()
        self.assertIn('data-kind="changes"', body)
        self.assertIn('<title>Changes to review</title>', body)
        self.assertIn('<h1 class="page-title">Changes to review</h1>', body)
        self.assertNotIn("Which layout gives each review card enough space for its controls?", body)
        _, forms, body = self.browser("questions")
        self.assertIn('data-kind="questions"', body)
        self.assertIn('<title>Questions to answer</title>', body)
        self.assertIn('<h1 class="page-title">Questions to answer</h1>', body)
        self.assertIn("Which layout gives each review card enough space for its controls?", body)
        self.assertNotIn("Choose the layout", body)
        self.assertIn("Compact &lt;layout&gt;", body)
        self.assertIn('<dt>source:</dt><dd>page-owner · builder-unit</dd>', without_role_colors(body))
        self.assertNotIn("Asked by", body)
        self.assertNotIn("The old and new comments agree with the tests", body)
        self.assertEqual(forms.tabs[question], "page-owner")
        self.assertEqual(forms.outcomes[question], ["answer", "followup", "skip"])
        self.assertEqual(forms.question_counts["page-owner"], 1)
        for kind in ("changes", "questions"):
            with self.subTest(kind=kind, controls="absent"):
                body = self.browser(kind)[2]
                for removed in ('data-review-type', 'role="tab"', 'data-rebuilds', 'data-total', "total.textContent", "+' waiting'"):
                    self.assertNotIn(removed, body)
        with self.subTest(kind="unknown"):
            for query in ("?type=rebuilds", "?type=changes&type=questions"):
                self.assertEqual(self.request(path + query, {}).status, 303)

        rebuilds = path.rsplit("/", 1)[0] + "/" + change_page.REBUILDS_NAME
        with self.subTest(rebuilds="missing folder"):
            with patch.object(need, "read_needs", wraps=need.read_needs) as reads:
                body = change_browser.render_rebuilds().decode()
            reads.assert_called_once_with([])
            self.assertIn('<title>Rebuilds needed</title>', body)
            self.assertIn('<div data-rebuilds data-count="0" data-label=""><p>No rebuilds needed.</p></div>', body)
            self.assertFalse(Path(os.environ["REBUILD_NEEDS_DIR"]).exists())
            self.assertEqual(self.request(rebuilds, {}).status, 200)
            forwarded = self.http_request("/zzzzzz/" + change_page.REBUILDS_NAME, {})
            self.assertEqual((forwarded.status, forwarded.location), (303, "/console/rebuilds.html"))

        with self.subTest(rebuilds="machine reasons and current names"):
            owner = next(row for row in staff.snapshot().rows if row.name == "page-owner")
            second = fixture_member("unit", name="second-session", parent=owner.id)
            _ = staff.rename(self.unit.id, "renamed <unit>")
            rows: tuple[tuple[need.Machine, str, str, str, str, str], ...] = (
                ("natedev", "b" * 40, "Apply the second settings.", second.id, second.id, "2026-11-12T13:00:00+00:00"),
                ("natedev", "a" * 40, "Apply the first <settings>.", self.unit.id, owner.id, "2026-11-12T12:00:00+00:00"),
                ("mac", "c" * 40, "Apply the Mac settings.", "unknown-staff", "unknown-requester", "2026-11-12T11:00:00+00:00"),
            )
            for machine, commit, reason, concerns, requester, created in rows:
                need.add_need(machine, commit, reason, concerns, requester)
                path = Path(os.environ["REBUILD_NEEDS_DIR"]) / f"{machine}-{commit}.json"
                record = cast(need.NeedRecord, json.loads(path.read_text()))
                record["created_at"] = created
                _ = path.write_text(json.dumps(record))
            with patch.object(need, "read_needs", wraps=need.read_needs) as reads:
                body = change_browser.render_rebuilds().decode()
            reads.assert_called_once_with([])
            answer = rebuild_row.read(Path(os.environ["CONF_DIR"]) / "statusline.conf")
            self.assertIn(change_browser.rebuild_list(answer, {}, staff.snapshot()), self.request(rebuilds, {}).body)
            block = body.split('<div data-rebuilds data-count="2" data-label="Rebuild natedev and the Mac">', 1)[1].rsplit('</div>', 1)[0]
            self.assertLess(block.index('data-machine="natedev"'), block.index('data-machine="mac"'))
            self.assertIn('<h2>Rebuild natedev</h2>', block)
            self.assertIn('<h2>Rebuild the Mac</h2>', block)
            for removed in ("Run <code>rebuild</code>", "five minutes", "One rebuild applies", "Completed requests",
                            "Commit", "Affected session", "running system"):
                self.assertNotIn(removed, block)
            self.assertLess(block.index("Apply the second settings."), block.index("Apply the first &lt;settings&gt;."))
            natedev, mac = block.split('</article>', 1)
            self.assertIn('<div data-owner><h3>second-session (unit)</h3>'
                          + '<dl><dt><time datetime="2026-11-12T13:00:00+00:00">Nov 12, 2026, 08:00</time></dt>'
                          + '<dd>Apply the second settings.</dd></dl></div><div data-owner><h3>page-owner (showrunner)</h3>',
                          without_role_colors(natedev))
            self.assertIn('<h3>Unknown session: unknown-requester</h3>', mac)
            for control in ('<form', '<textarea', 'data-showrunner', 'data-next', 'data-key'):
                self.assertNotIn(control, block)

            with self.subTest(rebuilds="time column"):
                self.assertIn('[data-rebuilds] dl{display:grid;grid-template-columns:max-content minmax(0,1fr)', body)
                self.assertIn('[data-rebuilds] dt{grid-column:1;color:light-dark(#5f5f5f,#b0b0b0)}[data-rebuilds] dd{grid-column:2;', body)

            with self.subTest(rebuilds="requester absent"):
                natedev_needs = next(item for item in need.read_needs() if item.newest["machine"] == "natedev")
                single: need.NeedRecord = {**natedev_needs.newest, "requested_by": ""}
                summary = need.MachineNeeds(single, (single["reason"],), (single,))
                content = change_browser.rebuild_list(
                    rebuild_row.RebuildAnswer(("natedev",), False, needs=(summary,)), {}, staff.snapshot())
                self.assertIn('data-count="1" data-label="Rebuild natedev"', content)
                self.assertIn('<h3>second-session (unit)</h3>', without_role_colors(content))

            with self.subTest(rebuilds="status line comparison"):
                configuration = Path(os.environ["CONF_DIR"]) / "statusline.conf"
                cache = rebuild_row.cache_path(configuration)
                _ = configuration.write_text(f"rebuild.cache={cache}\n")
                expected = rebuild_row.ExpectedSystems(
                    "d" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                    "/nix/store/" + "1" * 32 + "-natedev", "/nix/store/" + "2" * 32 + "-mac")
                running = "/nix/store/running-mac"
                probes = rebuild_row.RunningSystemProbes(mac=True)
                details = comparison_cache_details(expected, {"mac": running}, probes)
                _ = cache.write_text(f"rebuild mac\n{2 ** 40}\n{configuration}\n{details}\n")
                mac_answer = rebuild_row.RebuildAnswer(
                    ("mac",), False, expected, compared=("mac",), probes=probes, running_paths={"mac": running})
                comparison = rebuild_row.ComparedChanges(running, "b" * 40, expected.commit, (
                    rebuild_row.Change("c" * 40, "2026-11-12T10:00:00+00:00", "Apply the Mac settings.", ""),
                    rebuild_row.Change("e" * 40, "2026-11-12T14:30:00+00:00", "memory: <defer> defrag", owner.id),
                ))
                _ = rebuild_row.changes_path(cache).write_text(json.dumps({"mac": asdict(comparison)}))
                body = change_browser.render_rebuilds().decode()
                self.assertEqual(rebuild_row.read(configuration).machines, ("natedev", "mac"))
                block = body.split('<div data-rebuilds data-count="2" data-label="Rebuild natedev and the Mac">', 1)[1]
                mac = block.split('</article>', 1)[1]
                # The filed need covers its commit, so that commit shows once, with the need's requester.
                self.assertEqual(mac.count("Apply the Mac settings."), 1)
                self.assertIn('<section class="rebuild-commits"><h3>Commits</h3>'
                              + '<div data-owner><h4>page-owner (showrunner)</h4>'
                              + '<dl><dt><time datetime="2026-11-12T14:30:00+00:00">Nov 12, 2026, 09:30</time></dt>'
                              + '<dd>memory: &lt;defer&gt; defrag</dd></dl></div></section>', mac)
                self.assertLess(mac.index("Apply the Mac settings."), mac.index("<h3>Commits</h3>"))
                only = change_browser.rebuild_list(mac_answer,
                                                   {"mac": (rebuild_row.Change("f" * 40, "2026-11-12T15:00:00+00:00",
                                                                               "Turn on swap", ""),)},
                                                   staff.snapshot())
                self.assertEqual(only, '<div data-rebuilds data-count="1" data-label="Rebuild the Mac">'
                                 + '<article data-machine="mac"><h2>Rebuild the Mac</h2>'
                                 + '<p>Changes not read yet</p></article></div>')

            with self.subTest(rebuilds="one owner and one time each"):
                ordered = (
                    rebuild_row.Change("1" * 40, "2026-11-12T13:00:00+00:00", "Older", owner.id),
                    rebuild_row.Change("2" * 40, "2026-11-12T15:00:00+00:00", "First", owner.id),
                    rebuild_row.Change("3" * 40, "2026-11-12T14:00:00+00:00", "Between", ""),
                    rebuild_row.Change("4" * 40, "2026-11-12T15:00:00+00:00", "Second", owner.id),
                )
                grouped = change_browser.rebuild_list(
                    mac_answer, {"mac": replace(comparison, commits=ordered)}, staff.snapshot())
                self.assertEqual(grouped.count('<h4>page-owner (showrunner)</h4>'), 1)
                self.assertIn('<div data-owner><h4>page-owner (showrunner)</h4><dl>'
                              + '<dt><time datetime="2026-11-12T15:00:00+00:00">Nov 12, 2026, 10:00</time></dt>'
                              + '<dd>First</dd><dd>Second</dd>'
                              + '<dt><time datetime="2026-11-12T13:00:00+00:00">Nov 12, 2026, 08:00</time></dt>'
                              + '<dd>Older</dd></dl></div><div data-owner><h4>Unknown session</h4>', grouped)
                self.assertIn('<p>Changes not read yet</p>', change_browser.rebuild_list(mac_answer, {}, staff.snapshot()))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_changes_loader(self) -> None:
        _ = self.file_other_change()
        _ = self.file_user_question()
        _, _, body = self.browser()
        self.assertIn('</h1><p class="page-status"', body)
        self.assertIn(page_frame.STYLE, body)
        self.assertLess(body.index('data-page-status '), body.index('<div data-review-content'))
        assert_status_states(self, body, 15)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_questions_loader(self) -> None:
        _ = self.file_other_change()
        _ = self.file_user_question()
        _, _, body = self.browser("questions")
        self.assertEqual(body.count(page_frame.BUTTON_STATES), 1)
        self.assertIn('</h1><p class="page-status"', body)
        self.assertIn(page_frame.STYLE, body)
        self.assertLess(body.index('data-page-status '), body.index('<div data-review-content'))
        assert_status_states(self, body, 15)

    def test_user_question_answers_follow_each_typed_relay(self) -> None:
        destination = fixture_member("showrunner", name="destination")
        owner = next(row for row in staff.snapshot().rows if row.name == "page-owner")
        moved = fixture_member("unit", name="moved-unit", parent=owner.id)
        for name, asker, recipient in (("unit", self.unit, self.unit.name), ("owner", owner, owner.name),
                                        ("moved", moved, destination.name)):
            with self.subTest(relay=name):
                key = self.file_user_question("Choose " + name, asker=asker)
                if name == "moved":
                    _ = staff.move(moved.id, staff.ReportsTo(destination.id))
                path, forms, _ = self.browser("questions")
                self.delivery_done.clear()
                reply = self.http_request(path, self.browser_fields(forms, key, "answer", "Use compact\nKeep the choices"))
                self.assertEqual(reply.status, 200, reply.body)
                self.assertEqual(json.loads(reply.body), {"answer": "Use compact\nKeep the choices"})
                self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(self.messages[-1][0], recipient)
                self.assertTrue(self.messages[-1][2].startswith("From the user (via the review page): Choose " + name))
                self.assertIn("Use compact\nKeep the choices", self.messages[-1][2])
                if name == "moved":
                    self.assertIn("For: moved-unit", self.messages[-1][2])
                _, after, _ = self.browser("questions")
                self.assertNotIn(key, after.rows)
                count = len(self.messages)
                repeated = self.finished_save(path, self.browser_fields(forms, key, "answer", "Use compact\nKeep the choices"))
                self.assertEqual((repeated.status, json.loads(repeated.body)),
                                 (200, {"answer": "Use compact\nKeep the choices"}))
                for outcome, words in (("answer", "Use compact"), ("feedback", "Use compact\nKeep the choices")):
                    different = self.finished_save(path, self.browser_fields(forms, key, outcome, words))
                    self.assertEqual(different.status, 400)
                    self.assertIn("no longer open", different.body)
                self.assertEqual(len(self.messages), count)

        with self.subTest(requests="two prepared answers"):
            key = self.file_user_question("Keep one delivery")
            browser = change_page.ReviewBrowser("private-concurrent")
            first_status = change_page.DeliveryStatus(self.root)
            second_status = change_page.DeliveryStatus(self.root)
            first = next(item for item in change_browser.prepare(browser, first_status).questions if item.key == key)
            second = next(item for item in change_browser.prepare(browser, second_status).questions if item.key == key)
            delivery, _ = change_browser.submit_question(first, "answer", "First answer", first_status)
            pending = first_status.path(delivery.page, delivery.row).read_bytes()
            with self.assertRaises(change_page.QuestionAnswerRefused):
                _ = change_browser.submit_question(second, "answer", "Second answer", second_status)
            self.assertEqual(first_status.path(delivery.page, delivery.row).read_bytes(), pending)
            count = len(self.messages)
            change_page.deliver(delivery, first_status)
            change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
            self.assertEqual(len(self.messages), count + 1)
            self.assertIn("First answer", self.messages[-1][2])
            self.assertNotIn("Second answer", self.messages[-1][2])

    def test_exact_question_save_requires_a_revision_check(self) -> None:
        key = self.file_user_question("Check the selected question")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("fixture", kind="questions")
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        scope = update_registration.question_scope(question.owner, staff.snapshot())
        args = (scope, question, "answer", "Use the compact layout.")
        before_write = Mock()
        with self.assertRaises(TypeError):
            _ = signature(change_browser.save_question_record).bind(*args, before_write=before_write)

        def refuse() -> object:
            raise review_items.ReviewRecordChanged("The selected question changed.")

        previous = question.record.path.read_bytes()
        with self.assertRaises(review_items.ReviewRecordChanged):
            change_browser.save_question_record(scope, question, "answer", args[3],
                change_browser.ExactQuestionSave(refuse), before_write=before_write)
        before_write.assert_not_called()
        self.assertEqual(question.record.path.read_bytes(), previous)

    def test_failed_question_answer_alerts_the_tab_showrunner(self) -> None:
        producer = fixture_member("producer", name="bob")
        showrunner = showrunners.owner_for("page-owner")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        showrunner_key = self.file_user_question(asker=producer)
        path = record_store.default_question_folder(producer.id) / "question-from-bob.md"
        path.parent.mkdir(parents=True)
        question = update_registration.OutstandingItem(
            since="2026-11-12T12:00", text="Which timestamps should we use?",
            question="Which timestamps should we use?", asked_by=producer.id)
        update_registration.write_question_record(
            update_registration.QuestionRecord(path, producer.id, producer.id, question, "open"))
        for key in (showrunner_key, f"question/{producer.id}/{path.name}"):
            with self.subTest(key=key):
                status = change_page.DeliveryStatus(self.root)
                browser = change_page.ReviewBrowser("fixture", kind="questions")
                source = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
                delivery, _ = change_browser.submit_question(source, "answer", "Use the tool clock.", status)
                with patch.object(change_page, "send_to_staff", side_effect=[
                    RuntimeError("recipient is offline"), None,
                ]) as send:
                    change_page.deliver(delivery, status)
                    change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
                self.assertEqual([call.args[0] for call in send.call_args_list], [producer.id, showrunner.id])
                alert = cast(str, send.call_args.args[2])
                self.assertIn("Change review delivery needs attention", alert)
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertIn(f"List: {delivery.page.review_list}", alert)
                self.assertIn(f"Row: {delivery.row}", alert)
                self.assertIn(f"Recipient: {producer.id}", alert)
                self.assertIn("Tries: 1", alert)
                self.assertIn("Last error: recipient is offline", alert)
                self.assertIn("The user's answer is saved. Pass it on by hand.", alert)
                self.assertIn("Use the tool clock.", alert)

    def test_recovery_reuses_the_alert_key_after_the_clear_write_fails(self) -> None:
        producer = fixture_member("producer", name="bob")
        showrunner = showrunners.owner_for("page-owner")
        status = change_page.DeliveryStatus(self.root)
        path = status.closeout_path(self.page, "C1")
        fields = status.closeout_fields(self.page, "C1")
        alert = change_page.delivery_failure_alert(change_page.DeliveryFailure(producer.id, "Offline"), 3,
                                                  self.page.review_list, "C1", "Use the tool clock.")
        key = change_page.review_delivery_key(self.page.review_list, "C1", "fixture", purpose="alert")
        fields["pending_alerts"] = [{"recipient": showrunner.id, "message": alert, "key": key}]
        status.write_closeout(path, fields)
        sent = subprocess.CompletedProcess([], 0, "SENT: fixture accepted the alert", "")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=sent) as run):
            with patch.object(status, "write_closeout", side_effect=OSError("The clear write failed.")) as write:
                status.send_pending_alerts(path)
            write.assert_called_once()
            change_page.DeliveryStatus(self.root).send_pending_alerts(path)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--key") + 1], key)
        self.assertEqual(command[command.index("--recipient-key") + 1], showrunner.id)
        self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [])

    def test_missing_staff_row_keeps_the_saved_alert_for_retry(self) -> None:
        showrunner = showrunners.owner_for("page-owner")
        status = change_page.DeliveryStatus(self.root)
        path = status.closeout_path(self.page, "C1")
        fields = status.closeout_fields(self.page, "C1")
        alert: change_page.PendingDeliveryAlert = {
            "recipient": showrunner.id, "message": "Pass the answer on by hand.", "key": "review:fixture-alert"}
        fields["pending_alerts"] = [alert]
        status.write_closeout(path, fields)
        with (patch.object(change_page, "send_message") as send, redirect_stderr(StringIO()) as errors):
            with staff.supplied_snapshot(staff.StaffSnapshot(())):
                status.send_pending_alerts(path)
                send.assert_not_called()
                self.assertTrue(status.has_deferred_alerts())
                self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [alert])
            send.return_value = None
            status.recover_deferred_alerts()
        send.assert_called_once_with(f"staff:{showrunner.id}", change_page.SENDER, alert["message"],
                                     key=alert["key"], recipient_key=showrunner.id, purpose="alert")
        self.assertIn(f"no staff record for {showrunner.id}", errors.getvalue())
        self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [])

    def test_a_server_on_a_list_copy_keeps_the_alert_and_does_not_try_again(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        path = status.closeout_path(self.page, "C1")
        fields = status.closeout_fields(self.page, "C1")
        alert: change_page.PendingDeliveryAlert = {
            "recipient": showrunners.owner_for("page-owner").id, "message": "Pass the answer on by hand.", "key": "review:fixture-alert"}
        fields["pending_alerts"] = [alert]
        status.write_closeout(path, fields)
        with patch.object(change_page, "send_message") as send, patch.object(showrunner_state, "on_record_copy", return_value=True):
            status.send_pending_alerts(path)
        send.assert_not_called()
        self.assertFalse(status.has_deferred_alerts())
        self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [alert])

    def test_question_with_no_staff_row_keeps_the_main_refusal(self) -> None:
        with (staff.supplied_snapshot(staff.StaffSnapshot(())),
              patch.object(change_page, "console_words_outcome") as send):
            outcome, error = change_page.send_question(self.showrunner_id, "Can you check?", "review:fixture")
        send.assert_not_called()
        self.assertIsInstance(outcome, send_result.ConfirmedSendOutcome)
        assert isinstance(outcome, send_result.ConfirmedSendOutcome)
        self.assertEqual((outcome.header.outcome, outcome.header.detail, error),
                         ("refused", "No staff record.", "No staff record."))

    def test_pending_alert_retries_with_its_saved_key_until_the_result_is_final(self) -> None:
        showrunner = showrunners.owner_for("page-owner")
        status = change_page.DeliveryStatus(self.root)
        path = status.closeout_path(self.page, "C1")
        fields = status.closeout_fields(self.page, "C1")
        alert: change_page.PendingDeliveryAlert = {
            "recipient": showrunner.id, "message": "Pass the answer on by hand.", "key": "review:fixture-alert"}
        fields["pending_alerts"] = [alert]
        status.write_closeout(path, fields)
        outcomes = [
            subprocess.CompletedProcess([], 5, "PENDING: delivery unconfirmed", ""),
            subprocess.CompletedProcess([], 6, "RETRY: delivery unconfirmed", ""),
            subprocess.CompletedProcess([], 2, "REFUSED: the recipient cannot take alerts", ""),
        ]
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", side_effect=outcomes) as run, redirect_stderr(StringIO()) as errors):
            status.send_pending_alerts(path)
            self.assertTrue(status.has_deferred_alerts())
            self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [alert])
            status.recover_deferred_alerts()
            self.assertTrue(status.has_deferred_alerts())
            self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [alert])
            status.recover_deferred_alerts()
            status.recover_deferred_alerts()
        self.assertFalse(status.has_deferred_alerts())
        self.assertEqual(status.closeout_fields(self.page, "C1").get("pending_alerts"), [])
        self.assertIn("REFUSED: the recipient cannot take alerts", errors.getvalue())
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args_list, [run.call_args_list[0]] * 3)
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[command.index("--key") + 1], alert["key"])

    def test_pending_review_alert_uses_the_current_duty_holder_on_retry(self) -> None:
        producer = fixture_member("producer", name="offline-producer")
        successor = fixture_member("producer", name="alert-producer")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.MessageDelivery(self.page, "C1", (producer.id,), "Saved words.", "review-attempt")
        path = status.closeout_path(self.page, delivery.row)
        failures = [change_page.DeliveryFailure(producer.id, "Offline")]
        targets = change_page.review_alert_showrunners(producer.id)
        alerts = change_page.pending_delivery_alerts(delivery, failures, 3, targets)
        with status.locked():
            status.record_result_locked(delivery, change_page.NO_FAILED_DELIVERY, alerts)
            status.record_result_locked(delivery, change_page.NO_FAILED_DELIVERY, alerts)
        alert, = status.closeout_fields(self.page, delivery.row).get("pending_alerts", [])
        assert "duty" in alert
        self.assertEqual(alert["duty"], "unrouted-alerts")
        self.assertNotIn("recipient", alert)
        self.assertNotIn(self.showrunner_id, path.read_text())
        with patch.object(change_page, "send_to_staff", side_effect=[
            change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed(),
        ]) as send:
            status.send_pending_alerts(path)
            self.assertTrue(status.has_deferred_alerts())
            _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, successor.id)
            status.recover_deferred_alerts()
        first, second = send.call_args_list
        self.assertEqual((first.args[0], second.args[0]), (self.showrunner_id, successor.id))
        self.assertEqual(first.args[1:], second.args[1:])
        self.assertEqual(first.kwargs, second.kwargs)
        self.assertEqual(second.kwargs["key"], alert.get("key"))
        self.assertEqual(status.closeout_fields(self.page, delivery.row).get("pending_alerts"), [])

    def test_alert_transport_releases_the_delivery_lock_and_preserves_later_writes(self) -> None:
        showrunner = showrunners.owner_for("page-owner")
        status = change_page.DeliveryStatus(self.root)
        path = status.closeout_path(self.page, "C1")
        fields = status.closeout_fields(self.page, "C1")
        fields["pending_alerts"] = [{
            "recipient": showrunner.id, "message": "Pass the answer on by hand.", "key": "review:fixture-alert"}]
        status.write_closeout(path, fields)

        def send(_recipient: staff.StaffId, _sender: str, _message: str, *, key: str, purpose: str) -> None:
            self.assertEqual(key, "review:fixture-alert")
            self.assertEqual(purpose, "alert")
            with (self.root / ".review-link-delivery.lock").open("a", encoding="utf-8") as contender:
                fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                current = status.closeout_fields(self.page, "C1")
                current["messages"].append("Another request updated this record.")
                status.write_closeout(path, current)

        with patch.object(change_page, "send_to_staff", side_effect=send) as sender:
            status.send_pending_alerts(path)
        sender.assert_called_once()
        current = status.closeout_fields(self.page, "C1")
        self.assertEqual(current.get("pending_alerts"), [])
        self.assertEqual(current["messages"], ["Another request updated this record."])

    def test_studio_alert_uses_a_separate_fallback_when_the_showrunner_is_the_owner(self) -> None:
        failed = fixture_member("showrunner", name="offline-owner")
        fallback = showrunners.owner_for("page-owner")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.MessageDelivery(self.page, "C1", (failed.id,), "Use the tool clock.", "studio-attempt")
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            reached = status.alert_studio_failure(delivery, [change_page.DeliveryFailure(failed.id, "Offline")], 3)
        self.assertEqual(reached, (fallback.id,))
        send.assert_called_once()
        self.assertEqual(send.call_args.args[:2], (fallback.id, change_page.SENDER))
        self.assertIn(delivery.message, cast(str, send.call_args.args[2]))

    def test_studio_alert_uses_the_console_owner_when_its_words_to_the_owner_failed(self) -> None:
        owner = showrunners.owner_for("page-owner")
        record = staff.snapshot()
        without_holder = replace(record, rows=tuple(
            replace(row, duties=()) if row.id == owner.id else row for row in record.rows))
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.MessageDelivery(self.page, "C1", (owner.id,), "Saved words.", "studio-attempt")
        with (staff.supplied_snapshot(without_holder),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send):
            reached = status.alert_studio_failure(delivery, [change_page.DeliveryFailure(owner.id, "Offline")], 3)
        self.assertEqual(reached, (owner.id,))
        send.assert_called_once()
        self.assertEqual(send.call_args.args[:2], (owner.id, change_page.SENDER))
        self.assertTrue(cast(str, send.call_args.args[2]).startswith(
            "No staff row holds unrouted-alerts; run agents duty move unrouted-alerts --to STAFF.\n"))
        self.assertEqual(status.closeout_fields(self.page, delivery.row).get("pending_alerts"), [])

    def test_studio_alert_reaches_the_fallback_when_the_first_send_is_unconfirmed(self) -> None:
        primary = fixture_member("showrunner", name="primary-team")
        fallback = showrunners.owner_for("page-owner")
        owner = fixture_member("unit", name="offline-unit", parent=primary.id)
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        failures = [change_page.DeliveryFailure(owner.id, "Offline")]
        for index, result in enumerate((change_page.DeliveryUnconfirmed(), change_page.UnconfirmedSend("Unconfirmed"))):
            with self.subTest(result=result):
                delivery = change_page.MessageDelivery(self.page, f"C1/Studio/{index}", (owner.id,),
                                                       "Use the tool clock.", f"studio-attempt-{index}")
                with patch.object(change_page, "send_to_staff", side_effect=[result, None]) as send:
                    reached = status.alert_studio_failure(delivery, failures, 3)
                self.assertEqual(reached, (fallback.id,))
                first, second = send.call_args_list
                self.assertEqual(first.args[0], primary.id)
                self.assertEqual(second.args[0], fallback.id)
                self.assertEqual(first.args[1:], second.args[1:])
                self.assertEqual(first.kwargs, second.kwargs)
                self.assertIn(delivery.message, cast(str, second.args[2]))
                self.assertEqual(status.closeout_fields(self.page, delivery.row).get("pending_alerts"), [])

    def test_a_repeated_studio_failure_keeps_one_pending_alert(self) -> None:
        owner = fixture_member("unit", name="offline-unit", parent=showrunners.owner_for("page-owner").id)
        status = change_page.DeliveryStatus(self.root)
        failures = [change_page.DeliveryFailure(owner.id, "Offline")]
        with patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")):
            for attempt in ("first", "second", "first"):
                delivery = change_page.MessageDelivery(self.page, "C1/Studio/repeat", (owner.id,), "Saved words.", attempt)
                self.assertEqual(status.alert_studio_failure(delivery, failures, 3), ())
        pending = status.closeout_fields(self.page, "C1/Studio/repeat").get("pending_alerts", [])
        self.assertEqual(len(pending), 2)
        self.assertEqual(len({alert.get("key") for alert in pending}), 2)

    def test_studio_alert_without_a_route_records_the_case_in_the_service_journal(self) -> None:
        owner = fixture_member("producer", name="offline-producer")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=backup-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.MessageDelivery(self.page, "C1/Studio/attempt", (owner.id,),
                                               "Use the tool clock.", "studio-attempt")
        with (patch.object(change_page, "send_to_staff") as send, redirect_stderr(StringIO()) as journal):
            self.assertEqual(status.alert_studio_failure(delivery, [change_page.DeliveryFailure(owner.id, "Offline")], 3), ())
            restarted = change_page.DeliveryStatus(self.root)
            restarted.send_pending_alerts(restarted.closeout_path(self.page, delivery.row))
        send.assert_not_called()
        entry = next(line for line in journal.getvalue().splitlines() if "with no team route" in line)
        header, _, message = entry.partition(": ")
        alert, = restarted.closeout_fields(self.page, delivery.row).get("pending_alerts", [])
        assert "failed_recipient" in alert
        self.assertEqual(header, f"review-links Studio delivery alert with no team route {alert['key']}")
        self.assertIn("Row: C1", cast(str, json.loads(message)))
        self.assertIn("Last error: Offline", cast(str, json.loads(message)))
        self.assertIn(delivery.message, cast(str, json.loads(message)))
        self.assertTrue(restarted.has_deferred_alerts())

    def test_studio_terminal_alert_failure_keeps_the_team_record_until_confirmation(self) -> None:
        team = showrunners.owner_for("page-owner")
        producer = fixture_member("producer", name="offline-producer")
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.MessageDelivery(self.page, "C1", (producer.id,), "Use the tool clock.", "studio-attempt")
        failures = [change_page.DeliveryFailure(producer.id, "Offline")]
        with patch.object(change_page, "send_to_staff", side_effect=change_page.FinalSendFailure("Team is offline.")) as first:
            self.assertEqual(status.alert_studio_failure(delivery, failures, 3), ())
        self.assertTrue(status.has_deferred_alerts())
        alert, = status.closeout_fields(self.page, "C1").get("pending_alerts", [])
        self.assertIn(delivery.message, alert["message"])
        with status.locked():
            status.record_result_locked(delivery, change_page.NO_FAILED_DELIVERY)
        restarted = change_page.DeliveryStatus(self.root)
        self.assertEqual(restarted.closeout_fields(self.page, "C1").get("pending_alerts"), [alert])
        with patch.object(change_page, "send_to_staff", return_value=None) as confirmed:
            restarted.send_pending_alerts(restarted.closeout_path(self.page, "C1"))
        confirmed.assert_called_once()
        self.assertEqual(confirmed.call_args, first.call_args)
        self.assertEqual(restarted.closeout_fields(self.page, "C1").get("pending_alerts"), [])
        self.assertEqual(restarted.closeout_fields(self.page, "C1").get("studio_alert_recipients"), [team.id])

    def test_open_question_answer_recovers_for_the_asker_when_the_saved_mark_fails(self) -> None:
        key = self.file_user_question("Keep the saved answer")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        write_slots = status.write_slots

        def write(page: change_page.ReviewPage, row: str, slots: change_page.DeliverySlots) -> None:
            if (isinstance(page, change_page.UserQuestionPage) and page.saved["saved"]
                    and isinstance(slots.verdict, change_page.DeliveryIntent)):
                raise OSError("fixture saved mark failed")
            write_slots(page, row, slots)

        with patch.object(status, "write_slots", new=write):
            delivery, answer = change_browser.submit_question(question, "answer", "Keep it", status)
        self.assertEqual(answer, "Keep it")
        self.assertEqual(delivery.recipients, (self.unit.id,))
        self.assertTrue(status.review_save_receipt(delivery.page, delivery.row).exists())
        self.assertEqual(self.messages, [])
        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, _ in self.messages], [self.unit.name])
        self.assertIn("Keep it", self.messages[0][2])
        self.assertFalse(status.review_save_receipt(delivery.page, delivery.row).exists())

    def test_a_delivery_file_that_holds_a_list_does_not_stop_answer_recovery(self) -> None:
        key = self.file_user_question("Keep the answer past a bad file")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        write_slots = status.write_slots

        def write(page: change_page.ReviewPage, row: str, slots: change_page.DeliverySlots) -> None:
            if (isinstance(page, change_page.UserQuestionPage) and page.saved["saved"]
                    and isinstance(slots.verdict, change_page.DeliveryIntent)):
                raise OSError("fixture saved mark failed")
            write_slots(page, row, slots)

        with patch.object(status, "write_slots", new=write):
            _ = change_browser.submit_question(question, "answer", "Keep it", status)
        bad = self.root / (change_page.DELIVERY_PREFIX + "list")
        _ = bad.write_text("[]")
        with redirect_stderr(StringIO()) as errors:
            change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, _ in self.messages], [self.unit.name])
        self.assertIn(f"review-links recovery {bad.name}: Expected a delivery record object.", errors.getvalue())

    def test_a_failed_question_log_write_preserves_the_answer_delivery(self) -> None:
        key = self.file_user_question("Keep the answer if its log fails")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        with patch.object(update_registration, "record_review_log", side_effect=OSError("fixture log write failed")):
            delivery, answer = change_browser.submit_question(question, "answer", "Keep this answer", status)
        self.assertEqual(answer, "Keep this answer")
        self.assertIsInstance(status.slots(delivery.page, delivery.row).verdict, change_page.DeliveryIntent)
        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, _ in self.messages], [self.unit.name])
        self.assertIn(answer, self.messages[0][2])

    def test_question_recovery_ignores_read_errors_on_other_questions(self) -> None:
        key = self.file_user_question("Recover this answer")
        unrelated_key = self.file_user_question("Leave this question alone")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        questions = {item.key: item for item in change_browser.prepare(browser, status).questions}
        unrelated = questions[unrelated_key].record.path
        _ = change_browser.submit_question(questions[key], "answer", "Use this answer", status)
        open_path = Path.open

        def read(path: Path, mode: Literal["r"] = "r", buffering: int = -1,
                 encoding: str | None = None, errors: str | None = None, newline: str | None = None) -> TextIO:
            if path == unrelated:
                raise OSError("fixture unrelated question read failed")
            return open_path(path, mode, buffering, encoding, errors, newline)

        with patch.object(Path, "open", new=read):
            change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, _ in self.messages], [self.unit.name])
        self.assertIn("Use this answer", self.messages[0][2])

    def test_question_recovery_keeps_the_receipt_when_the_source_read_fails(self) -> None:
        key = self.file_user_question("Read the saved answer again")
        status = change_page.DeliveryStatus(self.root)
        browser = change_page.ReviewBrowser("private", kind="questions")
        question = next(item for item in change_browser.prepare(browser, status).questions if item.key == key)
        delivery, _ = change_browser.submit_question(question, "answer", "Use the saved answer", status)
        page = delivery.page
        assert isinstance(page, change_page.UserQuestionPage)
        slots = status.slots(page, delivery.row)
        status.write_slots(replace(page, saved={**page.saved, "saved": False}), delivery.row, slots)
        receipt = status.review_save_receipt(page, delivery.row)
        _ = receipt.write_text(delivery.attempt + "\n")
        open_path = Path.open

        def read(path: Path, mode: Literal["r"] = "r", buffering: int = -1,
                 encoding: str | None = None, errors: str | None = None, newline: str | None = None) -> TextIO:
            if path == question.record.path:
                raise OSError("fixture question read failed")
            return open_path(path, mode, buffering, encoding, errors, newline)

        with patch.object(Path, "open", new=read):
            change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual(status.slots(page, delivery.row), slots)
        self.assertTrue(receipt.exists())
        self.assertEqual(self.messages, [])
        change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
        self.assertEqual([recipient for recipient, _, _ in self.messages], [self.unit.name])
        self.assertIn("Use the saved answer", self.messages[0][2])
        self.assertFalse(receipt.exists())

    def test_followup_waits_for_the_reply_and_skip_moves_a_question_to_the_end(self) -> None:
        texts = {self.file_user_question("Choose first"): "Choose first",
                 self.file_user_question("Choose second"): "Choose second"}
        path, forms, body = self.browser("questions")
        first, second = [key for key in forms.rows if key.startswith("question/")]
        self.assertEqual({first, second}, set(texts))
        self.assertIn('<p class="answer-help" id=', body)
        self.assertIn('>Your answer</label>', body)

        with self.subTest(outcome="skip"):
            self.delivery_done.clear()
            self.assertEqual(self.http_request(path, self.browser_fields(forms, first, "skip", "")).status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
            _, after, _ = self.browser("questions")
            self.assertEqual([key for key in after.rows if key.startswith("question/")], [second, first])
            self.assertEqual(self.messages[-1][2], "From the user (via the review page), skipped for now; "
                             + f"it stays open at the end of the list: {texts[first]}\nFor: builder-unit")

        with self.subTest(outcome="followup without text"):
            reply = self.http_request(path, self.browser_fields(forms, second, "followup", " "))
            self.assertEqual(reply.status, 400)

        with self.subTest(outcome="followup"):
            self.delivery_done.clear()
            reply = self.http_request(path, self.browser_fields(forms, second, "followup", "Which file holds it?"))
            self.assertEqual(reply.status, 200, reply.body)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(self.messages[-1][0], self.unit.name)
            self.assertIn("Which file holds it?", self.messages[-1][2])
            self.assertIn(f"update_registration.py reply --production page-owner --item '{texts[second]}' --text",
                          self.messages[-1][2])
            _, after, _ = self.browser("questions")
            self.assertNotIn(second, after.rows)
            self.assertIn(first, after.rows)

        with self.subTest(outcome="reply"):
            record = staff.snapshot()
            owner = next(row for row in record.rows if row.name == "page-owner")
            production = read_production(owner, record)
            identities = update_registration.QuestionStaff.for_record(record)
            update_registration.reply(production, texts[second], "The file is layout.toml.", identities=identities)
            _, after, body = self.browser("questions")
            self.assertIn(second, after.rows)
            self.assertIn("<h2>Follow-up</h2><p>Which file holds it?</p><h2>Reply</h2><p>The file is layout.toml.</p>", body)

    def test_staff_moves_the_unit_changes_to_its_current_showrunner_tab(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        path, forms, body = self.browser()
        self.assertEqual(forms.tabs["page-owner/C1"], "sdlc")
        self.assertIn('data-tab="sdlc"', body)
        self.assertNotIn('data-tab="page-owner"', body)
        self.assertNotIn('<dt>change:</dt>', self.request(self.page_path, {}).body)
        self.assertIn('sdlc (3)', body)
        reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "validate", "Check this yourself"))
        self.assertEqual(reply.status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["sdlc"])
        self.assertIn("Check this yourself", self.messages[0][2])
        self.assertEqual(len(change_review.pending(self.review_list)), 3)
        refreshed = BrowserForms()
        refreshed.feed(self.legacy_browser_reply(path).body)
        self.assertEqual(list(refreshed.rows), ["page-owner/C2", "page-owner/C3", "page-owner/C1"])

    def test_a_renamed_unit_gets_its_current_staff_session(self) -> None:
        _ = staff.rename(self.unit.id, "x")
        current = staff.update_current_session(self.unit.id, staff.native_id(fixture_runtime_id("session-x")))
        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works")).status, 303)
        self.assertEqual(self.raw_messages[0][0], f"staff:{current.id}")
        self.assertEqual(self.messages[0][0], "x")

    def test_a_delivery_resolves_the_staff_session_after_an_account_move(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="validate")), status)
        owner = staff.snapshot().by_path("page-owner")
        if owner is None:
            self.fail("the showrunner must have a staff row")
        moved = staff.update_current_session(owner.id, staff.native_id(fixture_runtime_id("moved-showrunner")))
        record = cast(dict[str, object], json.loads(status.path(self.page, "C1").read_text()))
        validation = cast(dict[str, object], record["validation"])
        self.assertEqual(validation["recipients"], [owner.id])
        change_page.deliver(delivery, status)
        self.assertEqual(self.raw_messages[-1][0], f"staff:{moved.id}")

    def test_tabs_with_waiting_changes_keep_their_order_before_empty_tabs(self) -> None:
        other = self.temporary / "change-review - zeta.md"
        document = self.production_copy("zeta")
        owner = fixture_member("showrunner", name="zeta", doc=staff.LiveDoc(local_machine(), document))
        _ = change_review.append_rows(other, pictured_changes([change_review.Visible("Other change", "Read", "Proof")]),
                                      date(2026, 11, 2), "", document, producers=[owner.id], record=staff.snapshot())
        path, forms, body = self.browser()
        browser = change_browser.page_at(self.root, path)
        prepared = change_browser.prepare(browser, change_page.DeliveryStatus(self.root))
        self.assertEqual(list(prepared.queues), ["page-owner", "zeta", "demo"])
        self.assertEqual(list(forms.counts.items()), [("page-owner", 3), ("zeta", 1), ("demo", 0)])
        self.assertIn("tab=place.get('showrunner') || ''", body)

    def test_sent_validation_and_question_tabs_sort_after_waiting_tabs(self) -> None:
        other = self.temporary / "change-review - alpha.md"
        _ = change_review.append_rows(other, pictured_changes([change_review.Visible("Other change", "Read", "Proof")]),
                                      date(2026, 11, 2), "", self.production, record=staff.snapshot())
        page = change_page.ReviewPage(other, self.production, ("C1",), "")
        status = change_page.DeliveryStatus(self.root)
        for kind in ("validation", "question"):
            with self.subTest(kind=kind):
                status.path(page, "C1").unlink(missing_ok=True)
                if kind == "validation":
                    attempt = status.begin(page, "C1", "validation", waiting_why="The owner must validate the change.")
                else:
                    question = status.ask(page, "C1", "Which change?")
                    if not isinstance(question, change_page.QuestionDelivery):
                        self.fail("a new question must create a message attempt")
                    attempt = question.attempt
                path, pending, body = self.browser()
                del body
                self.assertEqual(list(pending.counts.items()), [("page-owner", 3), ("alpha", 0), ("demo", 0)])
                status.record(change_page.MessageDelivery(page, "C1", (), "", attempt))
                forms = BrowserForms()
                forms.feed(self.legacy_browser_reply(path).body)
                self.assertEqual(list(forms.counts.items()), [("page-owner", 3), ("alpha", 0), ("demo", 0)])
                prepared = change_browser.prepare(change_browser.page_at(self.root, path), change_page.DeliveryStatus(self.root))
                self.assertEqual(list(prepared.queues), ["page-owner", "alpha", "demo"])

    def test_production_aliases_share_one_document_read_per_page_request(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        aliases = ("legacy-page-owner", "former-page-owner")
        listings = [change_review.list_file(alias) for alias in aliases]
        for listing in listings:
            _ = listing.write_text(f"---\nproductions:\n  - {self.production}\n---\n" + change_review.BODY)
        routing = change_page.list_routing({listing: change_review.review_snapshot(listing) for listing in listings})
        self.assertEqual([routing.production(alias) for alias in aliases], [self.production, self.production])
        reads: list[Path] = []
        read_text = Path.read_text

        def read_document(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            reads.append(path)
            return read_text(path, encoding=encoding, errors=errors)

        with patch.object(Path, "read_text", new=read_document):
            path, forms, body = self.browser()
        del path, body
        self.assertEqual(reads.count(self.production), 1)
        self.assertEqual([forms.counts[alias] for alias in aliases], [0, 0])
        self.assertEqual(forms.counts["sdlc"], 3)
        self.assertEqual(set(forms.save_urls), {"page-owner/C1", "page-owner/C2", "page-owner/C3"})

    def test_an_unrouted_row_refuses_a_question_without_saving_and_still_accepts_a_verdict(self) -> None:
        assert isinstance(self.unit.parent, staff.ReportsTo)
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Unknown", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", self.production, producers=[staff.StaffId("missing-producer")], record=staff.snapshot())
        path, forms, body = self.browser()
        self.assertIn('Owner unavailable (1)', body)
        self.assertNotIn('>unrouted (<span', body)
        self.assertEqual(forms.tabs["page-owner/C4"], "unrouted")
        self.assertNotIn("question", forms.outcomes["page-owner/C4"])
        with self.subTest(controls="unavailable owner"):
            self.assertEqual(forms.outcomes["page-owner/C4"], ["works", "not works"])
        before = self.review_list.read_bytes()
        status = change_page.DeliveryStatus(self.root)
        browser = change_browser.page_at(self.root, path)
        fields = self.browser_fields(forms, "page-owner/C4", "question", "Who checks this?")
        with self.assertRaisesRegex(question_record.AnswerRefused, "no showrunner to receive the request"):
            _ = change_browser.submit(browser, urlencode(fields), status)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertFalse(status.path(self.page, "C4").exists())
        self.assertEqual(self.http_request(path, fields).status, 400)
        with self.subTest(action="feedback without an owner"):
            fields = self.browser_fields(forms, "page-owner/C4", "feedback", "Make the title larger")
            self.assertEqual(self.http_request(path, fields).status, 400)
            self.assertEqual(self.review_list.read_bytes(), before)
            self.assertNotIn("feedback", forms.outcomes["page-owner/C4"])
        with (patch.object(scratch, "end", side_effect=conf.Unusable("scratch settings unavailable")),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(self.http_request(path, self.browser_fields(forms, "page-owner/C4")).status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertIn("scratch not removed: scratch settings unavailable", errors.getvalue())
        self.assertEqual(self.messages, [])
        saved = next(row for row in change_review.review_rows(self.review_list) if row["#"] == "C4")
        self.assertEqual(saved["Verdict"], "works")

    def test_a_question_without_recipients_alerts_its_showrunner_and_stays_open(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Who checks this?")
        assert isinstance(question, change_page.QuestionDelivery)
        change_page.deliver(change_page.MessageDelivery(self.page, "C1", (), "Question", question.attempt, change_page.route_owner(self.page, change_page.answer_row(self.page, "C1")).showrunner_recipients), status)
        self.assertNotIn(question.attempt, status.request_attempts)
        saved = status.slots(self.page, "C1").question
        assert isinstance(saved, change_page.OpenQuestion)
        self.assertIsInstance(saved.delivery, change_page.DeliveryIntent)
        self.assertTrue(change_page.has_unsent_questions(status))
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        self.assertIn("no showrunner to send to", self.messages[0][2])
        self.assertIn("Pass it on by hand", self.messages[0][2])

    def test_a_legacy_failed_verdict_shows_the_saved_answer_and_sends_nothing(self) -> None:
        before = self.review_list.read_bytes()
        conflict = change_review.VerdictConflict("not works", "2026-11-01")
        with (patch.object(change_review, "record_verdict", return_value=conflict),
              patch.object(scratch, "end", side_effect=conf.Unusable("scratch settings unavailable")),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 400)
        self.assertIn("scratch not removed: scratch settings unavailable", errors.getvalue())
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assert_record_cleared()

        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works")).status, 303)
        status = change_page.DeliveryStatus(self.root)
        _ = status.path(self.page, "C1").write_text(json.dumps({"attempt": "old", "state": "failed", "kind": "verdict"}))
        before = self.review_list.read_bytes()
        self.messages.clear()
        change_page.recover_pending(status)
        content = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>not works", content)
        self.assert_no_delivery_controls(content)
        self.assertEqual(self.messages, [])
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_a_producer_keeps_its_list_showrunner_without_a_new_staff_parent(self) -> None:
        path, forms, body = self.browser()
        del path, body
        self.assertEqual(forms.tabs["page-owner/C1"], "page-owner")

    def test_a_showrunner_own_change_stays_under_its_source_list(self) -> None:
        merged = self.git("rev-parse", "HEAD")
        _ = self.review_list.write_text(self.review_list.read_text().replace(merged, "").replace(self.unit.id, ""))
        path, forms, body = self.browser()
        del path
        self.assertEqual(forms.tabs["page-owner/C1"], "page-owner")
        self.assertIn('data-tab="page-owner"', body)
        self.assertNotIn('<dt>change:</dt>', self.request(self.page_path, {}).body)

    def test_an_unknown_unit_stays_in_its_list_even_when_production_names_another_showrunner(self) -> None:
        foreign = self.temporary / "sdlc-production.md"
        _ = foreign.write_text(self.production.read_text())
        _ = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), foreign))
        written = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Unknown unit", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", foreign, record=staff.snapshot())
        owner = staff.snapshot().by_path("sdlc")
        assert owner is not None
        _ = self.review_list.write_text(self.review_list.read_text().replace(
            written[0], written[0].replace(str(owner.id), "sdlc")))
        row = next(row for row in change_review.pending(self.review_list) if row["#"] == "C4")
        self.assertEqual(change_page.row_production(self.page, row), self.production)
        path, forms, body = self.browser()
        del path, body
        self.assertEqual(forms.tabs["page-owner/C4"], "page-owner")

    def test_a_registered_production_saves_when_the_list_has_only_a_missing_document_reference(self) -> None:
        text = self.review_list.read_text().replace(str(self.production), str(self.temporary / "missing.md"))
        _ = self.review_list.write_text(text)
        with patch.object(showrunners, "timer_docs", return_value={"page-owner": self.production}):
            path, forms, body = self.browser()
            del body
            reply = self.http_request(urljoin(path, forms.save_urls["page-owner/C1"]),
                                      self.browser_fields(forms, "page-owner/C1"))
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(cast(object, json.loads(reply.body)), {"answer": "works"})
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        row = next(row for row in change_review.review_rows(self.review_list) if row["#"] == "C1")
        self.assertEqual(row["Verdict"], "works")
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])

    def test_a_list_without_a_production_document_shows_its_changes_without_answer_controls(self) -> None:
        runner = staff.snapshot().by_path("page-owner")
        assert runner is not None
        _ = staff.set_doc(runner.id, staff.LiveDoc(local_machine(), self.temporary / "missing.md"))
        text = self.review_list.read_text().replace(str(self.production), str(self.temporary / "missing.md"))
        _ = self.review_list.write_text(text)
        path, forms, body = self.browser()
        self.assertEqual(set(forms.rows), {"page-owner/C1", "page-owner/C2", "page-owner/C3"})
        self.assertEqual(forms.save_urls, {})
        self.assertIn("The production document is not available. This change cannot accept an answer.", body)
        browser = change_browser.page_at(self.root, path)
        fields = {"row": "page-owner/C1", "token": change_browser.row_token(browser, "page-owner/C1"),
                  "outcome": "works", "feedback": ""}
        self.assertEqual(self.http_request(path, fields).status, 400)
        self.assertEqual(len(change_review.pending(self.review_list)), 3)

    def test_an_earlier_lists_prerequisites_keep_qualified_ids_in_the_embedded_tab_order(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        earlier = self.temporary / "change-review - earlier.md"
        _ = change_review.append_rows(earlier, pictured_changes([change_review.Visible("First", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", self.production,
                                      urgency.cell(urgency.read(), "C2"), producers=[self.unit.id], record=staff.snapshot())
        _ = change_review.append_rows(earlier, pictured_changes([change_review.Visible("Second", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", self.production, producers=[self.unit.id], record=staff.snapshot())
        path, forms, body = self.browser()
        del body
        keys = list(forms.rows)
        self.assertLess(keys.index("earlier/C2"), keys.index("earlier/C1"))
        self.assertEqual(forms.tabs["earlier/C1"], "sdlc")
        self.assertEqual(forms.tabs["earlier/C2"], "sdlc")
        self.assertEqual(forms.counts["sdlc"], 5)
        self.assertEqual(forms.counts["earlier"], 0)
        self.assertEqual(forms.counts["page-owner"], 0)
        self.assertEqual(set(forms.save_urls), set(forms.rows))
        reply = self.http_request(urljoin(path, forms.save_urls["earlier/C2"]),
                                  self.browser_fields(forms, "earlier/C2", "not works", "Needs a correction"))
        self.assertEqual(reply.status, 200, reply.body)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        row = next(row for row in change_review.review_rows(earlier) if row["#"] == "C2")
        self.assertEqual(row["Verdict"], "not works: Needs a correction")

    def test_a_dependent_row_follows_its_prerequisite_before_and_after_detachment(self) -> None:
        parent = staff.snapshot().by_path("page-owner")
        assert parent is not None
        earlier = self.temporary / "change-review - sdlc.md"
        document = self.temporary / "sdlc.md"
        _ = document.write_text(f"# Child\n- **Change review:** `{earlier}`\n")
        child = fixture_member("showrunner", name="sdlc", parent=parent.id,
                               doc=staff.LiveDoc(local_machine(), document))
        _ = staff.move(self.unit.id, staff.ReportsTo(child.id))
        _ = change_review.append_rows(earlier, pictured_changes([change_review.Visible("Prerequisite", "Read", "Proof")]),
                                      date(2026, 11, 2), "abcdef12", document,
                                      producers=[self.unit.id], record=staff.snapshot())
        _ = earlier.write_text(earlier.read_text().replace("| C1 |", "| C41 |"))
        result = self.command(change_review, change_review.main,
                              ["add", "--production", "sdlc", "--repo", str(self.repo),
                               "--change", "Dependent", "--check", "Read", "--see", "Proof",
                               "--urgency", "blocks", "--after", "sdlc/C41", "--image", fixture_image()])
        self.assertEqual((result.returncode, result.stdout), (0, "C4\n"), result.stderr)
        added = next(row for row in change_review.pending(self.review_list) if row["#"] == "C4")
        self.assertEqual(urgency.parse_cell(added[change_review.URGENCY])[1], "sdlc/C41")
        for attached in (True, False):
            with self.subTest(attached=attached):
                if not attached:
                    _ = staff.move(child.id, staff.StaffRoot())
                path, forms, body = self.browser()
                del path, body
                keys = list(forms.rows)
                self.assertEqual(forms.tabs["sdlc/C41"], "sdlc")
                self.assertEqual(forms.tabs["page-owner/C4"], "sdlc")
                self.assertLess(keys.index("sdlc/C41"), keys.index("page-owner/C4"))

    def test_rows_from_two_units_use_their_producer_ids_for_their_staff_tabs(self) -> None:
        first = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        second = fixture_member("showrunner", name="other", doc=staff.LiveDoc(local_machine(), self.production_copy("other")))
        _ = staff.move(self.unit.id, staff.ReportsTo(first.id))
        second_unit = fixture_member("unit", name="second-unit", parent=second.id)
        _ = change_review.append_rows(self.review_list,
                                      pictured_changes([change_review.Visible("First mixed change", "Read", "First proof"),
                                       change_review.Visible("Second mixed change", "Read", "Second proof")]),
                                      date(2026, 11, 2), "abcdef12", self.production, producers=[self.unit.id, second_unit.id], record=staff.snapshot())
        path, forms, body = self.browser()
        del path, body
        self.assertEqual(forms.tabs["page-owner/C4"], "sdlc")
        self.assertEqual(forms.tabs["page-owner/C5"], "other")

    def test_the_browser_response_does_not_wait_for_a_message_or_show_delivery_controls(self) -> None:
        path, forms, body = self.browser()
        del body
        entered, release = threading.Event(), threading.Event()

        def slow_send(recipient: str, sender: str, message: str, **_options: str) -> None:
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("send was not released")
            self.capture_message(recipient, sender, message)

        with patch.object(change_page, "send_message", side_effect=slow_send):
            try:
                reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1"))
                self.assertEqual(reply.status, 200)
                self.assertEqual(json.loads(reply.body), {"answer": "works"})
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(self.delivery_done.is_set())
                pending = self.legacy_browser_reply(path).body
                refreshed = BrowserForms()
                refreshed.feed(pending)
                self.assertNotIn("page-owner/C1", refreshed.rows)
                self.assertNotIn("Saved: works", pending)
                self.assert_no_delivery_controls(pending)
                self.assertIn('page-owner (2)', pending)
            finally:
                release.set()
                if entered.is_set():
                    self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        landed = self.legacy_browser_reply(path).body
        self.assert_no_delivery_controls(landed)

    def finished_save(self, path: str, fields: dict[str, str], request: str = "") -> Reply:
        """Send a save. Wait for its result when an earlier save of the item still runs."""
        reply = self.http_request(path, fields, request)
        if reply.status != 202:
            return reply
        return self.kept_result(f"{send_hold.HOLD_PATH}/{cast(send_hold.HeldFields, json.loads(reply.body))['hold']}")

    def kept_save(self, path: str, fields: dict[str, str], request: str = "") -> str:
        """Repeat a save while an earlier one waits. Return the address of its result."""
        kept = self.http_request(path, fields, request)
        self.assertEqual(kept.status, 202, kept.body)
        self.assertNotIn("/private/", kept.body)
        return f"{send_hold.HOLD_PATH}/{cast(send_hold.HeldFields, json.loads(kept.body))['hold']}"

    def kept_result(self, address: str) -> Reply:
        """Wait until the server applies a kept save."""
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while (reply := self.http_request(address, {})).status == 202:
            self.assertLess(time.monotonic(), deadline, "The server did not apply the kept save.")
        return reply

    def wait_for_repeats(self, action: Mock) -> None:
        """Wait until the server repeats the failed save two times."""
        calls, deadline = action.call_count, time.monotonic() + TEST_HANG_GUARD_SECS
        while action.call_count < calls + 2:
            self.assertLess(time.monotonic(), deadline, "The server did not repeat the save.")
            time.sleep(0.02)

    def test_a_failed_browser_save_returns_plain_words_and_applies_the_kept_answer_one_time(self) -> None:
        _ = write_config_fixture(self.temporary / "config/review_links.conf",
                                 "save.retry_seconds=1\npage_request_timeout_seconds=1\n")
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        path, forms, body = self.browser()
        del body
        fields = self.browser_fields(forms, "page-owner/C1", "not works", "Keep <my> words & outcome")
        other = self.browser_fields(forms, "page-owner/C3", "not works", "Another row")
        plain = {"reason": "The feature log could not be updated."}
        fault = "bad proposal /private/file.json"
        with patch.object(feature_log, "drop_review", side_effect=feature_log.FeatureLogError(fault)) as drop:
            # The server repeats only a failed save that has a request ID.
            failed = self.http_request(path, fields, send_hold.new_hold_id())
            self.assertEqual(failed.status, 503)
            self.assertEqual(json.loads(failed.body), plain)
            kept: list[str] = []
            for refusal in (fault, f"feature_log: {fault}"):
                with self.subTest(refusal=refusal):
                    drop.side_effect = feature_log.FeatureLogError(refusal)
                    kept.append(self.kept_save(path, fields))
                    self.wait_for_repeats(drop)
                    self.assertEqual(len(change_review.pending(self.review_list)), 3)
                    self.assertEqual(self.messages[-1][2].splitlines()[1], f"feature_log: {fault}")
                    self.assertEqual(len(self.messages), 1)
            drop.side_effect = feature_log.FeatureLogError("another failure")
            self.wait_for_repeats(drop)
            self.assertEqual(len(self.messages), 2)
            drop.side_effect = feature_log.FeatureLogError(fault)
            failed = self.http_request(path, other, send_hold.new_hold_id())
            self.assertEqual((failed.status, json.loads(failed.body)), (503, plain))
            self.assertEqual(len(self.messages), 3)
            kept.append(self.kept_save(path, other))
            status = change_page.DeliveryStatus(self.root)
            with self.assertRaises(change_page.FeatureLogFailed):
                _ = change_page.closeout_before_save(self.page, self.production, "C1", "not works", status)
            self.assertEqual(len(self.messages), 3)
        for address in kept:
            self.assertEqual(self.kept_result(address).status, 200)
        rows = {row["#"]: row.get("Verdict", "") for row in change_review.review_rows(self.review_list)}
        self.assertEqual((rows["C1"], rows["C3"]), ("not works: Keep <my> words & outcome", "not works: Another row"))
        for words in ("Keep <my> words & outcome", "Another row"):
            self.assertEqual(sorted(recipient for recipient, _, message in self.messages[3:] if words in message),
                             ["builder-unit", "page-owner"])

        key = self.file_user_question("Choose a safe save")
        path, forms, _ = self.browser("questions")
        fields = self.browser_fields(forms, key, "answer", "Keep my typed answer")
        before = len(self.messages)
        with patch.object(update_registration, "write_selected_item", side_effect=OSError("private save unavailable")):
            request = send_hold.new_hold_id()
            failed = self.http_request(path, fields, request)
            self.assertEqual(failed.status, 503)
            self.assertIn("could not be saved", failed.body)
            self.assertIn(key, self.browser("questions")[1].rows)
            address = self.kept_save(path, fields, request)
        saved = self.kept_result(address)
        self.assertEqual((saved.status, json.loads(saved.body)), (200, {"answer": "Keep my typed answer"}))
        self.assertNotIn(key, self.browser("questions")[1].rows)
        self.assertEqual(sum("Keep my typed answer" in message for _, _, message in self.messages[before:]), 1)

    def test_equal_words_of_a_new_request_get_no_earlier_receipt(self) -> None:
        key = self.file_user_question("Choose a draft")
        path, forms, _ = self.browser("questions")
        before = len(self.messages)

        def answer(words: str, request: str) -> tuple[int, dict[str, object]]:
            reply = self.finished_save(path, self.browser_fields(forms, key, "answer", words), request)
            return reply.status, cast(dict[str, object], json.loads(reply.body))

        first, second, third = (send_hold.new_hold_id() for _ in range(3))
        closed = (400, {"reason": "this question is no longer open; refresh the page"})
        self.assertEqual(answer("Keep the draft.", first), (200, {"answer": "Keep the draft."}))
        self.assertEqual(answer("Use the other draft.", second), closed)
        self.assertEqual(answer("Keep the draft.", third), closed)
        self.assertEqual(answer("Keep the draft.", first), (200, {"answer": "Keep the draft."}))
        self.assertEqual(sum("Keep the draft." in message for _, _, message in self.messages[before:]), 1)

    def test_a_later_browser_delivery_failure_leaves_the_row_saved_without_controls(self) -> None:
        path, forms, body = self.browser()
        del body
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "not works", "Please fix"))
            self.assertEqual(reply.status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        content = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>not works: Please fix", content)
        self.assert_no_delivery_controls(content)
        refreshed = BrowserForms()
        refreshed.feed(self.legacy_browser_reply(path).body)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        self.assert_record_cleared()

        for failures in (0, 1):
            with self.subTest(user_question_failures=failures):
                key = self.file_user_question("Choose retry " + str(failures))
                path, forms, _ = self.browser("questions")
                calls: list[str] = []
                remaining = failures

                def fail_question(recipient: str, sender: str, text: str, **_options: str) -> None:
                    nonlocal remaining
                    calls.append(text)
                    if remaining > 0 and "delivery needs attention" not in text:
                        remaining -= 1
                        raise RuntimeError("private sender unavailable")
                    self.capture_message(recipient, sender, text)

                self.delivery_done.clear()
                with patch.object(change_page, "send_message", side_effect=fail_question):
                    saved = self.http_request(path, self.browser_fields(forms, key, "answer", "Keep it"))
                    self.assertEqual(saved.status, 200, saved.body)
                    self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(len(calls), 1 + failures)
                self.assertEqual(sum("delivery needs attention" in text for text in calls), failures)
                self.assertNotIn(key, self.browser("questions")[1].rows)

    def test_the_browser_refuses_extra_fields_bad_tokens_and_unshown_rows(self) -> None:
        path, forms, body = self.browser()
        del body
        before = self.review_list.read_bytes()
        valid = self.browser_fields(forms, "page-owner/C1")
        for fields in (valid | {"path": str(self.review_list)}, valid | {"command": "true"},
                       valid | {"token": "é"}, valid | {"row": "page-owner/C999"}, valid | {"row": "../C1"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.http_request(path, fields).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

        key = self.file_user_question("Choose elsewhere")
        path, forms, _ = self.browser("questions")
        owner = next(row for row in staff.snapshot().rows if row.name == "page-owner")
        _ = update_registration.answer(read_production(owner, staff.snapshot()), "Choose elsewhere")
        count = len(self.messages)
        stale = self.http_request(path, self.browser_fields(forms, key, "answer", "Too late"))
        self.assertEqual(stale.status, 400)
        self.assertIn("no longer open", stale.body)
        self.assertEqual(len(self.messages), count)

    def test_the_browser_uses_the_existing_pin_and_move_order_without_publishing_next_pages(self) -> None:
        _ = next_item.move_to_end(next_item.CHANGE, self.production, key="C1")
        queue = next_item.change_queue(self.production)
        urgency.pin(queue.name, "C3")
        path, forms, body = self.browser()
        self.assertEqual(forms.orders["page-owner"], ["page-owner/C3", "page-owner/C2", "page-owner/C1"])
        before = set(self.root.iterdir())
        self.assertEqual(self.legacy_browser_reply(path).status, 200)
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertIn('data-next hidden>Skip for now', body)

    def test_change_views_use_next_queues_across_children_and_independent_roots(self) -> None:
        root = staff.snapshot().by_path("page-owner")
        assert root is not None
        root = staff.rename(root.id, "natedev")
        docs: dict[str, Path] = {root.name: self.production}
        for name, level, day in (("alpha", urgency.BLOCKS, 3), ("zeta", urgency.LATER, 2)):
            doc = self.temporary / f"{name}.md"
            _ = doc.write_text(f"# {name}\n- **Change review:** `{self.review_list}`\n")
            owner = fixture_member("showrunner", name=name, parent=root.id, doc=staff.LiveDoc(local_machine(), doc))
            docs[name] = doc
            _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible(name, "Read", "Proof")]),
                date(2026, 11, day), "", doc, urgency.cell(urgency.Urgency(level)),
                producers=[owner.id], record=staff.snapshot())
        _ = next_item.move_to_end(next_item.CHANGE, docs["alpha"], key="C4")
        tab_queue = next_item.change_queue(self.production)
        urgency.pin(tab_queue.name, "C3")
        all_queue = next_item.change_queue(self.production, below=True)
        urgency.pin(all_queue.name, "C2")
        urgency.move_to_end(all_queue.name, "C5", datetime(2026, 11, 5))
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Unrouted", "Read", "Proof")]),
            date(2026, 10, 1), "", self.production, urgency.cell(urgency.Urgency(urgency.BLOCKS)),
            producers=[staff.StaffId("missing-producer")], record=staff.snapshot())

        def expected(doc: Path, below: bool = False) -> list[str]:
            queue = next_item.change_queue(doc, below)
            prefix = change_review.scope_list(doc).stem.removeprefix(change_review.PREFIX) + "/"
            return [entry.key if "/" in entry.key else prefix + entry.key
                    for entry in urgency.queue_order(queue.entries, queue.name)]

        _, forms, _ = self.browser()
        for name, doc in docs.items():
            with self.subTest(tab=name):
                self.assertEqual(forms.orders[name], expected(doc))
        self.assertEqual(forms.orders[""], expected(self.production, below=True) + ["page-owner/C6"])
        self.assertEqual(list(forms.rows), forms.orders[""])
        self.assertEqual(forms.orders["natedev"][0], "page-owner/C3")
        self.assertEqual(forms.orders[""][0], "page-owner/C2")

        other = self.temporary / "change-review - hana.md"
        doc = self.temporary / "hana.md"
        _ = doc.write_text(f"# Hana\n- **Change review:** `{other}`\n")
        owner = fixture_member("showrunner", name="hana", doc=staff.LiveDoc(local_machine(), doc))
        docs[owner.name] = doc
        _ = change_review.append_rows(other, pictured_changes([change_review.Visible(f"Hana {number}", "Read", "Proof")
                                              for number in range(3)]),
            date(2026, 10, 2), "", doc, urgency.cell(urgency.Urgency(urgency.BLOCKS)),
            producers=[owner.id] * 3, record=staff.snapshot())
        hana_queue = next_item.change_queue(doc, below=True)
        urgency.pin(hana_queue.name, "C3")
        urgency.move_to_end(hana_queue.name, "C1", datetime(2026, 11, 5))
        self.assertEqual(expected(doc, below=True), ["hana/C3", "hana/C2", "hana/C1"])
        settings = self.temporary / "config/review_links.conf"
        ids = {row.name: row.id for row in staff.snapshot().rows}
        for first, roots in ((ids["natedev"], ("natedev", "hana")), (ids["hana"], ("hana", "natedev")),
                             ("natedev", ("hana", "natedev")), ("00000000-0000-4000-8000-000000000000", ("hana", "natedev"))):
            _ = write_config_fixture(settings, f"changes_first_root={first}\n")
            _, forms, _ = self.browser()
            with self.subTest(first_root=first):
                for name, production in docs.items():
                    self.assertEqual(forms.orders[name], expected(production))
                self.assertEqual(forms.orders[""], expected(docs[roots[0]], below=True)
                                 + expected(docs[roots[1]], below=True) + ["page-owner/C6"])
                self.assertEqual(forms.orders["unrouted"], ["page-owner/C6"])
                self.assertEqual(list(forms.rows), forms.orders[""])

    def test_empty_lists_keep_their_zero_count_tabs(self) -> None:
        for row in ("C1", "C2", "C3"):
            _ = change_review.record_verdict(self.review_list, row, "works", date(2026, 11, 2), self.production)
        path, forms, body = self.browser()
        del path
        self.assertEqual(forms.rows, {})
        self.assertIn('page-owner (0)', body)

    def test_validation_requests_leave_the_browser_queue_after_delivery_and_a_fresh_prepare(self) -> None:
        path, forms, body = self.browser()
        del body
        self.delivery_done.clear()
        reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "validate", "Check the proof"))
        self.assertEqual(reply.status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        browser = change_browser.page_at(self.root, path)
        status = change_page.DeliveryStatus(self.root)
        prepared = change_browser.prepare(browser, status)
        self.assertEqual([item.key for item in prepared.changes if item.waiting], ["page-owner/C2", "page-owner/C3"])
        self.assertEqual([entry.key for entry in prepared.queues["page-owner"].entries], ["C2", "C3"])
        self.assertFalse(any(row.get("Verdict") for row in change_review.review_rows(self.review_list)))
        fresh = BrowserForms()
        content = change_browser.render(browser, change_page.DeliveryStatus(self.root)).decode()
        fresh.feed(content)
        self.assertEqual(fresh.counts["page-owner"], 2)
        self.assertFalse(fresh.pending["page-owner/C1"])
        self.assertEqual(fresh.outcomes["page-owner/C1"], [])
        self.assertNotIn("page-owner/C1", fresh.save_urls)
        self.assertIn("With the showrunner for validation", content)
        self.assertIn("Change review: the user asks you to validate this", self.messages[0][2])
        queue = next_item.change_queue(self.production)
        self.assertNotIn("C1", [entry.key for entry in urgency.queue_order(queue.entries, queue.name)])

    def test_removing_a_validation_record_restores_waiting_until_a_verdict_saves(self) -> None:
        path, forms, body = self.browser()
        del body
        status = change_page.DeliveryStatus(self.root)
        browser = change_browser.page_at(self.root, path)
        delivery, answer = change_browser.submit(browser, urlencode(
            self.browser_fields(forms, "page-owner/C1", "validate")), status)
        self.assertEqual(answer, "")
        if isinstance(delivery, change_page.NoMessageDelivery):
            self.fail("the validation request must create a delivery attempt")
        status.record(delivery)
        self.assertNotIn("page-owner/C1", [item.key for item in change_browser.prepare(browser, status).changes if item.waiting])
        status.path(delivery.page, "C1").unlink()
        self.assertIn("page-owner/C1", [item.key for item in change_browser.prepare(browser, status).changes if item.waiting])
        _ = change_review.record_verdict(self.review_list, "C1", "works", date(2026, 11, 2), self.production)
        prepared = change_browser.prepare(browser, change_page.DeliveryStatus(self.root))
        self.assertNotIn("page-owner/C1", [item.key for item in prepared.changes if item.waiting])
        refreshed = BrowserForms()
        refreshed.feed(change_browser.render(browser, status).decode())
        self.assertEqual(refreshed.counts["page-owner"], 2)

    def test_unsent_validation_records_leave_the_waiting_count_without_delivery_controls(self) -> None:
        path, forms, body = self.browser()
        del forms, body
        status = change_page.DeliveryStatus(self.root)
        for state in ("pending", "failed"):
            with self.subTest(state=state):
                _ = status.path(self.page, "C1").write_text(json.dumps({"validation": {
                    "attempt": "old", "state": state, "feedback": "Keep these words"}}))
                prepared = change_browser.prepare(change_browser.page_at(self.root, path), status)
                self.assertNotIn("page-owner/C1", [item.key for item in prepared.changes if item.waiting])
                self.assertNotIn("C1", [entry.key for entry in prepared.queues["page-owner"].entries])
                content = self.legacy_browser_reply(path).body
                refreshed = BrowserForms()
                refreshed.feed(content)
                self.assertEqual(refreshed.counts["page-owner"], 2)
                self.assertFalse(refreshed.pending["page-owner/C1"])
                self.assertIn("With the showrunner for validation", content)
                self.assert_no_delivery_controls(content)

    def test_failed_validation_delivery_stays_out_of_the_count_without_answer_buttons(self) -> None:
        path, forms, body = self.browser()
        del body
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            self.delivery_done.clear()
            self.assertEqual(self.http_request(path, self.browser_fields(
                forms, "page-owner/C1", "validate", "Keep <these> words")).status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        self.assertFalse(refreshed.pending["page-owner/C1"])
        self.assertEqual(refreshed.outcomes["page-owner/C1"], [])
        self.assertEqual(footer_counts.changes(self.production), refreshed.counts["page-owner"])
        self.assertIn("With the showrunner for validation", content)
        self.assert_no_delivery_controls(content)

    def test_a_failed_validation_save_keeps_the_waiting_count(self) -> None:
        path, forms, body = self.browser()
        del body
        with patch.object(next_item, "move_to_end", side_effect=OSError("queue unavailable")):
            reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "validate", "Keep this answer"))
        self.assertEqual(reply.status, 503)
        refreshed = BrowserForms()
        refreshed.feed(self.legacy_browser_reply(path).body)
        self.assertEqual(refreshed.counts["page-owner"], 3)
        self.assertTrue(refreshed.pending["page-owner/C1"])

    def test_browser_feedback_waits_for_the_showrunner_note_before_returning_to_the_count(self) -> None:
        path, forms, _ = self.browser()
        before = change_page.answer_row(self.page, "C1")
        self.delivery_done.clear()
        fields = self.browser_fields(forms, "page-owner/C1", "feedback", "Make <this> proof clearer")
        reply = self.http_request(path, fields)
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(reply.body), {"answer": ""})
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        status = change_page.DeliveryStatus(self.root)
        feedback = status.slots(self.page, "C1").question
        self.assertIsInstance(feedback, change_page.OpenFeedback)
        assert isinstance(feedback, change_page.OpenFeedback)
        saved = cast(change_page.StoredDeliverySlots, json.loads(status.path(self.page, "C1").read_text()))
        saved_question = saved.get("question")
        assert saved_question is not None
        self.assertEqual(saved_question.get("kind"), "feedback")
        row = change_page.answer_row(self.page, "C1")
        log = review_events.decode(row.pop("Review log"))
        self.assertEqual(row, before)
        keeper = fixture_member("producer", name="morty")
        report, = the_list.records(keeper.id)
        self.assertEqual(report.report, list_records.ListReport(
            list_records.ReportKind.CHANGE, "page-owner/C1", "Make <this> proof clearer"))
        self.assertEqual([entry.words for entry in log],
                         ["feedback: Make <this> proof clearer", f"moved to List item {report.number}"])
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        for line in ("Change review: the user sends feedback to act on", f"Feedback id: {feedback.question_id}",
                     "Feedback: Make <this> proof clearer"):
            self.assertIn(line, self.messages[0][2])
        self.assertNotIn("Question id:", self.messages[0][2])
        self.assertNotIn("validate this", self.messages[0][2])
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        self.assertEqual(footer_counts.changes(self.production), 2)
        prepared = change_browser.prepare(change_browser.page_at(self.root, path), status)
        self.assertEqual([entry.key for entry in prepared.queues["page-owner"].entries], ["C2", "C3"])
        self.assertEqual(refreshed.outcomes["page-owner/C1"], [])
        self.assertIn("The showrunner will act on this", content)
        direct = self.request(self.page_path, {}).body.split('<section id="C1" data-change-card>', 1)[1].split('</section>', 1)[0]
        self.assertIn("The showrunner will act on this", direct)
        self.assertNotIn('<form', direct)
        repeat = self.http_request(path, fields)
        self.assertEqual(repeat.status, 400)
        self.assertEqual(json.loads(repeat.body), {"reason": "Open the report on the List."})
        self.assertEqual(len(self.messages), 1)
        note = self.answer_question("The <proof> now has three steps.", question_id=feedback.question_id)
        self.assertEqual(note.returncode, 0, note.stderr)
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 3)
        self.assertEqual(footer_counts.changes(self.production), 2)
        self.assertEqual(refreshed.outcomes["page-owner/C1"], ["works", "not works", "validate", "question", "feedback"])
        self.assertIn("Showrunner: The &lt;proof&gt; now has three steps.", without_role_colors(content))
        self.assertIsInstance(status.slots(self.page, "C1").question, change_page.CompletedFeedback)
        refused = self.http_request(path, self.browser_fields(refreshed, "page-owner/C1", "works"))
        self.assertEqual((refused.status, json.loads(refused.body)), (400, {"reason": "Open the report on the List."}))
        self.assertEqual(change_page.answer_row(self.page, "C1").get("Verdict", ""), "")
        current = next(item for item in review_items.read(self.root) if item.key == "page-owner/C1")
        self.assertEqual(review_items.list_reply(current), "The <proof> now has three steps.")

    def test_answer_preserves_the_time_of_the_change_handoff(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        path = status.path(self.page, 'C1')
        handed_at = '2026-11-16T12:49:08-05:00'
        with patch.object(time, 'time', return_value=datetime.fromisoformat(handed_at).timestamp()):
            request = status.ask(self.page, 'C1', 'Which groups?')
        assert isinstance(request, change_page.QuestionDelivery)
        self.assertEqual(cast(dict[str, object], json.loads(path.read_text())).get('handed_at'), handed_at)

        self.assertTrue(status.answer_question(self.page, 'C1', request.question_id, 'The numbered groups.'))
        self.assertEqual(cast(dict[str, object], json.loads(path.read_text())).get('handed_at'), handed_at)

    def test_an_open_question_leaves_waiting_rows_counts_and_next_after_a_fresh_prepare(self) -> None:
        path, forms, body = self.browser()
        del body
        self.delivery_done.clear()
        reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "question", "What does <this> change?"))
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(reply.body), {"answer": ""})
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        browser = change_browser.page_at(self.root, path)
        prepared = change_browser.prepare(browser, change_page.DeliveryStatus(self.root))
        self.assertEqual([item.key for item in prepared.changes if item.waiting], ["page-owner/C2", "page-owner/C3"])
        self.assertEqual([entry.key for entry in prepared.queues["page-owner"].entries], ["C2", "C3"])
        refreshed = BrowserForms()
        content = change_browser.render(browser, change_page.DeliveryStatus(self.root)).decode()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        self.assertFalse(refreshed.pending["page-owner/C1"])
        self.assertEqual(refreshed.outcomes["page-owner/C1"], [])
        self.assertIn('<h2>Question</h2><p>What does &lt;this&gt; change?</p>', content)
        self.assertIn("The showrunner will answer this", content)
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        message = self.messages[0][2]
        for text in ("Change review: the user asks a question", f"List: {self.review_list}", "Production: page-owner",
                     "Change: Numbered moves", "Question: What does <this> change?"):
            self.assertIn(text, message)
        question = change_page.DeliveryStatus(self.root).slots(self.page, "C1").question
        if not isinstance(question, change_page.OpenQuestion):
            self.fail("the sent question must remain open")
        self.assertIn(f"Question id: {question.question_id}", message.splitlines())
        self.assertFalse(any(row.get("Verdict") for row in change_review.review_rows(self.review_list)))

    def test_answer_question_restores_the_row_and_shows_the_answer_before_another_question_or_verdict(self) -> None:
        path, forms, body = self.browser()
        del body
        self.delivery_done.clear()
        self.assertEqual(self.http_request(path, self.browser_fields(forms, "page-owner/C1", "question", "Which groups?")).status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        result = self.answer_question("The <numbered> groups.")
        self.assertEqual(result.returncode, 0, result.stderr)
        browser = change_browser.page_at(self.root, path)
        prepared = change_browser.prepare(browser, change_page.DeliveryStatus(self.root))
        self.assertIn("page-owner/C1", [item.key for item in prepared.changes if item.waiting])
        self.assertIn("C1", [entry.key for entry in prepared.queues["page-owner"].entries])
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 3)
        self.assertEqual(refreshed.outcomes["page-owner/C1"], ["works", "not works", "validate", "question", "feedback"])
        start = content.index('data-key="page-owner/C1"')
        section = content[start:content.index('</section>', start)]
        self.assertIn('<h2>Question</h2><p>Which groups?</p><h2>Answer</h2><p>The &lt;numbered&gt; groups.</p>', section)
        self.assertLess(section.index('<h1>Numbered moves</h1>'), section.index('<h2>Question</h2>'))
        self.delivery_done.clear()
        self.assertEqual(self.http_request(path, self.browser_fields(refreshed, "page-owner/C1", "question", "Does it include nested groups?")).status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.answer_question("Yes, it includes nested groups.").returncode, 0)
        self.delivery_done.clear()
        self.assertEqual(self.http_request(path, self.browser_fields(refreshed, "page-owner/C1", "works")).status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(next(row["Verdict"] for row in change_review.review_rows(self.review_list) if row["#"] == "C1"), "works")

    @process_boundary
    def test_answer_question_refuses_missing_questions_and_changes_nothing_on_an_identical_rerun(self) -> None:
        result = self.answer_question("There is no question.")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no open question", result.stderr)
        status = change_page.DeliveryStatus(self.root)
        _ = status.ask(self.page, "C1", "Which groups?")
        self.assertEqual(self.answer_question("All groups.", in_process=True).returncode, 0)
        record = status.path(self.page, "C1")
        before = (record.read_bytes(), record.stat().st_mtime_ns, self.review_list.read_bytes())
        result = self.answer_question("All groups.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns, self.review_list.read_bytes()), before)
        self.assertEqual(self.answer_question("Some groups.", in_process=True).returncode, 1)
        self.assertEqual(record.read_bytes(), before[0])

    def test_answer_question_accepts_current_and_list_ids_without_changing_delivery_keys(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Which groups?")
        assert isinstance(question, change_page.QuestionDelivery)
        for identity in ("sdlc/C1", "page-owner/C1"):
            result = self.answer_question("All groups.", identity, question_id=question.question_id,
                                          caller=runner.id)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("sdlc/C1", result.stdout)
        slots = status.slots(self.page, "C1")
        self.assertIsInstance(slots.question, change_page.AnsweredQuestion)
        self.assertFalse(status.path(self.page, "sdlc/C1").exists())

    def test_selected_row_links_accept_current_and_list_ids_with_local_storage_keys(self) -> None:
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        before = self.review_list.read_bytes()
        for identity in ("sdlc/C1", "page-owner/C1"):
            with self.subTest(identity=identity):
                result = self.command(change_page, change_page.main, ["--production", "page-owner",
                    "--list", str(self.review_list), identity])
                self.assertEqual(result.returncode, 0, result.stderr)
                page = change_page.page_at(self.root, urlsplit(result.stdout.strip()).path)
                self.assertEqual((page.review_list, page.rows), (self.review_list, ("C1",)))
                self.assertIn('<dl class="change-details">', change_page.render(page, change_page.DeliveryStatus(self.root)).decode())
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_selected_row_link_resolves_the_productions_selected_legacy_list(self) -> None:
        legacy = self.review_list.with_name("legacy-review.md")
        _ = self.review_list.rename(legacy)
        _ = self.production.write_text(self.production.read_text().replace(str(self.review_list), str(legacy)))
        runner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc(local_machine(), self.production_copy("sdlc")))
        _ = staff.move(self.unit.id, staff.ReportsTo(runner.id))
        before = legacy.read_bytes()
        result = self.command(change_page, change_page.main, ["--production", "sdlc", "sdlc/C1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        page = change_page.page_at(self.root, urlsplit(result.stdout.strip()).path)
        self.assertEqual((page.review_list, page.rows), (legacy, ("C1",)))
        self.assertIn('<dl class="change-details">', change_page.render(page, change_page.DeliveryStatus(self.root)).decode())
        self.assertEqual(legacy.read_bytes(), before)
        self.assertFalse(self.review_list.exists())

    def test_question_posts_refuse_empty_and_blank_text_without_saving_or_sending(self) -> None:
        path, forms, body = self.browser()
        del body
        before = self.review_list.read_bytes()
        for text in ("", "   ", "\n\n", " \r\n \u2028"):
            with self.subTest(text=text):
                reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "question", text))
                self.assertEqual(reply.status, 400)
        reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "feedback", "\n \u2028"))
        self.assertEqual(reply.status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])
        self.assert_record_cleared()

    def test_feedback_textareas_use_one_live_row_setting_per_page_render(self) -> None:
        settings = self.temporary / "config/review_links.conf"
        browser = change_page.ReviewBrowser("test")
        status = change_page.DeliveryStatus(self.root)
        renderers: tuple[Callable[[], bytes], ...] = (
            lambda: change_page.render(self.page, status),
            lambda: change_browser.render(browser, status),
            lambda: change_page.fallback_answer(self.page, change_page.AnswerNotice("C1", "Try again")),
        )
        for height in (5, 8):
            _ = write_config_fixture(settings, f"feedback_rows={height}\n")
            for render in renderers:
                with self.subTest(height=height, render=render), patch.object(conf, "read", wraps=conf.read) as read:
                    content = render().decode()
                    self.assertRegex(content, rf'<textarea (?:data-[a-z-]+(?:="[^"]*")? )*id="feedback-C1" name="feedback" rows="{height}">\n</textarea>')
                    self.assertIn('label,textarea{display:block}', content)
                    self.assertIn('resize:vertical', content)
                    self.assertEqual(sum(call.args == ("review_links",) for call in read.call_args_list), 1)

        for interval in (15, 5, 300):
            with self.subTest(page_refresh_seconds=interval):
                _ = write_config_fixture(settings,
                    f"page_refresh_seconds={interval}\ncard_fade_out_ms=365\ncard_fade_in_ms=725\n")
                path, _, content = self.browser()
                del path
                self.assertIn(f'data-refresh-seconds="{float(interval)}"', content)
                self.assertIn('data-card-fade-out-ms="365" data-card-fade-in-ms="725"', content)
                # An open page reloads, not updates, when the server's page script is newer than its own.
                self.assertIn(f'data-script-version="{change_browser.SCRIPT_VERSION}"', content)
                self.assertNotIn('data-script=', content)
        for interval in ("4", "301", "nan"):
            with self.subTest(page_refresh_seconds=interval, range="invalid"):
                _ = write_config_fixture(settings, f"page_refresh_seconds={interval}\n")
                with self.assertRaises(conf.Unusable), conf.diagnostics(report=False):
                    _ = conf.read(settings).number("page_refresh_seconds")

    def test_a_missing_feedback_rows_setting_refuses_the_render(self) -> None:
        settings = self.temporary / "config/review_links.conf"
        _ = settings.write_text("\n".join(line for line in settings.read_text().splitlines()
                                         if line.partition("=")[0].strip() != "feedback_rows") + "\n")
        with self.assertRaisesRegex(conf.Unusable, "feedback_rows.*key is missing"):
            _ = change_page.render(self.page, change_page.DeliveryStatus(self.root))

    def test_multiline_browser_answers_preserve_messages_and_repeat_without_changes(self) -> None:
        path, forms, body = self.browser()
        del body
        original = self.review_list.read_bytes()
        status = change_page.DeliveryStatus(self.root)
        record = status.path(self.page, "C1")
        words = "\n First <line> \r\n\r Second & line\u2028Third\n"
        normalized = "\n First <line> \n\n Second & line\nThird"
        joined = "First <line> Second & line Third"
        for outcome in ("works", "not works", "feedback", "validate", "question"):
            with self.subTest(outcome=outcome):
                _ = self.review_list.write_bytes(original)
                record.unlink(missing_ok=True)
                self.messages.clear()
                fields = self.browser_fields(forms, "page-owner/C1", outcome, words)
                self.delivery_done.clear()
                reply = self.http_request(path, fields)
                self.assertEqual(reply.status, 200, reply.body)
                self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
                verdict = next(row.get("Verdict", "") for row in change_review.review_rows(self.review_list) if row["#"] == "C1")
                expected = f"{outcome}: {joined}" if outcome in ("works", "not works") else ""
                self.assertEqual(verdict, expected)
                self.assertEqual(json.loads(reply.body), {"answer": expected})
                message = next(message for recipient, _, message in self.messages if recipient == "page-owner")
                self.assertIn(("Question: " if outcome == "question" else "Feedback: " if outcome == "feedback" else "User feedback: ") + normalized, message)
                slots = status.slots(self.page, "C1")
                if outcome == "validate":
                    assert isinstance(slots.validation, change_page.ValidationRequested)
                    self.assertEqual(slots.validation, change_page.ValidationRequested(slots.validation.attempt, normalized))
                if outcome in ("question", "feedback"):
                    self.assertIsInstance(slots.question, change_page.OpenQuestion)
                    assert isinstance(slots.question, change_page.OpenQuestion)
                    self.assertEqual(slots.question.text, normalized)
                    self.assertIn('<p> First &lt;line&gt; \n\n Second &amp; line\nThird</p>',
                                  self.legacy_browser_reply(path).body)
                saved = self.review_list.read_bytes()
                delivery = record.read_bytes() if record.exists() else b""
                messages = list(self.messages)
                self.delivery_done.clear()
                repeated = self.http_request(path, fields)
                if outcome in ("works", "not works"):
                    self.assertEqual(repeated.status, 200)
                    self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
                else:
                    self.assertEqual(repeated.status, 400)
                    reason = change_page.WITH_SHOWRUNNER if outcome == "question" else "Open the report on the List."
                    self.assertEqual(json.loads(repeated.body), {"reason": reason})
                    self.assertFalse(self.delivery_done.is_set())
                self.assertEqual(self.review_list.read_bytes(), saved)
                self.assertEqual(record.read_bytes() if record.exists() else b"", delivery)
                self.assertEqual(self.messages, messages)

    def test_a_failed_multiline_save_refills_the_textarea_with_its_leading_blank_line(self) -> None:
        words = "\nFirst <line>\n\nSecond & line"
        before = self.review_list.read_bytes()
        with patch.object(change_page, "shown_rows", side_effect=ValueError("render failed")):
            reply = self.request(self.page_path, self.answer(outcome="not works", feedback=words))
        self.assertEqual(reply.status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertIn('rows="5">\n\nFirst &lt;line&gt;\n\nSecond &amp; line</textarea>', reply.body)
        parser = SavedAnswerForm()
        parser.feed(reply.body)
        self.assertEqual(parser.feedback["C1"], words)
        self.assertEqual(parser.selected_outcomes["C1"], "not works")
        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works", feedback=parser.feedback["C1"])).status, 303)
        row = next(row for row in change_review.review_rows(self.review_list) if row["#"] == "C1")
        self.assertEqual(row["Verdict"], "not works: First <line> Second & line")

    def test_question_sends_after_the_response_and_repeated_posts_do_not_write_or_send_twice(self) -> None:
        path, forms, body = self.browser()
        del body
        fields = self.browser_fields(forms, "page-owner/C1", "question", "Which groups?")
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        deliver = change_page.deliver

        def hold_delivery(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery, status: change_page.DeliveryStatus) -> None:
            if isinstance(delivery, change_page.NoMessageDelivery):
                return
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("the question delivery was not released")
            try:
                deliver(delivery, status)
            finally:
                finished.set()

        with patch.object(change_page, "deliver", side_effect=hold_delivery):
            try:
                self.assertEqual(self.http_request(path, fields).status, 200)
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                record = change_page.DeliveryStatus(self.root).path(self.page, "C1")
                pending = (record.read_bytes(), record.stat().st_mtime_ns)
                kept = self.kept_save(path, fields)
                self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), pending)
                self.assertEqual(self.messages, [])
            finally:
                release.set()
                self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
        sent = (record.read_bytes(), record.stat().st_mtime_ns)
        self.delivery_done.clear()
        for refused in (self.kept_result(kept), self.http_request(path, fields)):
            self.assertEqual(refused.status, 400)
            self.assertEqual(json.loads(refused.body), {"reason": change_page.WITH_SHOWRUNNER})
        self.assertFalse(self.delivery_done.is_set())
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), sent)
        self.assertEqual(len(self.messages), 1)

    def test_a_failed_question_delivery_leaves_the_count_and_preserves_the_question(self) -> None:
        path, forms, body = self.browser()
        del body
        with patch.object(change_page, "send_message", side_effect=ValueError("socket unavailable")):
            self.delivery_done.clear()
            self.assertEqual(self.http_request(path, self.browser_fields(
                forms, "page-owner/C1", "question", "Which <groups>?")).status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        prepared = change_browser.prepare(change_browser.page_at(self.root, path), change_page.DeliveryStatus(self.root))
        self.assertNotIn("page-owner/C1", [item.key for item in prepared.changes if item.waiting])
        self.assertNotIn("C1", [entry.key for entry in prepared.queues["page-owner"].entries])
        self.assertIn("Which &lt;groups&gt;?", content)
        self.assertNotIn("The showrunner will answer this", content)
        current = change_page.DeliveryStatus(self.root)
        question = current.slots(self.page, "C1").question
        self.assertTrue(change_page.review_question_failed(current, self.page, "C1", question))
        self.assertEqual(refreshed.outcomes["page-owner/C1"], ["question"])
        self.assertEqual(footer_counts.changes(self.production), refreshed.counts["page-owner"])
        self.assert_no_delivery_controls(content)

        with self.subTest(delivery="the next start sends the question"):
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            assert isinstance(question, change_page.OpenQuestion)
            self.assertEqual(current.slots(self.page, "C1").question, replace(question, delivery=change_page.NoDelivery()))
            self.assertEqual(sum(message.startswith("Change review: the user asks a question")
                                 for _, _, message in self.messages), 1)

        with self.subTest(delivery="feedback uses the question path once"):
            attempts: list[str] = []
            def fail_once(recipient: str, sender: str, message: str, **_options: str) -> None:
                attempts.append(message)
                if len(attempts) == 1:
                    raise RuntimeError("fixture feedback delivery failed")
                self.capture_message(recipient, sender, message)
            self.delivery_done.clear()
            with patch.object(change_page, "send_message", side_effect=fail_once):
                self.assertEqual(self.http_request(path, self.browser_fields(forms, "page-owner/C3", "feedback", "Add a title")).status, 200)
                self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(attempts), 1)
            self.assertIn("the user sends feedback to act on", attempts[0])
            feedback = change_page.DeliveryStatus(self.root).slots(self.page, "C3").question
            self.assertIsInstance(feedback, change_page.OpenFeedback)
            assert isinstance(feedback, change_page.OpenFeedback)
            self.assertIsInstance(feedback.delivery, change_page.NoDelivery)

    def test_a_failed_question_save_keeps_the_row_waiting(self) -> None:
        path, forms, body = self.browser()
        del body
        with patch.object(change_page.DeliveryStatus, "write_slots", side_effect=OSError("record unavailable")):
            reply = self.http_request(path, self.browser_fields(forms, "page-owner/C1", "question", "Which groups?"))
        self.assertEqual(reply.status, 503)
        refreshed = BrowserForms()
        refreshed.feed(self.legacy_browser_reply(path).body)
        self.assertEqual(refreshed.counts["page-owner"], 3)
        self.assertTrue(refreshed.pending["page-owner/C1"])
        self.assertEqual(self.messages, [])

    def test_an_old_answer_cannot_answer_a_new_question(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        first = status.ask(self.page, "C1", "Which groups?")
        if not isinstance(first, change_page.QuestionDelivery):
            self.fail("a new question must create a message attempt")
        result = self.answer_question("All groups.", question_id=first.question_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = status.path(self.page, "C1")
        answered = (record.read_bytes(), record.stat().st_mtime_ns)
        result = self.answer_question("All groups.", question_id=first.question_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), answered)
        self.assertEqual(self.answer_question("Some groups.", question_id=first.question_id).returncode, 1)
        second = status.ask(self.page, "C1", "Does it include nested groups?")
        if not isinstance(second, change_page.QuestionDelivery):
            self.fail("an answered row must accept a new question")
        self.assertNotEqual(first.question_id, second.question_id)
        pending = (record.read_bytes(), record.stat().st_mtime_ns)
        result = self.answer_question("All groups.", question_id=first.question_id)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("question id", result.stderr)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), pending)
        question = status.slots(self.page, "C1").question
        if not isinstance(question, change_page.OpenQuestion):
            self.fail("the second question must remain open")
        self.assertEqual(question.question_id, second.question_id)
        self.assertEqual(question.text, "Does it include nested groups?")

    def test_a_stale_question_resend_cannot_reopen_an_answered_question(self) -> None:
        path, forms, body = self.browser()
        del body
        status = change_page.DeliveryStatus(self.root)
        self.delivery_done.clear()
        self.assertEqual(self.http_request(path, self.browser_fields(forms, "page-owner/C1", "question", "Which groups?")).status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        record = status.path(self.page, "C1")
        sent = (record.read_bytes(), record.stat().st_mtime_ns)
        retry = self.browser_fields(forms, "page-owner/C1", "retry")
        self.assertEqual(self.http_request(path, retry).status, 400)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), sent)
        self.assertEqual(self.answer_question("All groups.").returncode, 0)
        answered = (record.read_bytes(), record.stat().st_mtime_ns)
        reply = self.http_request(path, retry)
        self.assertEqual(reply.status, 400)
        self.assertEqual(json.loads(reply.body), {"reason": "Check the answer and submit it again."})
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), answered)
        self.assertEqual(len(self.messages), 1)

    def test_a_pending_question_leaves_the_count_and_repeated_saves_change_nothing(self) -> None:
        path, forms, body = self.browser()
        del forms, body
        status = change_page.DeliveryStatus(self.root)
        first = status.ask(self.page, "C1", "Which groups?")
        self.assertIsInstance(first, change_page.QuestionDelivery)
        record = status.path(self.page, "C1")
        pending = (record.read_bytes(), record.stat().st_mtime_ns)
        self.assertIsInstance(status.ask(self.page, "C1", "Which groups?"), change_page.NoDelivery)
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), pending)
        prepared = change_browser.prepare(change_browser.page_at(self.root, path), change_page.DeliveryStatus(self.root))
        self.assertNotIn("page-owner/C1", [item.key for item in prepared.changes if item.waiting])
        self.assertNotIn("C1", [entry.key for entry in prepared.queues["page-owner"].entries])
        content = self.legacy_browser_reply(path).body
        refreshed = BrowserForms()
        refreshed.feed(content)
        self.assertEqual(refreshed.counts["page-owner"], 2)
        self.assertFalse(refreshed.pending["page-owner/C1"])
        self.assertNotIn("C1", [entry.key for entry in next_item.change_queue(self.production).entries])
        self.assert_no_delivery_controls(content)

    def test_a_fresh_question_post_can_retry_a_failed_question(self) -> None:
        path, forms, body = self.browser()
        del body
        fields = self.browser_fields(forms, "page-owner/C1", "question", "Which groups?")
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            self.delivery_done.clear()
            self.assertEqual(self.http_request(path, fields).status, 200)
            self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        refreshed = BrowserForms()
        refreshed.feed(self.legacy_browser_reply(path).body)
        self.assertIn("question", refreshed.outcomes["page-owner/C1"])
        self.messages.clear()
        self.delivery_done.clear()
        fresh = self.browser_fields(refreshed, "page-owner/C1", "question", "Which groups?")
        self.assertEqual(self.http_request(path, fresh).status, 200)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.http_request(path, fresh).status, 400)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Which groups?", self.messages[0][2])

    def test_review_question_checks_the_change_list_before_sending(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.page.review_list.unlink()
        with patch.object(change_page, "send_to_staff") as send:
            change_page.deliver(delivery, status)
        send.assert_not_called()
        self.assertEqual(status.request_attempts, {})

    def test_review_send_blocks_only_its_own_answer(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        question = status.slots(delivery.page, delivery.row).question
        assert isinstance(question, change_page.OpenQuestion)
        started = threading.Event()
        release = threading.Event()

        def send(*_args: str, **_options: str) -> change_page.DeliveryOutcome:
            started.set()
            _ = release.wait(TEST_HANG_GUARD_SECS)
            return change_page.DeliveryUnconfirmed(held=True)

        with patch.object(change_page, "send_to_staff", side_effect=send) as transport, ThreadPoolExecutor(3) as pool:
            job = pool.submit(change_page.deliver, delivery, status)
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                answer = pool.submit(status.answer_question, self.page, "C1", question.question_id, "All groups.")
                other = pool.submit(status.ask, self.page, "C3", "Which title?")
                self.assertIsInstance(other.result(timeout=TEST_HANG_GUARD_SECS), change_page.QuestionDelivery)
                path = question_record.lock_path(delivery.page.review_list, question.question_id)
                with file_lock.exclusive(path, wait=False) as lock:
                    self.assertEqual(lock, file_lock.LockResult.BUSY)
                self.assertFalse(answer.done())
            finally:
                release.set()
            job.result()
            self.assertTrue(answer.result())
            transport.assert_called_once()
            transport.reset_mock()
            change_page.deliver(delivery, status)
            # Only the other question on C3 goes out at startup.
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            transport.assert_called_once()
            self.assertIn("Which title?", cast(str, transport.call_args.args[2]))
        self.assertIsInstance(status.slots(self.page, "C1").question, change_page.AnsweredQuestion)

    def test_review_question_stops_after_the_relay_exhausts_its_tries(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        failed = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("failed", send.RELAY_FAILED, ""))
        count = len(delivery.recipients)
        outcomes = [(failed, send.RELAY_FAILED)] * count
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=outcomes) as transport,
              patch.object(change_page, "alert_delivery_failures", return_value=False) as alert):
            change_page.deliver(delivery, status)
            self.assertFalse(status.has_deferred_studio_notices())
            self.assertIsInstance(status.failed_delivery(delivery.page, delivery.row), change_page.FailedDelivery)
            change_page.recover_deferred_studio_notices(status)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        alert.assert_called_once()
        self.assertEqual(transport.call_count, count)

    def test_an_unconfirmed_review_question_goes_again_until_it_arrives(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_copy_limit=3\ndelivery_timeout=40\ncaller_margin_seconds=15\n")
        stopped = subprocess.TimeoutExpired("send.py", 55)
        unconfirmed = subprocess.CompletedProcess([], 5, "PENDING: no receipt", "")
        sent = subprocess.CompletedProcess([], 0, "SENT: ok", "")
        for case, first_result in (("stopped", stopped), ("unconfirmed", unconfirmed), ("server start", stopped),
                                   ("second press", stopped), ("answered", stopped), ("closed", stopped)):
            with self.subTest(case=case):
                status = change_page.DeliveryStatus(self.root)
                body = urlencode(self.answer(outcome="question", feedback=f"Which groups are {case}?"))
                delivery = change_page.submit(self.page, body, status)
                assert isinstance(delivery, change_page.MessageDelivery)
                self.assertEqual(len(delivery.recipients), 1)
                question = status.slots(delivery.page, delivery.row).question
                assert isinstance(question, change_page.OpenQuestion)
                wire = Mock(side_effect=[first_result, stopped, sent])
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(change_page, "alert_delivery_failures") as alert,
                      patch.object(session_send, "subprocess", Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired))):
                    change_page.deliver(delivery, status)
                    self.assertTrue(change_page.has_unsent_questions(status))
                    if case in ("answered", "closed"):
                        if case == "answered":
                            self.assertTrue(status.answer_question(delivery.page, delivery.row, question.question_id, "All groups."))
                        with patch.object(change_page, "change_accepts_question_answer", return_value=case == "answered"):
                            for _ in range(2):
                                change_page.resend_questions(status)
                        self.assertEqual(wire.call_count, 1)
                        self.assertFalse(change_page.has_unsent_questions(status))
                        continue
                    if case == "server start":
                        status = change_page.DeliveryStatus(self.root)
                        change_page.recover_pending(status)
                    else:
                        if case == "second press":
                            # The question stays open, so a second press makes no second question.
                            with self.assertRaisesRegex(change_page.ChangeHandoffRefused, change_page.WITH_SHOWRUNNER):
                                _ = change_page.submit(self.page, body, status)
                        change_page.resend_questions(status)
                    self.assertEqual(wire.call_count, 2)
                    for _ in range(2):
                        change_page.resend_questions(status)
                self.assertEqual(wire.call_count, 3)
                alert.assert_not_called()
                commands = [cast(list[str], call.args[0]) for call in wire.call_args_list]
                self.assertEqual(commands[1:], commands[:1] * 2)
                self.assertIn("--urgent", commands[0])
                self.assertIn(change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt), commands[0])
                self.assertEqual({cast(float, call.kwargs["timeout"]) for call in wire.call_args_list}, {55})
                self.assertFalse(status.has_deferred_studio_notices())
                self.assertFalse(change_page.has_unsent_questions(status))
                current = status.slots(delivery.page, delivery.row).question
                assert isinstance(current, change_page.OpenQuestion)
                self.assertIsInstance(current.delivery, change_page.NoDelivery)
                self.assertTrue(status.answer_question(delivery.page, delivery.row, question.question_id, "All groups."))

    def test_a_resend_beside_the_first_send_does_not_skip_the_question(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="question", feedback="Which groups?")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        keep = status.keep_unsent_question

        def keep_unsent(kept: change_page.MessageDelivery) -> None:
            keep(kept)
            self.assertNotIn(kept.attempt, status.request_attempts)

        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()),
              patch.object(status, "keep_unsent_question", side_effect=keep_unsent) as kept):
            change_page.deliver(delivery, status)
        kept.assert_called_once()

    def test_review_question_alerts_after_a_refusal_before_transport(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        refused = subprocess.CompletedProcess([], 2, "", "send.py: the roster entry cannot receive messages")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(subprocess, "run", return_value=refused),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            change_page.deliver(delivery, status)
        failures = cast(list[change_page.DeliveryFailure], alert.call_args.args[0])
        self.assertEqual({failure.error for failure in failures}, {"send.py: the roster entry cannot receive messages"})
        self.assertFalse(status.has_deferred_studio_notices())

    def test_a_refused_review_question_and_its_alert_have_the_same_limit(self) -> None:
        _ = write_config_fixture(conf.path("send"), "delivery_timeout=40\ncaller_margin_seconds=15\n")
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        wire = Mock(side_effect=[subprocess.CompletedProcess([], 2, "", "The recipient is offline."), subprocess.TimeoutExpired("send.py", 55)])
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE), redirect_stderr(StringIO()),
              patch.object(session_send, "subprocess", Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired))):
            change_page.deliver(delivery, status)
        self.assertEqual([cast(float, call.kwargs["timeout"]) for call in wire.call_args_list], [55, 55])
        self.assertTrue(change_page.has_unsent_questions(status))

    def test_review_question_does_not_read_retry_settings(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome='question', feedback='Which groups?')), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(conf, "read", side_effect=OSError("Cannot read the retry settings.")),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send):
            change_page.deliver(delivery, status)
        send.assert_called_once()
        self.assertEqual(status.request_attempts, {})

    def test_a_refused_review_question_goes_again_until_the_recipient_has_it(self) -> None:
        for answered in (False, True):
            with self.subTest(answered=answered):
                status = change_page.DeliveryStatus(self.root)
                row = 'C3' if answered else 'C1'
                delivery = change_page.submit(self.page, urlencode(self.answer(
                    row=row, outcome='question', feedback='Which groups?')), status)
                assert isinstance(delivery, change_page.MessageDelivery)
                question = status.slots(delivery.page, row).question
                assert isinstance(question, change_page.OpenQuestion)
                refused = change_page.FinalSendFailure("The recipient is offline.")
                results = [refused, refused, change_page.DeliveryConfirmed()]
                with (patch.object(change_page, "send_to_staff", side_effect=results) as sender,
                      patch.object(change_page, "alert_delivery_failures") as alert, redirect_stderr(StringIO())):
                    change_page.deliver(delivery, status)
                    if answered:
                        self.assertTrue(status.answer_question(delivery.page, row, question.question_id, "All groups."))
                    for _ in range(3):
                        change_page.resend_questions(status)
                keys = [cast(str, call.kwargs["key"]) for call in sender.call_args_list]
                self.assertEqual(keys, [change_page.review_delivery_key(
                    delivery.page.review_list, row, delivery.attempt)] * (1 if answered else 3))
                alert.assert_called_once()
                self.assertFalse(change_page.has_unsent_questions(status))
                self.assertFalse(change_page.review_question_failed(
                    status, delivery.page, row, status.slots(delivery.page, row).question))

    def test_a_restart_sends_a_started_question_again(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        fields = self.answer(outcome='question', feedback='Which groups?')
        delivery = change_page.submit(self.page, urlencode(fields), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, 'send_to_staff', side_effect=SystemExit),
              self.assertRaises(SystemExit)):
            change_page.deliver(delivery, status)
        self.assertEqual(self.messages, [])
        closeout = status.closeout_fields(delivery.page, delivery.row)
        self.assertEqual(closeout.get('question_dispatch'), {'attempt': delivery.attempt, 'state': 'started'})
        pending = status.slots(delivery.page, delivery.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        assert isinstance(pending.delivery, change_page.DeliveryIntent)
        self.assertFalse(status.has_review_save_receipt(delivery.page, delivery.row, pending.delivery))

        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, 'send_to_staff', return_value=change_page.DeliveryConfirmed()) as sender:
            change_page.recover_pending(restarted)
            change_page.recover_pending(restarted)
        sender.assert_called_once()
        self.assertEqual(sender.call_args.kwargs["key"], change_page.review_delivery_key(
            delivery.page.review_list, delivery.row, delivery.attempt))
        self.assertEqual(restarted.slots(delivery.page, delivery.row).question,
                         replace(pending, delivery=change_page.NoDelivery()))

    def test_question_locks_use_shared_state_and_distinct_sources(self) -> None:
        source = self.page.review_list
        path = question_record.lock_path(source, "Q1")
        self.assertNotEqual(path.parent, source.parent)
        self.assertEqual(path.parent, record_store.state_root() / "question-locks")
        self.assertNotEqual(path, question_record.lock_path(source.parent / "other" / source.name, "Q1"))
        self.assertNotEqual(path, question_record.lock_path(source, "Q2"))

    def test_studio_reports_the_write_error_after_a_direct_alert(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="question", feedback="Which groups?")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "studio_review_delivery", return_value=True),
              patch.object(change_page, "send_to_staff", side_effect=[OSError("Refused"), change_page.DeliveryConfirmed()]) as sender,
              patch.object(change_page, "studio_alert_targets", return_value=(duty_alert.Recipient(self.showrunner_id),)),
              patch.object(status, "record_studio_failure_locked", side_effect=OSError("Disk full")),
              redirect_stderr(StringIO()) as errors):
            change_page.deliver(delivery, status)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args.kwargs["purpose"], "alert")
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("Refused", errors.getvalue())
        self.assertIn("alert write failed: Disk full", errors.getvalue())
        self.assertNotIn("alert error", errors.getvalue())

    def test_studio_refusal_alert_precedes_a_failed_result_write(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="question", feedback="Which groups?")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "studio_review_delivery", return_value=True),
              patch.object(change_page, "send_to_staff", side_effect=[OSError("Refused"), None]) as sender,
              patch.object(change_page, "studio_alert_targets", return_value=(duty_alert.Recipient(self.showrunner_id),)),
              patch.object(status, "record_studio_failure_locked", side_effect=OSError("Disk full")),
              patch.object(status, "record_result_locked", side_effect=OSError("Disk full")),
              redirect_stderr(StringIO()) as errors):
            result = change_page.deliver_with_outcome(delivery, status)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args.kwargs["purpose"], "alert")
        self.assertIsInstance(result, change_page.FailedDelivery)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("Refused", errors.getvalue())
        self.assertIn("Disk full", errors.getvalue())

    def test_restart_sends_a_question_to_the_only_showrunner_once(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        _ = status.ask(self.page, "C1", "Which groups?")
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sender,
              redirect_stderr(StringIO()) as errors):
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        sender.assert_called_once()
        self.assertEqual(sender.call_args.args[0], self.showrunner_id)
        self.assertNotIn("purpose", sender.call_args.kwargs)
        self.assertEqual(errors.getvalue(), "")

    def test_review_refusal_survives_a_failed_result_write(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="question", feedback="Which groups?")), status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "send_to_staff", side_effect=[OSError("Refused"), None]) as sender,
              patch.object(status, "record_result_locked", side_effect=OSError("Disk full")),
              redirect_stderr(StringIO()) as errors):
            result = change_page.deliver_with_outcome(delivery, status)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args.kwargs["purpose"], "alert")
        self.assertIsInstance(result, change_page.FailedDelivery)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("Refused", errors.getvalue())
        self.assertIn("Disk full", errors.getvalue())

    def test_a_server_restart_sends_an_unsent_question_once(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        question = status.ask(self.page, "C1", "Which groups?")
        assert isinstance(question, change_page.QuestionDelivery)
        with (patch.object(change_page, "alert_delivery_failures", return_value=False) as alert,
              redirect_stderr(StringIO()) as errors):
            with started_review_server(("127.0.0.1", 0), self.root):
                pass
            change_page.recover_pending(status)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Which groups?", self.messages[0][2])
        alert.assert_not_called()
        self.assertEqual(errors.getvalue(), "")
        saved = status.slots(self.page, "C1").question
        self.assertFalse(change_page.review_question_failed(status, self.page, "C1", saved))

        with self.subTest(recovery="feedback uses the question record"):
            feedback = status.ask(self.page, "C3", "Use a larger title", kind="feedback")
            assert isinstance(feedback, change_page.QuestionDelivery)
            count = len(self.messages)
            self.delivery_done.clear()
            with started_review_server(("127.0.0.1", 0), self.root):
                self.assertTrue(self.delivery_done.is_set())
            recovered = change_page.DeliveryStatus(self.root).slots(self.page, "C3").question
            self.assertIsInstance(recovered, change_page.OpenFeedback)
            self.assertEqual(len(self.messages), count + 1)
            self.assertIn("the user sends feedback to act on", self.messages[-1][2])
            self.assertIn("Feedback id: " + feedback.question_id, self.messages[-1][2])
            self.assertIn("Feedback: Use a larger title", self.messages[-1][2])
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            self.assertEqual(len(self.messages), count + 1)

        key = self.file_user_question("Keep the spacing")
        path, forms, _ = self.browser("questions")
        browser = change_browser.page_at(self.root, path + "?type=questions")
        status = change_page.DeliveryStatus(self.root)
        fields = self.browser_fields(forms, key, "answer", "Keep it")
        delivery, answer = change_browser.submit(browser, urlencode(fields), status)
        self.assertEqual(answer, "Keep it")
        self.assertIsInstance(delivery, change_page.MessageDelivery)
        recovered = change_page.DeliveryStatus(self.root)
        before = len(self.messages)
        change_page.recover_pending(recovered)
        self.assertEqual(len(self.messages), before + 1)
        self.assertIn("Keep the spacing", self.messages[-1][2])
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(len(self.messages), before + 1)

        with self.subTest(answer="save error before another close"):
            key = self.file_user_question("Do not send a failed answer")
            pending_status = change_page.DeliveryStatus(self.root)
            question = next(item for item in change_browser.prepare(browser, pending_status).questions if item.key == key)
            with patch.object(update_registration, "answer", side_effect=OSError("answer disk unavailable")):
                with self.assertRaisesRegex(OSError, "answer disk unavailable"):
                    _ = change_browser.submit_question(question, "answer", "Failed answer", pending_status)
            page = change_page.ReviewPage(question.record.path, self.production, (question.record.path.stem,), "")
            self.assertIsInstance(pending_status.slots(page, page.rows[0]).verdict, change_page.NoDelivery)
            self.assertEqual(pending_status.request_attempts, {})
            update_registration.write_question_record(replace(question.record, status="closed"))
            count = len(self.messages)
            change_page.recover_question_answers(change_page.DeliveryStatus(self.root))
            self.assertEqual(len(self.messages), count)

        with self.subTest(answer="closed with unknown save state"):
            key = self.file_user_question("Keep an uncertain answer private")
            pending_status = change_page.DeliveryStatus(self.root)
            question = next(item for item in change_browser.prepare(browser, pending_status).questions if item.key == key)
            delivery, _ = change_browser.submit_question(question, "answer", "Unconfirmed answer", pending_status)
            path = pending_status.path(delivery.page, delivery.row)
            saved = cast(change_page.StoredDeliverySlots, json.loads(path.read_text()))
            saved_answer = saved.get("user_answer")
            assert saved_answer is not None
            saved_answer["saved"] = False
            _ = path.write_text(json.dumps(saved))
            count = len(self.messages)
            restarted = change_page.DeliveryStatus(self.root)
            with redirect_stderr(StringIO()) as errors:
                change_page.recover_question_answers(restarted)
            self.assertEqual(errors.getvalue(), f"review-links recovery {path.name}: answer save state unknown; not sent\n")
            self.assertEqual(len(self.messages), count)
            self.assertIsInstance(restarted.slots(delivery.page, delivery.row).verdict, change_page.NoDelivery)
            self.assertEqual(restarted.request_attempts, {})

        with self.subTest(answer="deleted question sends nothing"):
            key = self.file_user_question("Delete this question before recovery")
            pending_status = change_page.DeliveryStatus(self.root)
            question = next(item for item in change_browser.prepare(browser, pending_status).questions if item.key == key)
            _ = change_browser.submit_question(question, "answer", "Do not send this", pending_status)
            question.record.path.unlink()
            count = len(self.messages)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            self.assertEqual(len(self.messages), count)

    def test_browser_markup_supplies_waiting_rows_and_navigation_after_saves(self) -> None:
        path, forms, body = self.browser()
        del path
        self.assertEqual(forms.pending, dict.fromkeys(forms.rows, True))
        self.assertEqual(forms.outcomes["page-owner/C1"], ["works", "not works", "validate", "question", "feedback"])
        with self.subTest(button="negative verdict label"):
            self.assertIn('name="outcome" value="not works">Does not work</button>', body)
            self.assertNotIn('>Not works</button>', body)
        self.assertIn('data-next hidden>Skip for now', body)
        self.assertNotIn('data-left', body)
        self.assertIn('<p hidden data-empty></p>', body)
        self.assertIn("empty.hidden=current!==null", body)
        self.assertIn("No questions for this showrunner.", body)
        self.assertIn("No questions to answer.", body)
        self.assertIn("No changes for this showrunner.", body)
        self.assertIn("No changes to review.", body)
        self.assertIn("current===row && (tab==='' || tab===row.dataset.tab) && navigation===position", body)
        self.assertIn("motion.settled().then(()=>{if(row.dataset.pending==='false') form.hidden=true;});", body)
        self.assertIn("go(following?.dataset.key || '')", body)
        self.assertIn("const skip=kind==='questions' && outcome==='skip';", body)
        with self.subTest(refresh="visibility, held content, and position"):
            for rule in ("document.visibilityState!=='visible'", "void refresh();",
                         "createPageRefresh(refreshPage,()=>content.dataset.refreshSeconds,()=>", "pageRefresh.restart()",
                         "document.addEventListener('visibilitychange'", "fetch(location.href,{cache:'no-store'})",
                         "new DOMParser()", "content.replaceWith(fresh)", "fresh.outerHTML===shownPage",
                         "if(!heldPage || activeSaves", "field.value!==''", "document.addEventListener('input'",
                         "details[open]", "field.setSelectionRange(...selection)", "window.scrollTo({left,top,behavior:'instant'})",
                         "row.dataset.key===current?.dataset.key", "ordered.slice(previous+1)"):
                self.assertIn(rule, body)
            # Only the shared script reloads: reloadForNewScript, and reloadWhenHoldEnds after a held reload.
            self.assertEqual(page_frame.REFRESH_SCRIPT.count('location.reload'), 2)
            self.assertEqual(body.count('location.reload'), 2)
            self.assertIn('const newer=reloadForNewScript(page,()=>activeSaves>0);', body)
        with self.subTest(refresh="one automatic load and a replacement load after saving"):
            self.assertIn("activeLoads && !supersede", body)
            self.assertIn("activeLoads=true", body)
            self.assertIn("finally{if(request===newestRequest) activeLoads=false;}", body)
            self.assertIn("heldPage=null;newestRequest++;pageRefresh.refresh(true)", body)
            self.assertIn("if(request!==newestRequest || !current()) return", body)
            self.assertIn("if(!fresh) throw new Error('The page has no review list.')", body)
        with self.subTest(refresh="a visible tab replaces an active load"):
            self.assertIn("async function refreshPage(supersede=false,current=()=>true,pauseForTyping=()=>{})", body)
            self.assertIn("document.addEventListener('visibilitychange',()=>{restart();void refresh(true);})", body)
            self.assertIn("if(hidden()){draw();return;}", body)
        with self.subTest(navigation="one kind and a showrunner menu"):
            self.assertNotIn('role="tablist"', body)
            self.assertIn('data-kind="changes"', body)
            self.assertIn("kind=content.dataset.kind", body)
            self.assertIn('id="review-showrunner" aria-label="Showrunner"', body)
            self.assertIn("runnerMenu.replaceChildren(new Option('All ('", body)
            self.assertIn("tab=place.get('showrunner') || ''", body)
            self.assertIn("tab==='' || r.dataset.tab===tab", body)
            self.assertIn("runnerMenu.value=tab", body)
        with self.subTest(controls="labels and action groups"):
            self.assertIn('<label for="review-showrunner"><span class="staff-name" data-color-text="role.showrunner"'
                          + ' style="color:#a379fd">Showrunner:</span></label>', body)
            self.assertIn('>Comment, question or feedback</label>', body)
            self.assertIn('value="validate">Ask showrunner to check</button>', body)
            self.assertIn('<div class="answer-actions"><button name="outcome" value="works">Works</button>'
                          + '<button name="outcome" value="not works">Does not work</button>'
                          + '<button name="outcome" value="validate">Ask showrunner to check</button>', body)
            self.assertIn('value="feedback">Send feedback</button></div></form>', body)
            self.assertNotIn('secondary-actions', body)
        with self.subTest(navigation="Skip joins the action row"):
            self.assertIn("target?.querySelector('form:not([hidden]) .answer-actions')", body)
            self.assertIn('.navigation:empty{display:none}', body)
            self.assertNotIn('position:sticky', change_browser.PAGE_STYLE)
        with self.subTest(card="title and metadata"):
            card = body.split('<section hidden data-type="changes"', 1)[1].split('</section>', 1)[0]
            proof, metadata = card.split('<dl class="change-details">', 1)
            details = metadata.split('</dl>', 1)[0]
            self.assertIn('<h1>Numbered moves</h1>', proof)
            self.assertIn('<h2>How to check</h2>', proof)
            self.assertLess(proof.index('<h2>How to check</h2>'), proof.index('</form>'))
            self.assertNotIn('<dt>change:</dt>', details)
            self.assertIn('<dt>date:</dt><dd>2026-11-01</dd>', details)
            self.assertIn(f'<dt>commit:</dt><dd>{self.git("rev-parse", "HEAD")}</dd>', details)
            self.assertIn('<dt>kind:</dt><dd>See in action</dd>', details)
            self.assertNotIn('<dt>time:</dt>', details)
            self.assertNotIn('<details', card)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        _ = write_config_fixture(self.temporary / "config/review_links.conf", "page_request_timeout_seconds=5\n")
        for text in ("First question", "Second question", "Third question"):
            _ = self.file_user_question(text, question="Pick one.\n\nChoices:\n1. Compact\n2. Wide")
        _, _, body = self.browser("questions")
        self.assertEqual(body.count(f'data-script-version="{change_browser.SCRIPT_VERSION}"'), 1)
        newer = "(url,options)=>options?.cache==='no-store' ? Promise.resolve({ok:true,text:async()=>NEWER_PAGE}) : undefined"
        newer = newer.replace("NEWER_PAGE", json.dumps(body.replace(change_browser.SCRIPT_VERSION, "newer-script"))
                              .replace("</", "<\\/"))
        second = "[...document.querySelectorAll('section[data-key]')][1].dataset.key"
        placed = f"document.querySelector('section[data-key]:not([hidden])')?.dataset.key==={second}"
        # The card switch fades out the old card first, so the probe waits until the second card shows.
        place = (f"location.hash=new URLSearchParams({{showrunner:'',row:{second}}});"
                 + f"check(await until(()=>{placed}),'the second card shows');scrollTo({{top:120,behavior:'instant'}});")
        field = "document.querySelector('section[data-key]:not([hidden]) textarea')"
        with self.subTest(hold="a visible draft"):
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, start=f"type({field},'typed words');",
                end=f"type({field},'');"), [[]])
        with self.subTest(hold="none, for a draft on a card that is not shown"):
            # The page keeps its own data refresh for this draft, but the draft does not hold a reload.
            first = "document.querySelector('section[data-key]').querySelector('textarea')"
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, holds=False,
                start=f"check({first}.closest('section').hidden,'the draft card is not shown');type({first},'typed words');"),
                [[]])
        with self.subTest(hold="a selection that a hidden element ends"):
            # The selection holds while it shows. When its element hides, the page reloads with no refresh call.
            selected = ("const shown=document.querySelector('section[data-key]:not([hidden])');"
                        + "const words=[...shown.querySelectorAll('*')].find(node=>node instanceof HTMLElement && !node.children.length"
                        + " && node.textContent.trim() && node.getClientRects().length && !node.closest('form'));"
                        + "getSelection().selectAllChildren(words);check(!getSelection().isCollapsed,'the probe selects text');")
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=placed, start=selected,
                end="words.hidden=true;check(getSelection().getRangeAt(0).getClientRects().length===0,"
                    + "'the selection does not show');"), [[]])
        with self.subTest(hold="a Skip save that never answers"):
            shown = "document.querySelector('section[data-key]:not([hidden])')?.dataset.key"
            third = "[...document.querySelectorAll('section[data-key]')][2].dataset.key"
            save = ("const form=document.querySelector('section[data-key]:not([hidden]) form');"
                    + "form.requestSubmit(form.querySelector('[value=\"skip\"]'));"
                    + f"check(await until(()=>{shown}==={third}),'Skip opens the next question');"
                    + f"sessionStorage.setItem('reload-skip-place',{third});")
            skip_place = f"{shown}===(sessionStorage.getItem('reload-skip-place') || {second})"
            self.assertEqual(newer_script_reload_results(
                body, newer=newer, place=place, placed=skip_place, start=save, saves=True), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_skip_save_and_empty_states_in_the_browser(self) -> None:
        settings = self.temporary / "config/review_links.conf"
        _ = write_config_fixture(settings, "card_fade_out_ms=25\ncard_fade_in_ms=35\n")
        for text in ("First question", "Second question"):
            _ = self.file_user_question(text, question="Pick one.\n\nChoices:\n1. Compact\n2. Wide")
        other = self.temporary / "change-review - all.md"
        document = self.temporary / "all.md"
        _ = document.write_text(f"# All\n- **Change review:** `{other}`\n")
        owner = fixture_member("showrunner", name="all", doc=staff.LiveDoc(local_machine(), document))
        _ = change_review.append_rows(other, pictured_changes([change_review.Visible("Another production", "Read", "Proof")]),
                                      date(2026, 11, 2), "", self.production, producers=[owner.id], record=staff.snapshot())
        status = change_page.DeliveryStatus(self.root)
        feedback = status.ask(self.page, "C3", "Make the proof clearer.", kind="feedback")
        assert isinstance(feedback, change_page.QuestionDelivery)
        self.assertTrue(status.answer_question(self.page, "C3", feedback.question_id, "The proof has three steps."))
        urgency.pin(next_item.change_queue(self.production).name, "C3")
        probe = r'''
<script>
(async()=>{
 const failures=[], check=(value,label)=>{if(!value) failures.push(label);};
 const realFetch=window.fetch;
 const mode=new URLSearchParams(location.search).get('scheme');document.documentElement.style.colorScheme=mode;
 try{
  const navigate=(runner='page-owner')=>{
   history.replaceState(null,'','#'+new URLSearchParams({showrunner:runner}));show();
  };
  const stubSave=outcome=>{
   let sent;
   window.fetch=async(url,request)=>{
    if(request.method!=='POST') return {headers:new Headers(),ok:false};
    if(String(url).endsWith('/confirm')) return Response.json({});
    sent=new URLSearchParams(request.body);return Response.json({answer:outcome});
   };
   return ()=>sent;
  };
  check(tab==='','the page starts with All');
  check(!content.querySelector('[role=tab]'),'the page has no type tabs');
  if(kind==='questions'){
   navigate('');
   check(waiting().length===2 && rows.length===2,'the page holds only the waiting questions');
   const question=current;
   check(!question.querySelector('.kind') && question.firstElementChild.tagName==='H1','question title replaces the Question label');
   check(question.querySelector('.change-details').textContent.includes('source:page-owner · builder-unit'),'question keeps the asker');
   check(!question.textContent.includes('Asked by'),'the question has no Asked by line');
   const form=question.querySelector('form'),box=form.querySelector('textarea');
   check(form.querySelector('label[for="'+box.id+'"]').textContent==='Your answer','the box label is Your answer');
   check(form.querySelector('.answer-help').textContent.startsWith('A choice fills this.'),'the box has its help line');
   check(getComputedStyle(question.querySelector('h1')).fontSize==='20px','card title size');
   const buttons=[...form.querySelectorAll('button[name=outcome]')];
   check(buttons.map(button=>button.textContent).join(',')==='Answer,Followup,Skip','the three question buttons');
   check(new Set(buttons.map(button=>Math.round(button.getBoundingClientRect().top))).size===1,'the three buttons share one row');
   check(buttons[0].disabled && buttons[1].disabled && !buttons[2].disabled,'Answer and Followup wait for text');
   check(getComputedStyle(buttons[0]).opacity<getComputedStyle(buttons[2]).opacity,'a disabled button looks disabled');
   check(next.hidden,'a question shows its own Skip, not Skip for now');
   const radios=[...form.querySelectorAll('input[type=radio][name=choice]')];
   check(radios.length===2,'the choices are a list of radio items');
   radios[0].click();
   check(box.value==='Compact' && !buttons[0].disabled,'a choice fills the box and enables Answer');
   box.value='Use compact';box.dispatchEvent(new Event('input',{bubbles:true}));
   check(!buttons[0].disabled && !buttons[1].disabled,'text enables Answer and Followup');
   const sent=stubSave('answer');
   await save(question,form,'answer');
   check(sent().get('outcome')==='answer' && sent().get('feedback')==='Use compact' && !sent().has('choice'),'the answer sends the shared field');
   check(current!==question && question.dataset.pending==='false' && form.hidden,'the answer advances after saving');
   check(saveNotice.hidden && !saveNotice.textContent && !question.querySelector('[data-save-state]').textContent,
    'Answer saves without action status.');
   for(const outcome of ['followup','skip']){
    for(const row of rows){row.dataset.pending='true';row.querySelector('form').hidden=false;}
    navigate('');const row=current,rowForm=row.querySelector('form');
    rowForm.querySelector('textarea').value=outcome==='skip' ? '' : 'Which file?';
    const posted=stubSave('');
    await save(row,rowForm,outcome);
    check(posted().get('outcome')===outcome,outcome+' sends its outcome');
    check(current!==row,outcome+' advances to the next question.');
    if(outcome==='skip'){
     check(row.dataset.pending==='true' && waiting().at(-1)===row,'Skip moves the question to the end.');
     check(!saveNotice.hidden && saveNotice.textContent==='Skipped.','Skip confirms the move.');
    }else{
     check(row.dataset.pending==='false' && saveNotice.hidden && !saveNotice.textContent,
      'Followup advances without action status.');
    }
   }
   for(const row of rows) row.dataset.pending='false';
   navigate('');check(!empty.hidden && empty.textContent==='No questions to answer.','questions empty page');
   check(next.hidden,'an empty page hides skip');
  } else {
   navigate('');
   check(tab==='' && runnerMenu.options[0].value==='','All is the first menu option and the default filter');
   check(runnerMenu.options[0].textContent==='All (4)' && waiting().length===4,'All counts every waiting change');
   check(waiting().map(row=>row.dataset.tab).join(',')==='all,page-owner,page-owner,page-owner','All follows the root name order');
   check([...runnerMenu.options].slice(1).map(option=>option.value).join(',')==='all,page-owner,demo','the menu keeps the showrunner order');
   check(rows.every(row=>row.dataset.type==='changes'),'the page holds only changes');
   check(current.dataset.key==='all/C1','All starts with its first ordered change');
   navigate('page-owner');
   check(current.dataset.key==='page-owner/C3','the tab starts with its pinned change');
   check(waiting().map(row=>row.dataset.key).join(',')==='page-owner/C3,page-owner/C1,page-owner/C2','the tab receives the /next order');
   next.click();check(current.dataset.key==='page-owner/C1','Skip follows the selected tab order');
   navigate('');check(current.dataset.key==='all/C1','All retains its own order');
   navigate('all');
   check(tab==='all' && runnerMenu.value==='all' && waiting().length===1 && current.dataset.tab==='all','the showrunner named all has a separate filter');
   runnerMenu.focus();
   const focusUpdate=content.cloneNode(true);focusUpdate.dataset.focusUpdate='menu';heldPage=focusUpdate;applyHeldPage();
   check(document.activeElement.id==='review-showrunner','refresh retains focus on the showrunner menu');
   check(tab==='all' && runnerMenu.value==='all' && waiting().length===1,'refresh retains the showrunner named all');
   current=null;tab='';show();
   check(tab==='all' && waiting().length===1,'a page load retains the showrunner named all');
   runnerMenu.value='demo';runnerMenu.dispatchEvent(new Event('change'));
   check(tab==='demo' && current===null,'the menu selects an empty showrunner');
   check(!empty.hidden && empty.textContent==='No changes for this showrunner.','changes empty group');
   check(next.hidden,'empty group hides skip');
   const refreshed=content.cloneNode(true);refreshed.dataset.testUpdate='new';heldPage=refreshed;applyHeldPage();
   check(tab==='demo' && runnerMenu.value==='demo','an automatic update retains the filter');
   current=null;tab='';show();
   check(tab==='demo','a page load reads the filter from the URL');
   navigate();
   for(const key of ['page-owner/C1','page-owner/C3']){
    go(key);await motion.settled();const actions=[...current.querySelectorAll('button[name=outcome]')];
    check(current.dataset.key!== 'page-owner/C3' || current.textContent.includes('Showrunner: The proof has three steps.'),'the feedback note appears above the actions');
    check(getComputedStyle(next.parentElement).position==='static','Skip uses the normal flow');
    check(next.parentElement===actions[0].parentElement && actions.every(button=>button.compareDocumentPosition(next)&Node.DOCUMENT_POSITION_FOLLOWING),'Skip ends the action row');
    check(current.querySelector('.change-details').getBoundingClientRect().top>=next.getBoundingClientRect().bottom,'the details follow the buttons');
    for(const button of actions){
     button.scrollIntoView({block:'center'});const rect=button.getBoundingClientRect();
     check([[rect.left+2,rect.top+2],[rect.right-2,rect.bottom-2]].every(([x,y])=>button.contains(document.elementFromPoint(x,y))),'the full '+button.textContent+' button is visible on '+key);
    }
   }
   await realFetch('/measurements',{method:'POST',body:JSON.stringify({mode,width:innerWidth,actionViews:['initial','feedback note']})});
   window.scrollTo(0,0);navigate();
   const first=current, pending=waiting().length;
   next.click();
   check(current!==first && waiting().length===pending && first.dataset.pending==='true','skip keeps the change open');
   for(const row of rows) row.dataset.pending=String(row===first);
   go(first.dataset.key);check(next.hidden,'one waiting change hides skip');
   first.dataset.pending='false';
   const other=rows.find(r=>r.dataset.tab===tab && r!==first);other.dataset.pending='true';show();
   check(!next.hidden,'a saved card can skip to another waiting change');
   for(const [outcome,comment] of [['works',''],['works','Clear numbers'],['not works','Still small'],
     ['validate','Check the number'],['question','Which number?'],['feedback','Use larger numbers']]){
    for(const row of rows){row.dataset.pending='true';const form=row.querySelector('form');if(form) form.hidden=false;}
    navigate();check(current!==null,'the card exists before '+outcome+' with filter '+tab);
    const row=current,form=row.querySelector('form'),box=form.querySelector('textarea');
    box.value=comment;box.dispatchEvent(new Event('input',{bubbles:true}));
    for(const action of form.querySelectorAll('button[value="question"],button[value="feedback"]'))
     check(action.disabled===!comment,'Question and feedback require words.');
    const sent=stubSave(outcome);
    await save(row,form,outcome);
    check(sent().get('outcome')===outcome && sent().get('feedback')===comment,outcome+' sends the shared field');
    check(current!==row && row.dataset.pending==='false' && form.hidden,outcome+' advances after saving');
    check(saveNotice.hidden && !saveNotice.textContent && !row.querySelector('[data-save-state]').textContent,
     outcome+' saves without action status.');
    next.click();
   }
   for(const row of rows){row.dataset.pending='true';const form=row.querySelector('form');if(form) form.hidden=false;}
   navigate();const row=current,form=row.querySelector('form'),field=form.querySelector('textarea');
   field.value='Keep <these> words';
   let answer;
   window.fetch=url=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) :
    new Promise(resolve=>{answer=resolve;});
   const saving=save(row,form,'not works');
   check(current!==row && row.dataset.pending==='false','Does not work shows the next change before the server answers');
   check(saveNotice.hidden && !saveNotice.textContent,'The pending review shows no action status.');
   const shown=current;
   answer(Response.json({reason:'Fixture save failed.'},{status:400}));await saving;
   check(current===shown,'a failed save does not move the shown change');
   check(row.dataset.pending==='true' && !form.hidden,'a failed save puts the change back in the list');
   check(field.value==='Keep <these> words','failed save keeps the text');
   check(row.querySelector('[data-save-state]').textContent==='Fixture save failed.','failed save shows the reason');
   check(row.dataset.shown && [row.querySelector('h1').textContent, row.querySelector('.change-details dd')?.textContent].includes(row.dataset.shown),'the notice uses the item number or title the card shows');
   check(saveNotice.textContent===row.dataset.shown+'. Fixture save failed. Open it','the notice names the change that was not saved');
   saveNotice.querySelector('button').click();
   check(current===row && saveNotice.hidden,'Open it shows the change again');
   for(const row of rows) row.dataset.pending='false';
   navigate('');check(!empty.hidden && empty.textContent==='No changes to review.','changes empty page');
   first.dataset.pending='true';go(first.dataset.key);
   check(parseFloat(getComputedStyle(first.querySelector('h2')).fontSize)<20,'section labels are smaller than the title');
   check(!first.querySelector('details') && !!first.querySelector('.change-details dt'),'the details are always shown');
  }
 }catch(error){failures.push(String(error)+'\n'+(error.stack || ''));}
 await realFetch('/results'+location.search,{method:'POST',body:JSON.stringify(failures)});
 parent.postMessage('finished',location.origin);
})();
</script>'''
        cases = (("changes", "light"), ("changes", "dark"), ("questions", "light"))
        pages = {kind: self.browser(kind)[2].replace('</body>', probe + '</body>').encode()
                 for kind in ("changes", "questions")}
        urls = [f"/case?scheme={mode}&kind={kind}" for kind, mode in cases]
        page = f"""<!doctype html><meta charset="utf-8">
        <style>body{{margin:0}}iframe{{display:block;border:0;width:390px;height:1200px}}</style>
        <iframe title="Review probe"></iframe><img src="/probe-complete" alt="" hidden>
        <script>
        const urls={json.dumps(urls)}, frame=document.querySelector('iframe');
        let next=0;
        const load=()=>{{if(next<urls.length)frame.src=urls[next++];}};
        addEventListener('message', event=>{{
          if(event.origin===location.origin && event.source===frame.contentWindow && event.data==='finished')load();
        }});
        load();
        </script>""".encode()
        results: dict[tuple[str, str], list[list[str]]] = {}
        probe_complete = threading.Event()

        class BrowserProbe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                address = urlsplit(self.path)
                if address.path == "/probe-complete":
                    if not probe_complete.wait(20):
                        self.send_error(504, "The browser checks did not complete.")
                        return
                    self.send_response(204)
                    self.end_headers()
                    return
                if address.path == "/":
                    body = page
                elif address.path == "/case":
                    body = pages[parse_qs(address.query)["kind"][0]]
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/measurements":
                    print("Review tab measurements:", payload.decode())
                else:
                    query = parse_qs(urlsplit(self.path).query)
                    case = (query["kind"][0], query["scheme"][0])
                    results.setdefault(case, []).append(cast(list[str], json.loads(payload)))
                    if all(case in results for case in cases):
                        probe_complete.set()
                self.send_response(204)
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), BrowserProbe) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                # A clean tab of the shared Firefox stays open until the last case posts its results.
                try:
                    firefox_until_complete(f"http://127.0.0.1:{server.server_port}/", probe_complete,
                                           window_size=(390, 1200), timeout=45)
                except AssertionError as error:
                    missing = [case for case in cases if case not in results]
                    error.add_note(f"Firefox did not report these Review cases: {missing}")
                    raise
                for kind, mode in cases:
                    with self.subTest(kind=kind, mode=mode):
                        self.assertEqual(results.get((kind, mode)), [[]],
                                         "The browser must complete every check without a failure.")
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_undo_puts_an_early_answer_back_in_the_list(self) -> None:
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const realFetch=window.fetch.bind(window),host=window.top.document,posts=[];
 const until=async(test,label)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>setTimeout(resolve,20));
  }
 };
 window.fetch=async(url,request={})=>{
  if(String(url).endsWith('/undo')) return Response.json({outcome:'undone'});
  if(request.method!=='POST') return new Promise(()=>{});
  const held=new Headers(request.headers).get('X-Undo-Hold');
  posts.push([new URLSearchParams(request.body).get('outcome'),held]);
  if(held==='1') return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  return Response.json({answer:''});
 };
 try{
  if(!current) show();
  const row=current,form=row.querySelector('form'),field=form.querySelector('textarea');
  field.value='Keep these words.';
  const saving=save(row,form,'not works');
  check(current!==row && row.dataset.pending==='false','Does not work shows the next change during the hold.');
  await until(()=>host.querySelector('[data-send-undo] button'),'The Undo toast did not show.');
  check(host.querySelector('[data-send-undo] span').textContent==='Sent to page-owner and builder-unit.',
   'The toast names both receivers.');
  host.querySelector('[data-send-undo] button').click();
  await saving;
  check(row.dataset.pending==='true' && !form.hidden && field.value==='Keep these words.',
   'After Undo the change is back in the list with its words.');
  check(saveNotice.textContent==='Undone: '+row.dataset.shown+'. It is back in the list. Open it',
   'The notice says that the undone change is back in the list.');
  const open=saveNotice.querySelector('button');
  check(open?.textContent==='Open it','The notice has an Open it button.');
  open?.click();
  check(current===row,'Open it shows the change again.');
  check(JSON.stringify(posts)===JSON.stringify([['not works','1']]),'The verdict creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''
        page = self.browser("changes")[2].replace('</body>', probe + '</body>')
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_actions_advance_before_the_reply_and_restore_the_draft_on_failure(self) -> None:
        _ = self.file_user_question("Pick a size")
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window);
 try{
  const actions=kind==='questions' ? ['answer','followup'] : ['question','feedback','validate'];
  for(const action of actions){
   const row=current,form=row.querySelector('form'),field=form.elements.feedback;
   field.value='Keep my words.';
   let reply;
   window.fetch=url=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) :
    new Promise(resolve=>{reply=resolve;});
   const saving=save(row,form,action);
   if(current===row || waiting().includes(row)) failures.push(action+' did not advance at once.');
   await motion.settled();
   if(!row.querySelector('[data-save-state]').hidden || !row.querySelector('[data-save-wait]').hidden) failures.push(action+' shows a status for a stored save.');
   reply(Response.json({reason:'Try again.'},{status:400}));
   await saving;
   if(current!==row) saveNotice.querySelector('button').click();
   await motion.settled();
   if(current!==row || row.hidden || form.hidden || !waiting().includes(row) ||
      field.value!=='Keep my words.' || row.querySelector('[data-save-state]').textContent!=='Try again.')
    failures.push(action+' did not restore the card, words and reason.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        kinds: tuple[change_page.ReviewKind, ...] = ("changes", "questions")
        for kind in kinds:
            with self.subTest(kind=kind):
                markup = self.browser(kind)[2].replace('</body>', probe+'</body>')
                self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_answer_stays_in_view_until_the_reply_when_the_browser_cannot_store_it(self) -> None:
        _ = self.file_user_question("Pick a size")
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window);
 Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};
 try{
  const row=current,form=row.querySelector('form'),field=form.elements.feedback,action=kind==='questions' ? 'answer' : 'feedback';
  field.value='Keep my words.';
  let reply;
  window.fetch=url=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) :
   new Promise(resolve=>{reply=resolve;});
  const saving=save(row,form,action);
  await motion.settled();
  const open=()=>!field.readOnly && [...form.querySelectorAll('button[name=outcome]')].some(button=>!button.disabled);
  if(current!==row || form.hidden || field.value!=='Keep my words.') failures.push('The words left before the reply.');
  if(!field.readOnly || open() || [...form.querySelectorAll('button[name=outcome]')].some(button=>!button.disabled))
   failures.push('The answer can change before the reply.');
  const state=row.querySelector('[data-save-state]');
  const wait=row.querySelector('[data-save-wait]');
  const closed=()=>state.hidden && !wait.hidden && wait.textContent==='Sending your words. Keep this page open.';
  if(!closed()) failures.push('The closed box gives no reason.');
  if(!(field.compareDocumentPosition(wait)&Node.DOCUMENT_POSITION_FOLLOWING) || wait.nextElementSibling!==form.querySelector('.answer-actions,.question-actions'))
   failures.push('The save state is not between the box and its buttons.');
  const opacity=button=>Number(getComputedStyle(button).opacity);
  if([...form.querySelectorAll('button[name=outcome]')].some(button=>opacity(button)>=1)) failures.push('A button that is off looks active.');
  if(next.disabled || opacity(next)!==1) failures.push('Skip for now looks off.');
  reply(Response.json({reason:'The server refused it.'},{status:409}));
  await saving;
  if(!wait.hidden || state.hidden || state.textContent!=='The server refused it.') failures.push('The refusal did not replace the reason.');
  if(current!==row || form.hidden || field.value!=='Keep my words.' || !open()) failures.push('The refusal did not open the box again.');
  const again=save(row,form,action);
  await motion.settled();
  if(!closed()) failures.push('The second wait gives no reason.');
  reply(Response.json({answer:''}));
  await again;
  if(!wait.hidden || wait.textContent || !state.hidden) failures.push('The reason stays after the reply.');
  if(current===row || waiting().includes(row)) failures.push('The answer did not advance after the reply.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        kinds: tuple[change_page.ReviewKind, ...] = ("changes", "questions")
        for kind in kinds:
            with self.subTest(kind=kind):
                markup = self.browser(kind)[2].replace('</body>', probe+'</body>')
                self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_undo_of_an_unstored_save_shows_only_the_undone_line(self) -> None:
        _ = self.file_user_question("Pick a size")
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),respond=window.fetch,failures=[];
 Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};
 let release;
 window.fetch=(url,options)=>String(url).endsWith('/undo') ?
  new Promise(resolve=>{release=()=>resolve(respond(url,options));}) : respond(url,options);
 try{
  const row=current,form=row.querySelector('form');
  const state=row.querySelector('[data-save-state]'),wait=row.querySelector('[data-save-wait]');
  form.elements.feedback.value='Keep my words.';
  const saving=save(row,form,kind==='questions' ? 'answer' : 'feedback');
  const button=()=>top.document.querySelector('[data-send-undo] button');
  await until(button,'Undo did not appear.');
  if(wait.hidden || wait.textContent!=='Sending your words. Keep this page open.') failures.push('The wait shows no save line.');
  button().click();
  const undone=()=>wait.hidden && !wait.textContent && !state.hidden && state.textContent==='Undone. Edit and send again.';
  if(!release || !undone()) failures.push('Only the Undone line must show before the Undo reply.');
  release();await saving;
  if(!undone() || current!==row || form.elements.feedback.value!=='Keep my words.')
   failures.push('Only the Undone line must show after the Undo reply.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        kinds: tuple[change_page.ReviewKind, ...] = ("changes", "questions")
        for kind in kinds:
            with self.subTest(kind=kind):
                markup = self.browser(kind)[2].replace('</body>', probe+'</body>')
                self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_answer_without_a_reply_waits_under_the_outage_page(self) -> None:
        probe = "<script>" + outage_view_script() + r"""
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window);
 const until=async(ready,reason)=>{
  for(const end=performance.now()+8000;!ready();await new Promise(resolve=>setTimeout(resolve,10)))
   if(performance.now()>end) throw new Error(reason);
 };
 Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};
 try{
  const row=current,form=row.querySelector('form'),field=form.elements.feedback,sent=[];
  const buttons=()=>[...form.querySelectorAll('button[name=outcome]')];
  field.value='Keep my words.';
  let reply;
  window.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   sent.push(new Headers(options.headers).get('X-Undo-Request'));
   return consoleDown ? Promise.reject(new TypeError('The connection broke.')) : new Promise(resolve=>{reply=resolve;});
  };
  const saving=save(row,form,'feedback');
  await until(shownPress,'The outage page does not name the press.');
  if(!/^Send feedback on “.+”, with your words, at \d\d:\d\d \+07\.\s+This browser keeps it and sends it when the console is back\.$/.test(shownPress()))
   failures.push(shownPress());
  const waits=()=>current===row && !form.hidden && field.readOnly && field.value==='Keep my words.' && buttons().every(button=>button.disabled);
  if(!waits()) failures.push('The box does not wait with its words.');
  consoleDown=false;
  await until(()=>reply && !document.getElementById('console-down').open,'The page did not send the answer again.');
  if(!waits()) failures.push('The box does not wait for the reply.');
  if(!sent[0] || new Set(sent).size!==1) failures.push('A repeat has a different request number.');
  reply(Response.json({reason:'The server refused it.'},{status:409}));
  await saving;
  if(current!==row || form.hidden || field.readOnly || field.value!=='Keep my words.' || buttons().every(button=>button.disabled))
   failures.push('The box did not open again with the same words.');
  if(saveOutbox.lastPress()) failures.push('A press with a reply is still the last press.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = self.browser("changes")[2].replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_retry_hides_the_source_failure_until_the_read_fails(self) -> None:
        markup = self.browser()[2].replace(
            '<div data-showrunner-filter>', '<p role="status">Source unavailable. '
            + '<button type="button" data-retry-review-read>Retry</button></p><div data-showrunner-filter>')
        self.assertEqual(source_retry_results(markup), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_undo_offers_the_card_before_the_reply(self) -> None:
        _ = self.file_user_question("First question")
        _ = self.file_user_question("Second question")
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),respond=window.fetch,failures=[];
 let release;
 window.fetch=(url,options)=>String(url).endsWith('/undo') ?
  new Promise(resolve=>{release=()=>resolve(respond(url,options));}) : respond(url,options);
 try{
  for(const action of kind==='questions' ? ['answer','followup'] : ['feedback']){
   const row=current,form=row.querySelector('form');
   form.elements.feedback.value='Keep my words.';
   const saving=save(row,form,action),next=current;
   const button=()=>top.document.querySelector('[data-send-undo] button');
   await until(button,'Undo did not appear.');
   button().click();
   const open=saveNotice.querySelector('button');
   if(!release || !next || next===row || next!==current || !waiting().includes(row) || open?.textContent!=='Open it')
    failures.push(action+' must offer Open it before the Undo reply.');
   open?.click();
   if(current!==row || form.hidden || form.elements.feedback.value!=='Keep my words.')
    failures.push(action+' must restore the draft.');
   const field=form.elements.feedback,submit=form.querySelector('[value="'+action+'"]');
   field.value='My edited words.';
   field.dispatchEvent(new Event('input',{bubbles:true}));
   if(!submit.disabled) failures.push(action+' must stay disabled until Undo finishes.');
   release();await saving;await motion.settled();
   if(submit.disabled || field.value!=='My edited words.') failures.push(action+' must allow the edited draft after Undo.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        kinds: tuple[change_page.ReviewKind, ...] = ("changes", "questions")
        for kind in kinds:
            with self.subTest(kind=kind):
                markup = self.browser(kind)[2].replace('</body>', probe+'</body>')
                self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_browser_undo_restores_the_skipped_question(self) -> None:
        _ = self.file_user_question("Pick the first choice")
        _ = self.file_user_question("Pick the second choice")
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until,undo}=fixtureUndo(),respond=window.fetch;
 let release;
 window.fetch=(url,options)=>String(url).endsWith('/undo') ?
  new Promise(resolve=>{release=()=>resolve(respond(url,options));}) : respond(url,options);
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  const row=current,form=row.querySelector('form'),words=form.querySelector('textarea');
  const order=()=>waiting().map(item=>item.dataset.key).join(',');
  const previous=order(),place=location.hash;
  words.value='Keep this answer.';
  form.querySelector('[value="skip"]').click();
  check(current!==row && !waiting().includes(row),'Skip advances at once.');
  const done=undo();
  await until(()=>release,'Undo did not start.');
  check(current===row && waiting().includes(row) && !form.hidden,'Undo restores the question before the reply.');
  release();await done;
  await until(()=>current===row && !row.hidden && !form.hidden,'Undo did not restore the open question.');
  check(location.hash===place && order()===previous,'Undo restores the question order and location.');
  check(words.value==='Keep this answer.','Undo keeps the draft.');
  check(posts.length===1 && posts[0].get('outcome')==='skip','Skip creates one hold.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        markup = self.browser("questions")[2].replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_late_undo_shows_the_skip_result(self) -> None:
        _ = self.file_user_question("Pick a size")
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),respond=window.fetch,failures=[];
 const row=current,form=row.querySelector('form');
 window.fetch=async(url,options)=>{
  if(String(url).endsWith('/undo')) return Response.json({outcome:'already sent'},{status:409});
  if(String(url).startsWith('/send-hold/')) return Response.json({answer:''},{headers:{'X-Send-Hold-Outcome':'result'}});
  return respond(url,options);
 };
 try{
  form.elements.feedback.value='Keep the draft.';
  const saving=save(row,form,'skip');
  const button=()=>top.document.querySelector('[data-send-undo] button');
  await until(button,'Missing Undo.');
  button().click();
  await saving;
  if(current!==row || form.hidden || row.querySelector('[data-save-state]').textContent ||
     saveNotice.hidden || saveNotice.textContent!=='Skipped.' || form.elements.feedback.value!=='Keep the draft.')
   failures.push('A successful Skip must replace the rejected Undo and keep the draft.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = self.browser("questions")[2].replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_browser_skip_restores_the_last_question(self) -> None:
        _ = self.file_user_question("The last question")
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),row=current,form=row.querySelector('form');
 let reply,release;
 const response=new Promise(resolve=>{release=resolve;});
 window.fetch=async(url,options={})=>{
  if(options.method!=='POST') return realFetch(url,options);
  if(String(url).endsWith('/confirm')) return Response.json({});
  reply=new URLSearchParams(options.body);
  return response;
 };
 const skipping=save(row,form,'skip');
 if(current!==null || waiting().length) failures.push('Skip hides the last question while it saves.');
 release(Response.json({answer:''}));
 await skipping;
 if(reply.get('outcome')!=='skip' || waiting().at(-1)!==row || current!==row || row.hidden || form.hidden)
  failures.push('Skip restores the last question and its form in the local queue.');
 if(saveNotice.hidden || saveNotice.textContent!=='Skipped.') failures.push('Skip shows its notice.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        self.assertEqual(firefox_probe_results(self.browser("questions")[2].replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_browser_undo_skip_names_the_question_after_navigation(self) -> None:
        for title in ("First question", "Second question", "Third question"):
            _ = self.file_user_question(title)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,undo}=fixtureUndo(),failures=[];
 try{
  const [row,next,last]=waiting(),heading=row.querySelector('h1').textContent;
  const skipping=save(row,row.querySelector('form'),'skip');
  if(current!==next) failures.push('Skip advances to the next question.');
  go(last.dataset.key);
  await undo();await skipping;
  if(current!==last || saveNotice.textContent!=='Undone: '+heading+'. It is back in the list. Open it')
   failures.push('Undo names the question and keeps the current question.');
  saveNotice.querySelector('button')?.click();
  if(current!==row) failures.push('Open it returns to the restored question.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(self.browser("questions")[2].replace('</body>', probe+'</body>').encode()), [[]])

    def test_submit_writes_through_verdict_and_a_fresh_get_reads_the_saved_record(self) -> None:
        reply = self.request(self.page_path, self.answer())
        self.assertEqual((reply.status, reply.location), (303, self.page_path))
        rows = {row["#"]: row for row in change_review.review_rows(self.review_list)}
        self.assertEqual(rows["C1"]["Verdict"], "works")
        self.assertEqual([row["#"] for row in change_review.pending(self.review_list)], ["C2", "C3"])
        reloaded = self.request(self.page_path, {})
        self.assertEqual(reloaded.status, 200)
        self.assertIn("verdict:</dt><dd>works", reloaded.body)
        self.assertNotIn('<p role="status">', reloaded.body)
        self.assertIn("Each group starts at 1", reloaded.body)
        self.assertIn("Read only", reloaded.body)
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        self.assertIn("C1 landed", self.messages[0][2])
        folder = self.root / self.page_path.split("/")[1]
        self.assertNotIn("works", (folder / change_page.MANIFEST).read_text())
        self.assertNotIn("Saved:", (folder / change_page.PAGE_NAME).read_text())
        self.assertEqual(self.request(self.page_path.rsplit("/", 1)[0] + "/" + change_page.MANIFEST, {}).status, 404)

    def test_only_the_rows_shown_on_this_page_can_be_answered(self) -> None:
        before = self.review_list.read_bytes()
        for row in ("C2", "C999", "../C1"):
            with self.subTest(row=row):
                self.assertEqual(self.request(self.page_path, self.answer(row)).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_validate_yourself_keeps_the_verdict_unset_and_leaves_the_next_order(self) -> None:
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        proposal = feature_log.state_dir() / "proposals/page-owner/C1.json"
        before_proposal = proposal.read_bytes()
        initial = self.request(self.page_path, {}).body
        self.assertEqual(initial.count('value="validate">Ask showrunner to check'), len(self.page.rows))
        words = "Please check this yourself"
        reply = self.request(self.page_path, self.answer(outcome="validate", feedback=words))
        self.assertEqual((reply.status, reply.location), (303, self.page_path))
        self.assertFalse(change_page.answer_row(self.page, "C1").get("Verdict"))
        self.assertEqual(proposal.read_bytes(), before_proposal)
        self.assertCountEqual([row["#"] for row in change_review.pending(self.review_list)], ["C1", "C2", "C3"])
        queue = next_item.change_queue(self.production)
        self.assertEqual([entry.key for entry in urgency.queue_order(queue.entries, queue.name)], ["C2", "C3"])
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        self.assertIn("Change review: the user asks you to validate this", self.messages[0][2])
        self.assertIn(words, self.messages[0][2])
        validation = change_page.DeliveryStatus(self.root).slots(self.page, "C1").validation
        assert isinstance(validation, change_page.ValidationRequested)
        message_lines = self.messages[0][2].splitlines()
        self.assertIn(f"Validation id: {validation.attempt}", message_lines)
        command = message_lines[message_lines.index("Answer with this command:") + 1]
        self.assertEqual(shlex.split(command), [
            "~/.claude/scripts/lib/py", "~/.claude/scripts/production/change_review.py", "verdict",
            "--production", "page-owner", "--list", str(self.review_list), "--row", "C1",
            "--validation", validation.attempt, "--verdict", "<works or problem>",
        ])
        page = self.request(self.page_path, {}).body
        self.assertNotIn("changes left", page)
        self.assertIn('value="next">Skip for now', page)
        self.assertNotIn("Saved:", page)
        self.assert_no_delivery_controls(page)
        following = self.request(self.page_path, {"outcome": "next", "token": self.page.token})
        self.assertEqual(following.status, 303)
        self.assertEqual(change_page.page_at(self.root, urlsplit(following.location).path).rows, ("C2",))

    def test_a_refused_validation_request_does_not_wait_for_delivery(self) -> None:
        with (patch.object(self, "http_request", return_value=Reply(400, "refused", "")),
              patch.object(threading.Event, "wait", side_effect=AssertionError("delivery did not start")) as wait):
            with self.assertRaisesRegex(AssertionError, "400 != 303"):
                self.test_a_failed_validation_message_keeps_the_saved_feedback()
            wait.assert_not_called()

    def test_a_failed_validation_message_keeps_the_saved_feedback(self) -> None:
        words = "Check <this> & keep the proof"
        sent: list[str] = []
        started, release = threading.Event(), threading.Event()
        send = self.fail_all_but_alerts(sent)
        def paused_send(recipient: str, sender: str, message: str, **_options: str) -> None:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("test did not release delivery")
            send(recipient, sender, message)
        with patch.object(change_page, "send_message", side_effect=paused_send):
            try:
                reply = self.http_request(self.page_path, self.answer(outcome="validate", feedback=words))
                self.assertEqual(reply.status, 303)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(self.delivery_done.is_set())
                body = self.http_request(self.page_path, {}).body
                self.assertNotIn(str(self.temporary), body)
                self.assertNotIn("Saved:", body)
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(len(sent), 1)
        self.assertFalse(change_page.answer_row(self.page, "C1").get("Verdict"))
        self.assertEqual(self.messages, [])
        self.assertTrue(all(words in message for message in sent))
        content = self.request(self.page_path, {}).body
        self.assertIn("With the showrunner for validation", content)
        self.assert_no_delivery_controls(content)

    def test_validate_yourself_refuses_a_saved_row_without_moving_it(self) -> None:
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        before = self.review_list.read_bytes()
        queue = next_item.change_queue(self.production)
        self.assertEqual(self.request(self.page_path, self.answer(outcome="validate")).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(urgency.ended(queue.name), {})
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])

    def test_validate_yourself_moves_the_qualified_row_from_an_earlier_list(self) -> None:
        earlier = self.temporary / "change-review - demo.md"
        demo = fixture_member("showrunner", name="demo")
        document = self.production_copy("demo")
        _ = staff.set_doc(demo.id, staff.LiveDoc(local_machine(), document))
        _ = change_review.append_rows(earlier, pictured_changes([change_review.Visible("Earlier change", "Run it", "Proof")]),
                                      date(2026, 11, 1), "", document, producers=[demo.id], record=staff.snapshot())
        _ = change_review.set_row_kind(earlier, "C1", "Read only", document)
        path = urlsplit(change_page.publish(document, earlier, ["C1"])).path
        page = change_page.page_at(self.root, path)
        fields = dict(self.answer(outcome="validate"), token=page.token)
        self.assertEqual(self.request(path, fields).status, 303)
        self.assertFalse(change_page.answer_row(page, "C1").get("Verdict"))
        queue = next_item.change_queue(document)
        self.assertEqual(set(urgency.ended(queue.name)), {"demo/C1"})
        self.assertNotIn("demo/C1", [entry.key for entry in urgency.queue_order(queue.entries, queue.name)])
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["demo"])
        self.assertNotIn("changes left", self.legacy_browser_reply(path).body)

    def test_paths_commands_extra_fields_and_forged_page_tokens_are_refused(self) -> None:
        before = self.review_list.read_bytes()
        for fields in (dict(self.answer(), path=str(self.production)), dict(self.answer(), command="touch /tmp/no"),
                       dict(self.answer(), token="wrong"), dict(self.answer(), row=str(self.review_list))):
            with self.subTest(fields=fields):
                self.assertEqual(self.request(self.page_path, fields).status, 400)
        self.assertEqual(self.request(self.page_path + "?path=/tmp/no", self.answer()).status, 400)
        self.assertEqual(self.request("/unpublished/changes.html", self.answer()).status, 404)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_write_path_refuses_a_non_tailnet_bind_and_a_lost_address(self) -> None:
        before = self.review_list.read_bytes()
        with patch.object(serve, "tailscale_ip", return_value="100.64.0.99"):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 403)
        with patch.object(serve, "tailscale_ip", side_effect=OSError("address lost")):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 403)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_not_works_and_free_text_follow_the_stored_producer_route(self) -> None:
        for row, outcome, feedback, verdict in (("C1", "not works", "", "not works"),
                                               ("C2", "not works", "café | <still tiny>",
                                                "not works: café | <still tiny>")):
            with self.subTest(outcome=outcome):
                path = urlsplit(change_page.publish(self.production, self.review_list, [row])).path
                page = change_page.page_at(self.root, path)
                fields = dict(self.answer(row, outcome, feedback), token=page.token)
                self.assertEqual(self.request(path, fields).status, 303)
                self.assertEqual([recipient for recipient, _, _ in self.messages[-2:]],
                                 ["builder-unit", "page-owner"])
                for _, _, message in self.messages[-2:]:
                    self.assertIn(feedback or "not works", message)
                    self.assertIn("Numbered moves", message)
                    self.assertIn(str(self.review_list), message)
                saved = next(item for item in change_review.review_rows(self.review_list) if item["#"] == row)
                self.assertEqual(saved["Verdict"], verdict)
                self.assertIn("verdict:</dt><dd>" + verdict.replace("<", "&lt;").replace(">", "&gt;"),
                              self.legacy_browser_reply(path).body)

    def test_not_works_with_words_preserves_them_and_returns_to_the_unit(self) -> None:
        words = "I still see the internal ids"
        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works", feedback=words)).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["builder-unit", "page-owner"])
        self.assertIn("C1 returns to its unit", self.messages[0][2])
        self.assertIn("User feedback: " + words, self.messages[0][2])
        self.assertIn("verdict:</dt><dd>not works: " + words, self.request(self.page_path, {}).body)

    def test_a_change_outside_a_unit_returns_to_its_production_session(self) -> None:
        words = "The proof needs the actual test output"
        self.assertEqual(self.request(self.page_path, self.answer("C3", "not works", words)).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["builder-unit", "page-owner"])
        # C3 has no matching trailer. Its merge names one unit, which receives the answer.
        self.messages.clear()
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Local docs", "Read", "Proof")]),
                                      date(2026, 11, 1), "", self.production, record=staff.snapshot())
        _ = change_review.set_row_kind(self.review_list, "C4", "Read only", self.production)
        path = urlsplit(change_page.publish(self.production, self.review_list, ["C4"])).path
        page = change_page.page_at(self.root, path)
        self.assertEqual(self.request(path, dict(self.answer("C4", "not works", words), token=page.token)).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])

    def test_read_only_change_stays_visible_with_kind_change_proof_and_controls_after_reload(self) -> None:
        body = self.request(self.page_path, {}).body
        self.assertIn('<dt>kind:</dt><dd>See in action</dd>', body)
        self.assertIn('<dt>kind:</dt><dd>Read only</dd>', body)
        self.assertIn("Internal comments clarified", body)
        self.assertIn("The old and new comments agree with the tests", body)
        self.assertIn('id="feedback-C3"', body)
        self.assertIn('value="works">Works', body)
        self.assertEqual(self.request(self.page_path, self.answer("C3")).status, 303)
        reloaded = self.request(self.page_path, {}).body
        self.assertIn("Internal comments clarified", reloaded)
        self.assertIn("The old and new comments agree with the tests", reloaded)
        self.assertIn('<dt>kind:</dt><dd>Read only</dd>', reloaded)
        self.assertIn("verdict:</dt><dd>works", reloaded)

    @process_boundary
    def test_command_publishes_one_row_and_a_batch_through_the_same_path(self) -> None:
        for rows in (["C1"], ["C1", "C2", "C3"]):
            with self.subTest(rows=rows):
                result = self.command(change_page, change_page.main,
                                      ["--production", "page-owner", "--list", str(self.review_list), *rows])
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                path = urlsplit(result.stdout.strip()).path
                reply = self.legacy_browser_reply(path)
                self.assertEqual(reply.status, 200)
                for row in ("C1", "C2", "C3"):
                    self.assertEqual(f'<section id="{row}" data-change-card>' in reply.body, row in rows)

    def test_delivery_failure_keeps_the_saved_answer_and_repeated_saves_send_nothing(self) -> None:
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            reply = self.request(self.page_path, self.answer())
        self.assertEqual(reply.status, 303)
        self.assert_no_delivery_controls(self.request(self.page_path, {}).body)
        self.assertIn("verdict:</dt><dd>works", self.request(self.page_path, {}).body)
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], [])
        before = self.review_list.read_bytes()
        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works")).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(len(self.messages), 0)

    def feature_command(self, *arguments: str) -> None:
        result = self.command(feature_log, feature_log.main, list(arguments))
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def note_arguments(self, project: str, title: str) -> list[str]:
        return ["--project", project, "--title", title, "--kind", "feature", "--summary", title,
                "--behavior", "Each group starts at 1", "--see", "Numbers start at 1",
                "--link", self.git("rev-parse", "HEAD"), "--evidence", "The page test passes",
                "--completed", "2026-11-01", *(["--crate", "hana"] if project == "hana" else [])]

    def proposal(self, review: str) -> dict[str, object]:
        path = feature_log.state_dir() / "proposals" / f"{review}.json"
        return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))

    def test_a_feature_log_project_saves_when_the_writer_skips_an_absent_proposal(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        configured = self.temporary / "configured-lists"
        configured.mkdir()
        _ = self.enterContext(patch.object(change_review, "lists_directory", return_value=configured))
        published = self.command(change_page, change_page.main,
                                 ["--production", "page-owner", "--list", str(self.review_list), "C1"])
        self.assertEqual((published.returncode, published.stderr), (0, ""))
        path = urlsplit(published.stdout.strip()).path
        page = change_page.page_at(self.root, path)
        cleanup = replace(change_review.PendingVerdictCleanup.for_row(self.root, self.review_list, "C1"),
                          verdict="works")
        with (patch.object(subprocess, "run", wraps=subprocess.run) as commands,
              patch.object(feature_log, "project_of", wraps=feature_log.project_of) as project,
              patch.object(feature_log, "land_review", wraps=feature_log.land_review) as land,
              patch.object(change_review, "save_verdict", wraps=change_review.save_verdict) as save,
              patch.object(scratch, "end", side_effect=conf.Unusable("scratch settings unavailable"))):
            reply = self.request(path, dict(self.answer(), token=page.token))
        self.assertEqual((reply.status, reply.location), (303, path))
        invocations = [cast(list[str], call.args[0]) for call in commands.call_args_list]
        self.assertTrue(invocations)
        self.assertTrue(all(args[0] == "git" for args in invocations), invocations)
        project.assert_called_once_with(str(self.repo))
        land.assert_called_once_with("page-owner/C1", if_proposed=True, check_only=True)
        save.assert_called_once_with(self.review_list, "C1", "works", self.production, cleanup=cleanup)
        saved = next(row for row in change_review.review_rows(self.review_list) if row["#"] == "C1")
        self.assertEqual(saved["Verdict"], "works")
        self.assertEqual([row["#"] for row in change_review.pending(self.review_list)], ["C2", "C3"])
        self.assertIn("verdict:</dt><dd>works", self.request(path, {}).body)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertIn("C1 landed", self.messages[0][2])
        self.assertFalse((feature_log.state_dir() / "proposals/page-owner/C1.json").exists())
        self.assertEqual(change_review.PendingVerdictCleanup.load(cleanup.intent, self.temporary),
                         replace(cleanup, work=change_review.VerdictWork.SCRATCH))
        shutil.rmtree(self.root / path.split("/")[1])
        before = self.review_list.read_bytes()
        with (patch.object(scratch, "end", wraps=scratch.end) as end,
              patch.object(change_review, "_commit") as commit):
            cleanup.intent.chmod(0o644)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            end.assert_not_called()
            self.assertTrue(cleanup.intent.exists())
            cleanup.intent.chmod(0o600)
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
            end.assert_called_once_with("row:page-owner-C1")
            commit.assert_not_called()
        self.assertFalse(cleanup.intent.exists())
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])

    def test_works_with_feedback_lands_the_proposal_after_saving_the_verdict(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        self.assertEqual(self.request(self.page_path, self.answer(feedback="The numbers are clear")).status, 303)
        self.assertEqual(self.proposal("page-owner/C1")["status"], "landed")
        self.assertTrue((feature_log.vault_dir() / "feature-log/claude/numbered moves.md").is_file())
        saved = next(row for row in change_review.review_rows(self.review_list) if row["#"] == "C1")
        self.assertEqual(saved["Verdict"], "works: The numbers are clear")
        self.assertTrue(change_review.lands(saved["Verdict"]))
        self.assertIn("C1 landed", self.messages[-1][2])
        self.assertIn("verdict:</dt><dd>works: The numbers are clear", self.request(self.page_path, {}).body)

    def test_a_negative_verdict_that_starts_with_dashes_drops_the_proposal_and_saves_the_words(self) -> None:
        _ = self.git("remote", "add", "origin", "git@github.com:hanallc/claude_commands.git")
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        self.assertEqual(self.request(self.page_path, self.answer(outcome="not works", feedback="--help")).status, 303)
        self.assertEqual(self.proposal("page-owner/C1")["status"], "dropped")
        self.assertEqual(self.proposal("page-owner/C1")["verdict"], "not works: --help")
        self.assertIn("verdict:</dt><dd>not works: --help", self.request(self.page_path, {}).body)
        self.assertEqual([target for target, _, _ in self.messages], ["builder-unit", "page-owner"])

    def test_a_landing_replacement_supersedes_the_old_note(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands")
        self.feature_command("add", *self.note_arguments("claude", "Old numbers"))
        self.feature_command("propose", "--review", "page-owner/C1", "--old", "Old numbers",
                             *self.note_arguments("claude", "Numbered moves"))
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertEqual(self.proposal("page-owner/C1")["status"], "landed")
        old = feature_log.parse_note(feature_log.vault_dir() / "feature-log/claude/old numbers.md")
        self.assertEqual((old["state"], old["replaced_by"]), ("superseded", ["numbered moves"]))

    def test_a_malformed_proposal_keeps_the_row_open_and_tells_the_showrunner(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        before = self.review_list.read_bytes()
        _ = (feature_log.state_dir() / "proposals/page-owner/C1.json").write_text("{", encoding="utf-8")
        reply = self.request(self.page_path, self.answer())
        self.assertEqual(reply.status, 503)
        self.assertIn("The feature log could not be updated.", reply.body)
        self.assertNotIn("Not saved", reply.body)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertIn("Change review stays open", self.messages[0][2])
        self.assertIn("cannot read proposal", self.messages[0][2])

    def test_a_saved_answer_needs_no_delivery_control_or_feature_log_proposal(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        (feature_log.state_dir() / "proposals/page-owner/C1.json").unlink()
        self.assert_no_delivery_controls(self.request(self.page_path, {}).body)
        for _ in range(2):
            change_page.recover_pending(change_page.DeliveryStatus(self.root))
        [(target, sender, alert)] = self.messages
        self.assertEqual((target, sender), ("page-owner", change_page.SENDER))
        self.assertIn("delivery needs attention", alert)
        self.assertIn("socket unavailable", alert)

    def test_other_projects_close_the_row_without_a_feature_log_proposal(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/nixos.git")
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertIn("verdict:</dt><dd>works", self.request(self.page_path, {}).body)
        self.assertFalse((feature_log.state_dir() / "proposals").exists())

    def test_the_project_policy_can_require_feature_log_closeout_before_saving(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/natepiano/nixos.git")
        project = feature_log.PROJECTS["natedev"]._replace(closes_by_change_review=True)
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("natedev", "Numbered moves"))
        before = self.review_list.read_bytes()
        _ = (feature_log.state_dir() / "proposals/page-owner/C1.json").write_text("{", encoding="utf-8")
        with patch.dict(feature_log.PROJECTS, {"natedev": project}):
            reply = self.request(self.page_path, self.answer())
        self.assertEqual(reply.status, 503)
        self.assertIn("The feature log could not be updated.", reply.body)
        self.assertNotIn("Not saved", reply.body)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])

    def test_the_project_policy_can_skip_the_feature_log_operation(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        project = feature_log.PROJECTS["claude"]._replace(closes_by_change_review=False)
        with patch.dict(feature_log.PROJECTS, {"claude": project}):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertIn("verdict:</dt><dd>works", self.request(self.page_path, {}).body)
        self.assertFalse((feature_log.state_dir() / "proposals").exists())

    def test_the_hana_list_uses_a_bare_review_id(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/hana.git")
        review_list = self.review_list.with_name("change-review - hana.md")
        _ = self.review_list.rename(review_list)
        path = urlsplit(change_page.publish(self.production, review_list, ["C1"])).path
        page = change_page.page_at(self.root, path)
        self.feature_command("propose", "--review", "C1", *self.note_arguments("hana", "Numbered moves"))
        self.assertEqual(self.request(path, dict(self.answer(), token=page.token)).status, 303)
        self.assertEqual(self.proposal("C1")["status"], "landed")
        self.assertIn("verdict:</dt><dd>works", self.legacy_browser_reply(path).body)

    def test_a_producer_id_routes_feedback_to_its_unit(self) -> None:
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Direct checkpoint", "Run", "Proof")]),
                                      date(2026, 11, 1), "abcdef12", self.production, producers=[self.unit.id], record=staff.snapshot())
        _ = change_review.set_row_kind(self.review_list, "C4", "See in action", self.production)
        path = urlsplit(change_page.publish(self.production, self.review_list, ["C4"])).path
        page = change_page.page_at(self.root, path)
        self.assertEqual(self.request(path, dict(self.answer("C4", "not works"), token=page.token)).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["builder-unit", "page-owner"])

    def test_a_child_page_routes_a_sibling_row_through_the_shared_root(self) -> None:
        notifier = self.temporary / "notifier"
        _ = self.enterContext(patch.object(showrunners, "NOTIFIER_STATE_DIR", notifier))
        root = fixture_member("showrunner", name="root")
        child = self.temporary / "child-production.md"
        sibling = self.temporary / "sibling-production.md"
        root_doc = self.temporary / "root-production.md"
        _ = staff.set_doc(root.id, staff.LiveDoc(local_machine(), root_doc))
        for name, doc in (("root", root_doc), ("child", child), ("sibling", sibling)):

            _ = doc.write_text(self.production.read_text().replace("builder-unit", f"{doc.stem}-unit").replace(
                "fallback-owner", name))
            timer = notifier / f"showrunner-{name}"
            timer.mkdir(parents=True)
            _ = (timer / "conf").write_text(f"EVERY=15\nTARGET=session:test\nPROMPT_FILE={timer / 'prompt'}\n"
                                           + f"CHECK=zsh /unused/production_check.sh {name}\n")
            if doc != root_doc:
                _ = fixture_member("showrunner", name=name, parent=root.id, doc=staff.LiveDoc(local_machine(), doc))
        owner = staff.snapshot().by_path("page-owner")
        if owner is None:
            self.fail("the list showrunner must have a staff record")
        sibling_unit = fixture_member("unit", name="sibling-production-unit", parent=owner.id)
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Sibling change", "Run", "Proof")]),
                                      date(2026, 11, 1), "abcdef12", sibling, producers=[sibling_unit.id], record=staff.snapshot())
        _ = change_review.set_row_kind(self.review_list, "C4", "Read only", child)
        path = urlsplit(change_page.publish(child, self.review_list, ["C4"])).path
        page = change_page.page_at(self.root, path)
        self.assertEqual(self.request(path, dict(self.answer("C4", "not works"), token=page.token)).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["sibling-production-unit", "page-owner"])

    def test_an_unknown_production_is_refused_before_saving(self) -> None:
        owner = fixture_member("showrunner", name="missing-owner",
                               doc=staff.LiveDoc(local_machine(), self.temporary / "missing-production.md"))
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, owner.id)
        _ = change_review.append_rows(self.review_list, pictured_changes([change_review.Visible("Unknown owner", "Run", "Proof")]),
                                      date(2026, 11, 1), "", self.production, producers=[owner.id], record=staff.snapshot())
        _ = change_review.set_row_kind(self.review_list, "C4", "Read only", self.production)
        path = urlsplit(change_page.publish(self.production, self.review_list, ["C4"])).path
        page = change_page.page_at(self.root, path)
        before = self.review_list.read_bytes()
        self.assertEqual(self.request(path, dict(self.answer("C4"), token=page.token)).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_a_saved_verdict_has_no_delivery_form_after_failure(self) -> None:
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            self.assertEqual(self.request(self.page_path, self.answer(outcome="not works", feedback="Still small")).status, 303)
        content = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>not works: Still small", content)
        self.assert_no_delivery_controls(content)
        self.assertEqual(self.request(self.page_path, self.answer("C3", "retry")).status, 400)
        before = self.review_list.read_bytes()
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_a_non_ascii_token_is_refused_without_changing_the_record(self) -> None:
        before = self.review_list.read_bytes()
        self.assertEqual(self.request(self.page_path, dict(self.answer(), token="é")).status, 400)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])

    def test_each_section_shows_its_change_text_once(self) -> None:
        body = self.request(self.page_path, {}).body
        text = re.sub(r'alt="[^"]*"', "", body)
        self.assertEqual(text.count("Numbered moves"), 1)
        self.assertEqual(text.count("Internal comments clarified"), 1)

    def test_feedback_that_starts_with_works_still_requests_action_once(self) -> None:
        with self.subTest(request="fine through Send feedback"):
            self.assertEqual(self.request(self.page_path, self.answer("C3", "feedback", "fine with the title")).status, 303)
            self.assertFalse(change_page.answer_row(self.page, "C3").get("Verdict"))
            self.assertIsInstance(change_page.DeliveryStatus(self.root).slots(self.page, "C3").question,
                                  change_page.OpenFeedback)
            self.messages.clear()
        def report_delivery_failure(recipient: str, sender: str, message: str, **_options: str) -> None:
            self.capture_message(recipient, sender, message)
            raise RuntimeError("delivery receipt missing")
        with patch.object(change_page, "send_message", side_effect=report_delivery_failure), redirect_stderr(StringIO()) as error:
            self.assertEqual(self.request(self.page_path, self.answer(outcome="feedback", feedback="works")).status, 303)
        self.assertEqual([target for target, _, _ in self.messages], ["page-owner"])
        self.assertIn("C1: delivery receipt missing; no separate showrunner for the alert", error.getvalue())
        self.assert_no_delivery_controls(self.request(self.page_path, {}).body)
        before = self.review_list.read_bytes()
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_a_failed_unit_delivery_alerts_the_showrunner_once(self) -> None:
        attempts: list[str] = []
        def fail_unit_delivery(recipient: str, sender: str, message: str, **_options: str) -> None:
            name = self.recipient_name(recipient)
            if "delivery needs attention" not in message:
                attempts.append(name)
            if name == "builder-unit":
                raise RuntimeError("unit socket unavailable")
            self.capture_message(recipient, sender, message)
        with patch.object(change_page, "send_message", side_effect=fail_unit_delivery):
            reply = self.request(self.page_path, self.answer(outcome="not works", feedback="Use a smaller title"))
        self.assertEqual(reply.status, 303)
        self.assertEqual(attempts, ["builder-unit", "page-owner"])
        self.assertEqual(sum("delivery needs attention" in message for _, _, message in self.messages), 1)
        self.assertTrue(all("Use a smaller title" in message for _, _, message in self.messages))
        self.assertIn("Recipient: " + str(self.unit.id), self.messages[-1][2])
        self.assertIn("unit socket unavailable", self.messages[-1][2])
        self.assert_record_cleared()
        before = self.review_list.read_bytes()
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(self.review_list.read_bytes(), before)

    def test_not_works_keeps_the_unit_alert_if_the_server_stops_before_sending_it(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        delivery = change_page.submit(self.page, urlencode(self.answer(outcome="not works", feedback="Keep these words")), status)
        self.assertIsInstance(delivery, change_page.MessageDelivery)

        def stop_at_alert(recipient: staff.StaffId, _sender: str, message: str, *, key: str = "", **_options: str) -> None:
            if "delivery needs attention" in message:
                self.assertTrue(key)
                raise SystemExit("server stopped")
            if recipient == self.unit.id:
                raise RuntimeError("unit offline")

        with patch.object(change_page, "send_to_staff", side_effect=stop_at_alert):
            with self.assertRaisesRegex(SystemExit, "server stopped"):
                _ = change_page.deliver_with_outcome(delivery, status)
        self.assert_record_cleared()
        [alert] = status.closeout_fields(self.page, "C1").get("pending_alerts", [])
        self.assertIn("Keep these words", alert["message"])
        key = alert.get("key", "")
        self.assertTrue(key)

        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            change_page.recover_pending(restarted)
            change_page.recover_pending(restarted)
        send.assert_called_once_with(self.showrunner_id, change_page.SENDER, alert["message"], key=key,
                                     purpose="alert")

    def test_a_failed_unit_send_does_not_block_the_showrunner_send(self) -> None:
        events: list[str] = []

        def fail_the_unit_once(recipient: str, sender: str, message: str, **_options: str) -> None:
            name = self.recipient_name(recipient)
            events.append(name)
            if name == "builder-unit" and events.count(name) == 1:
                raise RuntimeError("unit session unavailable")
            self.capture_message(recipient, sender, message)

        with patch.object(change_page, "send_message", side_effect=fail_the_unit_once):
            reply = self.request(self.page_path, self.answer(outcome="not works"))
        self.assertEqual(reply.status, 303)
        self.assertEqual(events, ["builder-unit", "page-owner", "page-owner"])
        self.assertIn("delivery needs attention", self.messages[-1][2])
        self.assert_record_cleared()

    def test_a_failed_showrunner_send_does_not_repeat_the_unit_send(self) -> None:
        attempts: list[str] = []

        def fail_the_showrunner_once(recipient: str, sender: str, message: str, **_options: str) -> None:
            name = self.recipient_name(recipient)
            attempts.append(name)
            if name == "page-owner" and attempts.count(name) == 1:
                raise RuntimeError("showrunner session unavailable")
            self.capture_message(recipient, sender, message)

        with patch.object(change_page, "send_message", side_effect=fail_the_showrunner_once):
            reply = self.request(self.page_path, self.answer(outcome="not works"))
        self.assertEqual(reply.status, 303)
        self.assertEqual(attempts, ["builder-unit", "page-owner", "page-owner"])
        self.assertEqual([target for target, _, _ in self.messages], ["builder-unit", "page-owner"])
        self.assertIn("delivery needs attention", self.messages[-1][2])
        self.assert_record_cleared()

    def test_saved_verdict_keeps_the_feature_closeout_until_its_alert_arrives(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        review = "page-owner/C1"
        with patch.object(change_page, "closeout_before_save", return_value=review):
            delivery = change_page.submit(self.page, urlencode(self.answer()), status, defer_verdict_cleanup=True)
        self.assertIsInstance(delivery, change_page.MessageDelivery)
        assert isinstance(delivery, change_page.MessageDelivery)
        cleanup = delivery.scratch_cleanup
        self.assertIsInstance(cleanup, change_review.PendingVerdictCleanup)
        assert isinstance(cleanup, change_review.PendingVerdictCleanup)

        blocked = feature_log.ProposalCloseoutBlocked("The proposal already has a different verdict.")
        with patch.object(change_page, "close_feature_log", side_effect=blocked):
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as send:
                _ = change_page.finish_verdict_cleanup(delivery, status)
            send.assert_called_once()
            first_send = send.call_args
            status.record(delivery)
            self.assertEqual(change_review.PendingVerdictCleanup.load(cleanup.intent).feature_review, review)

            restarted = change_page.DeliveryStatus(self.root)
            with patch.object(change_page, "send_to_staff", return_value=None) as send:
                change_page.recover_pending(restarted)
                change_page.recover_pending(restarted)
            self.assertEqual(send.call_args_list, [first_send])
        self.assertFalse(cleanup.intent.exists())
        self.assertIn("feature log failed", cast(str, first_send.args[2]))

    def test_a_failed_feature_log_save_keeps_the_form_and_hides_error_details(self) -> None:
        _ = self.git("remote", "add", "origin", "https://github.com/hanallc/claude_commands.git")
        self.feature_command("propose", "--review", "page-owner/C1", *self.note_arguments("claude", "Numbered moves"))
        proposal = feature_log.state_dir() / "proposals/page-owner/C1.json"
        original = proposal.read_bytes()
        _ = proposal.write_text("{", encoding="utf-8")
        words = "Still <small> & 'awkward'"
        before = self.review_list.read_bytes()
        errors = StringIO()
        with redirect_stderr(errors):
            reply = self.request(self.page_path, self.answer(outcome="not works", feedback=words))
        self.assertEqual(reply.status, 503)
        self.assertIn("<style>", reply.body)
        self.assertIn("<main>", reply.body)
        self.assertIn("The feature log could not be updated.", reply.body)
        self.assertNotIn("Not saved", reply.body)
        self.assertNotIn(str(self.temporary), reply.body)
        self.assertNotIn("Traceback", reply.body)
        self.assertNotIn("feature_log:", reply.body)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertIn(str(self.review_list), errors.getvalue())
        self.assertIn("cannot read proposal", errors.getvalue())
        self.assertIn("cannot read proposal", self.messages[0][2])
        self.assertIn(str(self.review_list), self.messages[0][2])
        parser = SavedAnswerForm()
        parser.feed(reply.body)
        self.assertEqual(parser.feedback["C1"], words)
        self.assertEqual(parser.selected_outcomes["C1"], "not works")
        _ = proposal.write_bytes(original)
        self.assertEqual(self.request(self.page_path, self.answer(
            "C1", parser.selected_outcomes["C1"], parser.feedback["C1"])).status, 303)
        self.assertIn("verdict:</dt><dd>not works: Still &lt;small&gt;", self.request(self.page_path, {}).body)

    def test_unknown_post_paths_use_the_review_page_style_without_error_details(self) -> None:
        reply = self.request("/missing/changes.html", self.answer())
        self.assertEqual(reply.status, 404)
        self.assertIn("<style>", reply.body)
        self.assertIn("<main><p>This review page is not available.</p></main>", reply.body)
        self.assertNotIn("Error response", reply.body)
        self.assertNotIn(str(self.root), reply.body)

    def test_the_response_and_saved_page_do_not_wait_for_a_slow_message(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def slow_send(recipient: str, sender: str, message: str, **_options: str) -> None:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("test message was not released")
            self.capture_message(recipient, sender, message)

        with patch.object(change_page, "send_message", side_effect=slow_send):
            try:
                reply = self.http_request(self.page_path, self.answer())
                self.assertEqual(reply.status, 303)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(self.delivery_done.is_set())
                self.assertEqual(self.messages, [])
                page = self.http_request(self.page_path, {}).body
                self.assertIn("verdict:</dt><dd>works", page)
                self.assert_no_delivery_controls(page)
            finally:
                release.set()
                self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual([recipient for recipient, _, _ in self.messages], ["page-owner"])
        self.assert_no_delivery_controls(self.request(self.page_path, {}).body)

    def test_a_later_message_failure_keeps_delivery_details_off_every_link(self) -> None:
        with patch.object(change_page, "send_message", side_effect=RuntimeError("private failure")):
            self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        self.assertTrue(self.delivery_done.wait(TEST_HANG_GUARD_SECS))
        other_path = urlsplit(change_page.publish(self.production, self.review_list, ["C1"])).path
        for path in (self.page_path, other_path):
            body = self.legacy_browser_reply(path).body
            self.assertIn("verdict:</dt><dd>works", body)
            self.assert_no_delivery_controls(body)
            self.assertNotIn("private failure", body)
            self.assertNotIn(str(self.temporary), body)
        self.assert_record_cleared()
        status = change_page.DeliveryStatus(self.root)
        _ = status.begin(self.page, "C1", "validation", "Keep private")
        self.assertTrue(status.path(self.page, "C1").exists())
        self.assertEqual(self.request("/" + status.path(self.page, "C1").name, {}).status, 404)

    def test_an_interruption_after_the_verdict_preserves_a_pending_message_for_server_recovery(self) -> None:
        save = change_review.save_verdict

        def interrupt_after_verdict(path: Path, row: str, verdict: str, production: Path, *,
                                    cleanup: change_review.PendingVerdictCleanup) -> change_review.VerdictSaved | change_review.VerdictRefused:
            result = save(path, row, verdict, production, cleanup=cleanup)
            if isinstance(result, change_review.VerdictSaved):
                raise RuntimeError("interrupted after verdict")
            return result

        with patch.object(change_review, "save_verdict", side_effect=interrupt_after_verdict):
            reply = self.request(self.page_path, self.answer(feedback="Clear numbers"))
        self.assertEqual(reply.status, 503)
        self.assertEqual(self.messages, [])
        body = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>works: Clear numbers", body)
        self.assert_no_delivery_controls(body)
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertIn("works: Clear numbers", self.messages[0][2])
        self.assert_no_delivery_controls(self.request(self.page_path, {}).body)

    def test_an_intent_write_failure_refuses_the_verdict_write(self) -> None:
        before = self.review_list.read_bytes()
        with patch.object(change_page.DeliveryStatus, "begin", side_effect=OSError("disk full")):
            reply = self.request(self.page_path, self.answer())
        self.assertEqual(reply.status, 503)
        self.assertEqual(self.review_list.read_bytes(), before)
        self.assertEqual(self.messages, [])
        self.assertNotIn("Saved:", reply.body)

    def test_a_git_launch_failure_keeps_the_saved_verdict_and_delivers_it(self) -> None:
        run = cast(Callable[..., object], subprocess.run)

        def fail_commit_probe(args: list[str], **kwargs: object) -> object:
            if args[3:] == ["--literal-pathspecs", "rev-parse", "--is-inside-work-tree"]:
                self.assertIn("works: keep the verdict", self.review_list.read_text())
                raise FileNotFoundError("fixture Git launch failed")
            return run(args, **kwargs)

        with patch.object(subprocess, "run", new=fail_commit_probe):
            reply = self.request(self.page_path, self.answer(feedback="keep the verdict"))
        self.assertEqual(reply.status, 303)
        self.assertIn("verdict:</dt><dd>works: keep the verdict", self.request(self.page_path, {}).body)
        self.assertCountEqual([recipient for recipient, _, message in self.messages if "works: keep the verdict" in message],
                              ["builder-unit", "page-owner"])
        self.assert_record_cleared()

    def test_a_failed_or_interrupted_owner_verdict_preserves_validation_ownership_and_feedback(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        self.assertEqual(self.request(self.page_path, self.answer(outcome="validate", feedback="Keep these words")).status, 303)
        validation = status.slots(self.page, "C1").validation
        assert isinstance(validation, change_page.ValidationRequested)
        before = self.review_list.read_bytes()
        for failure in (change_review.ChangeReviewError("verdict write failed"), OSError("verdict write failed"),
                        RuntimeError("interrupted before verdict")):
            with self.subTest(failure=failure):
                with patch.object(change_review, "record_verdict", side_effect=failure):
                    with self.assertRaises(type(failure)):
                        _ = change_review.save_verdict(self.review_list, "C1", "works", self.production,
                                                      validation_id=validation.attempt)
                self.assertEqual(self.review_list.read_bytes(), before)
                self.assertEqual(status.slots(self.page, "C1").validation, validation)
                self.assertEqual(validation.feedback, "Keep these words")
                self.assertIn("C1", [row["#"] for row in change_review.pending(self.review_list)])
                self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.NoDelivery)
                body = self.request(self.page_path, {}).body
                self.assertIn("With the showrunner for validation", body)
                self.assertNotIn("Saved:", body)
                self.assert_no_delivery_controls(body)

    def test_an_interruption_after_saving_an_owner_verdict_keeps_validation_feedback(self) -> None:
        words = "Check the small text"
        with patch.object(change_page, "send_message", side_effect=RuntimeError("socket unavailable")):
            self.assertEqual(self.request(self.page_path, self.answer(outcome="validate", feedback=words)).status, 303)
        messages = list(self.messages)
        status = change_page.DeliveryStatus(self.root)
        validation = status.slots(self.page, "C1").validation
        assert isinstance(validation, change_page.ValidationRequested)
        with patch.object(change_review, "_verdict_output", side_effect=RuntimeError("interrupted after verdict")):
            with self.assertRaisesRegex(RuntimeError, "interrupted after verdict"):
                _ = change_review.save_verdict(self.review_list, "C1", "works", self.production,
                                              validation_id=validation.attempt)
        slots = status.slots(self.page, "C1")
        self.assertEqual(slots.validation, validation)
        self.assertIsInstance(slots.verdict, change_page.NoDelivery)
        self.assertEqual(self.messages, messages)
        body = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>works", body)
        self.assert_no_delivery_controls(body)
        change_page.recover_pending(change_page.DeliveryStatus(self.root))
        self.assertEqual(status.slots(self.page, "C1").validation, validation)
        self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.NoDelivery)
        body = self.request(self.page_path, {}).body
        self.assert_no_delivery_controls(body)

    def test_completing_one_delivery_kind_preserves_the_other_slot(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        for first in ("validation", "verdict"):
            with self.subTest(first=first):
                validation = status.begin(self.page, "C1", "validation", "Keep these words")
                verdict = status.begin(self.page, "C1", "verdict")
                attempts = {"validation": validation, "verdict": verdict}
                other = "verdict" if first == "validation" else "validation"
                first_delivery = change_page.MessageDelivery(self.page, "C1", (), "", attempts[first])
                other_delivery = change_page.MessageDelivery(self.page, "C1", (), "", attempts[other])
                before = status.slots(self.page, "C1")
                remaining = before.verdict if other == "verdict" else before.validation
                status.record(first_delivery)
                after = status.slots(self.page, "C1")
                self.assertEqual(after.verdict if other == "verdict" else after.validation, remaining)
                status.record(first_delivery)
                status.record(first_delivery)
                after = status.slots(self.page, "C1")
                self.assertEqual(after.verdict if other == "verdict" else after.validation, remaining)
                if first == "validation":
                    self.assertEqual(after.validation, change_page.ValidationRequested(validation, "Keep these words"))
                else:
                    self.assertIsInstance(after.verdict, change_page.NoDelivery)
                stored = status.path(self.page, "C1").read_text(encoding="utf-8")
                self.assertEqual(f'"{first}"' in stored, first == "validation")
                self.assertIn(f'"{other}"', stored)
                status.record(other_delivery)
                self.assertEqual(status.slots(self.page, "C1").validation,
                                 change_page.ValidationRequested(validation, "Keep these words"))
                self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.NoDelivery)

    def test_single_intent_records_migrate_to_their_kind_without_losing_feedback(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        kinds: tuple[Literal["validation", "verdict"], ...] = ("validation", "verdict")
        for kind in kinds:
            with self.subTest(kind=kind):
                _ = status.path(self.page, "C1").write_text(json.dumps({
                    "attempt": "old-attempt", "state": "pending", "kind": kind,
                    "feedback": "Keep these words" if kind == "validation" else "",
                }), encoding="utf-8")
                slots = status.slots(self.page, "C1")
                original = slots.validation if kind == "validation" else slots.verdict
                self.assertEqual(original, change_page.DeliveryIntent(
                    "old-attempt", kind,
                    "Keep these words" if kind == "validation" else ""))
                if kind == "validation":
                    _ = status.begin(self.page, "C1", "verdict")
                else:
                    _ = status.begin(self.page, "C1", "validation", "New words")
                migrated = status.slots(self.page, "C1")
                self.assertEqual(migrated.validation if kind == "validation" else migrated.verdict, original)

    def test_a_stopped_send_leaves_a_pending_record_without_delivery_controls(self) -> None:
        stopped = threading.Event()

        def stop_delivery(delivery: change_page.MessageDelivery, status: change_page.DeliveryStatus) -> None:
            del delivery, status
            stopped.set()
            raise OSError("server stopped")

        with patch.object(change_page, "deliver", side_effect=stop_delivery):
            self.assertEqual(self.http_request(self.page_path, self.answer()).status, 303)
            self.assertTrue(stopped.wait(TEST_HANG_GUARD_SECS))
        status = change_page.DeliveryStatus(self.root)
        intent = status.slots(self.page, "C1").verdict
        self.assertIsInstance(intent, change_page.DeliveryIntent)
        if not isinstance(intent, change_page.DeliveryIntent):
            self.fail("the delivery intent is missing")
        self.assertEqual((intent.kind, intent.feedback), ("verdict", ""))
        body = self.request(self.page_path, {}).body
        self.assertIn("verdict:</dt><dd>works", body)
        self.assert_no_delivery_controls(body)

    def test_an_older_success_cannot_clear_a_newer_validation_ownership_mark(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        older = status.begin(self.page, "C1", "validation", "old words")
        newer = status.begin(self.page, "C1", "validation", "new words")
        old = change_page.MessageDelivery(self.page, "C1", (), "", older)
        new = change_page.MessageDelivery(self.page, "C1", (), "", newer)
        status.record(new)
        status.record(old)
        status.record(old)
        self.assertEqual(status.slots(self.page, "C1").validation,
                         change_page.ValidationRequested(newer, "new words"))
        body = self.request(self.page_path, {}).body
        parser = SavedAnswerForm()
        parser.feed(body)
        self.assertNotIn("C1", parser.validation_requests)
        self.assertNotIn("The validation message did not send", body)

    def test_attempt_comparison_and_update_hold_the_lock_against_a_new_attempt(self) -> None:
        status = change_page.DeliveryStatus(self.root)
        attempt = status.begin(self.page, "C1", "validation", "old words")
        old = change_page.MessageDelivery(self.page, "C1", (), "", attempt)
        checked = threading.Event()
        release = threading.Event()
        entering = threading.Event()
        write_bytes = atomic_file.write_bytes_atomic

        def pause_before_write(path: Path, content: bytes, *, mode: int | None = None) -> None:
            if path == status.path(self.page, "C1") and threading.current_thread().name.startswith("old-attempt"):
                checked.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise RuntimeError("the old attempt was not released")
            write_bytes(path, content, mode=mode)

        def newer_failure() -> str:
            entering.set()
            newer = status.begin(self.page, "C1", "validation", "new words")
            status.record(change_page.MessageDelivery(self.page, "C1", (), "", newer))
            return newer

        with patch.object(atomic_file, "write_bytes_atomic", new=pause_before_write), \
                ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-attempt") as old_worker, \
                ThreadPoolExecutor(max_workers=1) as new_worker:
            previous = old_worker.submit(status.record, old)
            try:
                self.assertTrue(checked.wait(TEST_HANG_GUARD_SECS))
                current = new_worker.submit(newer_failure)
                self.assertTrue(entering.wait(TEST_HANG_GUARD_SECS))
                with (self.root / ".review-link-delivery.lock").open("a+", encoding="utf-8") as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                release.set()
            previous.result(TEST_HANG_GUARD_SECS)
            newest = current.result(TEST_HANG_GUARD_SECS)
        self.assertEqual(status.slots(self.page, "C1").validation,
                         change_page.ValidationRequested(newest, "new words"))

    def test_legacy_failed_records_offer_no_delivery_controls_and_send_nothing(self) -> None:
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        status = change_page.DeliveryStatus(self.root)
        self.messages.clear()
        for content in ("failed\n", json.dumps({"feedback": "Check the proof"})):
            _ = status.path(self.page, "C1").write_text(content)
            change_page.recover_pending(status)
            body = self.request(self.page_path, {}).body
            self.assertIn("verdict:</dt><dd>works", body)
            self.assert_no_delivery_controls(body)
            self.assertIsInstance(status.slots(self.page, "C1").verdict, change_page.NoDelivery)
        self.assertEqual(self.messages, [])

    def test_a_render_failure_keeps_the_typed_answer_in_an_independent_form(self) -> None:
        words = "Still <small> & 'awkward'"
        before = self.review_list.read_bytes()
        with patch.object(change_page, "shown_rows", side_effect=ValueError(f"private path {self.temporary}")):
            reply = self.request(self.page_path, self.answer(outcome="not works", feedback=words))
        self.assertEqual(reply.status, 400)
        self.assertIn("<style>", reply.body)
        self.assertIn('method="post"', reply.body)
        self.assertNotIn(str(self.temporary), reply.body)
        self.assertNotIn("<small>", reply.body)
        self.assertEqual(self.review_list.read_bytes(), before)
        parser = SavedAnswerForm()
        parser.feed(reply.body)
        self.assertEqual(parser.feedback["C1"], words)
        self.assertEqual(parser.selected_outcomes["C1"], "not works")
        self.assertEqual(self.request(self.page_path, self.answer(
            "C1", parser.selected_outcomes["C1"], parser.feedback["C1"])).status, 303)

    def test_after_a_save_next_publishes_the_queue_head_without_advancing_on_get(self) -> None:
        self.assertEqual(self.request(self.page_path, self.answer()).status, 303)
        queue = next_item.change_queue(self.production)
        urgency.pin(queue.name, "C3")
        folders = set(self.root.iterdir())
        page = self.request(self.page_path, {}).body
        self.assertNotIn("changes left", page)
        self.assertIn('value="next">Skip for now', page)
        self.assertEqual(set(self.root.iterdir()), folders)
        for fields in ({"outcome": "next", "token": "wrong"},
                       {"outcome": "next", "token": self.page.token, "row": "C2"}):
            self.assertEqual(self.request(self.page_path, fields).status, 400)
        reply = self.request(self.page_path, {"outcome": "next", "token": self.page.token})
        self.assertEqual(reply.status, 303)
        path = urlsplit(reply.location).path
        self.assertNotEqual(path, self.page_path)
        self.assertEqual(change_page.page_at(self.root, path).rows, ("C3",))
        self.assertIn("Internal comments clarified", self.legacy_browser_reply(path).body)
        self.assertEqual([row["#"] for row in change_review.pending(self.review_list)], ["C2", "C3"])

    def test_an_empty_queue_shows_zero_without_a_next_control(self) -> None:
        path = urlsplit(change_page.publish(self.production, self.review_list, ["C1", "C2", "C3"])).path
        page = change_page.page_at(self.root, path)
        for row in page.rows:
            self.assertEqual(self.request(path, dict(self.answer(row), token=page.token)).status, 303)
        body = self.legacy_browser_reply(path).body
        self.assertIn("No changes to review.", body)
        self.assertNotIn('value="next"', body)
        self.assertEqual(self.request(path, {"outcome": "next", "token": page.token}).status, 400)


class FixtureStartupRecoveryTests(unittest.TestCase):
    @contextmanager
    def startup_with_record(self, prepare: Callable[[ChangePageTests], None]) -> Generator[ChangePageTests]:
        fixture = ChangePageTests()
        prepared = False
        start = threading.Thread.start

        def prepare_before_start(thread: threading.Thread) -> None:
            nonlocal prepared
            if not prepared:
                prepare(fixture)
                prepared = True
            start(thread)

        try:
            with patch.object(threading.Thread, "start", new=prepare_before_start):
                fixture.setUp()
            self.assertTrue(prepared)
            yield fixture
        finally:
            fixture.doCleanups()

    def test_fixture_startup_cannot_clear_a_later_legacy_verdict(self) -> None:
        def prepare(fixture: ChangePageTests) -> None:
            status = change_page.DeliveryStatus(fixture.root)
            _ = status.path(fixture.page, "C1").write_text(json.dumps({
                "attempt": "old-attempt", "state": "pending", "kind": "verdict",
            }), encoding="utf-8")

        with self.startup_with_record(prepare) as fixture:
            status = change_page.DeliveryStatus(fixture.root)
            _ = status.begin(fixture.page, "C1", "validation", "New words")
            self.assertEqual(status.slots(fixture.page, "C1").verdict,
                             change_page.DeliveryIntent("old-attempt", "verdict"))
            self.assertEqual(fixture.messages, [])

    def test_fixture_startup_cannot_send_during_a_legacy_context_rewrite(self) -> None:
        before = b""

        def prepare(fixture: ChangePageTests) -> None:
            nonlocal before
            before = fixture.review_list.read_bytes()
            status = change_page.DeliveryStatus(fixture.root)
            _ = status.begin(fixture.page, "C1", "validation", "Keep these words", recipients=(fixture.showrunner_id,))

        with self.startup_with_record(prepare) as fixture:
            self.assertEqual(fixture.messages, [])
            status = change_page.DeliveryStatus(fixture.root)
            path = status.path(fixture.page, "C1")
            fields = cast(dict[str, object], json.loads(path.read_text()))
            fields["page"] = {"review_list": "/missing-list", "production": "/wrong-production", "row": "C999"}
            _ = path.write_text(json.dumps(fields), encoding="utf-8")
            restarted = change_page.DeliveryStatus(fixture.root)
            change_page.recover_pending(restarted)
            change_page.recover_pending(restarted)
            self.assertEqual(len(fixture.messages), 1)
            self.assertIn("User feedback: Keep these words", fixture.messages[0][2])
            self.assertIn("Production: page-owner", fixture.messages[0][2])
            self.assertNotIn("page", cast(dict[str, object], json.loads(path.read_text())))
            self.assertEqual(fixture.review_list.read_bytes(), before)
            self.assertIsInstance(status.slots(fixture.page, "C1").validation, change_page.ValidationRequested)



class ChangeDetailsTests(unittest.TestCase):
    def test_the_merged_cell_gives_the_date_time_and_commit(self) -> None:
        row = {"Merged": "2026-11-13 16:20 · 31770c75", change_review.KIND: "See in action", change_review.ITEM: "L9"}
        self.assertEqual(change_page.ChangeDetails.read(row).lines(), [
            ("item", "#9"), ("date", "2026-11-13"), ("time", "16:20"), ("commit", "31770c75"), ("kind", "See in action")])

    def test_an_unknown_value_is_left_out(self) -> None:
        for merged in ("", "2026-11-13 later · not a hash", "merged 2026-11-13"):
            with self.subTest(merged=merged):
                self.assertEqual(change_page.ChangeDetails.read({"Merged": merged}).lines(), [])



class ReviewHeadingTests(unittest.TestCase):
    def test_a_change_message_names_the_list_item_and_no_row_id(self) -> None:
        # List 2304: '#2290' names the item; a row with no item shows no number.
        self.assertEqual(change_page.review_heading({"#": "C7", change_review.ITEM: "L2290"}), "Change review #2290")
        self.assertEqual(change_page.review_heading({"#": "C7"}), "Change review")
        self.assertEqual(change_page.review_heading({"#": "C7", change_review.ITEM: "C7"}), "Change review")
        self.assertEqual(change_page.change_details({"#": "C7", change_review.ITEM: "L2290"}),
                         '<dl class="change-details"><dt>item:</dt><dd>#2290</dd></dl>')
        self.assertEqual(change_page.change_details({"#": "C7"}), '<dl class="change-details"></dl>')


if __name__ == "__main__":
    _ = unittest.main()

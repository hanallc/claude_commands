"""Check the workflow examples and the words that the browser shows."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import cast, override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy import proof
from scripts.list_copy.inside import PageServer
from scripts.list_copy.wait import Failed
from scripts.review_links import serve, settings_page, workflow_page
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox
from scripts.review_links.list_page_test_support import CONTRAST_SCRIPT
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule

ADDRESS = "/console/workflow.html"


class WorkflowPageTests(ReviewLinksServerFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(conf.path("workflow"))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))

    @contextmanager
    def workflow_tab(self, fragment: str, *, width: int = 1500,
                     reduced_motion: bool = False) -> Generator[MarionetteFirefox]:
        browser = shared_firefox()
        address = f"http://127.0.0.1:{self.port}{ADDRESS}#{fragment}"
        with browser.page(address, width, 900, reduced_motion=reduced_motion):
            browser.wait_for_load(address)
            yield browser

    def test_show_buttons_open_the_charts_from_the_picture(self) -> None:
        with self.workflow_tab("code/normal/0") as browser:
            self.assertEqual(browser.script("""
const text = document.querySelector('#chart .node b').firstChild;
const word = 'Enhancement';
const start = text.data.indexOf(word);
const range = document.createRange();
range.setStart(text, start);
range.setEnd(text, start + word.length);
return range.getClientRects().length;
""", []), 1)
            charts = browser.script("""
const charts = {};
const tabs = () => document.querySelectorAll('#tabs button');
const scenarios = () => document.querySelectorAll('#scen button');
for (const [i, tab] of tabs().entries()) {
    const name = tab.firstChild.textContent.trim();
    tabs()[i].click();
    charts[name] = {};
    const titles = new Set();
    for (const [j, button] of scenarios().entries()) {
        scenarios()[j].click();
        const selected = document.querySelector('#scen button[aria-pressed="true"]').textContent.trim();
        const title = document.querySelector('#chart .node b').textContent;
        if (selected !== button.textContent.trim() || titles.has(title)) {
            throw new Error(name + ' / ' + button.textContent + ' opened ' + selected + ' / ' + title);
        }
        titles.add(title);
        charts[name][selected] = document.querySelectorAll('#chart .node').length;
    }
}
return charts;
""", [])
        self.assertEqual(charts, {
            "Code": {"The normal path": 12, "Needs me": 4, "Waiting on question": 4, "New answer": 3,
                     "Blocked": 4, "Paused": 4, "Not fixed": 3},
            "Study": {"The normal path": 6, "Turn into": 2, "Needs me": 4, "Waiting on question": 3,
                      "New answer": 2, "Blocked": 3, "Paused": 2},
            "Task": {"Three starts": 7, "A repeat": 5, "Needs me": 3, "Waiting on question": 3,
                     "New answer": 2, "Blocked": 3, "Paused": 2},
            "Question": {"You ask": 3, "An agent asks": 2, "Ask question back": 4, "Turn into": 2},
            "Plan": {"The normal path": 6, "The sequence of a plan": 8, "Paused": 2},
        })

        with self.workflow_tab("study/normal/0", width=390) as browser:
            measurements = cast(dict[str, float], browser.script(CONTRAST_SCRIPT + """
const bar=document.querySelector('#bar').getBoundingClientRect();
return {left:bar.left,right:bar.right,contrast:contrastRatio(document.querySelector('#num'))};
""", []))
            with self.subTest(part="step count"):
                self.assertGreaterEqual(measurements["contrast"], 4.5)
            with self.subTest(part="step bar"):
                self.assertEqual((measurements["left"], measurements["right"]), (12, 378))

    def test_next_request_uses_the_new_words_and_the_default_for_a_missing_step(self) -> None:
        first = self.request(ADDRESS)
        self.assertEqual(first.status, 200)
        self.assertEqual(first.headers["content-security-policy"],
                         self.request(settings_page.PAGE_PATH).headers["content-security-policy"])
        changes = (
            ("states.queued", "Queued", "Pending"),
            ("states.closed", "Closed", "Finished"),
            ("marks.needs_me", "Needs me", "Decision due"),
            ("steps.design", "Design", "Sketch"),
            ("types.bug", "Bug", "Defect"),
            ("buttons.add_to_queue", "Add to queue", "Enqueue"),
            ("workflow.code", "Code", "Development"),
        )
        for _, old, _ in changes:
            self.assertIn(old.encode(), first.body)
        # The fixture holds only these words, so each other word, such as Proving, is the default.
        _ = write_config_fixture(conf.path("workflow"), "".join(f"{key}.shown={new}\n" for key, _, new in changes))
        with self.workflow_tab("code/normal/3") as browser:
            words = str(browser.script("return document.body.innerText;", []))
        for key, old, new in changes:
            with self.subTest(key=key):
                self.assertIn(new, words)
                self.assertNotIn(old, words)
        self.assertIn("Proving", words)
        self.assertNotIn("Feature", words)
        with self.workflow_tab("plan/normal/3") as browser:
            count = browser.script("return document.querySelector('#count').innerText;", [])
            self.assertEqual(str(count).lower(), "2 of 6 finished")

    def test_code_without_the_old_type_or_design_step(self) -> None:
        _ = write_config_fixture(conf.path("workflow"),
                                 "types.bug.old=yes\nworkflow.code.steps=writing, reviewing, testing, merging, proving\n")
        self.assertEqual(self.request(ADDRESS).status, 200)
        with self.workflow_tab("code/normal/0", reduced_motion=True) as browser:
            self.assertEqual(browser.script("""
const tab = document.querySelector('#tabs button');
return [tab.firstChild.textContent, tab.querySelector('small').textContent];
""", []), ["Code", "Enhancement"])
            self.assertIn("Bug", str(browser.script("return document.querySelector('#ct').innerText;", [])))
            self.assertEqual(browser.script("""
const errors = [];
for (const button of document.querySelectorAll('#scen button')) {
    document.querySelector('#scen [data-k="' + button.dataset.k + '"]').click();
    for (const node of document.querySelectorAll('#chart .node')) {
        node.click();
        const box = document.querySelector('#lane .here');
        const place = box.lastChild.textContent;
        const move = node.querySelector('.mv')?.textContent;
        const card = document.querySelector('#tokn').getBoundingClientRect();
        const bounds = box.getBoundingClientRect();
        const offset = (card.left + card.right - bounds.left - bounds.right) / 2;
        if (place === 'Design' || (move && !move.endsWith(' ' + place)) || Math.abs(offset) > 2)
            errors.push([location.hash, place, move, offset]);
    }
}
return errors;
""", []), [])

    def test_pause_stops_the_lines(self) -> None:
        with self.workflow_tab("code/paused/1") as browser:
            self.assertEqual(browser.script("""
return getComputedStyle(document.querySelector('#wires .e')).animationPlayState;
""", []), "paused")

    def test_workflow_failure_keeps_the_browser_for_the_next_operation(self) -> None:
        _ = write_config_fixture(conf.path("list_copy"), """
proof_producer=producer
proof_member=unit
proof_ssh_target=host.invalid
proof_internet_address=192.0.2.1
proof_wait_seconds=1
""")
        server = PageServer()
        server.address = f"http://127.0.0.1:{self.port}"
        page = proof.Page(shared_firefox(), server)
        with patch.object(proof, "REPORT", self.root), self.assertRaises(Failed):
            page.workflow_picture("Wrong word", "unexpected")
        self.assertTrue((self.root / "failure.png").read_bytes().startswith(b"\x89PNG"))
        with page.tab(server.address + ADDRESS + "#code/normal/0", 1500):
            page.press("#next")
            self.assertEqual(page.script("return location.hash;"), "#code/normal/1")

    def test_word_with_markup_stays_literal_in_the_chart(self) -> None:
        word = "Draw </script><b>draft</b>"
        _ = write_config_fixture(conf.path("workflow"), f"steps.design.shown={word}\n")
        with self.workflow_tab("code/normal/0") as browser:
            self.assertEqual(browser.script("return document.querySelector('#chart [data-i=\"2\"] .mv').textContent;",
                                            []), f"moves to {word}")

    def test_access_requires_the_local_origin_and_the_tailscale_address(self) -> None:
        self.assertEqual(self.request(ADDRESS, headers={"Origin": "https://elsewhere.invalid"}).status, 403)
        with patch.object(self.server, "verified_tailscale_address", "100.64.0.2"):
            self.assertEqual(self.request(ADDRESS).status, 403)

    def test_read_error_shows_one_sentence(self) -> None:
        with patch.object(workflow_page, "read", side_effect=OSError("private file name")):
            reply = self.request(ADDRESS)
        _ = write_config_fixture(conf.path("workflow"), "workflow.code.steps=unknown_step\n")
        missing = self.request(ADDRESS)
        for response in (reply, missing):
            self.assertEqual(response.status, 503)
            self.assertIn(b"<p>The workflow page is not available.</p>", response.body)
            self.assertNotIn(b"private file name", response.body)

"""Test List item links in escaped prose."""

import re
import unittest
from time import process_time

from scripts.review_links import item_links


class ItemLinkTests(unittest.TestCase):
    def test_context_controls_which_numbers_are_item_references(self) -> None:
        targets = {number: item_links.ItemLinkTarget("keeper", number, f"Item {number}", False)
                   for number in (1, 2, 3, 12, 22, 120, 333, 1079, 1112, 2257)}
        cases = (
            ("See item 2, #12, List 3, and (L120).", (2, 12, 3, 120)),
            ("Choose item 2 of the 3 items", ()),
            ("Choose item 2 of 3", ()),
            ("Item 1: do X", ()),
            ("color #333", ()),
            ("PR #12", ()),
            ("attempt #3", ()),
            ("the L2 cache", ()),
            ("list_page.py L120", ()),
            ("check the list 3 times", ()),
            ("ftp://host/x/#22 and item 2", (2,)),
            ("/console/studio.html#item=morty/L2257 and #12", (12,)),
            ("host.test/lookup(x)#22 and index.html?item=L120 and #12", (12,)),
            ("items 1079 and 1112", (1079, 1112)),
            ("items 1079, 9999 and 1112 took 3 runs", (1079, 9999, 1112)),
        )
        for markup, candidates in cases:
            with self.subTest(markup=markup):
                self.assertEqual(tuple(item_links.reference_numbers(markup)), candidates)
                linked = item_links.link_html(markup, targets.get, item_links.ItemLinkLocation.STUDIO_DIALOG)
                numbers = tuple(map(int, re.findall(r'href="#item=keeper%2FL([0-9]+)"', linked)))
                self.assertEqual(numbers, tuple(number for number in candidates if number != 9999))

    def test_backtick_runs_match_only_delimiters_of_equal_length(self) -> None:
        target = item_links.ItemLinkTarget("keeper", 2262, "Compare the result", False)
        code = "``item 2262 `\n#2262``"
        markup = code + " and item 2262. Then ``item 2262``` and #2262"
        self.assertEqual(tuple(item_links.reference_numbers(markup)), (2262, 2262, 2262))
        linked = item_links.link_html(markup, {2262: target}.get, item_links.ItemLinkLocation.STUDIO_DIALOG)
        labels = re.findall(r'<a class="list-number-reference"[^>]+>([^<]+)</a>', linked)
        self.assertEqual(labels, ["2262", "2262", "#2262"])
        self.assertTrue(linked.startswith(code + " and item <a "))

    def test_long_unmatched_backtick_run_has_bounded_cpu_time(self) -> None:
        markup = "`" * 8000 + " item 2262"
        target = item_links.ItemLinkTarget("keeper", 2262, "Compare the result", False)
        lookup = {2262: target}.get
        with self.subTest(call="reference_numbers"):
            start = process_time()
            candidates = tuple(item_links.reference_numbers(markup))
            self.assertLess(process_time() - start, 1)
            self.assertEqual(candidates, (2262,))
        with self.subTest(call="link_html"):
            start = process_time()
            linked = item_links.link_html(markup, lookup, item_links.ItemLinkLocation.STUDIO_DIALOG)
            self.assertLess(process_time() - start, 1)
            self.assertTrue(linked.startswith("`" * 8000 + " item <a "))
            self.assertTrue(linked.endswith("2262</a>"))

    def test_links_only_item_references_in_prose(self) -> None:
        target = item_links.ItemLinkTarget("keeper", 2262, 'Read <the> "target" & result', True)
        lookup = {target.number: target}.get
        anchor = ('<a class="list-number-reference" data-list-linked-card aria-haspopup="dialog"'
                  ' href="#item=keeper%2FL2262&amp;reveal=1"'
                  ' title="Read &lt;the&gt; &quot;target&quot; &amp; result">')
        cases = (
            ("item 2262", f"item {anchor}2262</a>"),
            ("#2262", f"{anchor}#2262</a>"),
            ("List 2262", f"List {anchor}2262</a>"),
            ("(L2262)", f"({anchor}L2262</a>)"),
            ("<p>See &lt;item 2262&gt;.</p>", f"<p>See &lt;item {anchor}2262</a>&gt;.</p>"),
            ("3 runs at 12:55", "3 runs at 12:55"),
            ("item 9999", "item 9999"),
            ("label_L2262 L2262x &#2262;", "label_L2262 L2262x &#2262;"),
            ('<a href="/proof/#2262"><strong>item 2262</strong></a> L2262',
             f'<a href="/proof/#2262"><strong>item 2262</strong></a> {anchor}L2262</a>'),
            ("<pre><code>item 2262</code>\n#2262</pre>", "<pre><code>item 2262</code>\n#2262</pre>"),
            ("<code>L2262</code> and `List 2262`", "<code>L2262</code> and `List 2262`"),
            ('<span title="item 2262 > #2262">Plain text</span>', '<span title="item 2262 > #2262">Plain text</span>'),
        )
        dialog = item_links.ItemLinkLocation.STUDIO_DIALOG
        studio = item_links.ItemLinkLocation.STUDIO_PAGE
        studio_anchor = ('<a class="list-number-reference" target="_top"'
                         ' href="/console/?page=studio&amp;at.studio=%2Fconsole%2Fstudio.html'
                         '%23item%3Dkeeper%252FL2262%26reveal%3D1"'
                         ' title="Read &lt;the&gt; &quot;target&quot; &amp; result">')
        for markup, expected, location in (
            *((markup, expected, dialog) for markup, expected in cases),
            ("List 2262", f"List {studio_anchor}2262</a>", studio),
        ):
            with self.subTest(markup=markup, location=location):
                self.assertEqual(item_links.link_html(markup, lookup, location), expected)

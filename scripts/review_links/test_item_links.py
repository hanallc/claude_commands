"""Test List item links in escaped prose."""

import re
import unittest
from dataclasses import replace
from html import escape
from time import process_time

from scripts.review_links import item_links, list_page


class ItemLinkTests(unittest.TestCase):
    def test_css_colors_after_quoted_values_stay_plain(self) -> None:
        css = """background: url("hero.png") #222; border-color: 'current' #2222; color: #22222222;"""
        targets = {number: item_links.ItemLinkTarget("keeper", number, f"Item {number}", False)
                   for number in (222, 2222, 22222222)}
        for declaration in (css, escape(css)):
            with self.subTest(declaration=declaration):
                markup = f"<p>Use {declaration}. See #222.</p>"
                self.assertEqual(tuple(item_links.reference_numbers(markup)), (222,))
                linked = item_links.link_html(markup, item_links.LinkTargets(targets, frozenset()),
                                              item_links.ItemLinkLocation.REVIEW_DIALOG)
                self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', linked), ["#222"])
                self.assertEqual(re.sub(r'<a [^>]+>([^<]+)</a>', r'\1', linked), markup)

    def test_only_the_issue_that_names_a_list_item_links(self) -> None:
        markup = ('<p>See issue #2461. Keep border: 1px solid #222; fill=&quot;#222&quot;, '
                  'bug #12 and step #2. Outline: medium solid #222; **bug** #12. '
                  '<strong>bug</strong> #12. <em>step</em> <b>#2</b>. '
                  'Use background-image: linear-gradient(45deg, #222, #222222); '
                  'Use box-shadow: 0 1px var(--shadow, #222)} '
                  'Use outline: <strong>medium solid</strong> #222; see item #2461. '
                  'Check pull <strong>request</strong> #12 and GitHub <em>issue</em> #12. <svg fill="#222"></svg></p>')
        targets = {number: item_links.ItemLinkTarget("keeper", number, f"Item {number}", False)
                   for number in (2461, 222, 222222, 12, 2)}

        self.assertEqual(tuple(item_links.reference_numbers(markup)), (2461, 2461))
        for location in item_links.ItemLinkLocation:
            with self.subTest(location=location):
                linked = item_links.link_html(markup, item_links.LinkTargets(targets, frozenset()), location)
                self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', linked), ["#2461", "#2461"])
                self.assertEqual(re.sub(r'<a [^>]+>([^<]+)</a>', r'\1', linked), markup)

    def test_hash_numbers_link_items_and_keep_css_issues_and_code_as_text(self) -> None:
        markup = ("<p>See: #2461. Use background: #222; and border-color: #333; "
                  "Read issue #123 and pull request #456. <code>#2461</code></p>")
        targets = {number: item_links.ItemLinkTarget("keeper", number, f"Item {number}", False)
                   for number in (2461, 222, 333, 123, 456)}

        self.assertEqual(tuple(item_links.reference_numbers(markup)), (2461,))
        for location in item_links.ItemLinkLocation:
            with self.subTest(location=location):
                linked = item_links.link_html(markup, item_links.LinkTargets(targets, frozenset()), location)
                self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', linked), ["#2461"])
                self.assertEqual(re.sub(r'<a [^>]+>([^<]+)</a>', r'\1', linked), markup)

    def test_hash_words_link_only_known_tags_outside_code_and_addresses(self) -> None:
        markup = ("<p>Same GPU work as #GPUhana and #2461. See #other, x.test/a#gpuhana, &#x27;"
                  " and <code>#gpuhana</code>.</p>")
        item = item_links.ItemLinkTarget("keeper", 2461, "Item 2461", False)
        links = item_links.LinkTargets({2461: item}, frozenset({"gpuhana"}))

        self.assertEqual(tuple(item_links.reference_tags(markup)), ("gpuhana", "other"))
        linked = item_links.link_html(markup, links, item_links.ItemLinkLocation.STUDIO_DIALOG)
        self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', linked), ["#GPUhana", "#2461"])
        self.assertIn(('<a class="list-number-reference" data-list-tag-link'
                       ' href="#tag=%5B%22gpuhana%22%5D">#GPUhana</a>'), linked)
        self.assertEqual(re.sub(r'<a [^>]+>([^<]+)</a>', r'\1', linked), markup)
        for location in item_links.ItemLinkLocation:
            with self.subTest(location=location):
                linked = item_links.link_html(markup, links, location)
                in_studio = location in (item_links.ItemLinkLocation.STUDIO_DIALOG, item_links.ItemLinkLocation.STUDIO_ROW)
                attributes = 'data-list-tag-link href="' if in_studio else (
                    'target="_top" href="/console/?page=studio&amp;at.studio=%2Fconsole%2Fstudio.html')
                self.assertIn('<a class="list-number-reference" ' + attributes, linked)
                self.assertEqual("data-list-tag-link" in linked, in_studio)
        untagged = item_links.link_html(markup, replace(links, tags=frozenset()), item_links.ItemLinkLocation.STUDIO_DIALOG)
        self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', untagged), ["#2461"])

        for words, known, candidates, expected in (
            ("open(#gpuhana.md)", {"gpuhana"}, (), "open(#gpuhana.md)"),
            ("&quot;#gpuhana.md&quot;", {"gpuhana"}, (), "&quot;#gpuhana.md&quot;"),
            ("#gpuhana-", {"gpuhana"}, ("gpuhana-", "gpuhana"), "[#gpuhana]-"),
            ("#gpuhana-", {"gpuhana", "gpuhana-"}, ("gpuhana-", "gpuhana"), "[#gpuhana-]"),
            ("#gpuhana/#hanadocs", {"gpuhana", "hanadocs"}, ("gpuhana", "hanadocs"), "[#gpuhana]/[#hanadocs]"),
            ("see:#gpuhana", {"gpuhana"}, ("gpuhana",), "see:[#gpuhana]"),
            ("#gpu hana #1gpu #none", {"gpu hana", "1gpu", "none"}, ("gpu",), "#gpu hana #1gpu #none"),
            ("page.html#gpu /#gpu/#docs #gpu.md", {"gpu", "docs"}, (), "page.html#gpu /#gpu/#docs #gpu.md"),
        ):
            with self.subTest(words=words, known=known):
                self.assertEqual(tuple(item_links.reference_tags(words)), candidates)
                linked = item_links.link_html(words, replace(links, tags=frozenset(known)), item_links.ItemLinkLocation.STUDIO_DIALOG)
                self.assertEqual(re.sub(r'<a [^>]+>([^<]+)</a>', r'[\1]', linked), expected)

    def test_css_property_names_do_not_hide_list_references_in_prose(self) -> None:
        for words, number in (
            ("Background: the page broke after #2461 merged", 2461),
            ("Filter: the chip of #2519 hides it", 2519),
            ("Outline: do #2538 first", 2538),
            ("Outline: do #2538 first;", 2538),
            ("Background:\n#2461;", 2461),
        ):
            with self.subTest(words=words):
                target = item_links.ItemLinkTarget("keeper", number, "Open the item", False)
                self.assertEqual(tuple(item_links.reference_numbers(words)), (number,))
                linked = item_links.link_html(words, item_links.LinkTargets({number: target}, frozenset()),
                                              item_links.ItemLinkLocation.REVIEW_DIALOG)
                self.assertEqual(re.findall(r'<a [^>]+>([^<]+)</a>', linked), [f"#{number}"])

    def test_backtick_runs_match_only_delimiters_of_equal_length(self) -> None:
        target = item_links.ItemLinkTarget("keeper", 2262, "Compare the result", False)
        code = "``item 2262 `\n#2262``"
        markup = code + " and item 2262. Then ``item 2262``` and #2262"
        self.assertEqual(tuple(item_links.reference_numbers(markup)), (2262, 2262, 2262))
        linked = item_links.link_html(markup, item_links.LinkTargets({2262: target}, frozenset()),
                                      item_links.ItemLinkLocation.STUDIO_DIALOG)
        labels = re.findall(r'<a class="list-number-reference"[^>]+>([^<]+)</a>', linked)
        self.assertEqual(labels, ["2262", "2262", "#2262"])
        self.assertTrue(linked.startswith(code + " and item <a "))

    def test_long_unmatched_backtick_run_has_bounded_cpu_time(self) -> None:
        markup = "`" * 8000 + " item 2262"
        target = item_links.ItemLinkTarget("keeper", 2262, "Compare the result", False)
        links = item_links.LinkTargets({2262: target}, frozenset())
        with self.subTest(call="reference_numbers"):
            start = process_time()
            candidates = tuple(item_links.reference_numbers(markup))
            self.assertLess(process_time() - start, 1)
            self.assertEqual(candidates, (2262,))
        with self.subTest(call="link_html"):
            start = process_time()
            linked = item_links.link_html(markup, links, item_links.ItemLinkLocation.STUDIO_DIALOG)
            self.assertLess(process_time() - start, 1)
            self.assertTrue(linked.startswith("`" * 8000 + " item <a "))
            self.assertTrue(linked.endswith("2262</a>"))

    def test_links_only_item_references_in_prose(self) -> None:
        target = item_links.ItemLinkTarget("keeper", 2262, 'Read <the> "target" & result', True)
        targets = {number: item_links.ItemLinkTarget("keeper", number, f"Item {number}", False)
                   for number in (1, 2, 3, 12, 22, 120, 333, 1079, 1112, 2257)}
        targets[target.number] = target
        anchor = ('<a class="list-number-reference" data-list-linked-card aria-haspopup="dialog"'
                  ' href="#item=keeper%2FL2262&amp;reveal=1"'
                  ' title="Read &lt;the&gt; &quot;target&quot; &amp; result">')

        def low_link(number: int, label: str) -> str:
            return ('<a class="list-number-reference" data-list-linked-card aria-haspopup="dialog"'
                    f' href="#item=keeper%2FL{number}" title="Item {number}">{label}</a>')

        link2, link12 = low_link(2, "2"), low_link(12, "#12")
        link1079, link1112 = low_link(1079, "1079"), low_link(1112, "1112")
        address = '<a href="/proof">https://x.test/p</a>'
        emphasis = '<em title="`">#3</em>'
        url_link = '<a class="item-url" href="https://x.test/p" target="_blank" rel="noopener">https://x.test/p</a>'
        plain_text = "`item 2262 https://x.test/p` and #12"
        skipped = ("<!-- ` -->", *(f"<{tag}>`</{tag}>" for tag in ("a", "code", "pre", "script", "style")))
        cases = (
            ("item 2262", (2262,), f"item {anchor}2262</a>"),
            ("#2262", (2262,), f"{anchor}#2262</a>"),
            ("List 2262", (2262,), f"List {anchor}2262</a>"),
            ("(L2262)", (2262,), f"({anchor}L2262</a>)"),
            ("<p>See &lt;item 2262&gt;.</p>", (2262,), f"<p>See &lt;item {anchor}2262</a>&gt;.</p>"),
            ("item 9999", (9999,), "item 9999"),
            ('<a href="/proof/#2262"><strong>item 2262</strong></a> L2262', (2262,),
             f'<a href="/proof/#2262"><strong>item 2262</strong></a> {anchor}L2262</a>'),
            ("See item 2, #12, List 3, and (L120).", (2, 12, 3, 120),
             f"See item {link2}, {link12}, List {low_link(3, '3')}, and ({low_link(120, 'L120')})."),
            ("ftp://host/x/#22 and item 2", (2,), f"ftp://host/x/#22 and item {link2}"),
            ("/console/studio.html#item=morty/L2257 and #12", (12,),
             f"/console/studio.html#item=morty/L2257 and {link12}"),
            ("host.test/lookup(x)#22 and index.html?item=L120 and #12", (12,),
             f"host.test/lookup(x)#22 and index.html?item=L120 and {link12}"),
            ("list 2262", (2262,), f"list {anchor}2262</a>"),
            ("review item 2262.", (2262,), f"review item {anchor}2262</a>."),
            ("Lists 1079 and 1112", (1079, 1112), f"Lists {link1079} and {link1112}"),
            ("Lists 1079 and 1112(1.5s)", (1079, 1112), f"Lists {link1079} and {link1112}(1.5s)"),
            ("Lists 1079, 9999, and 1112", (1079, 9999, 1112), f"Lists {link1079}, 9999, and {link1112}"),
            ("items 1079-1112.", (1079, 1112), f"items {link1079}-{link1112}."),
            ("items 120", (120,), f"items {low_link(120, '120')}"),
            *((f"items 1079{join}1112", (1079, 1112), f"items {link1079}{join}{link1112}") for join in (" to ", "-", "–")),
            ("item 1079/1112", (1079, 1112), f"item {link1079}/{link1112}"),
            ("#12/#22", (12, 22), f"{link12}/{low_link(22, '#22')}"),
            ("see:#12", (12,), f"see:{link12}"),
            ("items 1079 and 1112", (1079, 1112), f"items {link1079} and {link1112}"),
            ("items 1079, 9999 and 1112 took 3 runs", (1079, 9999, 1112),
             f"items {link1079}, 9999 and {link1112} took 3 runs"),
            *((words, (2262,), words.replace("2262", f"{anchor}2262</a>"))
              for words in ("item 2262 of the plan", "review item 48, adhoc item 16 and item 2262")),
            *((words, (2262,), words.replace("L2262", f"{anchor}L2262</a>"))
              for words in ("L2262 - 3 tests failed", "L2262 – 2026-12-25 done", "lines L10-L20, L2262", "L10-20 and L2262")),
            ("L1079-L1112", (1079, 1112), f"{low_link(1079, 'L1079')}-{low_link(1112, 'L1112')}"),
            ("queue items 22, 7 and 2262", (2262,), f"queue items 22, 7 and {anchor}2262</a>"),
            ("items 1, 120, 22 and 1112", (120, 1112), f"items 1, {low_link(120, '120')}, 22 and {link1112}"),
            ("Lists 1079 and 12", (1079,), f"Lists {link1079} and 12"),
            ("item 3/7 and item 2", (2,), f"item 3/7 and item {link2}"),
            ("items 1079 to 2 and items 120", (120,), f"items 1079 to 2 and items {low_link(120, '120')}"),
            ("ticket #12/#22 and #12/#22", (12, 22), f"ticket #12/#22 and {link12}/{low_link(22, '#22')}"),
            ("lists 2268 and 2517. Lists 1079 and 1112", (1079, 1112), f"lists 2268 and 2517. Lists {link1079} and {link1112}"),
            (f"`item 2262 {address}` #12", (12,), f"`item 2262 {address}` {link12}"),
            (f"`item 2262 {emphasis}` #12", (12,), f"`item 2262 {emphasis}` {link12}"),
            *((f"`item 2262 {element} #3` #12", (12,), f"`item 2262 {element} #3` {link12}")
              for element in skipped),
            *((f"{element} item 2262 `", (2262,), f"{element} item {anchor}2262</a> `") for element in skipped),
            ("<p>One ` mark</p><p>item 2262 ` again</p>", (2262,), f"<p>One ` mark</p><p>item {anchor}2262</a> ` again</p>"),
            ("<p>Proof: ```<br>item 2262</p><p>item 2</p><p>```</p> #12", (12,),
             f"<p>Proof: ```<br>item 2262</p><p>item 2</p><p>```</p> {link12}"),
            (list_page.item_text_html(plain_text), (12,), f"`item 2262 {url_link}` and {link12}"),
            (list_page.item_text_html(plain_text, paragraphs=True), (12,),
             f"<p><code>item 2262 {url_link}</code> and {link12}</p>"),
        )
        unchanged = (
            "3 runs at 12:55",
            "label_L2262 L2262x &#2262;",
            "<pre><code>item 2262</code>\n#2262</pre>",
            "<code>L2262</code> and `List 2262`",
            '<span title="item 2262 > #2262">Plain text</span>',
            "Choose item 2 of the 3 items",
            "Choose item 2 of 3",
            "Item 1: do X",
            "color #333",
            "PR #12",
            "attempt #3",
            "the L2 cache",
            "L2 caches",
            "run #812",
            "PR #812/#813",
            "run #812/#813",
            "attempt #12/#13",
            "item 3/7",
            "item 12/1079",
            "item 1079/12",
            "items 1 to 3",
            "items 1-3",
            "items 12–1079",
            "items 1079-12",
            "The page lists 250 and 500 rows",
            "lists 2268 and 2517",
            "the #1 cause",
            "open(L2275.md)",
            "items 1079-1112.log Lists 1079,1112.csv",
            '"#12.md" &quot;#12.md&quot; &#x27;L120.txt&#x27;',
            "<p>Proof: ```</p><ul><li>#12</li></ul><h3>item 2</h3><table><tr><td>L120</td></tr></table><p>```</p>",
            "list 5 reasons",
            "lists 12 and 22",
            "items 5 or items 12",
            "page.html#12 http://host/#12 owner/repo#12 #12.md L120.txt item 1079/1112.md",
            "https://host/#12/#22 /see:#12 file:#12 List 1079/1112",
            "lines L10-L20 and lines L30, L40 and L50",
            "L10-L20",
            "line L120",
            "item 3 of the plan",
            "review item 48, adhoc item 16 and queue items 20, 7 and 17",
            "review item 48, 2026-12-25 done",
            "item 7.9 seconds",
            "items 2 and 8.9",
            "lines L4286-L4290 and L12",
            "list_page.py L120",
            "check the list 3 times",
        )
        dialog = item_links.ItemLinkLocation.STUDIO_DIALOG
        studio = item_links.ItemLinkLocation.STUDIO_PAGE
        studio_anchor = ('<a class="list-number-reference" target="_top"'
                         ' href="/console/?page=studio&amp;at.studio=%2Fconsole%2Fstudio.html'
                         '%23item%3Dkeeper%252FL2262%26reveal%3D1"'
                         ' title="Read &lt;the&gt; &quot;target&quot; &amp; result">')
        for markup, candidates, expected, location in (
            *((markup, candidates, expected, dialog) for markup, candidates, expected in cases),
            *((markup, (), markup, dialog) for markup in unchanged),
            ("List 2262", (2262,), f"List {studio_anchor}2262</a>", studio),
        ):
            with self.subTest(markup=markup, location=location):
                self.assertEqual(tuple(item_links.reference_numbers(markup)), candidates)
                self.assertEqual(item_links.link_html(markup, item_links.LinkTargets(targets, frozenset()), location), expected)

"""Test List item links in escaped prose."""

import unittest

from scripts.review_links import item_links


class ItemLinkTests(unittest.TestCase):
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
        for markup, expected in cases:
            with self.subTest(markup=markup):
                self.assertEqual(item_links.link_html(markup, lookup, item_links.ItemLinkLocation.STUDIO_DIALOG),
                                 expected)

"""Check shared switch markup in rendered console pages."""

from html.parser import HTMLParser
from typing import override
import unittest

from scripts.review_links import setting_controls


class SwitchMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.switches: list[tuple[str, dict[str, str | None]]] = []
        self.styles: list[str] = []
        self.in_style: bool = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.in_style = tag == "style"
        attributes = dict(attrs)
        if attributes.get("role") == "switch":
            self.switches.append((tag, attributes))

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self.in_style = False

    @override
    def handle_data(self, data: str) -> None:
        if self.in_style:
            self.styles.append(data)


def assert_shared_switches(test: unittest.TestCase, page: bytes, *,
                           has_switches: bool | None = True, renderer_calls: int | None = None) -> None:
    """Check that the rendered page uses only the shared switch and its style."""
    markup = SwitchMarkup()
    markup.feed(page.decode())
    markup.close()
    if has_switches is not None:
        test.assertEqual(bool(markup.switches), has_switches)
    if renderer_calls is not None:
        test.assertEqual(len(markup.switches), renderer_calls, "Each switch must come from the shared renderer.")
    for tag, attrs in markup.switches:
        with test.subTest(switch=attrs.get("aria-label")):
            test.assertEqual((tag, attrs.get("class")), ("button", "setting-switch"))
            test.assertIn(attrs.get("aria-checked"), ("true", "false"))
            test.assertNotIn("style", attrs)

    styles = "".join(markup.styles)
    shared_count = styles.count(setting_controls.SWITCH_STYLE)
    if has_switches is not None or markup.switches:
        test.assertEqual(shared_count, int(bool(markup.switches)))
    else:
        test.assertLessEqual(shared_count, 1)

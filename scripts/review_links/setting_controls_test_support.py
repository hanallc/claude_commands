"""Supply common fixtures and check the shared switch markup in console tests."""

from html.parser import HTMLParser
from pathlib import Path
import shutil
from typing import override
from unittest import TestCase

from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.review_links import setting_controls


MODEL_CONFIG_FIXTURE = """[roles]
producer.model=claude:fable:medium
showrunner.model=claude:opus:high
unit.model=claude:opus:medium
unit.compact_window=283800
designer.model=codex:astra:xhigh
reviewer.model=codex:astra:xhigh

[claude.agents]
fable=medium,high
opus=medium,high,xhigh
sonnet=medium,high

[claude.families]
fable=fable
opus=opus
sonnet=sonnet

[codex.agents]
gpt-6.2-astra=medium,xhigh
gpt-6.2-sol=medium,high

[codex.families]
astra=gpt-6.2-astra
sol=gpt-6.2-sol
"""


def write_model_config_fixture(folder: Path) -> None:
    """Supply the model catalog and CLI family for console tests."""
    _ = (folder / "models.conf").write_text(MODEL_CONFIG_FIXTURE, encoding="utf-8")
    _ = (folder / "cli.conf").write_text("family=codex\n", encoding="utf-8")


def copy_console_config_fixture(source: Path, folder: Path) -> Path:
    """Copy the other settings and supply private model and CLI settings."""
    def copy_file(original: str, target: str) -> str:
        path = Path(original)
        if path.suffix == ".conf":
            return str(copy_config_file_fixture(path, Path(target)))
        return shutil.copy2(original, target)

    _ = shutil.copytree(source, folder, copy_function=copy_file,
                        ignore=shutil.ignore_patterns("models.conf", "cli.conf"))
    write_model_config_fixture(folder)
    return folder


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


def assert_shared_switches(test: TestCase, page: bytes, *,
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

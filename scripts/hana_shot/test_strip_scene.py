"""Check the scene copy at the command line."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


STRIP_SCENE = Path(__file__).with_name("strip_scene.py")


def tool(tool_id: int, definition: str, *, owner: int | None = None) -> str:
    ownership = "" if owner is None else f"""\
        "hana_catalyst::assembly::OwnedByAssembly": (
          assembly: ({owner}),
        ),
"""
    return f"""\
    {tool_id}: (
      components: {{
        "hana_catalyst::identity::Tool<Fixture>": (
          id: ({tool_id}),
          definition: "{definition}",
        ),
{ownership}      }},
    ),
"""


def scene(tools: str, jacks: str) -> str:
    return f"""\
(
  resources: {{
    "hana_catalyst::graph::Graph": (
      input_jacks: [
{jacks}      ],
      scene_persisted_jacks: [],
    ),
  }},
  entities: {{
{tools}  }},
)
"""


def endpoint(tool_id: int, *, port: str, indent: str, inline: bool) -> str:
    if inline:
        return f'(tool: ({tool_id}), port: ("{port}"))'
    return f'(\n{indent}  tool: ({tool_id}),\n{indent}  port: ("{port}"),\n{indent})'


def jack(destination: str, state: str, *, inline: bool) -> str:
    if inline:
        return f"        (destination: {destination}, state: {state}),\n"
    return f"        (\n          destination: {destination},\n          state: {state},\n        ),\n"


class StripSceneTests(unittest.TestCase):
    def run_strip(self, saved: Path, copied: Path, original: str) -> subprocess.CompletedProcess[str]:
        _ = saved.write_text(original)
        result = subprocess.run(
            [sys.executable, str(STRIP_SCENE), str(saved), str(copied)],
            text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(saved.read_text(), original)
        return result

    def test_strips_tools_and_jacks_in_each_layout(self) -> None:
        kept = tool(1, "hana.fixture") + tool(2, "hana.fixture")
        tools = (
            kept + tool(12, "hana.output") + tool(13, "hana_mimesis.screen_source")
            + tool(14, "hana_mimesis.camera") + tool(15, "hana.assembly.screen")
            + tool(16, "hana.fixture", owner=15)
        )
        for label, inline_destination, inline_source, inline_state, inline_jack in (
            ("multiline", False, False, False, False),
            ("single-line destination", True, False, False, False),
            ("single-line source", False, True, False, False),
            ("single-line Plugged state", False, True, True, False),
            ("single-line jack", True, True, True, True),
        ):
            with self.subTest(layout=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                dest = endpoint(1, port="image", indent="          ", inline=inline_destination)
                kept_dest = endpoint(1, port="background", indent="          ", inline=inline_destination)
                removed_dest = endpoint(12, port="dropped", indent="          ", inline=inline_destination)
                bare_dest = endpoint(2, port="already_bare", indent="          ", inline=inline_destination)

                def plugged(source: int) -> str:
                    address = endpoint(source, port=r'quote \" )', indent="            ", inline=inline_source)
                    if inline_state:
                        return f"Plugged(source: {address})"
                    return f"Plugged(\n            source: {address},\n          )"

                kept_jack = jack(kept_dest, plugged(2), inline=inline_jack)
                bare_jack = jack(bare_dest, "Bare", inline=inline_jack)
                original = scene(
                    tools,
                    jack(removed_dest, plugged(2), inline=inline_jack)
                    + jack(dest, plugged(16), inline=inline_jack)
                    + kept_jack + bare_jack,
                )
                copied = root / "test copy.ron"
                result = self.run_strip(root / "saved scene.ron", copied, original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("removed 5 tools", result.stdout)
                expected_jacks = jack(dest, "Bare", inline=inline_jack) + kept_jack + bare_jack
                self.assertEqual(copied.read_text(), scene(kept, expected_jacks))

    def test_comments_between_jack_fields(self) -> None:
        kept = tool(1, "hana.fixture")
        tools = kept + tool(2, "hana.output")
        dest = endpoint(1, port=r'http://fixture/*port*/ \"', indent="          ", inline=True)
        changed_dest = endpoint(1, port="changed", indent="          ", inline=True)
        source = endpoint(2, port="image", indent="", inline=True)
        for layout, comment, inline in (
            ("multiline line comment", "// Keep this comment.\n          ", False),
            ("multiline block comment", "/* Keep\n             this comment. */\n          ", False),
            ("compact line comment", "// Keep this comment.\n          ", True),
            ("one-line block comment", "/* Keep /* nested */ comment. */ ", True),
        ):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                kept_jack = jack(dest, "Bare", inline=inline).replace("state:", f"{comment}state:")
                plugged = f"Plugged(source: {source})"
                to_bare = jack(changed_dest, plugged, inline=inline).replace("state:", f"{comment}state:")
                original = scene(tools, kept_jack + to_bare)
                copied = root / "copy.ron"
                result = self.run_strip(root / "saved.ron", copied, original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(copied.read_text(), scene(kept, kept_jack + to_bare.replace(plugged, "Bare")))

    def test_retains_jack_endpoints_that_survive(self) -> None:
        safe = endpoint(1, port="image", indent="", inline=True)
        removed = endpoint(2, port="image", indent="", inline=True)
        kept = tool(1, "hana.fixture")
        tools = kept + tool(2, "hana.output")
        for before, after in (
            (f"Normalled(normal: {removed})", "Bare"),
            (f"PluggedOverNormal(source: {removed}, normal: {safe})", f"Normalled(normal: {safe})"),
            (f"PluggedOverNormal(source: {safe}, normal: {removed})", f"Plugged(source: {safe})"),
            (f"PluggedOverNormal(source: {removed}, normal: {removed})", "Bare"),
        ):
            with self.subTest(state=before), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                copied = root / "copy.ron"
                original = scene(tools, jack(safe, before, inline=True))
                result = self.run_strip(root / "saved.ron", copied, original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(copied.read_text(), scene(kept, jack(safe, after, inline=True)))

    def test_malformed_jack_names_its_line(self) -> None:
        destination = endpoint(1, port="image", indent="          ", inline=True)
        for label, bad_jack in (
            ("destination", jack('(tool: ("bad"), port: ("image"))', "Bare", inline=True)),
            ("source", jack(destination, "Plugged(source: (tool: ()))", inline=True)),
        ):
            with self.subTest(field=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                original = scene(tool(1, "hana.fixture"), bad_jack)
                number = original[:original.index(bad_jack)].count("\n") + 1
                copied = root / "copy.ron"
                result = self.run_strip(root / "saved.ron", copied, original)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"line {number}: cannot parse input jack", result.stderr)
                self.assertFalse(copied.exists())

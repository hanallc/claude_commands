"""Check the scene copy at the command line."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.hana_shot.strip_scene import strip_scene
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


def jack(destination: str, state: str, *, inline: bool, comment: str = "") -> str:
    if inline:
        return f"        (destination: {destination}, {comment}state: {state}),\n"
    return f"        (\n          destination: {destination},\n          {comment}state: {state},\n        ),\n"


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
            + tool(14, "hana_mimesis.camera") + tool(15, "hana.fixture", owner=14)
            + tool(16, "hana.fixture", owner=15)
        )
        for label, inline_destination, inline_source, inline_state, inline_jack, comment in (
            ("multiline", False, False, False, False, ""),
            ("single-line destination", True, False, False, False, ""),
            ("single-line source", False, True, False, False, ""),
            ("single-line Plugged state", False, True, True, False, ""),
            ("single-line jack", True, True, True, True, ""),
            ("multiline line comment", True, True, True, False, "// Keep this comment.\n          "),
            ("multiline block comment", True, True, True, False, "/* Keep\n             this comment. */\n          "),
            ("compact line comment", True, True, True, True, "// Keep this comment.\n          "),
            ("one-line block comment", True, True, True, True, "/* Keep /* nested */ comment. */ "),
        ):
            with self.subTest(layout=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                dest = endpoint(1, port="image", indent="          ", inline=inline_destination)
                kept_dest = endpoint(1, port="background", indent="          ", inline=inline_destination)
                removed_dest = endpoint(12, port="dropped", indent="          ", inline=inline_destination)
                bare_dest = endpoint(2, port=r'http://fixture/*port*/ \"', indent="          ", inline=inline_destination)

                def plugged(source: int) -> str:
                    address = endpoint(source, port=r'quote \" )', indent="            ", inline=inline_source)
                    if inline_state:
                        return f"Plugged(source: {address})"
                    return f"Plugged(\n            source: {address},\n          )"

                kept_jack = jack(kept_dest, plugged(2), inline=inline_jack)
                bare_jack = jack(bare_dest, "Bare", inline=inline_jack, comment=comment)
                original = scene(
                    tools,
                    jack(removed_dest, plugged(2), inline=inline_jack)
                    + jack(dest, plugged(16), inline=inline_jack, comment=comment)
                    + kept_jack + bare_jack,
                )
                copied = root / "test copy.ron"
                result = self.run_strip(root / "saved scene.ron", copied, original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("removed 5 tools", result.stdout)
                expected_jacks = jack(dest, "Bare", inline=inline_jack, comment=comment) + kept_jack + bare_jack
                self.assertEqual(copied.read_text(), scene(kept, expected_jacks))

    def test_keeps_screen_members_and_disconnects_capture_and_output(self) -> None:
        def member(number: int, definition: str, setting: str, switch: str) -> str:
            return f"""\
    {number}: (
      components: {{
        "hana_catalyst::assembly::OwnedByAssembly": (
          assembly: (1),
        ),
        "hana_catalyst::identity::Tool<Fixture>": (
          id: ({number}),
          definition: "{definition}",
          settings: (
            {setting},
            label: NeverSeen,
          ),
        ),
        "hana_catalyst::switch::SwitchSlider": {switch},
      }},
    ),
"""

        def cable(dest: int, source: int, port: str) -> str:
            address = endpoint(source, port="image", indent="", inline=True)
            return jack(endpoint(dest, port=port, indent="", inline=True), f"Plugged(source: {address})", inline=True)

        def bare(dest: int, port: str) -> str:
            return jack(endpoint(dest, port=port, indent="", inline=True), "Bare", inline=True)

        capture = "hana_mimesis.screen_source"
        output = "hana.output"
        kept = (tool(4, "hana.assembly.rounded_box", owner=1) + tool(5, "hana.shape", owner=4)
                + tool(6, "hana.color", owner=4) + tool(1, "hana.assembly.screen") + tool(7, "hana.effects"))
        connected = (member(2, capture, 'device: Selected((name: "Monitor"))', "On")
                     + member(3, output, 'target: (\n              intent: Desired((id: (7))),\n            )', "On"))
        disconnected = (member(2, capture, "device: Unselected", "Off")
                        + member(3, output, "target: (\n              intent: Unbound,\n            )", "Off"))
        outside = tool(8, "hana_mimesis.camera") + tool(9, output) + tool(10, capture)
        untouched = cable(5, 6, "color") + cable(1, 5, "shape") + cable(7, 1, "screen")
        original = scene(kept + connected + outside,
                         cable(2, 6, "on") + cable(3, 6, "on") + cable(3, 5, "image") + cable(7, 2, "capture")
                         + cable(7, 3, "output") + cable(7, 8, "camera") + cable(9, 10, "image") + untouched)
        expected = scene(kept + disconnected,
                         bare(2, "on") + bare(3, "on") + bare(3, "image") + bare(7, "capture")
                         + bare(7, "output") + bare(7, "camera") + untouched)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copied = root / "copy.ron"
            result = self.run_strip(root / "saved.ron", copied, original)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(copied.read_bytes(), expected.encode())

    def test_rejects_screen_capture_without_device(self) -> None:
        tools = tool(1, "hana.assembly.screen") + tool(17, "hana_mimesis.screen_source", owner=1)
        original = scene(tools, "")
        message = "tool 17: missing device field"
        with self.assertRaisesRegex(ValueError, message):
            _ = strip_scene(original)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copied = root / "copy.ron"
            result = self.run_strip(root / "saved.ron", copied, original)
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)
            self.assertFalse(copied.exists())

    def test_keeps_screens_without_capture_or_output(self) -> None:
        tools = tool(1, "hana.assembly.screen") + tool(2, "hana.assembly.screen") + tool(3, "hana.shape", owner=2)
        original = scene(tools, jack('(tool: (2), port: ("image"))',
                                     'Plugged(source: (tool: (3), port: ("image")))', inline=True))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            copied = root / "copy.ron"
            result = self.run_strip(root / "saved.ron", copied, original)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(copied.read_bytes(), original.encode())

    def test_removes_the_outermost_assembly_that_owns_a_camera(self) -> None:
        kept = tool(9, "hana.effects")
        viewfinder = "hana.assembly.viewfinder"
        for outer in (viewfinder, "hana.assembly.screen"):
            with self.subTest(outer=outer), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                copied = root / "copy.ron"
                nested = tool(2, viewfinder, owner=1) if outer != viewfinder else ""
                camera = tool(3, "hana_mimesis.camera", owner=2 if nested else 1)
                tools = camera + nested + tool(1, outer) + tool(4, "hana.shape", owner=1) + kept
                dest = '(tool: (9), port: ("image"))'
                jacks = (jack(dest, 'Plugged(source: (tool: (4), port: ("image")))', inline=True)
                         + jack('(tool: (1), port: ("on"))', 'Plugged(source: (tool: (9), port: ("on")))', inline=True)
                         + jack('(tool: (3), port: ("on"))', 'Plugged(source: (tool: (4), port: ("on")))', inline=True))
                result = self.run_strip(root / "saved.ron", copied, scene(tools, jacks))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(copied.read_bytes(), scene(kept, jack(dest, "Bare", inline=True)).encode())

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

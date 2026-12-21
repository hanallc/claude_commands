"""Remove cameras and the entire outermost assembly that owns each camera.

Keep other Screens, even those without Capture or Output members.
Disconnect Screen Capture and Output members before switching them off and clearing their devices and targets.
Remove Screen Capture and Output tools outside Screens with their descendants and cables.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import sys

SCREEN = "hana.assembly.screen"
CAPTURE = "hana_mimesis.screen_source"
OUTPUT = "hana.output"
CAMERA = "hana_mimesis.camera"
SWITCH = '"hana_catalyst::switch::SwitchSlider"'

# Each endpoint uses the same tool and port fields.
ENDPOINT = (
    r'\(\s*tool\s*:\s*\(\s*(?P<{}>[0-9]+)\s*,?\s*\)\s*,\s*'
    + r'port\s*:\s*\(\s*"(?:[^"\\]|\\.)*"\s*,?\s*\)\s*,?\s*\)'
)
JACK_LIST = re.compile(r"^      input_jacks:\s*\[", re.MULTILINE)
JACK_LIST_END = re.compile(r"\s*]")
JACK_TEXT_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*|]')
BLOCK_COMMENT_DELIMITER = re.compile(r"/\*|\*/")
JACK = re.compile(
    rf"\s*(?P<opening>\()\s*destination\s*:\s*{ENDPOINT.format('destination')}\s*,\s*state\s*:\s*"
    + rf"(?P<state>Bare|Plugged\s*\(\s*source\s*:\s*{ENDPOINT.format('source')}\s*,?\s*\)"
    + rf"|Normalled\s*\(\s*normal\s*:\s*{ENDPOINT.format('normal')}\s*,?\s*\)"
    + rf"|PluggedOverNormal\s*\(\s*source\s*:\s*(?P<cable>{ENDPOINT.format('override_source')})"
    + rf"\s*,\s*normal\s*:\s*(?P<retained>{ENDPOINT.format('retained_normal')})\s*,?\s*\))"
    + r"\s*,?\s*\)(?:\s*,|(?=\s*]))",
)


@dataclass(frozen=True)
class JackListEdit:
    body_start: int
    body_end: int
    replacement: str


def block_comment_end(scene: str, start: int) -> int:
    depth = 1
    for delimiter in BLOCK_COMMENT_DELIMITER.finditer(scene, start + 2):
        depth += 1 if delimiter[0] == "/*" else -1
        if depth == 0:
            return delimiter.end()
    line = scene.count("\n", 0, start) + 1
    raise ValueError(f"line {line}: unclosed block comment in input jacks")


def mask_jack_comments(scene: str, start: int) -> str:
    """Replace jack comments with spaces and keep the original offsets."""
    parts: list[str] = []
    copied = 0
    pos = start
    while token := JACK_TEXT_TOKEN.search(scene, pos):
        pos = token.end()
        if token[0] == "]":
            break
        if token[0].startswith('"'):
            continue
        if token[0] == "/*":
            pos = block_comment_end(scene, token.start())
        parts.extend((scene[copied:token.start()], re.sub(r"[^\n]", " ", scene[token.start():pos])))
        copied = pos
    if not parts:
        return scene
    parts.append(scene[copied:])
    return "".join(parts)


def blocks(lines: list[str], start: int, end: int, indent: str) -> list[tuple[int, int]]:
    """Return (first, last) line index pairs of blocks opened at `indent`."""
    out: list[tuple[int, int]] = []
    i = start
    while i < end:
        line = lines[i]
        if line.startswith(indent) and not line.startswith(indent + " ") and line.rstrip().endswith("("):
            j = i + 1
            while j < end and not lines[j].startswith(indent + ")"):
                j += 1
            if j == end:
                raise ValueError(f"line {i + 1}: entity has no closing parenthesis")
            out.append((i, j))
            i = j + 1
        else:
            i += 1
    return out


def strip_jacks(scene: str, removed: set[int], disconnected: set[int]) -> JackListEdit:
    unavailable = removed | disconnected
    jack_list = JACK_LIST.search(scene)
    if jack_list is None:
        raise ValueError("no input_jacks list")
    pos = jack_list.end()
    masked = mask_jack_comments(scene, pos)
    parts: list[str] = []
    while (closing := JACK_LIST_END.match(masked, pos)) is None:
        jack = JACK.match(masked, pos)
        if jack is None:
            remainder = masked[pos:]
            start = pos + len(remainder) - len(remainder.lstrip())
            line = scene.count("\n", 0, start) + 1
            raise ValueError(f"line {line}: cannot parse input jack")
        pos = jack.end()
        dest = int(jack["destination"])
        if dest in removed:
            before_jack = slice(jack.start(), jack.start("opening"))
            if scene[before_jack] != masked[before_jack]:
                parts.append(scene[before_jack])
            continue
        source_text = jack["source"] or jack["override_source"]
        normal_text = jack["normal"] or jack["retained_normal"]
        source_removed = source_text is not None and int(source_text) in removed
        normal_removed = normal_text is not None and int(normal_text) in unavailable
        if dest in disconnected or (source_text is not None and int(source_text) in disconnected):
            parts.extend((scene[jack.start():jack.start("state")], "Bare", scene[jack.end("state"):pos]))
            continue
        if not source_removed and not normal_removed:
            parts.append(scene[jack.start():pos])
            continue
        state = "Bare"
        if source_removed and jack["retained"] is not None and not normal_removed:
            address = scene[jack.start("retained"):jack.end("retained")]
            state = f"Normalled(normal: {address})"
        elif normal_removed and jack["cable"] is not None and not source_removed:
            address = scene[jack.start("cable"):jack.end("cable")]
            state = f"Plugged(source: {address})"
        parts.extend((scene[jack.start():jack.start("state")], state, scene[jack.end("state"):pos]))
        if state == "Bare" and source_removed:
            print(f"bare jack into tool {dest} from removed {source_text}")
    body_end = closing.end() - 1
    parts.append(scene[pos:body_end])
    return JackListEdit(jack_list.end(), body_end, "".join(parts))


@dataclass(frozen=True)
class SceneTool:
    first: int
    last: int
    definition: str


def descendants(roots: set[int], children: dict[int, list[int]]) -> set[int]:
    found = roots.copy()
    pending = list(roots)
    while pending:
        for child in children.get(pending.pop(), []):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


def switch_off(lines: list[str], definition: str, number: int) -> list[str]:
    """Replace the complete setting, including nested device or target fields."""
    capture = definition == CAPTURE
    field = "device" if capture else "target"
    value = "Unselected" if capture else "(\n              intent: Unbound,\n            )"
    switch = f"        {SWITCH}: Off,"
    for i, line in enumerate(lines):
        if line.startswith(f"        {SWITCH}:"):
            lines[i] = switch
            break
    else:
        lines.insert(-2, switch)
    for i, line in enumerate(lines):
        if line.startswith(f"            {field}:"):
            end = i + 1
            while lines[end].startswith(("              ", "            )")):
                end += 1
            lines[i:end] = [f"            {field}: {value},"]
            return lines
    raise ValueError(f"tool {number}: missing {field} field")


def strip_scene(scene: str) -> tuple[str, int]:
    lines = scene.split("\n")
    ent_start = next((i for i, line in enumerate(lines) if line == "  entities: {"), None)
    if ent_start is None:
        raise ValueError("no entities map")
    ent_end = next((i for i in range(ent_start + 1, len(lines)) if lines[i].startswith("  }")), None)
    if ent_end is None:
        raise ValueError(f"line {ent_start + 1}: entities map has no closing brace")
    ents = blocks(lines, ent_start + 1, ent_end, "    ")
    tools: dict[int, SceneTool] = {}
    children: dict[int, list[int]] = {}
    owners: dict[int, int] = {}
    for a, b in ents:
        text = "\n".join(lines[a : b + 1])
        tid = re.search(r'Tool<[^>]*(?:<[^>]*>)?[^>]*>": \(\n\s*id: \((\d+)\)', text)
        if not tid:
            continue
        number = int(tid[1])
        dfn = re.search(r'definition: "([^"]*)"', text)
        tools[number] = SceneTool(a, b, dfn[1] if dfn else "")
        if owner := re.search(r'OwnedByAssembly": \(\n\s*assembly: \((\d+)\)', text):
            owners[number] = int(owner[1])
            children.setdefault(owners[number], []).append(number)
    screens = descendants({n for n, tool in tools.items() if tool.definition == SCREEN}, children)
    devices = {n for n, tool in tools.items() if tool.definition in (CAPTURE, OUTPUT)}
    # A camera invalidates every enclosing assembly, including its other branches.
    camera_family = {n for n, tool in tools.items() if tool.definition == CAMERA}
    pending = list(camera_family)
    while pending:
        number = pending.pop()
        if number in owners and (parent := owners[number]) in tools and parent not in camera_family:
            camera_family.add(parent)
            pending.append(parent)
    removed = descendants(camera_family | (devices - screens), children)
    disconnected = (devices & screens) - removed
    # A cable on the on port overrides the saved slider.
    jacks = strip_jacks(scene, removed, disconnected)
    entity_start = sum(len(line) + 1 for line in lines[:ent_start + 1])
    entity_end = entity_start + sum(len(line) + 1 for line in lines[ent_start + 1:ent_end])
    kept: list[str] = []
    cursor = ent_start + 1
    for number, tool in tools.items():
        if number in removed or number in disconnected:
            kept.extend(lines[cursor:tool.first])
            cursor = tool.last + 1
            if number in removed:
                print(f"drop tool {number} {tool.definition}")
            else:
                kept.extend(switch_off(lines[tool.first:cursor], tool.definition, number))
    kept.extend(lines[cursor:ent_end])
    entities = "".join(f"{line}\n" for line in kept)
    parts: list[str] = []
    pos = 0
    for start, end, replacement in sorted((
        (jacks.body_start, jacks.body_end, jacks.replacement),
        (entity_start, entity_end, entities),
    )):
        parts.extend((scene[pos:start], replacement))
        pos = end
    parts.append(scene[pos:])
    return "".join(parts), len(removed)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: strip_scene.py <source> <destination>", file=sys.stderr)
        return 2
    src, dst = map(Path, argv)
    try:
        stripped, removed = strip_scene(src.read_text())
        _ = dst.write_text(stripped)
    except (OSError, ValueError) as error:
        print(f"strip_scene.py: {src}: {error}", file=sys.stderr)
        return 1
    print(f"removed {removed} tools")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

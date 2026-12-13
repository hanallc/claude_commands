"""Copy a Hana scene without screen sources, cameras, Output tools and Screen assemblies."""

from pathlib import Path
import re
import sys

UNSAFE = {
    "hana_mimesis.screen_source",
    "hana_mimesis.camera",
    "hana.output",
    "hana.assembly.screen",
}

# Each endpoint uses the same tool and port fields.
ENDPOINT = (
    r'\(\s*tool\s*:\s*\(\s*(?P<{}>[0-9]+)\s*,?\s*\)\s*,\s*'
    + r'port\s*:\s*\(\s*"(?:[^"\\]|\\.)*"\s*,?\s*\)\s*,?\s*\)'
)
JACK_LIST = re.compile(r"^      input_jacks:\s*\[", re.MULTILINE)
JACK_LIST_END = re.compile(r"\s*]")
JACK = re.compile(
    rf"\s*\(\s*destination\s*:\s*{ENDPOINT.format('destination')}\s*,\s*state\s*:\s*"
    + rf"(?P<state>Bare|Plugged\s*\(\s*source\s*:\s*{ENDPOINT.format('source')}\s*,?\s*\)"
    + rf"|Normalled\s*\(\s*normal\s*:\s*{ENDPOINT.format('normal')}\s*,?\s*\)"
    + rf"|PluggedOverNormal\s*\(\s*source\s*:\s*(?P<cable>{ENDPOINT.format('override_source')})"
    + rf"\s*,\s*normal\s*:\s*(?P<retained>{ENDPOINT.format('retained_normal')})\s*,?\s*\))"
    + r"\s*,?\s*\)(?:\s*,|(?=\s*]))",
)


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


def strip_jacks(scene: str, removed: set[int]) -> tuple[int, int, str]:
    jack_list = JACK_LIST.search(scene)
    if jack_list is None:
        raise ValueError("no input_jacks list")
    pos = jack_list.end()
    parts: list[str] = []
    while JACK_LIST_END.match(scene, pos) is None:
        jack = JACK.match(scene, pos)
        if jack is None:
            remainder = scene[pos:]
            start = pos + len(remainder) - len(remainder.lstrip())
            line = scene.count("\n", 0, start) + 1
            raise ValueError(f"line {line}: cannot parse input jack")
        pos = jack.end()
        dest = int(jack["destination"])
        if dest in removed:
            continue
        source_text = jack["source"] or jack["override_source"]
        normal_text = jack["normal"] or jack["retained_normal"]
        source_removed = source_text is not None and int(source_text) in removed
        normal_removed = normal_text is not None and int(normal_text) in removed
        if not source_removed and not normal_removed:
            parts.append(jack[0])
            continue
        state = "Bare"
        if source_removed and jack["retained"] is not None and not normal_removed:
            state = f"Normalled(normal: {jack['retained']})"
        elif normal_removed and jack["cable"] is not None and not source_removed:
            state = f"Plugged(source: {jack['cable']})"
        parts.extend((scene[jack.start():jack.start("state")], state, scene[jack.end("state"):pos]))
        if state == "Bare" and source_removed:
            print(f"bare jack into tool {dest} from removed {source_text}")
    return jack_list.end(), pos, "".join(parts)


def strip_scene(scene: str) -> tuple[str, int]:
    lines = scene.split("\n")
    ent_start = next((i for i, line in enumerate(lines) if line == "  entities: {"), None)
    if ent_start is None:
        raise ValueError("no entities map")
    ent_end = next((i for i in range(ent_start + 1, len(lines)) if lines[i].startswith("  }")), None)
    if ent_end is None:
        raise ValueError(f"line {ent_start + 1}: entities map has no closing brace")
    ents = blocks(lines, ent_start + 1, ent_end, "    ")
    info: list[tuple[int, int, int | None, str | None, int | None]] = []
    for a, b in ents:
        text = "\n".join(lines[a : b + 1])
        tid = re.search(r"Tool<[^>]*(?:<[^>]*>)?[^>]*>\": \(\n\s*id: \((\d+)\)", text)
        dfn = re.search(r'definition: "([^"]*)"', text)
        own = re.search(r"OwnedByAssembly\": \(\n\s*assembly: \((\d+)\)", text)
        info.append(
            (
                a,
                b,
                int(tid.group(1)) if tid else None,
                dfn.group(1) if dfn else None,
                int(own.group(1)) if own else None,
            )
        )
    removed = {t for _, _, t, d, _ in info if d in UNSAFE and t is not None}
    changed = True
    while changed:
        changed = False
        for _, _, t, _, o in info:
            if o in removed and t is not None and t not in removed:
                removed.add(t)
                changed = True
    drop_lines: set[int] = set()
    for a, b, t, d, _ in info:
        if t in removed:
            drop_lines.update(range(a, b + 1))
            print(f"drop tool {t} {d}")
    jack_start, jack_end, jacks = strip_jacks(scene, removed)
    entity_start = sum(len(line) + 1 for line in lines[:ent_start + 1])
    entity_end = entity_start + sum(len(line) + 1 for line in lines[ent_start + 1:ent_end])
    entities = "".join(f"{lines[i]}\n" for i in range(ent_start + 1, ent_end) if i not in drop_lines)
    parts: list[str] = []
    pos = 0
    for start, end, replacement in sorted(((jack_start, jack_end, jacks), (entity_start, entity_end, entities))):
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

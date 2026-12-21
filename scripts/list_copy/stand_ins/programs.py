"""The model programs and the address program of a sealed copy."""
from __future__ import annotations

import json
import sys
from typing import cast

sys.path.insert(0, "/sealed/stand_ins")
import outbox  # noqa: E402  # pyright: ignore[reportImplicitRelativeImport]

type Json = dict[str, object]


def _field(value: object, name: str) -> object:
    return value.get(name) if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]


def _asked_parts(prompt: str) -> list[int]:
    """Read the numbers of the text parts in the JSON on the last line of a part review request."""
    try:
        request = cast(object, json.loads(prompt.splitlines()[-1]))
    except (IndexError, ValueError):
        return []
    parts = _field(request, "parts")
    return [int(number) for number in parts] if isinstance(parts, dict) else []  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _passing(schema: object) -> object:
    """Give the smallest value that the schema accepts: no failure, no question. A list of types includes null."""
    choices = _field(schema, "enum")
    if isinstance(choices, list) and choices:
        return choices[0]  # pyright: ignore[reportUnknownVariableType]
    kind = _field(schema, "type")
    if isinstance(kind, list):
        return None
    match kind:
        case "object":
            fields = _field(schema, "properties")
            assert isinstance(fields, dict)
            return {name: _passing(field) for name, field in fields.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        case "array":
            return []
        case "boolean":
            return True
        case "integer" | "number":
            return 0
        case _:
            return ""


def main(name: str, arguments: list[str]) -> int:
    if name == "tailscale":
        if arguments[:1] == ["ip"]:
            print("127.0.0.1" if "-6" not in arguments else "::1")
            return 0
        return 1
    if "--json-schema" not in arguments:
        outbox.write(name, arguments, "", "refused")
        print("no model session runs in a sealed copy", file=sys.stderr)
        return 1
    schema = cast(object, json.loads(arguments[arguments.index("--json-schema") + 1]))
    passing = _passing(schema)
    rows = _field(_field(schema, "properties"), "parts")
    if isinstance(passing, dict) and rows is not None:
        row = _passing(_field(rows, "items"))
        assert isinstance(row, dict)
        passing["parts"] = [{**row, "number": number} for number in _asked_parts(arguments[-1])]
    answer = json.dumps({"is_error": False, "structured_output": passing})
    outbox.write(name, arguments, "", answer)
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))

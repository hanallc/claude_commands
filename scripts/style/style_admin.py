#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Deterministic style guideline admin operations."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import cast

from scripts.style import _rule_request
from scripts.style.style_reader import json_integer, json_list, json_object, json_text
from scripts.style.style_rules import HISTORY_DIR, NATE_STYLE_DIR, HistoryRow

RUST_STYLE_DIR = NATE_STYLE_DIR / "rust"


def load_jsonl(path: Path) -> list[HistoryRow]:
    rows: list[HistoryRow] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        parsed: object = json.loads(line)  # pyright: ignore[reportAny]
        rows.append(cast("HistoryRow", parsed))
    return rows


def write_jsonl(path: Path, rows: list[HistoryRow]) -> None:
    if not rows:
        path.unlink(missing_ok=True)
        return
    replace_text(path, "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))


def replace_text(path: Path, text: str) -> None:
    """Publish a complete rewrite without truncating the previous file."""
    descriptor, filename = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            _ = stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_change(name: str, change: str | dict[str, str]) -> None:
    files = {str(path): load_jsonl(path) for path in sorted(HISTORY_DIR.glob("*.jsonl"))}
    history = {path: [[unit.get("guideline_id", "") for unit in row.get("reviewed_units", [])]
                      for row in rows] for path, rows in files.items()}
    plan = _rule_request.read("rule_change", directory=str(RUST_STYLE_DIR), name=name, change=change,
                              markdown={str(path): path.read_text() for path in NATE_STYLE_DIR.rglob("*.md")},
                              history=history)
    if "refusal" in plan:
        raise SystemExit(json_text(plan["refusal"]))
    old = json_text(plan["old"])
    source = RUST_STYLE_DIR / old
    action = json_object(plan["action"])
    front = json_object(plan["front"])
    for path, text in front.items():
        replace_text(Path(path), json_text(text))
    if "delete" in action:
        source.unlink(missing_ok=True)
    elif action["move"]:
        _ = source.rename(RUST_STYLE_DIR / json_text(action["new"]))
    edits = json_object(plan["history"])
    entries = removed = 0
    for path, edit in edits.items():
        rows = files[path]
        changes = json_object(edit)
        affected: set[int] = set()
        for pair in reversed(json_list(changes["units"])):
            run, unit = map(json_integer, json_list(pair))
            affected.add(run)
            row = rows[run]
            if "reviewed_units" not in row:
                raise KeyError("reviewed_units")
            reviewed = row["reviewed_units"]
            if "delete" in action:
                del reviewed[unit]
            else:
                reviewed[unit]["guideline_id"] = json_text(action["replacement"])
            entries += 1
        for index in reversed(json_list(changes["runs"])):
            del rows[json_integer(index)]
            removed += int(json_integer(index) in affected)
        write_jsonl(Path(path), rows)
    links = json_object(plan["links"])
    for path, text in links.items():
        replace_text(Path(path), json_text(text))
    if "delete" in action:
        print(f"Deleted: {old}")
        print(f".history files updated: {len(edits)}")
        print(f".history entries removed: {entries}")
        print(f"Run records removed: {removed}")
        print(f"see_also frontmatter cleaned: {len(front)} file(s), {json_integer(plan['references'])} reference(s)")
        print(f"Obsidian files updated: {len(links)}")
    else:
        print(f"Renamed: {old} -> {json_text(action['new'])}")
        print(f".history files updated: {len(edits)}")
        print(f".history entries updated: {entries}")
        print(f"Obsidian files updated: {len(links)} (covers see_also frontmatter)")


def run_rename(old_name: str, new_name: str) -> None:
    return _publish_change(old_name, {"rename": new_name})


def run_delete(style_name: str) -> None:
    return _publish_change(style_name, "delete")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    rename = subparsers.add_parser("rename")
    _ = rename.add_argument("old_name")
    _ = rename.add_argument("new_name")

    delete = subparsers.add_parser("delete")
    _ = delete.add_argument("style_name")

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    command: str = str(args.command)  # pyright: ignore[reportAny]
    if command == "rename":
        old_name: str = str(args.old_name)  # pyright: ignore[reportAny]
        new_name: str = str(args.new_name)  # pyright: ignore[reportAny]
        run_rename(old_name, new_name)
        return
    style_name: str = str(args.style_name)  # pyright: ignore[reportAny]
    run_delete(style_name)


if __name__ == "__main__":
    main()

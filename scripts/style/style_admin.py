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
import re
import tempfile
from pathlib import Path
from typing import cast

from scripts.style import _rule_request, style_config
from scripts.style.style_reader import json_integer, json_list, json_object, json_text
from scripts.style.style_rules import HISTORY_DIR, NATE_STYLE_DIR, HistoryRow

RUST_STYLE_DIR = NATE_STYLE_DIR / "rust"


def replace_wikilinks_for_rename(text: str, old_stem: str, new_stem: str) -> str:
    return text.replace(f"[[{old_stem}]]", f"[[{new_stem}]]").replace(f"[[{old_stem}|", f"[[{new_stem}|")


def replace_wikilinks_for_delete(text: str, stem: str) -> str:
    text = re.sub(rf"\[\[{re.escape(stem)}\|([^\]]+)\]\]", r"\1", text)
    text = re.sub(rf"\[\[{re.escape(stem)}\]\]", stem, text)
    return text


def resolve_source_name(name: str) -> str:
    """Resolve a style filename, auto-appending .md if missing and that file exists."""
    as_given = RUST_STYLE_DIR / name
    if as_given.exists():
        return name
    if not name.endswith(".md"):
        with_suffix = f"{name}.md"
        if (RUST_STYLE_DIR / with_suffix).exists():
            return with_suffix
    raise SystemExit(f"Source style file not found: {name}")


def ensure_md_suffix(name: str) -> str:
    """Append .md to a target name if it isn't already there."""
    return name if name.endswith(".md") else f"{name}.md"


def strip_frontmatter_see_also(text: str, stem: str) -> tuple[str, int]:
    """Remove `see_also` references to `stem` from the frontmatter only.
    Handles both single-value (`see_also: "[[stem]]"`) and list-item
    (`  - "[[stem]]"`) forms. Returns (new_text, references_removed).
    Body content is not touched — callers do that separately."""
    if not text.startswith("---"):
        return text, 0
    # Split into [pre-fm, frontmatter, rest]
    parts = text.split("---\n", 2)
    if len(parts) < 3:
        return text, 0
    _, frontmatter, rest = parts

    single_re = re.compile(
        rf'^see_also:\s*"?\[\[{re.escape(stem)}(\|[^\]]+)?\]\]"?\s*$'
    )
    list_item_re = re.compile(
        rf'^\s*-\s*"?\[\[{re.escape(stem)}(\|[^\]]+)?\]\]"?\s*$'
    )
    key_re = re.compile(r"^[a-z_]+:")

    removed = 0
    new_lines: list[str] = []
    in_see_also_list = False
    for line in frontmatter.splitlines():
        if single_re.match(line):
            removed += 1
            in_see_also_list = False
            continue
        if in_see_also_list and list_item_re.match(line):
            removed += 1
            continue
        if re.match(r"^see_also:\s*$", line):
            in_see_also_list = True
        elif key_re.match(line):
            in_see_also_list = False
        new_lines.append(line)

    if removed == 0:
        return text, 0
    new_frontmatter = "\n".join(new_lines)
    if not new_frontmatter.endswith("\n"):
        new_frontmatter += "\n"
    new_text = f"---\n{new_frontmatter}---\n{rest}"
    return new_text, removed


def remove_see_also_references(stem: str) -> tuple[int, int]:
    """Strip see_also references to `stem` from every style file's frontmatter."""
    files_updated = 0
    references_removed = 0
    for path in sorted(NATE_STYLE_DIR.rglob("*.md")):
        original = path.read_text()
        rewritten, removed = strip_frontmatter_see_also(original, stem)
        if removed:
            replace_text(path, rewritten)
            files_updated += 1
            references_removed += removed
    return files_updated, references_removed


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


def update_history_for_rename(old_guideline_id: str, new_guideline_id: str) -> tuple[int, int]:
    files_changed = 0
    entries_updated = 0
    for path in sorted(HISTORY_DIR.glob("*.jsonl")):
        rows = load_jsonl(path)
        changed = False
        for row in rows:
            for reviewed in row.get("reviewed_units", []):
                if reviewed.get("guideline_id") == old_guideline_id:
                    reviewed["guideline_id"] = new_guideline_id
                    entries_updated += 1
                    changed = True
        if changed:
            write_jsonl(path, rows)
            files_changed += 1
    return files_changed, entries_updated


def update_history_for_delete(guideline_id: str) -> tuple[int, int, int]:
    files_changed = 0
    entries_removed = 0
    runs_removed = 0
    for path in sorted(HISTORY_DIR.glob("*.jsonl")):
        rows = load_jsonl(path)
        new_rows: list[HistoryRow] = []
        changed = False
        for row in rows:
            reviewed_units = row.get("reviewed_units", [])
            kept_units = [reviewed for reviewed in reviewed_units if reviewed.get("guideline_id") != guideline_id]
            removed_here = len(reviewed_units) - len(kept_units)
            if removed_here:
                entries_removed += removed_here
                changed = True
            if kept_units:
                row["reviewed_units"] = kept_units
                new_rows.append(row)
            else:
                if removed_here:
                    runs_removed += 1
                    changed = True
        if changed:
            write_jsonl(path, new_rows)
            files_changed += 1
    return files_changed, entries_removed, runs_removed


def update_markdown_wikilinks_for_rename(old_stem: str, new_stem: str) -> int:
    updated = 0
    for path in sorted(NATE_STYLE_DIR.rglob("*.md")):
        original = path.read_text()
        rewritten = replace_wikilinks_for_rename(original, old_stem, new_stem)
        if rewritten != original:
            replace_text(path, rewritten)
            updated += 1
    return updated


def update_markdown_wikilinks_for_delete(stem: str) -> int:
    updated = 0
    for path in sorted(NATE_STYLE_DIR.rglob("*.md")):
        original = path.read_text()
        rewritten = replace_wikilinks_for_delete(original, stem)
        if rewritten != original:
            replace_text(path, rewritten)
            updated += 1
    return updated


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
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        return _publish_change(old_name, {"rename": new_name})
    old_name = (resolve_source_name(old_name) if (RUST_STYLE_DIR / old_name).exists()
                or (RUST_STYLE_DIR / ensure_md_suffix(old_name)).exists() else ensure_md_suffix(old_name))
    new_name = ensure_md_suffix(new_name)
    source = RUST_STYLE_DIR / old_name
    target = RUST_STYLE_DIR / new_name
    if source.exists() and target.exists():
        raise SystemExit(f"Target style file already exists: {new_name}")
    if not source.exists() and not target.is_file():
        raise SystemExit(f"Source style file not found: {old_name}")

    old_guideline_id = f"rust/{old_name}"
    new_guideline_id = f"rust/{new_name}"
    if source.exists():
        _ = source.rename(target)
    history_files, entries_updated = update_history_for_rename(old_guideline_id, new_guideline_id)
    wikilink_files = update_markdown_wikilinks_for_rename(Path(old_name).stem, Path(new_name).stem)

    print(f"Renamed: {old_name} -> {new_name}")
    print(f".history files updated: {history_files}")
    print(f".history entries updated: {entries_updated}")
    print(f"Obsidian files updated: {wikilink_files} (covers see_also frontmatter)")


def run_delete(style_name: str) -> None:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        return _publish_change(style_name, "delete")
    style_name = (resolve_source_name(style_name) if (RUST_STYLE_DIR / style_name).exists()
                  or (RUST_STYLE_DIR / ensure_md_suffix(style_name)).exists() else ensure_md_suffix(style_name))
    source = RUST_STYLE_DIR / style_name

    guideline_id = f"rust/{style_name}"
    stem = Path(style_name).stem
    see_also_files, see_also_refs = remove_see_also_references(stem)

    source.unlink(missing_ok=True)
    history_files, entries_removed, runs_removed = update_history_for_delete(guideline_id)
    wikilink_files = update_markdown_wikilinks_for_delete(stem)

    print(f"Deleted: {style_name}")
    print(f".history files updated: {history_files}")
    print(f".history entries removed: {entries_removed}")
    print(f"Run records removed: {runs_removed}")
    print(f"see_also frontmatter cleaned: {see_also_files} file(s), {see_also_refs} reference(s)")
    print(f"Obsidian files updated: {wikilink_files}")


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

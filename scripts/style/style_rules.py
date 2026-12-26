#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Read style rules and emit focused evaluation units without changing state."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib.git_blob import git_blob_id
from scripts.style import _rule_request
from scripts.style.style_reader import json_integer, json_list, json_object, json_text

RUST_DIR = Path(os.environ.get("STYLE_HISTORY_RUST_DIR", str(Path.home() / "rust")))
NATE_STYLE_DIR = Path(os.environ.get("STYLE_HISTORY_NATE_STYLE_DIR", str(RUST_DIR / "nate_style")))
HISTORY_DIR = NATE_STYLE_DIR / ".history"
LOAD_STYLE_SCRIPT = Path(
    os.environ.get(
        "STYLE_HISTORY_LOAD_STYLE_SCRIPT",
        str(Path.home() / ".claude" / "scripts" / "rust_style" / "load-rust-style.sh"),
    )
)


class Outcome(TypedDict, total=False):
    status: str
    reason: str
    summary: str
    finding_source: str
    skipped_by: str


class ReviewedUnit(TypedDict, total=False):
    guideline_id: str
    outcome: Outcome
    finding_source: str


class HistoryRow(TypedDict, total=False):
    start_time: str
    end_time: str
    reviewed_units: list[ReviewedUnit]
    evaluation_summary: dict[str, object]
    fingerprint: str


@dataclass(frozen=True)
class Unit:
    unit_id: str
    budget_cost: int
    checklist_index: int
    display_name: str
    guideline_ids: tuple[str, ...]
    see_also_guideline_ids: tuple[str, ...]
    pre_filter: str = ""


# Closed grammar: scalar strings, flat lists of scalar strings, and one mapping
# under candidates. No general YAML coercion or implicit continuation is supported.
MetadataValue = str | list[str]
MetadataFields = dict[str, MetadataValue | dict[str, MetadataValue]]


@dataclass(frozen=True)
class RuleFrontmatter:
    """All parsed fields, retaining scalar/list shape and unknown keys for comparison."""

    fields: MetadataFields

    def __getitem__(self, key: str) -> list[str]:
        """The catalog's existing multi-value view; link extraction belongs to consumers."""
        value = self.fields.get(key, [])
        if isinstance(value, dict):
            raise ValueError(f"{key} is a mapping, not scalar values")
        return [value] if isinstance(value, str) else value


def _metadata(path: Path) -> dict[str, object]:
    content = path.read_bytes()
    text = content.decode().replace("\r\n", "\n").replace("\r", "\n")
    return _rule_request.metadata(path, git_blob_id(content), text)


def _evaluation(kind: str, **inputs: object) -> dict[str, object]:
    reply = _rule_request.read("rule_evaluation", evaluation=kind, **inputs)
    if "invalid" in reply:
        raise ValueError(json_text(reply["invalid"]))
    return reply


def parse_frontmatter(path: Path) -> RuleFrontmatter:
    """Parse only column-zero keys, block lists, and a candidates mapping.

    Values are closed quoted strings, flat inline lists, or plain scalars that
    start without a YAML indicator. Blank lines and full-line comments are allowed.
    All other structures, duplicate keys, BOMs and tab indentation are errors.
    Delimiters must occupy their own unindented line. Bodies are not interpreted.
    """
    reply = _metadata(path)
    if "invalid" in reply:
        raise ValueError(json_text(reply["invalid"]))
    return RuleFrontmatter(deepcopy(cast(MetadataFields, json_object(reply["fields"]))))


def list_style_files(project_root: Path) -> list[Path]:
    result = subprocess.run(
        ["zsh", str(LOAD_STYLE_SCRIPT), "--list-files", "--project-root", str(project_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    return [Path(line.strip()) for line in result.stdout.splitlines() if line.strip()]


def _corpus(project_root: Path, files: list[Path]) -> dict[str, object]:
    return {"project": str(project_root), "global_root": str(NATE_STYLE_DIR), "paths": list(map(str, files))}


def _unit(row: dict[str, object]) -> Unit:
    return Unit(json_text(row["unit_id"]), json_integer(row["budget_cost"]), json_integer(row["checklist_index"]),
                json_text(row["display_name"]), tuple(map(json_text, json_list(row["guideline_ids"]))),
                tuple(map(json_text, json_list(row["see_also_guideline_ids"]))), json_text(row["pre_filter"]))


def build_units_from_files(
    style_files: list[Path],
    project_root: Path,
    resolution_corpus: list[Path],
) -> list[Unit]:
    reply = _evaluation("units", corpus=_corpus(project_root, resolution_corpus), files=list(map(str, style_files)))
    return [_unit(json_object(row)) for row in json_list(reply["units"])]


def resolve_focus_targets(requested: list[str], project_root: Path) -> list[Path]:
    """Resolve user-supplied guideline identifiers to absolute style-file paths.

    Accepts any mix of:
      - bare stems (`when-to-split-a-module`)
      - filenames (`when-to-split-a-module.md`)
      - guideline IDs (`rust/when-to-split-a-module.md`)
      - absolute paths
    Raises SystemExit with the first unresolvable entry so the caller can fix input.
    """
    style_files = list_style_files(project_root)
    try:
        reply = _evaluation("focus", corpus=_corpus(project_root, style_files), requested=requested)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    return [Path(json_text(path)) for path in json_list(reply["targets"])]


def focused_units(project_root: Path, requested: list[str]) -> list[Unit]:
    """Build units for an explicit subset of guidelines — read-only, no state writes."""
    targets = resolve_focus_targets(requested, project_root)
    all_files = list_style_files(project_root)
    return build_units_from_files(targets, project_root, all_files)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    focused = subparsers.add_parser(
        "focused-eval",
        help="Read-only: emit one JSON unit per requested guideline (no pending/history state).",
    )
    _ = focused.add_argument("--project-root", required=True)
    _ = focused.add_argument(
        "--guideline",
        action="append",
        required=True,
        help="Guideline to include. Accepts stem, filename, or guideline id. Repeatable.",
    )
    return parser.parse_args()


def _arg_str(args: argparse.Namespace, name: str) -> str:
    value: object = getattr(args, name)  # pyright: ignore[reportAny]
    if not isinstance(value, str):
        raise SystemExit(f"Argument --{name.replace('_', '-')} must be a string.")
    return value


def _arg_str_list(args: argparse.Namespace, name: str) -> list[str]:
    value: object = getattr(args, name)  # pyright: ignore[reportAny]
    if not isinstance(value, list):
        raise SystemExit(f"Argument --{name.replace('_', '-')} must be a list.")
    items: list[str] = []
    for entry in cast(list[object], value):
        if not isinstance(entry, str):
            raise SystemExit(f"Argument --{name.replace('_', '-')} must contain strings.")
        items.append(entry)
    return items


def main() -> None:
    args = parse_args()
    command = _arg_str(args, "command")
    if command == "focused-eval":
        project_root = Path(_arg_str(args, "project_root")).expanduser().resolve()
        units = focused_units(project_root, _arg_str_list(args, "guideline"))
        for unit in units:
            print(json.dumps(
                {
                    "unit_id": unit.unit_id,
                    "display_name": unit.display_name,
                    "guideline_ids": list(unit.guideline_ids),
                    "see_also_guideline_ids": list(unit.see_also_guideline_ids),
                },
                sort_keys=True,
            ))
        return


if __name__ == "__main__":
    main()

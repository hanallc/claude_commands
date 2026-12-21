#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal


FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)
TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
EMPTY_LINE_RE = re.compile(r"\n{3,}")
COMMAND_BODY = "\n## Original Claude Command\n\n"
CODEX_TOOLS = {
    "Agent": "Codex sub-agent",
    "AskUserQuestion": "request_user_input",
    "Bash": "exec_command",
    "Edit": "apply_patch",
    "Read": "sed",
    "Skill": "Codex skill",
    "TodoWrite": "update_plan",
    "Write": "apply_patch",
}
CLAUDE_TOOL_NAMES = (
    "Agent|AskUserQuestion|Bash|Edit|EnterPlanMode|ExitPlanMode|Glob|Grep|MultiEdit|Read|"
    "Skill|Task|TodoWrite|ToolSearch|WebFetch|WebSearch|Write"
)
QUOTED_CLAUDE_TOOL = rf"`(?P<quoted>{CLAUDE_TOOL_NAMES})`"
BARE_CLAUDE_TOOL = rf"(?<![\w`-])(?P<bare>{CLAUDE_TOOL_NAMES})(?![\w`-])"
CLAUDE_TOOL = re.compile(rf"{QUOTED_CLAUDE_TOOL}|{BARE_CLAUDE_TOOL}")
QUOTED_TOOL = r"`(?:" + CLAUDE_TOOL_NAMES + "|" + "|".join(map(re.escape, sorted(set(CODEX_TOOLS.values())))) + r")`"
TOOL = rf"(?:{QUOTED_TOOL}|(?<![\w`-])(?:{CLAUDE_TOOL_NAMES})(?![\w`-]))"
TOOL_SEPARATOR = r"(?:[ \t]*/[ \t]*|[ \t]*,[ \t]*(?:(?:and|or)[ \t]+)?|[ \t]+(?:and|or)[ \t]+)"
TOOL_LIST_END = rf"(?:{TOOL_SEPARATOR}{TOOL})*"
TOOL_LIST = rf"{TOOL}{TOOL_LIST_END}"
TOOL_CONTEXT = re.compile(
    rf"\b(?i:use|with|via)[ \t]+(?:(?i:the)[ \t]+)?{TOOL_LIST}" +
    rf"|{TOOL_LIST}(?=[ \t]+tools?\b)" +
    rf"|{QUOTED_TOOL}{TOOL_LIST_END}"
)


@dataclass(frozen=True)
class ClaudeToolReference:
    name: str
    start: int
    end: int


def claude_tool_references(body: str) -> Iterator[ClaudeToolReference]:
    """Find Claude tool names and preserve their positions in the command."""
    for context in TOOL_CONTEXT.finditer(body):
        for match in CLAUDE_TOOL.finditer(body, context.start(), context.end()):
            yield ClaudeToolReference(match["quoted"] or match["bare"], match.start(), match.end())


@dataclass
class CommandDoc:
    source_path: pathlib.Path
    rel_path: pathlib.PurePosixPath
    body_text: str
    title: str
    description: str
    skill_name: str
    argument_hint: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate Codex skills from Claude command markdown files."
    )
    _ = parser.add_argument(
        "--source",
        default="~/.claude/commands",
        help="Claude commands directory (default: ~/.claude/commands)",
    )
    destination = parser.add_mutually_exclusive_group()
    _ = destination.add_argument(
        "--dest",
        help="Destination root for generated Codex skills",
    )
    _ = destination.add_argument(
        "--codex-home",
        help="Private Codex account home (default destination: ~/.codex/skills/generated-from-claude)",
    )
    preview = parser.add_mutually_exclusive_group()
    _ = parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing generated skill directories",
    )
    _ = preview.add_argument(
        "--check",
        action="store_true",
        help="Compare all installed skills with their command sources",
    )
    _ = preview.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned output without writing files",
    )
    return parser.parse_args()


def expand_path(raw: str) -> pathlib.Path:
    return pathlib.Path(raw).expanduser().resolve()


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    metadata: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        metadata[key.strip()] = value.strip().strip("\"'")

    return metadata, text[match.end() :]


def infer_title(body: str, rel_path: pathlib.PurePosixPath) -> str:
    match = TITLE_RE.search(body)
    if match:
        return match.group(1).strip()

    stem = rel_path.stem.replace("_", " ").replace("-", " ")
    return " ".join(part.capitalize() for part in stem.split())


def infer_summary(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith("<") and stripped.endswith(">"):
            continue
        if stripped.startswith("```"):
            continue
        if stripped.startswith("- ") or stripped.startswith("* "):
            stripped = stripped[2:].strip()
        stripped = re.sub(r"`([^`]+)`", r"\1", stripped)
        stripped = re.sub(r"\*\*([^*]+)\*\*", r"\1", stripped)
        stripped = stripped.rstrip(".")
        if stripped:
            return stripped
    return ""


def normalize_skill_name(rel_path: pathlib.PurePosixPath) -> str:
    base = "-".join(rel_path.with_suffix("").parts).lower()
    base = re.sub(r"[^a-z0-9._-]+", "-", base)
    base = re.sub(r"-{2,}", "-", base)
    return base.strip("-") or "generated-skill"


def command_for_family(command: str, family: Literal["claude", "codex"]) -> str:
    """Return the Claude command or its Codex skill call."""
    if family == "claude":
        return command
    path = command.removeprefix("/").replace(":", "/") + ".md"
    return "$" + normalize_skill_name(pathlib.PurePosixPath(path))


def collapse_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def infer_description(metadata: dict[str, str], title: str, summary: str, rel_path: pathlib.PurePosixPath) -> str:
    base = metadata.get("description") or summary or title
    base = collapse_whitespace(base).rstrip(".")
    return (
        f"{base}. Generated from Claude command `{rel_path.as_posix()}`. "
        f"Use when the user names that command or asks for this workflow."
    )


def build_skill_markdown(command: CommandDoc) -> str:
    description = command.description.replace('"', '\\"')
    return f"""---
name: {command.skill_name}
description: "{description}"
---

# {command.title}

This skill was generated from the Claude command file `{command.rel_path}`.

When using this skill:
- Treat any user-supplied extra text as `$ARGUMENTS`.
- If the original workflow requires arguments and none were provided, ask one concise follow-up question.
- If that command references other local files such as `@~/.claude/...`, read them only when needed.

Source: `{command.source_path}`
{COMMAND_BODY}{command.body_text}"""


def build_private_skill(command: CommandDoc) -> str:
    description = json.dumps(command.description, ensure_ascii=False)
    source_path = command.source_path.as_posix()
    rel_path = command.rel_path.as_posix()
    argument_hint = f"Argument form `{command.argument_hint}`.\n" if command.argument_hint else ""
    source = command.body_text
    position = 0
    translated: list[str] = []
    for reference in claude_tool_references(source):
        translated.append(source[position:reference.start])
        if reference.name in CODEX_TOOLS:
            translated.append(f"`{CODEX_TOOLS[reference.name]}`")
        else:
            translated.append(source[reference.start:reference.end])
        position = reference.end
    translated.append(source[position:])
    body = "".join(translated)
    return f"""---
name: {command.skill_name}
description: {description}
---

# {command.title}

This skill was generated from the Claude command file `{rel_path}`.

Use the text after the skill name as `$ARGUMENTS`.
Follow the command's rules for missing arguments.
Read each standalone `@path` import when its section applies.
{argument_hint}

Source: `{source_path}`
{COMMAND_BODY}{body}"""


def build_command_doc(path: pathlib.Path, source_root: pathlib.Path, *, private: bool) -> CommandDoc:
    rel_path = pathlib.PurePosixPath(path.relative_to(source_root).as_posix())
    source_text = path.read_text(encoding="utf-8")
    metadata, body = parse_frontmatter(source_text)
    if not private:
        body = EMPTY_LINE_RE.sub("\n\n", body.lstrip()).rstrip() + "\n"
    title = infer_title(body, rel_path)
    summary = infer_summary(body)
    description = infer_description(metadata, title, summary, rel_path)
    skill_name = normalize_skill_name(rel_path)
    return CommandDoc(
        source_path=path,
        rel_path=rel_path,
        body_text=body,
        title=title,
        description=description,
        skill_name=skill_name,
        argument_hint=metadata.get("argument-hint", ""),
    )


def atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            _ = handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def render_plan(commands: list[CommandDoc], dest_root: pathlib.Path) -> str:
    lines = [f"Generate {len(commands)} Codex skills into {dest_root}:"]
    for command in commands:
        lines.append(
            f"- {command.rel_path.as_posix()} -> {dest_root / command.skill_name}"
        )
    return "\n".join(lines)


def remove_stale_skill_dirs(dest_root: pathlib.Path, current_skill_names: set[str]) -> int:
    removed = 0
    if not dest_root.exists():
        return removed

    for child in dest_root.iterdir():
        if not child.is_dir() or child.name in current_skill_names:
            continue
        shutil.rmtree(child)
        removed += 1

    return removed


def private_skill_problems(command: CommandDoc, skill: str) -> list[str]:
    opening, separator, installed_body = skill.partition(COMMAND_BODY)
    problems: list[str] = []
    if not separator or f"Source: `{command.source_path}`" not in opening:
        problems.append("missing command source")
    if f"name: {command.skill_name}" not in opening.splitlines():
        problems.append("incorrect skill name")
    for instruction in ("Use the text after the skill name as `$ARGUMENTS`.",
                        "Follow the command's rules for missing arguments.",
                        "Read each standalone `@path` import when its section applies."):
        if instruction not in opening.splitlines():
            problems.append(f"missing instruction {instruction}")
    if command.argument_hint and f"Argument form `{command.argument_hint}`." not in opening.splitlines():
        problems.append("incorrect argument form")
    if names := sorted({reference.name for reference in claude_tool_references(installed_body)}):
        problems.append(f"Claude-only tools: {', '.join(names)}")

    # Match each source instruction and require the Codex tool at each tool reference.
    source = command.body_text
    position = 0
    required: list[str] = []
    unknown: set[str] = set()
    for reference in claude_tool_references(source):
        required.append(source[position:reference.start])
        tool = reference.name
        if tool in CODEX_TOOLS:
            required.append(f"`{CODEX_TOOLS[tool]}`")
        else:
            unknown.add(tool)
            required.append(source[reference.start:reference.end])
        position = reference.end
    required.append(source[position:])
    if unknown:
        problems.append(f"no Codex tool for {', '.join(sorted(unknown))}")
    if "".join(required) != installed_body:
        problems.append("command instructions or imports differ")
    return problems


def check_skills(commands: dict[str, CommandDoc], dest_root: pathlib.Path) -> int:
    installed = {path.parent.name: path for path in dest_root.glob("*/SKILL.md")}
    installed_count = len(installed)
    differences = 0
    for name, command in commands.items():
        path = installed.pop(name, None)
        problems = ["missing skill"] if path is None else private_skill_problems(command, path.read_text(encoding="utf-8"))
        if problems:
            print(f"{command.rel_path}: {', '.join(problems)}", file=sys.stderr)
        differences += bool(problems)
    for path in sorted(installed.values()):
        print(f"skill has no source: {path}", file=sys.stderr)
    differences += len(installed)
    print(f"Compared {len(commands)} commands with {installed_count} skills. Differences: {differences}")
    return int(bool(differences))


def main() -> int:
    args = parse_args()
    source: str = str(args.source)  # pyright: ignore[reportAny]
    dest: str | None = args.dest  # pyright: ignore[reportAny]
    account: str | None = args.codex_home  # pyright: ignore[reportAny]
    private = account is not None
    source_root = expand_path(source)
    home = pathlib.Path(account if account is not None else "~/.codex").expanduser()
    if private:
        from scripts.hooks.codex_hooks import HookError, refuse_live_role_home

        try:
            refuse_live_role_home(home)
        except (HookError, OSError, RuntimeError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    home = home.resolve()
    dest_root = (expand_path(dest) if dest is not None else
                 (home / "skills/generated-from-claude").resolve() if private else
                 expand_path("~/.codex/skills/generated-from-claude"))
    if private and not dest_root.is_relative_to(home):
        print(f"error: generated skills path is outside the selected home: {dest_root}", file=sys.stderr)
        return 1

    if not source_root.is_dir():
        print(f"error: source directory does not exist: {source_root}", file=sys.stderr)
        return 1
    if private and any(path.is_symlink() for path in dest_root.glob("*")):
        print(f"error: generated skills contain symbolic links: {dest_root}", file=sys.stderr)
        return 1

    command_paths = sorted(source_root.rglob("*.md"))
    commands: list[CommandDoc] = []
    private_commands: dict[str, CommandDoc] = {}
    for path in command_paths:
        if not path.is_file():
            continue
        command = build_command_doc(path, source_root, private=private)
        if private:
            if previous := private_commands.get(command.skill_name):
                print(f"error: {previous.rel_path} and {command.rel_path} select the same skill", file=sys.stderr)
                return 1
            private_commands[command.skill_name] = command
        commands.append(command)

    dry_run: bool = bool(args.dry_run)  # pyright: ignore[reportAny]
    if dry_run:
        print(render_plan(commands, dest_root))
        return 0
    check: bool = bool(args.check)  # pyright: ignore[reportAny]
    if check:
        if not private:
            print("error: --check requires --codex-home", file=sys.stderr)
            return 1
        return check_skills(private_commands, dest_root)

    force: bool = bool(args.force)  # pyright: ignore[reportAny]
    dest_root.mkdir(parents=True, exist_ok=True)
    removed = remove_stale_skill_dirs(dest_root, {command.skill_name for command in commands})
    generated = 0

    for command in commands:
        skill_dir = dest_root / command.skill_name
        references_dir = skill_dir / "references"
        skill_file = skill_dir / "SKILL.md"

        if skill_file.exists():
            if not force:
                print(f"skip: {skill_dir} already exists", file=sys.stderr)
                continue

        if references_dir.exists():
            shutil.rmtree(references_dir)

        skill_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(skill_file, build_private_skill(command) if private else build_skill_markdown(command))
        generated += 1

    print(f"generated {generated} skills in {dest_root}; removed {removed} stale skill dirs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

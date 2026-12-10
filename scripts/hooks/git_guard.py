"""Two checks on the git commands of a Bash call, for pre-tool-use-git-guard.py.

1. A git push runs alone. An ask rule such as Bash(git push * -f *) matches the
   whole command text, so in a compound command its `*` reaches the words of other
   commands: rca 261114-1 matched the -f of an `rm -f`. The rule then asks the user.
   This hook runs before the ask rules, so the session gets a deny and no prompt.
2. A git push keeps its pre-push hook: no --no-verify and no core.hooksPath (List 2607).
3. A new branch has a name that is free on origin, or continues the origin
   branch (rca 261129-3). See scripts/lib/origin_branches.py.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.hooks.checkpoint_gate import (
    ASSIGNMENT, WRAPPER_ARGUMENTS, dynamic_argument, shell_commands, shell_text, without_redirections,
)

PUSH_REASON = "run git push alone in its own Bash call"
HOOK_REASON = ("a git push keeps its pre-push hook: it checks that each delivery to main has its record (List 2607). "
               + "Record the delivery with merge_records.py record, then push without --no-verify or core.hooksPath")
KEYWORDS = frozenset({"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}"})
# git options that take their value as the next word.
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--exec-path"})
PUSH_TEXT = re.compile(r"\bgit\b.*\bpush\b", re.DOTALL)
HOOKS_CONFIG = re.compile(r"\bgit\b.*\bconfig\b.*hookspath", re.IGNORECASE | re.DOTALL)
# git config forms that only read (Opus read tip 2c, point 10): a read of core.hooksPath passes.
CONFIG_READ_VERBS = frozenset({"get", "list"})
CONFIG_WRITE_VERBS = frozenset({"set", "unset", "edit", "rename-section", "remove-section"})
CONFIG_READ_OPTIONS = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"})
CONFIG_WRITE_OPTIONS = frozenset({"--unset", "--unset-all", "--add", "--replace-all", "--edit", "-e",
                                  "--rename-section", "--remove-section"})
# git config options that take their value as the next word.
CONFIG_VALUE_OPTIONS = frozenset({"-f", "--file", "--blob", "--type", "--default", "--comment", "--value"})
BRANCH_TEXT = re.compile(r"\bgit\b.*\b(?:checkout|switch|branch|worktree)\b", re.DOTALL)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
# git branch modes that make no branch.
BRANCH_LIST_OPTIONS = frozenset({
    "-d", "-D", "--delete", "-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "--verbose",
    "--show-current", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at",
    "-u", "--set-upstream-to", "--unset-upstream", "--edit-description", "--format", "--sort", "-h", "--help",
})
BRANCH_MOVE_OPTIONS = frozenset({"-m", "-M", "--move", "-c", "-C", "--copy"})


class BashInput(TypedDict, total=False):
    command: str


class HookInput(TypedDict, total=False):
    tool_name: str
    tool_input: BashInput
    cwd: str


@dataclass(frozen=True)
class NewBranch:
    repository: Path
    name: str
    start: str  # "" for an orphan branch


def program_position(words: Sequence[str]) -> int:
    """The index of the program word, after assignments, keywords and wrappers with their options."""
    position = 0
    while position < len(words):
        raw = words[position]
        word = shell_text(raw)
        if ASSIGNMENT.match(raw) or raw in KEYWORDS:
            position += 1
            continue
        wrapper = word.rsplit("/", 1)[-1]
        if wrapper not in WRAPPER_ARGUMENTS:
            return position
        position += 1
        while position < len(words) and shell_text(words[position]).startswith("-"):
            option = shell_text(words[position])
            position += 2 if option in WRAPPER_ARGUMENTS[wrapper] else 1
            if option == "--":
                break
    return position


def is_git_push(words: Sequence[str]) -> bool:
    """Whether one shell command runs git push."""
    words = without_redirections(tuple(words))
    position = program_position(words)
    if position >= len(words) or shell_text(words[position]).rsplit("/", 1)[-1] != "git":
        return False
    position += 1
    while position < len(words):
        word = shell_text(words[position])
        if not word.startswith("-"):
            return word == "push"
        position += 2 if word in GIT_VALUE_OPTIONS else 1
    return False


def push_with_others(command: str) -> bool:
    """Whether the command holds git push and one or more other commands."""
    if not PUSH_TEXT.search(command):
        return False
    try:
        segments = [segment.words for segment in shell_commands(command) if segment.words]
        return len(segments) > 1 and any(is_git_push(words) for words in segments)
    except ValueError:
        # An unreadable command that names git and push and has a separator could hide a push.
        return re.search(r"[;&|\n`]|\$\(", command) is not None


def push_skips_hooks(command: str) -> bool:
    """Whether a command turns off the pre-push hook that checks the delivery records (List 2607).

    git takes a unique prefix of --no-verify, and a hook path can come from -c, --config-env,
    GIT_CONFIG_* variables or an earlier git config call, so each form is refused.
    """
    lowered = command.lower()
    if HOOKS_CONFIG.search(command) and _sets_hooks_path(command):
        return True
    if not PUSH_TEXT.search(command):
        return False
    if "hookspath" in lowered or "git_config" in lowered:
        return True
    try:
        segments = [without_redirections(segment.words) for segment in shell_commands(command) if segment.words]
    except ValueError:
        return "--no-v" in command
    for words in segments:
        if is_git_push(words) and any(_no_verify(shell_text(word)) for word in words):
            return True
    return False


def _sets_hooks_path(command: str) -> bool:
    """Whether a command can write core.hooksPath with git config. An unreadable command counts as a write."""
    try:
        segments = [without_redirections(segment.words) for segment in shell_commands(command) if segment.words]
        return any(_config_write(words) for words in segments)
    except ValueError:
        return True


def _config_write(words: Sequence[str]) -> bool:
    position = program_position(words)
    if position >= len(words) or shell_text(words[position]).rsplit("/", 1)[-1] != "git":
        return False
    position += 1
    while position < len(words) and shell_text(words[position]).startswith("-"):
        position += 2 if shell_text(words[position]) in GIT_VALUE_OPTIONS else 1
    if position >= len(words) or shell_text(words[position]) != "config":
        return False
    raw = words[position + 1:]
    # A variable can hold any key or form, so it counts as a write.
    if any(dynamic_argument(word) for word in raw):
        return True
    arguments = [shell_text(word) for word in raw]
    if not any("hookspath" in word.lower() for word in arguments):
        return False
    if arguments and arguments[0] in CONFIG_WRITE_VERBS | CONFIG_READ_VERBS:
        return arguments[0] in CONFIG_WRITE_VERBS
    if any(word.partition("=")[0] in CONFIG_WRITE_OPTIONS for word in arguments):
        return True
    if any(word.partition("=")[0] in CONFIG_READ_OPTIONS for word in arguments):
        return False
    positionals: list[str] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        index += 2 if word in CONFIG_VALUE_OPTIONS else 1
        if not word.startswith("-"):
            positionals.append(word)
    # git config <key> reads; git config <key> <value> writes.
    return len(positionals) >= 2


def _no_verify(word: str) -> bool:
    return len(word) >= len("--no-v") and "--no-verify".startswith(word)


def expanded(raw: str, names: dict[str, str]) -> str | None:
    """The word's text with literal variables of the same command, or None when the text is unknown."""
    try:
        if not dynamic_argument(raw):
            return shell_text(raw)
        if any(character in raw for character in "'\\`") or "$(" in raw:
            return None
        unknown = False

        def value(match: re.Match[str]) -> str:
            nonlocal unknown
            name = match.group(1) or match.group(2)
            unknown = unknown or name not in names
            return names.get(name, "")

        text = VARIABLE.sub(value, raw.replace('"', ""))
        return None if unknown or "$" in text else text
    except ValueError:
        return None


def split_options(arguments: Sequence[str], short_values: str,
                  long_values: frozenset[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """The options with their values and the positional words of one git subcommand, up to `--`."""
    options: list[tuple[str, str]] = []
    positionals: list[str] = []
    position = 0
    while position < len(arguments):
        word = arguments[position]
        position += 1
        if word == "--":
            break
        if word.startswith("--"):
            flag, equals, value = word.partition("=")
            if not equals and flag in long_values and position < len(arguments):
                value = arguments[position]
                position += 1
            options.append((flag, value))
        elif word.startswith("-") and len(word) > 1:
            for index, letter in enumerate(word[1:], 1):
                if letter not in short_values:
                    options.append(("-" + letter, ""))
                    continue
                value = word[index + 1:]
                if not value and position < len(arguments):
                    value = arguments[position]
                    position += 1
                options.append(("-" + letter, value))
                break
        else:
            positionals.append(word)
    return options, positionals


def start_point(options: list[tuple[str, str]], positionals: list[str], start_index: int) -> str:
    """The start of the new branch: "" for an orphan branch, else the named commit or HEAD."""
    if any(flag == "--orphan" for flag, _ in options):
        return ""
    return positionals[start_index] if len(positionals) > start_index else "HEAD"


def checkout_branches(arguments: Sequence[str]) -> list[tuple[str, str]]:
    options, positionals = split_options(arguments, "bB", frozenset({"--orphan"}))
    names = [value for flag, value in options if flag in {"-b", "-B", "--orphan"}]
    return [(names[-1], start_point(options, positionals, 0))] if names else []


def switch_branches(arguments: Sequence[str]) -> list[tuple[str, str]]:
    creating = frozenset({"--create", "--force-create", "--orphan"})
    options, positionals = split_options(arguments, "cC", creating)
    names = [value for flag, value in options if flag in creating | {"-c", "-C"}]
    return [(names[-1], start_point(options, positionals, 0))] if names else []


def branch_branches(arguments: Sequence[str]) -> list[tuple[str, str]]:
    options, positionals = split_options(arguments, "u", frozenset({
        "--set-upstream-to", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--format", "--sort",
    }))
    flags = {flag for flag, _ in options}
    if flags & BRANCH_LIST_OPTIONS or not 1 <= len(positionals) <= 2:
        return []
    if flags & BRANCH_MOVE_OPTIONS:
        return [(positionals[-1], positionals[0] if len(positionals) == 2 else "HEAD")]
    return [(positionals[0], positionals[1] if len(positionals) == 2 else "HEAD")]


def worktree_branches(arguments: Sequence[str]) -> list[tuple[str, str]]:
    if not arguments or arguments[0] != "add":
        return []
    options, positionals = split_options(arguments[1:], "bB", frozenset({"--reason"}))
    names = [value for flag, value in options if flag in {"-b", "-B"}]
    return [(names[-1], start_point(options, positionals, 1))] if names else []


SUBCOMMANDS: dict[str, Callable[[Sequence[str]], list[tuple[str, str]]]] = {
    "checkout": checkout_branches, "switch": switch_branches,
    "branch": branch_branches, "worktree": worktree_branches,
}


def git_branches(arguments: Sequence[str | None], directory: Path) -> list[NewBranch]:
    """The branches that one git command makes, after its -C options."""
    repository = directory
    position = 0
    while position < len(arguments):
        word = arguments[position]
        if word is None or word in {"--git-dir", "--work-tree"} or word.startswith(("--git-dir=", "--work-tree=")):
            return []
        if not word.startswith("-"):
            break
        if word == "-C":
            target = arguments[position + 1] if position + 1 < len(arguments) else None
            if target is None:
                return []
            repository = repository / os.path.expanduser(target)
        elif word.startswith("-C"):
            repository = repository / os.path.expanduser(word[2:])
        position += 2 if word in GIT_VALUE_OPTIONS else 1
    rest = arguments[position + 1:]
    if position >= len(arguments) or any(word is None for word in rest):
        return []
    parse = SUBCOMMANDS.get(cast(str, arguments[position]))
    if parse is None:
        return []
    return [NewBranch(repository, name, start) for name, start in parse(cast(list[str], rest))]


def new_branches(command: str, cwd: Path) -> list[NewBranch]:
    """The branches that the command makes; a command whose text is unknown adds none."""
    if not BRANCH_TEXT.search(command):
        return []
    try:
        segments = shell_commands(command)
    except ValueError:
        return []
    names: dict[str, str] = {}
    directory = cwd
    found: list[NewBranch] = []
    for segment in segments:
        words = without_redirections(segment.words)
        position = program_position(words)
        exported = position < len(words) and words[position] == "export"
        if position >= len(words) or exported:
            for raw in words[position + 1:] if exported else words:
                key, equals, value = raw.partition("=")
                if equals and ASSIGNMENT.match(raw):
                    literal = expanded(value, names)
                    if literal is None:
                        _ = names.pop(key, None)
                    else:
                        names[key] = literal
            continue
        program = expanded(words[position], names)
        if program == "cd":
            target = expanded(words[position + 1], names) if position + 1 < len(words) else None
            if target is None or target == "-":
                return found
            directory = directory / os.path.expanduser(target)
            continue
        if program is None or program.rsplit("/", 1)[-1] != "git":
            continue
        if any(shell_text(raw) in {"-C", "--chdir"} or shell_text(raw).startswith("--chdir=") for raw in words[:position]):
            continue
        found.extend(git_branches([expanded(raw, names) for raw in words[position + 1:]], directory))
    return found


def branch_refusal(command: str, cwd: Path) -> str:
    """The refusal for the first new branch whose name origin holds, else ""."""
    branches = new_branches(command, cwd)
    if not branches:
        return ""
    from scripts.lib import origin_branches

    until = origin_branches.deadline()
    for branch in branches:
        refusal = origin_branches.taken_refusal(branch.repository, branch.name, branch.start, until)
        if refusal:
            return refusal
    return ""


def deny_reason(raw: str) -> str:
    """The deny reason for one PreToolUse payload, or "" to allow it."""
    try:
        hook_input = cast(HookInput, json.loads(raw))
        if hook_input.get("tool_name") != "Bash":
            return ""
        command = hook_input.get("tool_input", {}).get("command")
        cwd = hook_input.get("cwd")
    except (ValueError, AttributeError):
        return ""
    if not isinstance(command, str):
        return ""
    if push_skips_hooks(command):
        return f"Refused: {HOOK_REASON}."
    if push_with_others(command):
        return f"Refused: {PUSH_REASON}. Put each other command in an earlier or later call."
    refusal = branch_refusal(command, Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd())
    return f"Refused: {refusal}" if refusal else ""

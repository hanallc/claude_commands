"""Parse the Claude options that launch commands share."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ClaudeArguments:
    values: dict[str, str]
    has_prompt: bool
    plugin_directories: tuple[str, ...] = ()

    def value(self, flags: frozenset[str]) -> str:
        return next((value for name, value in reversed(tuple(self.values.items())) if name in flags), "")


# Claude options used by launch commands; all consumers share this parse.
CLAUDE_VALUE_FLAGS = frozenset({"--resume", "-r", "--remote-control", "--settings",
    "--model", "--name", "-n", "--effort", "--autocompact", "--permission-mode", "--session-id", "--plugin-dir"})
RESUME_FLAGS = frozenset({"--resume", "-r"})


LaunchArguments = list[str] | tuple[str, ...]


def parse_claude_arguments(arguments: LaunchArguments) -> ClaudeArguments:
    return parse_claude_flags(arguments[1:])


def parse_claude_flags(arguments: Sequence[str]) -> ClaudeArguments:
    values: dict[str, str] = {}
    prompt = False
    plugin_directories: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            prompt = prompt or index < len(arguments)
            break
        option, equals, value = argument.partition("=")
        if option in CLAUDE_VALUE_FLAGS:
            if not equals and index < len(arguments) and not arguments[index].startswith("-"):
                value = arguments[index]
                index += 1
            _ = values.pop(option, None)
            values[option] = value
            if option == "--plugin-dir" and value:
                plugin_directories.append(value)
        elif not argument.startswith("-"):
            prompt = True
    return ClaudeArguments(values, prompt, tuple(plugin_directories))

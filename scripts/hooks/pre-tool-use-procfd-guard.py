#!/usr/bin/env python3
r"""Refuse Bash commands that access another process's file descriptors.

The guard reads time -- ! <cmd> and env -S strings with a \_ separator
as written.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
import json
import posixpath
import re
import shlex
import sys
from typing import cast

from scripts.copies import shell_syntax as shell
from scripts.hooks.tool_call_text import HookPayload


PROC_PATH = re.compile(r"/+proc/+([^/]+)(/+fd(?:/.*)?)?", re.DOTALL)
PID = re.compile(r"[0-9]+")
PARAMETER = re.compile(r"\$(?:\{[^/]+\}|[A-Za-z_][A-Za-z_0-9]*|[0-9?@*#!$-])")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
RAW_WORD = re.compile(r"""[^\s"'`();<>|&]+""")
BASH_PREFIXES = re.compile(r"^(?:[ \t]*(?:time(?:[ \t]+-p)?|!)(?=[ \t]|$))+(?:[ \t]+--(?=[ \t]|$))?")
ENV_SPLIT_OPTION = re.compile(r"(?:-[iv]*S(?P<short>.+)?|--split-string(?:=(?P<long>.*))?)", re.DOTALL)
SHELL_SYNTAX = frozenset(";|&()<>\n$`#")
SAFE_PROGRAMS = frozenset({"ls", "readlink", "realpath", "stat"})
GREP_PROGRAMS = frozenset({"grep", "egrep", "fgrep", "ugrep", "rg"})
GREP_SHORT_VALUE_OPTIONS = {
    "grep": "ABCDdefm",
    "ugrep": "ABCDJKMNOdefgmt?",
    "rg": "ABCEMTdefgjmrt",
}
GREP_LONG_FLAGS = frozenset({
    "--fixed-strings", "--ignore-case", "--invert-match", "--line-number", "--quiet", "--word-regexp",
})
UNSAFE_FIND_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"})
KNOWN_READERS = GREP_PROGRAMS | frozenset({
    "cat", "head", "tail", "less", "more", "strings",
    "od", "xxd", "hexdump", "dd", "sed", "awk", "tac", "wc", "file", "cp", "python",
})
WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "--argv0"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir", "-R",
                       "--chroot", "-p", "--prompt", "-r", "--role", "-t", "--type", "-h", "--host",
                       "-T", "--command-timeout", "-U", "--other-user"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "nohup": frozenset(),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "systemd-run": frozenset({"-p", "--property", "-E", "--setenv", "-u", "--unit", "--slice", "--description",
                              "--working-directory", "--uid", "--gid", "--service-type", "--nice",
                              "--on-active", "--on-boot", "--on-startup", "--on-unit-active",
                              "--on-unit-inactive", "--on-calendar", "--timer-property", "--path-property",
                              "--socket-property", "--job-mode", "-H", "--host", "-M", "--machine"}),
}


@dataclass(frozen=True)
class ProcFdRead:
    program: str
    path: str


def bash_command(raw: str) -> str | None:
    """Get the command text from Bash tool input."""
    try:
        payload = cast(HookPayload, json.loads(raw))
        if payload.get("tool_name") != "Bash":
            return None
        command = payload.get("tool_input", {}).get("command")
    except (ValueError, AttributeError):
        return None
    return command if isinstance(command, str) else None


def is_proc_fd(word: str, *, include_process_directory: bool = False) -> bool:
    if not word.startswith("/"):
        return False
    # Keep the original spelling because an FD link can change how Linux resolves '..'.
    for path in (posixpath.normpath(word), word):
        if (match := PROC_PATH.fullmatch(path)) is not None and (match[2] or include_process_directory):
            process = match[1]
            if (PID.fullmatch(process) is not None or PARAMETER.fullmatch(process) is not None
                    or process == "$(...)" or any(symbol in process for symbol in "*?[")):
                return True
    return False


def wrapper_operands(words: list[str], index: int, wrapper: str) -> tuple[list[str], int]:
    """Expand split strings and find the first operand after the wrapper options."""
    value_options = WRAPPER_VALUE_OPTIONS[wrapper]
    while index < len(words) and words[index].startswith("-"):
        option = words[index]
        if option == "-" and wrapper != "env":
            break
        index += 1
        if option == "--":
            break
        if wrapper == "env" and (split := ENV_SPLIT_OPTION.fullmatch(option)) is not None:
            value = split["short"] if split["short"] is not None else split["long"]
            if value is None:
                if index == len(words):
                    break
                value = words[index]
                index += 1
            words = shlex.split(value) + words[index:]
            index = 0
            continue
        if option in value_options:
            index += 1
    return words, index + (wrapper == "timeout")


def command_words(words: list[str]) -> list[str]:
    """Get the program and its arguments after shell assignments and wrappers."""
    index = 0
    while index < len(words):
        word = words[index]
        if ASSIGNMENT.match(word):
            index += 1
            continue
        program = word.rsplit("/", 1)[-1]
        if program not in WRAPPER_VALUE_OPTIONS:
            return words[index:]
        words, index = wrapper_operands(words, index + 1, program)
    return []


def grep_file_words(program: str, arguments: list[str]) -> Iterator[str]:
    """Skip explicit pattern values and keep file operands."""
    value_options = GREP_SHORT_VALUE_OPTIONS.get(program, GREP_SHORT_VALUE_OPTIONS["grep"])
    words = iter(arguments)
    for word in words:
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            if option in {"--regexp", "--file"}:
                value = value if equals else next(words, "")
                if option == "--file":
                    yield value
            else:
                yield word
                # An unknown long option can take the next word as its value.
                if word == "--" or (not equals and option not in GREP_LONG_FLAGS):
                    yield from words
                    return
            continue
        if not word.startswith("-"):
            yield word
            continue
        for index, option in enumerate(word[1:], start=2):
            if option in value_options:
                value = word[index:] or next(words, "")
                if option != "e":
                    yield value
                break
        else:
            yield word


def read_in_command(words: list[str], redirects: tuple[tuple[str, str], ...] = ()) -> Iterator[ProcFdRead]:
    command = command_words(words)
    executable, *arguments = command or ["shell"]
    program = executable.rsplit("/", 1)[-1]
    if is_proc_fd(executable):
        yield ProcFdRead(program, executable)
    targets = [(operator, path) for operator, path in redirects
               if operator not in {"<<", "<<-", "<<<"} and is_proc_fd(path)]
    for operator, path in targets:
        if operator in {"<", "<>", "<&"}:
            yield ProcFdRead(program, path)
    if not command or program in SAFE_PROGRAMS:
        return
    if program in {"cd", "pushd"}:
        for path in arguments:
            if is_proc_fd(path, include_process_directory=True):
                yield ProcFdRead("cd", path)
    if program == "find":
        for option, path in pairwise(arguments):
            if option == "-files0-from" and is_proc_fd(path):
                yield ProcFdRead(program, path)
        if UNSAFE_FIND_ACTIONS.isdisjoint(arguments):
            return
    operands = grep_file_words(program, arguments) if program in GREP_PROGRAMS else iter(arguments)
    for word in [*operands, *(path for _, path in targets)]:
        path = word if word.startswith("/") else word.partition("=")[2]
        if is_proc_fd(path):
            yield ProcFdRead(program, path)


def word_text(word: shell.Word) -> str:
    """Keep the path spelling and mark any expansion in the word."""
    parts: list[str] = []
    for part in word.segments:
        if isinstance(part, shell.Literal):
            parts.append(part.text)
        elif isinstance(part, shell.Parameter):
            parts.append("${" + part.name + "}")
        elif isinstance(part, shell.Execution):
            parts.append("$(...)")
    return "".join(parts)


def word_reads(word: shell.Word) -> Iterator[ProcFdRead]:
    for part in word.segments:
        if isinstance(part, shell.Execution):
            yield from program_reads(part.program)
        elif isinstance(part, shell.Parameter):
            for program in part.programs:
                yield from program_reads(program)
        elif isinstance(part, shell.ArrayElements):
            for element in part.words:
                yield from word_reads(element)


def program_reads(program: shell.Program, *, after_prefix: bool = False) -> Iterator[ProcFdRead]:
    for command in program.commands:
        if isinstance(command, shell.Compound):
            for header in command.headers:
                yield from word_reads(header)
            yield from program_reads(command.body, after_prefix=command.kind == "prefix")
            continue
        for word in command.words:
            yield from word_reads(word)
        for redirect in command.redirects:
            yield from word_reads(redirect.target)
            if isinstance(redirect.document, shell.HereDocument):
                for expansion in redirect.document.expansions:
                    yield from program_reads(expansion)
        redirects = tuple((redirect.operator, word_text(redirect.target)) for redirect in command.redirects)
        words = command.words
        if after_prefix and words and words[0].keyword("--"):
            words = words[1:]
        yield from read_in_command([word_text(word) for word in words], redirects)


def raw_reads(command: str) -> Iterator[ProcFdRead]:
    """Find a known reader and a target path when splitting fails."""
    words = [match[0] for match in RAW_WORD.finditer(command)]
    path = next((word for word in words if is_proc_fd(word)), None)
    if path is not None:
        for word in words:
            program = word.rsplit("/", 1)[-1]
            if program in KNOWN_READERS or re.fullmatch(r"python[0-9.]+", program):
                yield ProcFdRead(program, path)


def proc_fd_reads(command: str) -> Iterator[ProcFdRead]:
    try:
        if SHELL_SYNTAX.isdisjoint(command):
            yield from read_in_command(shlex.split(BASH_PREFIXES.sub("", command, count=1)))
        else:
            yield from program_reads(shell.parse(command, grammar=shell.ShellGrammar.SHOWRUNNER_PIPELINE))
    except ValueError:
        yield from raw_reads(command)


def refusal(read: ProcFdRead) -> str:
    return (
        f"Refused {read.program} on {read.path}. "
        "A read there takes data from the process that owns the pipe or socket. "
        r"Use ls -l /proc/*/fd/ 2>/dev/null | grep 'pipe:\[N\]' or find /proc/[0-9]*/fd -lname 'pipe:\[N\]'."
    )


def main() -> None:
    try:
        command = bash_command(sys.stdin.read())
    except UnicodeDecodeError:
        return
    if command is None:
        return
    read = next(proc_fd_reads(command), None)
    if read is not None:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": refusal(read),
            },
        }))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Refuse a Bash command or file write that makes a new loose folder in ~, /tmp, $TMPDIR, /tmp/claude,
~/rust, ~/rust/scratch, the session root (/session on natedev), the folder of a session, or the folder that
holds the scratch and copies roots (/tmp/claude). Refuse a new file directly in /tmp, /tmp/claude or the folder
of a session.

Agents made repo copies, repros and test trees in those folders, and nothing removed them
(user, 2026-10-26: "i need a more robust solution"). A scratch folder now belongs to a task and
goes when the task ends: `scripts/lib/scratch.py`, or the session's own scratchpad.

The commands judged are mkdir, mktemp -d, git clone, git worktree add, cp -r/-R/-a, mv of a folder, rsync,
cargo new/init, and tar extraction (-C or the working folder); a Write or NotebookEdit judges its
file's path. A command is refused when it makes a folder directly in one of the roots that does not
exist yet. Folders in the roots that stay allowed: the session scratchpads (/tmp/claude-<uid>),
/tmp/claude/unit, /tmp/claude/delegate, the session temp roots (/tmp/claude/session), the scratch roots
(build_folders.conf roots.scratch, /tmp/claude/scratch) and the copies roots (roots.copies, /tmp/claude/copies). A TMPDIR inside a session or run root still permits ordinary temporary files.
In ~ no new folder is allowed (resources, 2026-11-15: gate_tree.sh once cloned 45 GiB into ~/port-gate-tree-test*).
In the session root only the session-start hook makes folders (scripts/lib/session_folder.py).
In the folder of a session, progress_history.py work-folder and scratch.py make the folders and record their
work, so the cleanup knows when each folder can go. `unit`, `run` and the Claude scratchpad stay allowed.
A new file in one of these places comes from a redirect, tee, touch, cp, mv, mktemp, Write or NotebookEdit.
Use worktrees.py make for editable checkouts. Use copies.py run for fixed commits.
The hook restores the session folder from the hook input's session id.
The hook checks creation under the configured source and build roots. A path it cannot follow (a variable other
than HOME or TMPDIR, a command substitution, a command inside `bash -c` or ssh) is allowed: the
hourly tmp sweep is the backstop.

Claude Code and Codex both send a shell command as tool `Bash`; Codex accepts only a refusal
from a PreToolUse hook, so an allow is an exit 0 with no output.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import functools
import io
import json
import os
import re
import shlex
import sys
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast, override


from scripts.lib import copy_record, session_folder

PUNCTUATION = ";&|(){}<>\n"
COMMENT_BEFORE = frozenset(" \t\r\n;&|()")  # a comment starts after one of these characters
# shlex joins adjacent operators, as in `)>`. A process substitution starts a command, as a parenthesis does.
OPERATOR = re.compile(r"&&|\|\||\|&|\(\)|&>>?|>>|>\||>&|<<<|<<|<>|<&|[<>]\(|.", re.DOTALL)
WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", ">&"})
OTHER_REDIRECTS = frozenset({"<", "<<", "<<<", "<>", "<&"})
HEREDOC = re.compile(r"(?<!<)<<-?\s*(?:(['\"])(.+?)\1|\\?([A-Za-z_][\w.-]*))")
ENVIRONMENT_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
# A command follows each of these words.
LEADING_WORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "!", "time", "builtin", "command",
                           "{", "}", ")"})
# The words that open and close a group: a pipe or `&` beside the group applies to all of it.
GROUP_OPENS = frozenset({"{", "if", "while", "until", "for", "select", "case"})
GROUP_CLOSES = frozenset({"}", "done", "fi", "esac"})
PIPES = frozenset({"|", "|&"})
FOLDER_COMMANDS = frozenset({"cd", "pushd", "popd"})
FILE_NUMBER = re.compile(r"[0-9]*-?")
ENV_VALUE_OPTIONS = frozenset({"-C", "--chdir", "-u", "--unset", "-S", "--split-string"})
SESSION_SCRATCHPAD = re.compile(r"claude-[0-9]+")
OWN_TEMP_PARENTS = ("/tmp/claude/session", "/tmp/claude/unit", "/tmp/claude/delegate")
WRITE_TOOLS = {"Write": "file_path", "NotebookEdit": "notebook_path"}
KNOWN_VARIABLES = re.compile(r"\$(?:\{(HOME|TMPDIR)\}|(HOME|TMPDIR)\b)")
# Options of the judged commands that take a value as the next word.
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
CLONE_VALUE_OPTIONS = frozenset({"-b", "--branch", "-o", "--origin", "--depth", "--reference", "-u",
                                 "--upload-pack", "-c", "--config", "--separate-git-dir", "--filter",
                                 "-j", "--jobs", "--template", "--shallow-since", "--shallow-exclude",
                                 "--bundle-uri", "--server-option", "--reference-if-able"})
FILE_COPY_VALUE_OPTIONS = frozenset({"-t", "--target-directory", "-S", "--suffix"})
MKTEMP_VALUE_OPTIONS = frozenset({"-p", "--suffix"})
TOUCH_VALUE_OPTIONS = frozenset({"-d", "--date", "-r", "--reference", "-t", "--time"})
WORKTREE_VALUE_OPTIONS = frozenset({"-b", "-B", "--reason"})
CARGO_VALUE_OPTIONS = frozenset({"--name", "--vcs", "--edition", "--registry", "--config", "-Z"})
RSYNC_VALUE_OPTIONS = frozenset({
    "--info", "--debug", "--stderr", "--backup-dir", "--suffix", "--confine-root", "--chmod",
    "--checksum-choice", "--cc", "--block-size", "-B", "--rsh", "-e", "--rsync-path",
    "--max-delete", "--max-size", "--min-size", "--max-alloc", "--partial-dir", "--usermap",
    "--groupmap", "--chown", "--timeout", "--contimeout", "--modify-window", "-@", "--temp-dir", "-T",
    "--compare-dest", "--copy-dest", "--link-dest", "--compress-choice", "--zc", "--compress-level", "--zl",
    "--compress-threads", "--zt", "--skip-compress", "--filter", "-f", "--exclude", "--exclude-from",
    "--include", "--include-from", "--files-from", "--copy-as", "--address", "--port", "--sockopts",
    "--outbuf", "--remote-option", "-M", "--out-format", "--log-file", "--log-file-format",
    "--password-file", "--early-input", "--bwlimit", "--stop-after", "--stop-at", "--write-batch",
    "--only-write-batch", "--read-batch", "--protocol", "--iconv", "--checksum-seed",
})


class BashInput(TypedDict, total=False):
    command: str | list[str]
    file_path: str
    notebook_path: str


class HookInput(TypedDict, total=False):
    """The PreToolUse fields this hook reads."""

    tool_name: str
    tool_input: BashInput
    cwd: str
    session_id: str


def real(path: str) -> Path:
    return Path(os.path.realpath(os.path.expanduser(path)))


@functools.cache
def session_root() -> Path:
    """The configured session root, as a real path, whether or not it exists yet."""
    return real(str(session_folder.configured_root()))


def own_temp(temp: str) -> bool:
    """Whether TMPDIR is this session's or run's own: in a session temp root, a run folder or a
    scratchpad (a sandbox can point it there)."""
    path = real(temp)
    return (any(real(parent) in path.parents for parent in OWN_TEMP_PARENTS)
            or session_root() in path.parents
            or any(SESSION_SCRATCHPAD.fullmatch(part) for part in path.parts))


@functools.cache
def configured_roots() -> tuple[Path, Path]:
    """The configured scratch and copies roots, as real paths."""
    return real(str(copy_record.root())), real(str(copy_record.copies_root()))


def roots() -> list[Path]:
    """The folders in which a new loose folder is refused, as real paths, nested ones included."""
    found = [real("~"), real("/tmp"), real("/tmp/claude"), real("~/rust"), real("~/rust/scratch"), session_root(),
             *(root.parent for root in configured_roots())]
    temp = os.environ.get("TMPDIR")
    if temp and not own_temp(temp):
        found.append(real(temp))
    return list(dict.fromkeys(found))


def allowed(top: Path) -> bool:
    """A folder directly in a root that may be made: a scratchpad, the run folders, a scratch root."""
    if top.parent == real("/tmp") and (top.name == "claude" or SESSION_SCRATCHPAD.fullmatch(top.name)):
        return True
    if top.parent == real("/tmp/claude") and top.name in ("unit", "delegate", "scratch", "session", "copies"):
        return True
    return top in configured_roots()


def loose_folder(path: Path) -> Path | None:
    """The new folder that making `path` puts directly in a root, or None when there is none."""
    for root in roots():
        if path == root or root not in path.parents:
            continue
        top = root / path.relative_to(root).parts[0]
        if not allowed(top) and not os.path.lexists(top):
            return top
    return None


def session_work_folder(path: Path) -> Path | None:
    """The new folder that making `path` puts beside the `unit` folder of a session, or None."""
    if not path.is_relative_to(session_root()):
        return None
    parts = path.relative_to(session_root()).parts
    if len(parts) < 2 or allowed_beside_unit(parts[1]):
        return None
    top = session_root().joinpath(*parts[:2])
    return None if os.path.lexists(top) or temporary_session_folder(top.parent) else top


def allowed_beside_unit(name: str) -> bool:
    return name in (session_folder.UNIT, session_folder.RUN) or SESSION_SCRATCHPAD.fullmatch(name) is not None


def temporary_session_folder(folder: Path) -> bool:
    """Whether the folder of a session is also its TMPDIR, as in some running sessions."""
    temp = os.environ.get("TMPDIR")
    return bool(temp) and real(temp) == folder


def loose_file(path: Path) -> bool:
    """Whether `path` is a new file directly in a shared temporary folder."""
    return path.parent in (real("/tmp"), real("/tmp/claude")) and not allowed(path) and not os.path.lexists(path)


def loose_session_file(path: Path) -> bool:
    """Whether `path` is a new file beside the `unit` folder of a session."""
    return (path.parent.parent == session_root() and not allowed_beside_unit(path.name) and not os.path.lexists(path)
            and not temporary_session_folder(path.parent))


def managed_creation(path: Path, *, repository_copy: bool = False) -> Path | None:
    """Find creation that must go through the worktree or copy tool."""
    source, build = copy_record.worktree_root(), copy_record.build_root()
    if path.is_relative_to(source):
        parts = path.relative_to(source).parts
        if len(parts) >= 3 and not repository_copy:
            # Only a path in a worktree root needs these two imports.
            from scripts.lib import build_folders, git_files
            try:
                checkout = source / Path(*parts[:3])
                expected = build_folders.worktree_path(*parts[:3]).resolve()
                git = git_files.at(checkout)
                if (checkout == expected and git.git_dir.parent == git.common_dir / "worktrees"
                        and (git.git_dir / (git.git_dir / "gitdir").read_text().strip()).resolve()
                        == checkout / ".git"):
                    return None
            except (OSError, ValueError, RuntimeError):
                pass
        if not repository_copy and copy_record.copy_folder(path) is not None:
            return None
        return path if repository_copy or not path.exists() else None
    if path.is_relative_to(build):
        scratch = copy_record.root().resolve()
        if (scratch != build and path.is_relative_to(scratch)
                or path.is_relative_to(build / "session")
                or not repository_copy and copy_record.in_build_clone(path)):
            return None
        return path if repository_copy or not path.exists() else None
    return None


def expanded(word: str, cwd: Path | None) -> Path | None:
    """`word` as a real path from `cwd`. None when it holds an expansion this hook cannot follow, or when it is
    relative to a folder that this hook does not know."""
    text = KNOWN_VARIABLES.sub(lambda match: os.environ.get(match[1] or match[2], ""), word)
    if "$" in text or "`" in text or any(char in text for char in "*?["):
        return None
    if text.startswith("~"):
        text = os.path.expanduser(text)
    if cwd is None and not os.path.isabs(text):
        return None
    return Path(os.path.realpath(text if cwd is None else cwd / text))


def without_heredoc_bodies(text: str) -> str:
    """`text` with each heredoc body dropped: a body is data, never a command."""
    kept: list[str] = []
    waiting: list[tuple[str, bool]] = []
    for line in text.split("\n"):
        if waiting:
            delimiter, tabs = waiting[0]
            if (line.lstrip("\t") if tabs else line) == delimiter:
                _ = waiting.pop(0)
            continue
        kept.append(line)
        waiting = [(match[2] or match[3], match[0].startswith("<<-")) for match in HEREDOC.finditer(line)]
    return "\n".join(kept)


def without_continuations_and_comments(text: str) -> str:
    """Delete backslash-newline pairs outside single quotes, and comments. A quote in a comment is data."""
    if "\\\n" not in text and "#" not in text:
        return text
    kept: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'" and index + 1 < len(text):
            if text[index + 1] != "\n":
                kept.append(text[index:index + 2])
            index += 2
            continue
        if char == "#" and not quote and (not kept or kept[-1] in COMMENT_BEFORE):
            index = text.find("\n", index)
            if index < 0:
                break
            continue
        if char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote = char
        kept.append(char)
        index += 1
    return "".join(kept)


class CommandLexer(shlex.shlex):
    """Keep the source spelling that distinguishes an operator from a word."""

    operator: bool = False
    begin: int = 0

    def __init__(self, text: str) -> None:
        self.text: str = text
        self.stream: io.StringIO = io.StringIO(text)
        super().__init__(self.stream, posix=True, punctuation_chars=PUNCTUATION)
        self._pushback_chars: deque[str] = deque()

    @override
    def read_token(self) -> str | None:
        # shlex can read one character ahead and keep it for the next token.
        start = self.stream.tell() - len(self._pushback_chars)
        token = super().read_token()
        end = self.stream.tell() - len(self._pushback_chars)
        source = self.text[start:end]
        self.begin = end - len(source.lstrip(self.whitespace))
        self.operator = (token is not None and bool(token) and set(token) <= set(PUNCTUATION)
                         and source.strip(self.whitespace) == token)
        return token

    def follows(self, characters: str) -> bool:
        """Whether the token starts the text or comes directly after one of `characters`."""
        return self.begin == 0 or self.text[self.begin - 1] in characters


@dataclass(frozen=True)
class Command:
    """The words of one simple command and the files that its redirects write."""

    words: list[str]
    written: list[str]
    # The parentheses around the command, by their place in the text. A `cd` in a subshell ends with it.
    subshell: tuple[int, ...] = ()
    # The operator after the command, or nothing at the end of the text.
    ended: str = ""


def commands(text: str) -> Iterator[Command]:
    """Each simple command of `text`; nothing more when the text cannot be split."""
    lexer = CommandLexer(without_continuations_and_comments(without_heredoc_bodies(text)))
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""  # without_continuations_and_comments dropped them
    words: list[str] = []
    written: list[str] = []
    following = words  # the list that takes the next word
    redirect = ""
    subshell: tuple[int, ...] = ()
    comparison = False  # in `[[ ]]` or `(( ))`, where `>` compares
    try:
        for token in lexer:
            if not lexer.operator:
                if redirect != ">&" or not FILE_NUMBER.fullmatch(token):
                    following.append(token)
                following, redirect = words, ""
                comparison = token == "[[" or comparison and token != "]]"
                continue
            comparison = "((" in token or comparison and "))" not in token and "\n" not in token
            for place, operator in enumerate(cast(list[str], OPERATOR.findall(token)), start=lexer.begin):
                if operator in WRITE_REDIRECTS or operator in OTHER_REDIRECTS:
                    if token.startswith(operator) and words and words[-1].isdigit() and not lexer.follows(" \t\r"):
                        _ = words.pop()  # the file number of the redirect
                    following = written if operator in WRITE_REDIRECTS and not comparison else []
                    redirect = operator
                    continue
                if words or written:
                    yield Command(words, written, subshell, operator)
                # A brace, and the end of a subshell, start the next command: an operator or a redirect can follow them.
                words, written = [operator] if operator in ("{", "}", ")") else [], []
                following, redirect = words, ""
                if operator.endswith("("):
                    subshell = (*subshell, place)
                elif operator == ")":
                    subshell = subshell[:-1]
    except ValueError:
        return
    if words or written:
        yield Command(words, written, subshell)


def separated(words: list[str], value_options: frozenset[str]) -> Iterator[str]:
    """Split a value from the short options before it: `-at/tmp` becomes `-a`, `-t` and `/tmp`."""
    for index, word in enumerate(words):
        if word == "--":
            yield from words[index:]
            return
        if not word.startswith("-") or word.startswith("--"):
            yield word
            continue
        place = next((place for place, flag in enumerate(word) if place and f"-{flag}" in value_options), None)
        if place is None:
            yield word
            continue
        if place > 1:
            yield word[:place]
        yield f"-{word[place]}"
        if value := word[place + 1:]:
            yield value


def operands(words: list[str], value_options: frozenset[str]) -> list[str]:
    """The words that are not options, skipping each option's value."""
    found: list[str] = []
    skip = False
    ended = False
    for word in separated(words, value_options):
        if skip:
            skip = False
        elif ended or not word.startswith("-") or word == "-":
            found.append(word)
        elif word == "--":
            ended = True
        elif word in value_options:
            skip = True
    return found


def copy_target_directory(words: list[str]) -> str | None:
    """Read the copy destination from each form of the target-directory option."""
    words = list(separated(words, FILE_COPY_VALUE_OPTIONS))
    return next((words[index + 1] for index, word in enumerate(words[:-1])
                 if word in ("-t", "--target-directory")),
                next((word.split("=", 1)[1] for word in words if word.startswith("--target-directory=")), None))


def copy_arguments(words: list[str], *, rsync: bool) -> tuple[list[str], str | None]:
    """Apply the copy tool's option rules to its operands and destination."""
    if rsync:
        return operands(words, RSYNC_VALUE_OPTIONS), None
    return operands(words, FILE_COPY_VALUE_OPTIONS), copy_target_directory(words)


def copy_targets(words: list[str], cwd: Path | None, *, rsync: bool = False) -> list[Path | None]:
    """Return the destination folders of a recursive copy."""
    return destinations(*copy_arguments(words, rsync=rsync), cwd)


def destinations(names: list[str], target_folder: str | None, cwd: Path | None) -> list[Path | None]:
    """Return the path that a copy or a move gives each source."""
    if target_folder is None:
        if len(names) < 2:
            return []
        sources, target_word = names[:-1], names[-1]
    else:
        sources, target_word = names, target_folder
    target = expanded(target_word, cwd)
    if target is None:
        return [None]
    if not target.is_dir():
        return [target]
    return [target if source.endswith("/") else copied_name(target, Path(source).name) for source in sources]


def copied_name(folder: Path, name: str) -> Path | None:
    """The path of a source in `folder`. A name with an expansion, such as `*.md`, gives no path."""
    return folder / name if expanded(name, folder) is not None else None


def has_flag(words: list[str], letter: str, name: str) -> bool:
    """Whether the options hold a flag, alone or in a group such as `-qd`."""
    return any(word == name or re.fullmatch(rf"-[a-zA-Z]*{letter}[a-zA-Z]*", word) for word in words)


def mktemp_target(words: list[str], cwd: Path | None) -> list[Path | None]:
    """The file or folder that mktemp makes."""
    words = list(separated(words, MKTEMP_VALUE_OPTIONS))
    names = operands(words, MKTEMP_VALUE_OPTIONS)
    folder = next((words[index + 1] for index, word in enumerate(words[:-1]) if word == "-p"),
                  next((word.split("=", 1)[1] for word in words if word.startswith("--tmpdir=")), ""))
    if names and not folder and not has_flag(words, "t", "--tmpdir"):
        return [expanded(names[0], cwd)]
    resolved = expanded(folder or os.environ.get("TMPDIR") or "/tmp", cwd)
    return [None if resolved is None else resolved / (names[0] if names else "tmp.XXXXXXXXXX")]


def tar_targets(words: list[str], cwd: Path | None) -> list[Path | None]:
    """A tar extraction into a root or a session folder: every entry of the archive lands loose in it."""
    flags = words[0] if words and not words[0].startswith("-") else ""
    extracting = "x" in flags or any(word in ("-x", "--extract", "--get") or re.fullmatch(r"-[a-zA-Z]*x[a-zA-Z]*", word)
                                     for word in words)
    if not extracting:
        return []
    folder = next((words[index + 1] for index, word in enumerate(words[:-1]) if word in ("-C", "--directory")),
                  next((word.split("=", 1)[1] for word in words if word.startswith("--directory=")), None))
    target = expanded(folder, cwd) if folder is not None else cwd
    if target is None:
        return [None]
    return [target / "(archive entries)"] if target in roots() or target.parent == session_root() else []


def git_targets(words: list[str], cwd: Path | None) -> list[Path | None]:
    index = 0
    while index < len(words) and words[index].startswith("-"):
        if words[index] == "-C" and index + 1 < len(words):
            moved = expanded(words[index + 1], cwd)
            if moved is None:
                return [None]
            cwd = moved
        index += 2 if words[index] in GIT_VALUE_OPTIONS else 1
    rest = words[index:]
    if rest[:1] == ["clone"]:
        names = operands(rest[1:], CLONE_VALUE_OPTIONS)
        if not names:
            return []
        folder = names[1] if len(names) > 1 else re.sub(r"(\.git)?/*$", "", names[0]).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return [expanded(folder, cwd)]
    if rest[:2] == ["worktree", "add"]:
        names = operands(rest[2:], WORKTREE_VALUE_OPTIONS)
        return [expanded(names[0], cwd)] if names else []
    return []


def rsync_preview(words: list[str]) -> bool:
    """Find preview flags without treating option values as flags."""
    arguments = iter(words)
    for word in arguments:
        if word == "--":
            break
        if word == "--dry-run":
            return True
        if word.startswith("--"):
            if "=" not in word and word in RSYNC_VALUE_OPTIONS:
                _ = next(arguments, "")
        elif word.startswith("-"):
            for index, flag in enumerate(word[1:], start=1):
                if f"-{flag}" in RSYNC_VALUE_OPTIONS:
                    if index == len(word) - 1:
                        _ = next(arguments, "")
                    break
                if flag == "n":
                    return True
    return False


def targets(words: list[str], cwd: Path | None) -> list[Path | None]:
    """The folders the command makes; None for one this hook cannot follow."""
    verb, arguments = Path(words[0]).name, words[1:]
    if verb == "mkdir":
        return [expanded(word, cwd) for word in operands(arguments, frozenset({"-m", "--mode", "-Z", "--context"}))]
    if verb == "mktemp":
        return mktemp_target(arguments, cwd) if has_flag(arguments, "d", "--directory") else []
    if verb == "git":
        return git_targets(arguments, cwd)
    if verb == "cp" and any(word in ("--recursive", "--archive") or re.fullmatch(r"-[a-zA-Z]*[rRa][a-zA-Z]*", word)
                            for word in arguments):
        return copy_targets(arguments, cwd)
    if verb == "rsync":
        if rsync_preview(arguments):
            return []
        return copy_targets(arguments, cwd, rsync=True) if not any(":" in word.split("/", 1)[0] for word in arguments[-1:]) else []
    if verb == "cargo" and arguments[:1] in (["new"], ["init"]):
        names = operands(arguments[1:], CARGO_VALUE_OPTIONS)
        return [expanded(names[0], cwd)] if names else []
    if verb in ("tar", "gtar", "bsdtar"):
        return tar_targets(arguments, cwd)
    return []


def file_targets(words: list[str], cwd: Path | None) -> list[Path | None]:
    """The files the command makes; None for one this hook cannot follow."""
    verb, arguments = Path(words[0]).name, words[1:]
    if verb == "tee":
        return [expanded(word, cwd) for word in operands(arguments, frozenset())]
    if verb == "touch" and not has_flag(arguments, "c", "--no-create"):
        return [expanded(word, cwd) for word in operands(arguments, TOUCH_VALUE_OPTIONS)]
    if verb == "cp":
        return destinations(operands(arguments, FILE_COPY_VALUE_OPTIONS), copy_target_directory(arguments), cwd)
    if verb == "mktemp" and not has_flag(arguments, "d", "--directory") and not has_flag(arguments, "u", "--dry-run"):
        return mktemp_target(arguments, cwd)
    return []


def move_targets(words: list[str], cwd: Path | None) -> Iterator[tuple[Path, bool]]:
    """Each path that mv makes, and whether its source is a folder."""
    if Path(words[0]).name != "mv":
        return
    names = [word.rstrip("/") or "/" for word in operands(words[1:], FILE_COPY_VALUE_OPTIONS)]
    target_folder = copy_target_directory(words[1:])
    sources = names if target_folder is not None else names[:-1]
    for source, path in zip(sources, destinations(names, target_folder, cwd), strict=False):
        if path is not None:
            origin = expanded(source, cwd)
            yield path, origin is not None and origin.is_dir()


def repository_copy(words: list[str], cwd: Path | None) -> bool:
    """Identify repository creation without changing ordinary temporary-file rules."""
    verb = Path(words[0]).name
    if verb == "git":
        return bool(git_targets(words[1:], cwd))
    if verb not in ("cp", "rsync") or not targets(words, cwd):
        return False
    names, target_folder = copy_arguments(words[1:], rsync=verb == "rsync")
    sources = names if target_folder is not None else names[:-1]
    for source in sources:
        path = expanded(source, cwd)
        if path is not None and ((path / ".git").exists() or ((path / "HEAD").is_file() and (path / "objects").is_dir())):
            return True
    return False


def nested_build_copy(path: Path) -> bool:
    """Refuse repository copies below unit and session temporary roots."""
    parents = [*(real(parent) for parent in OWN_TEMP_PARENTS), session_folder.former_root().resolve(),
               session_root(), copy_record.build_root() / "session"]
    return any(parent in path.parents for parent in parents) or any(
        SESSION_SCRATCHPAD.fullmatch(part) for part in path.parts[:-1])


@dataclass(frozen=True)
class PlacedCommand:
    """A simple command without its environment words, and the folder in which it runs, when the text gives it."""

    command: Command
    cwd: Path | None


def without_env(words: list[str]) -> tuple[list[str], str | None]:
    """The command that `env` starts, and the folder that it starts it in."""
    folder: str | None = None
    while words and (words[0].startswith("-") or ENVIRONMENT_WORD.fullmatch(words[0])):
        option = list(separated(words[:1], ENV_VALUE_OPTIONS))
        words = words[1:]
        if option[-1] in ENV_VALUE_OPTIONS and words:
            option, words = [*option, words[0]], words[1:]
        if option[0].startswith("--chdir="):
            folder = option[0].split("=", 1)[1]
        elif option[-2:-1] in (["-C"], ["--chdir"]):
            folder = option[-1]
    return words, folder


def entered_folder(words: list[str], cwd: Path | None) -> Path | None:
    """The working folder after cd, pushd or popd, or None when this hook cannot follow it."""
    names = operands(words[1:], frozenset())
    if words[0] != "cd" and "-n" in words:
        return cwd  # only the list of folders changes
    if words[0] == "cd" and not names:
        return real("~")
    # `cd -`, `pushd +1`, `popd` and `pushd` with no folder use a folder of the past.
    if words[0] == "popd" or not names or names[0] == "-" or names[0].startswith("+"):
        return None
    return expanded(names[0], cwd)


@dataclass(frozen=True)
class Group:
    """The state of the shell before a group such as `{ }` or a loop."""

    folder: Path | None
    list_start: Path | None
    ended: str


class WorkingFolders:
    """The working folder of each command in a shell text."""

    def __init__(self, cwd: Path) -> None:
        self.folders: dict[tuple[int, ...], Path | None] = {(): cwd}  # by subshell
        # The folder before the command list that runs now, and the last operator, by subshell.
        self.list_start: dict[tuple[int, ...], Path | None] = {}
        self.ended: dict[tuple[int, ...], str] = {}
        self.groups: dict[tuple[int, ...], list[Group]] = {}  # the open groups, by subshell
        self.piped: bool = False
        self.certain: bool = True

    def folder_for(self, command: Command) -> Path | None:
        """The folder in which the command runs."""
        shell = command.subshell
        around = [shell[:depth] for depth in range(len(shell), -1, -1)]
        for outer in around:
            if self.ended.get(outer) == "&":
                self.folders[outer] = self.list_start[outer]  # the whole list ran in the background
        cwd = next(self.folders[outer] for outer in around if outer in self.folders)
        ended = self.ended.get(shell, "")
        if ended not in ("&&", "||", *PIPES):
            self.list_start[shell] = cwd
        words = command.words
        while words and words[0] in LEADING_WORDS | GROUP_OPENS | GROUP_CLOSES:
            if words[0] in GROUP_OPENS:
                self.groups.setdefault(shell, []).append(Group(cwd, self.list_start[shell], ended))
                self.list_start[shell], ended = cwd, ""
            elif words[0] in GROUP_CLOSES and self.groups.get(shell):
                group = self.groups[shell].pop()
                self.list_start[shell], ended = group.list_start, group.ended
                if ended in PIPES or command.ended in PIPES:
                    self.folders[shell] = cwd = group.folder
            # No function call and no branch of a `case` is followed.
            self.certain = self.certain and words[0] != "case"
            words = words[1:]
        if words[:1] == ["function"] or (command.ended == "()" and len(words) == 1
                                         and not ENVIRONMENT_WORD.fullmatch(words[0])):
            self.certain = False
        self.piped = command.ended in PIPES or ended in PIPES
        self.ended[shell] = command.ended
        return cwd

    def enter(self, command: Command, folder: Path | None) -> None:
        """Move the later commands. Each command of a pipeline has its own shell."""
        if not self.piped:
            self.folders[command.subshell] = folder if self.certain else None


def placed_commands(text: str, cwd: Path) -> Iterator[PlacedCommand]:
    """Follow environment words and working folders."""
    folders = WorkingFolders(cwd)
    for command in commands(text):
        words, folder = command.words, folders.folder_for(command)
        while words and (words[0] in LEADING_WORDS or ENVIRONMENT_WORD.fullmatch(words[0])):
            words = words[1:]
        if words and Path(words[0]).name == "env":
            words, moved = without_env(words[1:])
            yield PlacedCommand(Command(words, []), expanded(moved, folder) if moved is not None else folder)
            yield PlacedCommand(Command([], command.written), folder)  # the shell opens these files itself
        elif words and words[0] in FOLDER_COMMANDS:
            folders.enter(command, entered_folder(words, folder))
        else:
            yield PlacedCommand(Command(words, command.written), folder)


@dataclass(frozen=True)
class Refused:
    """The new entries that no cleanup knows, by the text that each one needs."""

    loose_folders: list[Path] = field(default_factory=list)
    session_folders: list[Path] = field(default_factory=list)
    shared_files: list[Path] = field(default_factory=list)
    session_files: list[Path] = field(default_factory=list)

    def reasons(self) -> Iterator[str]:
        if self.loose_folders:
            yield refusal(self.loose_folders)
        if self.session_folders:
            yield session_folder_refusal(self.session_folders)
        if self.shared_files:
            yield file_refusal("a shared temporary folder", self.shared_files)
        if self.session_files:
            yield file_refusal("a session folder", self.session_files)

    def add_folder(self, path: Path, *, repository_copy: bool = False) -> None:
        """Judge a folder that the call makes."""
        loose = (path if repository_copy and nested_build_copy(path) else
                 managed_creation(path, repository_copy=repository_copy) or loose_folder(path))
        if loose is not None:
            self.loose_folders.append(loose)
        elif beside_unit := session_work_folder(path):
            self.session_folders.append(beside_unit)

    def add_file(self, path: Path) -> None:
        """Judge a file that the call makes."""
        if loose_file(path) and path not in self.loose_folders:
            self.shared_files.append(path)
        elif loose_session_file(path) and path not in self.session_folders:
            self.session_files.append(path)


def judged_commands(text: str, cwd: Path) -> Refused:
    """Judge each command, following `cd` between them."""
    refused = Refused()
    for placed in placed_commands(text, cwd):
        words, folder = placed.command.words, placed.cwd
        files = [expanded(word, folder) for word in placed.command.written]
        if words:
            copying = repository_copy(words, folder)
            for path in targets(words, folder):
                if path is not None:
                    refused.add_folder(path, repository_copy=copying)
            for path, is_folder in move_targets(words, folder):
                if is_folder:
                    refused.add_folder(path)
                else:
                    refused.add_file(path)
            files.extend(file_targets(words, folder))
        for path in files:
            if path is not None:
                refused.add_file(path)
    return refused


def shown(paths: list[Path]) -> str:
    return ", ".join(dict.fromkeys(map(str, paths)))


def refusal(folders: list[Path]) -> str:
    return (
        f"Refused: this makes a new loose folder ({shown(folders)}).\n"
        + "Make an editable worktree with worktrees.py make <repo> <unit> <short-name>.\n"
        + "Run a fixed commit with copies.py run.\n"
        + "Make scratch that belongs to a task, and it goes when the task ends:\n"
        + "  ~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py new [--task <run:<id> | "
        + "phase:<unit>/<phase> | gate:<id> | row:<showrunner>-C<n>> | --until <YYYY-MM-DD [HH:MM]>] "
        + "[--name <word>]\n"
        + "With no task it lasts 24 h. It prints the folder to use. For temp files, use $TMPDIR (mktemp -d "
        + "with no path). Use add_unit for a new unit."
    )


def temporary_place() -> str:
    """A place for other files that works for this caller."""
    temp = os.environ.get("TMPDIR")
    if temp and own_temp(temp):
        return "$TMPDIR/<name>"
    return "the folder that this command makes: ~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py new"


def session_folder_refusal(folders: list[Path]) -> str:
    from scripts.lib import unit_runs

    run = folders[0].parent / session_folder.UNIT
    work = (
        "For a phase or an item of a unit, this command makes the folder and prints its path:\n"
        + "  ~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py work-folder "
        + f"--session-dir {run} --phase-id <id>\n"
        # The command needs the state of a unit run.
        if (run / unit_runs.STATE_FILE).is_file() else ""
    )
    return (f"Refused: this makes a new folder in a session folder ({shown(folders)}). No cleanup knows it.\n"
            + f"{work}For other files, use {temporary_place()}")


def file_refusal(place: str, files: list[Path]) -> str:
    return (f"Refused: this makes a new file in {place} ({shown(files)}). No cleanup knows it.\n"
            + f"Use {temporary_place()}")


def judged_write(raw: str) -> Refused:
    """Judge the file of a Write or NotebookEdit and the folder that it makes."""
    refused = Refused()
    try:
        hook_input = cast(HookInput, json.loads(raw))
        key = WRITE_TOOLS.get(hook_input.get("tool_name", ""))
        file_path = hook_input.get("tool_input", {}).get(key) if key else None
    except (ValueError, AttributeError):
        return refused
    if isinstance(file_path, str) and file_path:
        path = real(file_path)
        refused.add_folder(path.parent)
        refused.add_file(path)
    return refused


def bash_input(raw: str) -> tuple[str, Path] | None:
    """The command and working folder of a Bash tool call, or None for any other input."""
    try:
        hook_input = cast(HookInput, json.loads(raw))
        if hook_input.get("tool_name") != "Bash":
            return None
        command = hook_input.get("tool_input", {}).get("command")
        cwd = hook_input.get("cwd") or os.getcwd()
    except (ValueError, AttributeError):
        return None
    if isinstance(command, list):
        words = [word for word in cast(list[object], command) if isinstance(word, str)]
        # Codex may send argv: `bash -lc "<script>"` carries the script last.
        command = words[-1] if len(words) >= 3 and words[-2] in ("-c", "-lc") else shlex.join(words)
    if not isinstance(command, str):
        return None
    return command, real(cwd)


def remake_session_temp(raw: str, *, claude: bool = True) -> None:
    """Restore only the input session's folder; an error leaves the call allowed."""
    try:
        hook_input = cast(HookInput, json.loads(raw))
        session_id = hook_input.get("session_id")
    except (ValueError, AttributeError):
        return
    if not isinstance(session_id, str) or not session_folder.SESSION_ID.fullmatch(session_id):
        return
    # A Claude session that started without a folder exports TMPDIR only to its Bash commands, not to its hooks.
    if (claude and not os.environ.get("TMPDIR") and (root := session_folder.session_root()) is not None
            and (folder := session_folder.indexed_path(root, session_id)) is not None):
        os.environ["TMPDIR"] = str(session_folder.temp_folder(folder))
    session_folder.restore(session_id)


def main(*, claude: bool = True) -> None:
    """Judge one tool call. A Codex session exports no TMPDIR of its own to its shell."""
    try:
        raw = sys.stdin.read()
    except UnicodeDecodeError:
        return
    remake_session_temp(raw, claude=claude)
    found = bash_input(raw)
    refused = judged_commands(*found) if found is not None else judged_write(raw)
    reason = "\n".join(refused.reasons())
    if not reason:
        return
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }))


if __name__ == "__main__":
    main()

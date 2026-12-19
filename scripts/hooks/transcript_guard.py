"""Find tool calls that change a conversation file, for pre-tool-use-transcript-guard.py.

A conversation file is a .jsonl file under a ~/.claude*/projects folder. Every account
folder links its projects folder to one real folder; the check knows each path form.
Memory files and other files in the projects folders stay writable, and reads stay allowed.
"""
from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path
from typing import TypedDict, cast

HOME = Path.home()
CONVERSATION_SUFFIX = ".jsonl"
ACCOUNT_FOLDER = re.compile(r"\.claude\d*")
# Text that names a projects folder of an account, in any of the forms a command can use.
PROJECTS_TEXT = re.compile(r"(?<![\w.-])\.claude\d*/projects\b")
# Text that names an account folder itself, which holds a projects folder.
ACCOUNT_TEXT = re.compile(r"(?<![\w.-])\.claude\d*/?(?![\w.-]|/[\w.-])")
GLOB = re.compile(r"[*?\[]")
HOME_PREFIXES = ("~/", "$HOME/", "${HOME}/")
HOME_WORDS = ("~", "$HOME", "${HOME}")
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
# Programs that change each path they name.
CHANGERS = frozenset({"rm", "rmdir", "unlink", "shred", "truncate", "touch", "tee", "mv"})
# Programs that write their last path, or the -t folder.
COPIERS = frozenset({"cp", "install", "rsync", "ln", "scp"})
IN_PLACE_EDITORS = frozenset({"sed", "perl"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
INTERPRETER = re.compile(r"python[\d.]*|py|pypy\d*|perl|ruby|node|awk|gawk|mawk")
PYTHON = re.compile(r"python[\d.]*|py|pypy\d*")
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?:\n|$)", re.DOTALL)
# Python calls that change the path they are called on. A write call's arguments are the content, not a path.
PATH_METHODS = frozenset({"write_text", "write_bytes", "touch", "unlink", "rmdir", "symlink_to", "hardlink_to"})
MOVE_METHODS = frozenset({"rename", "replace"})
OPEN_WRITE_MODE = re.compile(r"[wax+]")
# Inline program text that writes, moves or removes a file.
WRITE_CODE = re.compile("|".join((
    r"\.write\w*\(", r"\.rename\(", r"\.unlink\(", r"\.touch\(", r"os\.(?:remove|rename|replace|truncate)\b",
    r"shutil\.\w+", r"open\((?:[^)]*,)?\s*(?:mode\s*=\s*)?['\"][rbtU]*[wax][rbt+]*['\"]", r"\bprint\b[^;\n]*>\s*\"", r"\bunlink\b")))


# The switch: config/transcript_guard.conf enabled=on|off. The record: one line for each refusal.
CONFIG = "transcript_guard"
RECORD = Path(".local/state/transcript-guard/refusals.log")


class ToolInput(TypedDict, total=False):
    command: str | list[str]
    workdir: str
    file_path: str
    notebook_path: str


class HookInput(TypedDict, total=False):
    tool_name: str
    tool_input: ToolInput
    cwd: str
    session_id: str


class SessionRecord(TypedDict, total=False):
    name: str


class Target(Enum):
    OTHER = auto()
    CONVERSATION = auto()
    FOLDER = auto()


def projects_roots() -> tuple[Path, ...]:
    """The real projects folder of each account, and the projects path of each account."""
    roots: set[Path] = set()
    for account in HOME.glob(".claude*"):
        if ACCOUNT_FOLDER.fullmatch(account.name):
            roots.add(account / "projects")
            if (account / "projects").exists():
                roots.add((account / "projects").resolve())
    return tuple(sorted(roots))


def expanded(word: str, cwd: Path) -> Path:
    """The path a shell word names, with the home forms expanded and a relative path joined to `cwd`."""
    text = word
    if text in HOME_WORDS:
        text = str(HOME)
    for prefix in HOME_PREFIXES:
        if text.startswith(prefix):
            text = f"{HOME}/{text[len(prefix):]}"
            break
    path = Path(text)
    return Path(os.path.normpath(path if path.is_absolute() else cwd / path))


def under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def in_projects(path: Path, roots: Sequence[Path]) -> bool:
    """Whether the path is in a projects folder, also through a link in its parent folders."""
    if PROJECTS_TEXT.search(str(path)) or any(under(path, root) for root in roots):
        return True
    try:
        real = path.parent.resolve() / path.name
    except OSError:
        return False
    return any(under(real, root) for root in roots)


def holds_conversation(path: Path) -> bool:
    try:
        return path.is_dir() and next(path.rglob(f"*{CONVERSATION_SUFFIX}"), None) is not None
    except OSError:
        return True


def target(path: Path, roots: Sequence[Path]) -> Target:
    """What a change to the path reaches: a conversation file, a folder that holds one, or neither."""
    name = path.name.lower()
    if in_projects(path, roots):
        if name.endswith(CONVERSATION_SUFFIX) or (GLOB.search(name) and (name.endswith("*") or ".jsonl" in name)):
            return Target.CONVERSATION
        if any(under(root, path) for root in roots) or holds_conversation(path):
            return Target.FOLDER
        return Target.OTHER
    # A folder above the projects folder, such as an account folder, holds the conversations too.
    if any(root != path and under(root, path) for root in roots):
        return Target.FOLDER
    return Target.OTHER


def file_tool_refusal(tool: str, tool_input: ToolInput, cwd: Path, roots: Sequence[Path]) -> str:
    raw = cast(object, tool_input.get(FILE_TOOLS[tool], ""))
    if not isinstance(raw, str) or not raw:
        return ""
    path = expanded(raw, cwd)
    if target(path, roots) is Target.CONVERSATION:
        return f"{tool} on conversation file {raw}"
    return ""


def arguments(words: Sequence[str]) -> list[str]:
    """The words that are not options."""
    result: list[str] = []
    options_end = False
    for word in words:
        if options_end or not word.startswith("-") or word == "-":
            result.append(word)
        elif word == "--":
            options_end = True
    return result


def copy_destination(words: Sequence[str]) -> str:
    for index, word in enumerate(words):
        if word in ("-t", "--target-directory") and index + 1 < len(words):
            return words[index + 1]
        if word.startswith("--target-directory="):
            return word.split("=", 1)[1]
    paths = arguments(words)
    return paths[-1] if len(paths) > 1 else ""


def writes_conversation(destination: str, sources: Sequence[str], cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether a copy or move to `destination` makes or replaces a conversation file."""
    path = expanded(destination, cwd)
    return target(path, roots) is Target.CONVERSATION or (
        in_projects(path, roots) and any(source.lower().endswith(CONVERSATION_SUFFIX) for source in sources))


def in_place(words: Sequence[str]) -> bool:
    return any(word.startswith("--in-place") or (word.startswith("-") and not word.startswith("--") and "i" in word[1:])
               for word in words)


def command_refusal(program: str, words: list[str], text: str, cwd: Path, roots: Sequence[Path]) -> str:
    """The refusal for one simple command: the program name and its argument words, unquoted."""
    def kind(word: str) -> Target:
        return target(expanded(word, cwd), roots)

    if program in CHANGERS or program in COPIERS:
        destination = copy_destination(words) if program == "mv" or program in COPIERS else ""
        sources = [word for word in arguments(words) if word != destination]
        if program in CHANGERS:
            for word in sources:
                if kind(word) is not Target.OTHER:
                    return f"{program} {word}"
        if destination and writes_conversation(destination, sources, cwd, roots):
            return f"{program} to {destination}"
    elif program == "dd":
        for word in words:
            if word.startswith("of=") and kind(word[3:]) is Target.CONVERSATION:
                return f"dd {word}"
    elif program in IN_PLACE_EDITORS:
        if in_place(words):
            for word in arguments(words):
                if kind(word) is Target.CONVERSATION:
                    return f"{program} in place on {word}"
        if program == "perl" and names_projects(text, cwd, roots) and WRITE_CODE.search(text):
            return "perl code that writes in a projects folder"
    elif program == "find":
        if any(kind(word) is not Target.OTHER for word in arguments(words)) and (
                "-delete" in words or any(word in CHANGERS or word in COPIERS for word in words)):
            return "find that changes files in a projects folder"
    elif program in SHELLS:
        for index, word in enumerate(words):
            # A login shell joins its flags, as Codex runs bash -lc.
            if word.startswith("-") and not word.startswith("--") and "c" in word[1:] and index + 1 < len(words):
                return bash_refusal(words[index + 1], cwd, roots)
    elif program == "xargs":
        if names_projects(text, cwd, roots) and any(word in CHANGERS or word in COPIERS for word in words):
            return "xargs that changes files in a projects folder"
    elif INTERPRETER.fullmatch(program) and names_projects(text, cwd, roots) and WRITE_CODE.search(text):
        if not PYTHON.fullmatch(program):
            return f"{program} code that writes in a projects folder"
        # A Python file or module run holds none of the inline code in the command text.
        sources = python_sources(words, text)
        if sources is not None and (not sources or any(python_writes_conversation(source, cwd, roots) for source in sources)):
            return f"{program} code that writes in a projects folder"
    return ""


def python_sources(words: Sequence[str], text: str) -> list[str] | None:
    """The inline Python of a command: its -c text or its here-documents; None for a file or module run.

    An empty list means standard input code that the text does not show, such as a pipe.
    """
    for index, word in enumerate(words):
        if word == "-c" and index + 1 < len(words):
            return [words[index + 1]]
        if word == "-m" or not word.startswith("-"):
            return None
    return [match[3] for match in HEREDOC.finditer(text)]


def python_writes_conversation(source: str, cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether a write call in the Python source targets a projects path. Unreadable code counts as a write.

    Only the target of each write counts: the path that a write method is called on, the path that open
    gets in a write mode, or the path arguments of an os or shutil call. Text that a call writes does not count.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return True
    values: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for name in (target for target in node.targets if isinstance(target, ast.Name)):
                values.setdefault(name.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.value:
            values.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            values.setdefault(node.optional_vars.id, []).append(node.context_expr)

    def text(node: ast.expr, depth: int = 0) -> str:
        parts = [ast.get_source_segment(source, node) or ""]
        if depth < 4:
            for name in (item for item in ast.walk(node) if isinstance(item, ast.Name)):
                parts.extend(text(value, depth + 1) for value in values.get(name.id, ()))
        return "\n".join(parts)

    def conversation(node: ast.expr) -> bool:
        named = text(node)
        if not (PROJECTS_TEXT.search(named) or (CONVERSATION_SUFFIX in named and any(under(cwd, root) for root in roots))):
            return False
        return CONVERSATION_SUFFIX in named or "/memory" not in named

    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        if any(conversation(node) for node in write_targets(call)):
            return True
    return False


def write_targets(call: ast.Call) -> list[ast.expr]:
    """The path expressions that a call writes, moves or removes; empty for a call that writes no file."""
    function = call.func
    name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""
    owner = function.value if isinstance(function, ast.Attribute) else None
    module = owner.id if isinstance(owner, ast.Name) and owner.id in ("os", "shutil") else ""
    mode = next((argument for argument in (*call.args[1 if name == "open" and owner is None else 0:][:1],
                                           *(keyword.value for keyword in call.keywords if keyword.arg == "mode"))), None)
    if module == "os" and name in ("remove", "unlink", "truncate", "rmdir"):
        return call.args[:1]
    if module == "os" and name in MOVE_METHODS or module == "shutil" and name == "move":
        return list(call.args)
    if module == "shutil":
        return call.args[:1] if name == "rmtree" else call.args[1:]
    if name == "open" and isinstance(mode, ast.Constant) and isinstance(mode.value, str) and OPEN_WRITE_MODE.search(mode.value):
        return call.args[:1] if owner is None else [owner]
    if owner is not None and (name in PATH_METHODS or name.startswith("write")):
        return [owner]
    # Path.rename and Path.replace take one target; str.replace takes two or more arguments.
    if owner is not None and name in MOVE_METHODS and len(call.args) == 1 and not call.keywords:
        return [owner, *call.args]
    return []


def names_projects(text: str, cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether program text names a projects folder, or a conversation file from inside one."""
    return PROJECTS_TEXT.search(text) is not None or (
        CONVERSATION_SUFFIX in text and any(under(cwd, root) for root in roots))


def redirection_refusal(words: Sequence[str], cwd: Path, roots: Sequence[Path]) -> str:
    for index, word in enumerate(words[:-1]):
        if ">" in word and not word.startswith("<<"):
            destination = shell_word_text(words[index + 1])
            if target(expanded(destination, cwd), roots) is Target.CONVERSATION:
                return f"redirection to {destination}"
    return ""


def shell_word_text(raw: str) -> str:
    from scripts.hooks.checkpoint_gate import shell_text
    try:
        return shell_text(raw)
    except ValueError:
        return raw


def bash_refusal(command: str, cwd: Path, roots: Sequence[Path]) -> str:
    """The refusal for a Bash command, or "" when it changes no conversation file."""
    if (PROJECTS_TEXT.search(command) is None and ACCOUNT_TEXT.search(command) is None
            and CONVERSATION_SUFFIX not in command and not any(under(cwd, root) for root in roots)):
        return ""
    from scripts.hooks.checkpoint_gate import shell_commands, without_redirections
    from scripts.hooks.git_guard import program_position
    try:
        segments = [segment.words for segment in shell_commands(command) if segment.words]
    except ValueError:
        return "an unreadable command that names a projects folder" if PROJECTS_TEXT.search(command) else ""
    for raw_words in segments:
        if reason := redirection_refusal(raw_words, cwd, roots):
            return reason
        plain = without_redirections(raw_words)
        position = program_position(plain)
        if position >= len(plain):
            continue
        program = shell_word_text(plain[position]).rsplit("/", 1)[-1]
        words = [text for word in plain[position + 1:] if (text := shell_word_text(word))]
        if reason := command_refusal(program, words, command, cwd, roots):
            return reason
    return ""


def refusal(raw: str) -> str:
    """The refusal for a PreToolUse payload, or "" to allow it."""
    try:
        payload = cast(HookInput, json.loads(raw))
        tool = payload.get("tool_name", "")
        value = cast(object, payload.get("tool_input", {}))
        cwd = Path(payload.get("cwd") or os.getcwd())
    except (ValueError, AttributeError, TypeError):
        return ""
    if not isinstance(value, dict):
        return ""
    tool_input = cast(ToolInput, cast(object, value))
    roots = projects_roots()
    if tool in FILE_TOOLS:
        return file_tool_refusal(tool, tool_input, cwd, roots)
    cwd = working_folder(cwd, cast(object, tool_input.get("workdir")))
    command = shell_command(cast(object, tool_input.get("command", "")))
    if tool == "Bash":
        return bash_refusal(command, cwd, roots)
    if tool == "apply_patch":
        return patch_refusal(command, cwd, roots)
    return ""


def shell_command(value: object) -> str:
    """The command text. Codex can send a shell command as a list of words."""
    import shlex

    if isinstance(value, list):
        words = cast(list[object], value)
        return shlex.join(cast(list[str], words)) if all(isinstance(word, str) for word in words) else ""
    return value if isinstance(value, str) else ""


def working_folder(cwd: Path, workdir: object) -> Path:
    """The folder a Codex command runs in: its workdir, joined to the payload cwd."""
    return cwd / workdir if isinstance(workdir, str) and workdir else cwd


def patch_refusal(patch: str, cwd: Path, roots: Sequence[Path]) -> str:
    """The refusal for a Codex apply_patch text that adds, changes, deletes or moves to a conversation file."""
    from scripts.lib.patch_text import patch_paths

    for path in patch_paths(patch):
        if target(expanded(path, cwd), roots) is Target.CONVERSATION:
            return f"apply_patch on conversation file {path}"
    return ""


def guard_on() -> bool:
    """Whether the guard refuses. Only `enabled=off` turns it off; an unusable value keeps it on."""
    from scripts.lib import conf
    try:
        return conf.read(CONFIG).text("enabled") != "off"
    except (OSError, ValueError):
        return True


def record_path() -> Path:
    return Path.home() / RECORD


def session_name(payload: HookInput) -> str:
    """The Claude session name from its session record, else the session id."""
    try:
        path = Path.home() / ".claude/sessions" / f"{os.environ['CLAUDE_PID']}.json"
        record = cast(SessionRecord, json.loads(path.read_text(encoding="utf-8")))
        name = cast(object, record.get("name"))
        if isinstance(name, str) and name:
            return name
    except (KeyError, OSError, ValueError, AttributeError):
        pass
    return payload.get("session_id") or "unknown session"


def record_refusal(raw: str, reason: str) -> str:
    """Append one line: time, session name, tool and the refused form, with no file content. Return a fault or ""."""
    try:
        payload = cast(HookInput, json.loads(raw))
        fields = (datetime.now(UTC).isoformat(timespec="seconds"), session_name(payload),
                  payload.get("tool_name", ""), reason)
        line = "\t".join(" ".join(str(field).split()) for field in fields) + "\n"
        path = record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            _ = os.write(descriptor, line.encode())
        finally:
            os.close(descriptor)
    except (OSError, ValueError, AttributeError) as error:
        return " ".join(str(error).split())
    return ""

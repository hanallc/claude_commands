"""Find tool calls that change a conversation file, for pre-tool-use-transcript-guard.py.

A conversation file is a .jsonl file under a ~/.claude*/projects folder. Every account
folder links its projects folder to one real folder; the check knows each path form.
Memory files and other files in the projects folders stay writable, and reads stay allowed.
List 3192: memory_refusal also refuses a memory file write by a unit director or a worker.
List 5689: it refuses one by a showrunner too. Only producers keep memory.
"""
from __future__ import annotations

import ast
import builtins
import json
import os
import re
from collections.abc import Iterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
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
# Search programs that never run an argument as code, except through these rg options.
SEARCHERS = frozenset({"grep", "rg", "jq"})
SEARCHER_RUN_OPTIONS = ("--pre", "--hostname-bin")
# Python code that can start another program or hide such a call.
RUN_CALL = re.compile(r"(?:system|popen|subprocess|exec|spawn|pty|eval|getattr|__import__|importlib|runpy|ctypes)", re.IGNORECASE)
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?:\n|$)", re.DOTALL)
# Python methods that change the path they are called on. A write method's arguments are the content, not a path.
PATH_METHODS = frozenset({"write_text", "write_bytes", "touch", "unlink", "rmdir", "mkdir", "symlink_to", "hardlink_to"})
# Functions that change each path argument, called bare or from os or shutil.
FILE_FUNCTIONS = frozenset({"remove", "unlink", "truncate", "rmdir", "removedirs", "rename", "renames", "replace", "link",
                            "symlink", "rmtree", "move", "copy", "copy2", "copyfile", "copytree", "copymode", "copystat",
                            "utime", "chmod", "chown"})
# shutil functions that read their first path and write the others.
COPY_FUNCTIONS = frozenset({"copy", "copy2", "copyfile", "copytree", "copymode", "copystat"})
# Keyword arguments that are never a path.
NOT_PATH_KEYWORDS = frozenset({"mode", "encoding", "errors", "newline", "buffering", "closefd", "opener", "exist_ok",
                               "parents", "missing_ok", "follow_symlinks", "dirs_exist_ok", "ignore_errors", "onerror",
                               "onexc", "symlinks", "ignore", "copy_function", "data", "length", "times", "ns",
                               "dir_fd", "src_dir_fd", "dst_dir_fd", "target_is_directory", "flags"})
# Calls and attributes whose result text the guard can read from their arguments.
SAFE_PATH_CALLS = frozenset({"Path", "pathlib.Path", "PurePath", "PosixPath", "str", "open", "io.open", "os.path.join",
                             "os.path.expanduser", "os.path.abspath", "os.path.realpath", "os.path.normpath",
                             "os.path.dirname", "Path.home", "Path.cwd", "os.getcwd", "tempfile.gettempdir"})
SAFE_PATH_METHODS = frozenset({"with_suffix", "with_name", "with_stem", "joinpath", "expanduser", "resolve", "absolute"})
SAFE_PATH_ATTRIBUTES = frozenset({"parent", "name", "stem", "suffix"})
# Calls that run other code, so the guard cannot see their writes.
RUNNERS_OF_CODE = frozenset({"exec", "eval", "compile", "__import__", "getattr", "os.system", "os.popen",
                             "importlib.import_module", "runpy.run_path", "runpy.run_module"})
PROOF_DEPTH = 8
FOLDER_CHANGERS = frozenset({"cd", "pushd"})
OPEN_WRITE_MODE = re.compile(r"[wax+]")
# Inline program text that writes, moves or removes a file.
WRITE_CODE = re.compile("|".join((
    r"\.write\w*\(", r"\.rename\(", r"\.unlink\(", r"\.touch\(", r"os\.(?:remove|rename|replace|truncate)\b",
    r"shutil\.\w+", r"open\((?:[^)]*,)?\s*(?:mode\s*=\s*)?['\"][rbtU]*[wax][rbt+]*['\"]", r"\bprint\b[^;\n]*>\s*\"", r"\bunlink\b")))
# The modules, open keywords and open modes of Python code that only reads.
READER_MODULES = frozenset({"json", "sys", "re", "collections", "itertools", "datetime", "math"})
READER_OPEN_KEYWORDS = frozenset({"mode", "encoding", "errors"})
READER_OPEN_MODES = frozenset({"r", "rb"})
# Names that reach a module or a built-in function without an import.
HIDDEN_ACCESS = frozenset({"modules", "globals", "vars", "locals"})
# With a word of RUN_CALL or WRITE_CODE in its text, Python code passes only with these attributes, from-imports and built-ins.
READER_NAMES = frozenset("""
    load loads dump dumps JSONDecodeError JSONDecoder raw_decode argv stdin stdout stderr exit maxsize version platform
    read readline readlines close closed seek tell flush name
    capitalize casefold center count decode encode endswith expandtabs find format format_map hex fromhex index isalnum
    isalpha isascii isdecimal isdigit isidentifier islower isnumeric isprintable isspace istitle isupper join ljust lower
    lstrip maketrans partition removeprefix removesuffix replace rfind rindex rjust rpartition rsplit rstrip split
    splitlines startswith strip swapcase title translate upper zfill
    append clear copy extend insert pop remove reverse sort fromkeys get items keys popitem setdefault update values
    add difference difference_update discard intersection intersection_update isdisjoint issubset issuperset
    symmetric_difference symmetric_difference_update union
    compile escape findall finditer fullmatch match search sub subn group groups groupdict span start end expand pattern
    string lastgroup lastindex error A ASCII I IGNORECASE M MULTILINE S DOTALL U UNICODE X VERBOSE
    datetime date time timedelta timezone utc UTC now today utcnow fromisoformat fromtimestamp utcfromtimestamp strptime
    strftime ctime isoformat timestamp astimezone combine total_seconds weekday isoweekday isocalendar year month day hour
    minute second microsecond tzinfo utcoffset days seconds microseconds min max
    Counter OrderedDict defaultdict deque ChainMap most_common elements subtract total move_to_end appendleft popleft
    extendleft rotate maxlen
    accumulate batched chain from_iterable combinations combinations_with_replacement compress cycle dropwhile
    filterfalse groupby islice pairwise permutations product repeat starmap takewhile tee zip_longest
    ceil floor sqrt isqrt log log2 log10 exp pow fsum prod gcd lcm comb perm factorial fabs fmod hypot dist trunc pi e
    inf nan isnan isinf isfinite isclose args msg pos lineno colno
""".split())
READER_BUILTINS = frozenset("""
    print open len sorted sum min max any all enumerate zip map filter range reversed next iter slice
    str int float complex bool bytes list dict set tuple frozenset isinstance issubclass callable hasattr hash id
    abs round divmod pow repr ascii format chr ord bin oct hex exit quit Ellipsis NotImplemented
    BaseException Exception ArithmeticError AssertionError AttributeError EOFError FileNotFoundError IndexError IOError
    KeyError KeyboardInterrupt LookupError NameError NotImplementedError OSError OverflowError PermissionError
    RecursionError RuntimeError StopIteration SystemExit TypeError UnicodeDecodeError UnicodeEncodeError UnicodeError
    ValueError ZeroDivisionError BrokenPipeError
""".split())
OTHER_BUILTINS = frozenset(dir(builtins)) - READER_BUILTINS


# A memory folder: projects/<project>/memory. While MEMORY_CLOSED is set, a memory path counts as a conversation file.
MEMORY_TEXT = re.compile(r"/projects/[^/]+/memory(?:/|$)")
MEMORY_CLOSED: ContextVar[bool] = ContextVar("memory_closed", default=False)
# Staff kinds that do not write memory files (List 3192, List 5689), with where each puts its note.
UNIT_ADVICE = ("A unit director or a worker does not write a memory file. "
               + "Put the note in your List item, or send it to your showrunner.")
NO_MEMORY_KINDS = {
    "unit": UNIT_ADVICE,
    "worker": UNIT_ADVICE,
    "showrunner": ("A showrunner does not write a memory file. "
                   + "Put the note in the List item, or send it to your producer."),
}


@dataclass(frozen=True)
class MemoryRefusal:
    """A refused memory file write: the refused form, and where the session puts its note."""
    form: str
    advice: str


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
        if MEMORY_CLOSED.get() and MEMORY_TEXT.search(str(path)):
            return Target.CONVERSATION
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
        return f"{tool} on {closed_file()} {raw}"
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


def command_refusal(program: str, words: list[str], text: str, cwd: Path, roots: Sequence[Path],
                    proof_cwd: Path | None = None) -> str:
    """The refusal for one simple command: the program name and its argument words, unquoted.

    proof_cwd is the folder for the Python proof, when a folder change makes it differ from cwd.
    """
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
        if sources is not None and (not sources or any(python_writes_conversation(source, text, proof_cwd or cwd, roots)
                                                       for source in sources)):
            return f"{program} code that writes in a projects folder"
    return ""


def python_sources(words: Sequence[str], text: str) -> list[str] | None:
    """The inline Python of a command: its -c text, else its here-documents; None for a file or module run.

    An empty list means standard input code that the text does not show, such as a pipe.
    """
    if "-c" in words[:-1]:
        return [words[words.index("-c") + 1]]
    if bodies := [match[3] for match in HEREDOC.finditer(text)]:
        return bodies
    if any(word == "-m" or not word.startswith("-") for word in words):
        return None
    return []


def python_writes_conversation(source: str, text: str, cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether the Python source can write a conversation file. False only when the code proves each write target.

    A target is proved when it is built only from text, safe path calls and names with plain assignments,
    and the text names no projects folder, or names only a memory file. Code that does not parse counts as a write.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return True
    proof = PythonPaths(tree)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    for call in calls:
        if dotted(call.func).rsplit(".", 1)[-1] in ("chdir", "fchdir"):
            folder = proof.text(call.args[0]) if call.args else None
            if folder is None or ".claude" in folder or "projects" in folder:
                cwd = unknown_folder(roots)
    for call in calls:
        name = dotted(call.func)
        if name in RUNNERS_OF_CODE or name.split(".")[0] == "subprocess" or name.startswith(("os.exec", "os.spawn")):
            if WRITE_CODE.search(text):
                return True
            continue
        for target in write_targets(call):
            named = proof.text(target)
            if named is None or not other_file(named, cwd, roots):
                return True
    return False


def other_file(named: str, cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether a proved target text names a file outside the conversation files.

    Inside a projects folder, a relative target is another file only when it is a memory file.
    """
    memory_only = (not MEMORY_CLOSED.get() and "/memory/" in f"/{named}" and ".." not in named
                   and CONVERSATION_SUFFIX not in named)
    if not named.startswith(("/", "~", "$")) and any(under(cwd, root) for root in roots):
        return memory_only
    return "projects" not in named or memory_only


def dotted(node: ast.expr) -> str:
    """The dotted name of a name or attribute chain, such as os.path.join; "" for any other expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (owner := dotted(node.value)):
        return f"{owner}.{node.attr}"
    return ""


class PythonPaths:
    """The text a path expression can hold, from the literal parts and plain assignments of one program."""

    def __init__(self, tree: ast.Module) -> None:
        self.values: dict[str, list[ast.expr]] = {}
        stored: dict[str, int] = {}
        bound: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                stored[node.id] = stored.get(node.id, 0) + 1
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                self.values.setdefault(node.targets[0].id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
                self.values.setdefault(node.target.id, []).append(node.value)
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                self.values.setdefault(node.optional_vars.id, []).append(node.context_expr)
        # A name is plain only when each of its bindings is a recorded assignment.
        self.plain: set[str] = {name for name, values in self.values.items()
                      if name not in bound and stored.get(name, 0) == len(values)}

    def text(self, node: ast.expr, depth: int = 0) -> str | None:
        """The text the expression can hold, or None when the code does not prove it."""
        if depth > PROOF_DEPTH:
            return None
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else node.value.decode(errors="replace") if isinstance(node.value, bytes) else ""
        if isinstance(node, ast.JoinedStr):
            return self.joined(node.values, depth)
        if isinstance(node, ast.FormattedValue):
            return self.text(node.value, depth + 1)
        if isinstance(node, ast.BinOp):
            return self.joined((node.left, node.right), depth, "/")
        if isinstance(node, ast.Name):
            if node.id not in self.plain:
                return None
            return self.joined(self.values[node.id], depth, "\n")
        if isinstance(node, ast.Attribute) and node.attr in SAFE_PATH_ATTRIBUTES:
            return self.text(node.value, depth + 1)
        if isinstance(node, ast.Call):
            name = dotted(node.func)
            arguments = (*node.args, *(keyword.value for keyword in node.keywords))
            if name in SAFE_PATH_CALLS:
                return self.joined(arguments, depth, "/")
            if isinstance(node.func, ast.Attribute) and node.func.attr in SAFE_PATH_METHODS:
                return self.joined((node.func.value, *arguments), depth, "/")
        return None

    def joined(self, nodes: Sequence[ast.expr], depth: int, separator: str = "") -> str | None:
        parts: list[str] = []
        for node in nodes:
            part = self.text(node, depth + 1)
            if part is None:
                return None
            parts.append(part)
        return separator.join(parts)


def write_targets(call: ast.Call) -> list[ast.expr]:
    """The path expressions that a call can write, move or remove; empty for a call that writes no file.

    A path keyword argument, a mode that is not text, and a bare call of a file function count as writes.
    """
    function = call.func
    name = dotted(function)
    attribute = function.attr if isinstance(function, ast.Attribute) else ""
    owner = function.value if isinstance(function, ast.Attribute) else None
    paths = [keyword.value for keyword in call.keywords if keyword.arg not in NOT_PATH_KEYWORDS]
    module = name.rsplit(".", 1)[0] if "." in name else ""
    leaf = name.rsplit(".", 1)[-1] if name else attribute
    if module in ("os", "shutil") or (owner is None and leaf in FILE_FUNCTIONS):
        if module == "shutil" and leaf in COPY_FUNCTIONS:
            return [*call.args[1:], *paths]
        # Each shutil function can write; one that the guard does not know counts each argument as a target.
        if leaf in FILE_FUNCTIONS or module == "shutil":
            return [*call.args, *paths]
        if module in ("os", "shutil") and leaf in ("open", "makedirs", "mkdir"):
            return [*call.args[:1], *paths]
    if leaf == "open" and (owner is None or module in ("io", "builtins")):
        return [*call.args[:1], *paths] if writes_mode(call, 1) else []
    if owner is None:
        return []
    if dotted(owner) in ("sys.stdout", "sys.stderr"):
        return []
    if attribute == "open":
        return [owner, *paths] if writes_mode(call, 0) else []
    if attribute in PATH_METHODS or attribute.startswith("write"):
        return [owner, *call.args[:1]] if dotted(owner) in ("Path", "pathlib.Path") else [owner]
    # Path.rename and Path.replace take one target; str.replace takes two or more arguments.
    if attribute == "rename" or (attribute == "replace" and (len(call.args) == 1 or paths)):
        return [owner, *call.args, *paths]
    return []


def writes_mode(call: ast.Call, position: int) -> bool:
    """Whether an open call can write: a write mode, or a mode that is not a text constant."""
    mode = next((keyword.value for keyword in call.keywords if keyword.arg == "mode"),
                call.args[position] if len(call.args) > position else None)
    if mode is None:
        return False
    return not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)) or OPEN_WRITE_MODE.search(mode.value) is not None


def names_projects(text: str, cwd: Path, roots: Sequence[Path]) -> bool:
    """Whether program text names a projects folder, or a conversation file from inside one."""
    return PROJECTS_TEXT.search(text) is not None or (
        CONVERSATION_SUFFIX in text and any(under(cwd, root) for root in roots))


def redirection_refusal(words: Sequence[str], cwd: Path, roots: Sequence[Path]) -> str:
    """The refusal for a redirection to a conversation file.

    Only an operator redirects in the outer shell. A ">" inside a word also counts, because a program can run
    that word as code, unless the command is a known reader.
    """
    reader = None
    for index, word in enumerate(words[:-1]):
        if ">" in word and not word.startswith("<<"):
            if not word.startswith(("<", ">")):
                reader = is_reader(words) if reader is None else reader
                if reader:
                    continue
            destination = shell_word_text(words[index + 1])
            if target(expanded(destination, cwd), roots) is Target.CONVERSATION:
                return f"redirection to {destination}"
    return ""


def is_reader(raw_words: Sequence[str]) -> bool:
    """Whether the command is one search program, or Python -c code that only reads."""
    from scripts.hooks.checkpoint_gate import dynamic_argument, without_redirections
    from scripts.hooks.git_guard import program_position

    words = without_redirections(tuple(raw_words))
    position = program_position(words)
    # program_position takes the folder of env -C for the program.
    if 1 < position < len(words) and words[position - 1] in ("-C", "--chdir") and words[position - 2] == "env":
        words = ["env", *words[position + 1:]]
        position = program_position(words)
    if position >= len(words):
        return False
    program = shell_word_text(words[position]).rsplit("/", 1)[-1]
    arguments = [shell_word_text(word) for word in words[position + 1:]]
    if program in SEARCHERS:
        return not any(argument.startswith(SEARCHER_RUN_OPTIONS) for argument in arguments)
    if PYTHON.fullmatch(program) is None or "-c" not in arguments[:-1]:
        return False
    options, code = arguments[:arguments.index("-c")], arguments[arguments.index("-c") + 1]
    # A file or module before -c gets it as its own argument.
    if any(not option.startswith("-") or option.startswith("-m") for option in options):
        return False
    # The shell can put other code in place of a variable or a command substitution.
    if dynamic_argument(words[position + 2 + len(options)]):
        return False
    return python_only_reads(code)


def python_only_reads(source: str) -> bool:
    """Whether the code imports only READER_MODULES and opens files only to read.

    When its text holds a word of RUN_CALL or WRITE_CODE, also as data, the code must use only known reading names.
    Code that does not parse does not only read.
    """
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    reads = {id(node.func) for node in nodes if isinstance(node, ast.Call) and opens_to_read(node)}
    for node in nodes:
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            modules = []
        if any(module not in READER_MODULES for module in modules):
            return False
        name = (node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute)
                else node.name if isinstance(node, ast.alias) else "")
        # Another name for open, or an open method, hides the mode.
        if name.startswith("__") or name in HIDDEN_ACCESS or (name == "open" and id(node) not in reads):
            return False
    if RUN_CALL.search(source) is None and WRITE_CODE.search(source) is None:
        return True
    return all(uses_reading_names(node) for node in nodes)


def uses_reading_names(node: ast.AST) -> bool:
    """Whether the node names no unknown attribute, from-import or built-in, no word of RUN_CALL, and no "__" name.

    A class and a class pattern can reach an attribute by text, so they are refused.
    """
    if isinstance(node, ast.Constant):
        return True
    if (isinstance(node, (ast.ClassDef, ast.MatchClass))
            or (isinstance(node, ast.Attribute) and node.attr not in READER_NAMES)
            or (isinstance(node, ast.ImportFrom) and any(alias.name not in READER_NAMES for alias in node.names))
            or (isinstance(node, ast.Name) and node.id in OTHER_BUILTINS)):
        return False
    fields = cast(Iterable[tuple[str, object]], ast.iter_fields(node))
    for _, value in fields:
        values = cast(list[object], value) if isinstance(value, list) else [value]
        if any(isinstance(name, str) and (name.startswith("__") or RUN_CALL.search(name)) for name in values):
            return False
    return True


def opens_to_read(call: ast.Call) -> bool:
    """Whether the call is open with one path, and at most a literal read mode, an encoding and an errors value."""
    if not isinstance(call.func, ast.Name) or call.func.id != "open" or not 1 <= len(call.args) <= 2:
        return False
    if isinstance(call.args[0], ast.Starred) or any(keyword.arg not in READER_OPEN_KEYWORDS for keyword in call.keywords):
        return False
    modes = [*call.args[1:], *(keyword.value for keyword in call.keywords if keyword.arg == "mode")]
    return all(isinstance(mode, ast.Constant) and mode.value in READER_OPEN_MODES for mode in modes)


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
    # The shell checks follow only a folder change that the text fixes. The Python proof also counts
    # a folder change that the text does not fix as a change into a projects folder.
    proof_cwd = cwd
    for raw_words in segments:
        if reason := redirection_refusal(raw_words, cwd, roots):
            return reason
        plain = without_redirections(raw_words)
        position = program_position(plain)
        if position >= len(plain):
            continue
        program = shell_word_text(plain[position]).rsplit("/", 1)[-1]
        words = [text for word in plain[position + 1:] if (text := shell_word_text(word))]
        if program in FOLDER_CHANGERS:
            folder = changed_folder(arguments(words), cwd, roots)
            proof_cwd = proof_cwd if any(under(proof_cwd, root) for root in roots) else folder or unknown_folder(roots)
            cwd = folder or cwd
        elif reason := command_refusal(program, words, command, cwd, roots, proof_cwd):
            return reason
    return ""


def changed_folder(words: Sequence[str], cwd: Path, roots: Sequence[Path]) -> Path | None:
    """The folder after a cd or pushd, or None when the text does not fix it.

    Inside a projects folder the folder stays, because a subshell can keep it.
    """
    if any(under(cwd, root) for root in roots):
        return cwd
    if not words:
        return HOME
    word = words[0]
    if word == "-" or GLOB.search(word) or any(mark in word.replace("${HOME}", "").replace("$HOME", "") for mark in "$`"):
        return None
    return expanded(word, cwd)


def unknown_folder(roots: Sequence[Path]) -> Path:
    """A stand-in folder inside a projects folder, for a folder change the text does not fix."""
    return (roots[0] if roots else HOME / ".claude/projects") / "unknown-folder"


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


def memory_refusal(raw: str) -> MemoryRefusal | None:
    """The refusal for a call by a unit director, a worker or a showrunner that writes a memory file, or None.

    The staff file is read only when the payload text names a memory folder.
    """
    if "/memory" not in raw:
        return None
    try:
        session = cast(object, cast(HookInput, json.loads(raw)).get("session_id"))
    except (ValueError, AttributeError, TypeError):
        return None
    if not isinstance(session, str) or not session:
        return None
    from scripts.production import staff
    from scripts.production.development_roles import base_kind

    try:
        row = staff.local_by_current_session(session)
    except (OSError, ValueError, staff.StaffUnreadable):
        return None
    advice = None if row is None else NO_MEMORY_KINDS.get(base_kind(row.kind))
    if advice is None:
        return None
    token = MEMORY_CLOSED.set(True)
    try:
        form = refusal(raw)
    finally:
        MEMORY_CLOSED.reset(token)
    return MemoryRefusal(form, advice) if form else None


def closed_file() -> str:
    return "memory file" if MEMORY_CLOSED.get() else "conversation file"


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
            return f"apply_patch on {closed_file()} {path}"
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

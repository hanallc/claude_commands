"""Read import, path, folder scan and script call facts from Python source.

No source is imported or evaluated. The affected_modules spawn workers import
this module alone, so keep its imports small.
Bump affected_modules.EXTRACTOR_VERSION whenever these fact semantics change.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain
from multiprocessing.connection import Connection
from pathlib import Path, PurePosixPath
import re
import signal
from typing import cast

from scripts.lib import cancellation


PATH_TOKEN = re.compile(r"[A-Za-z0-9_.\-/]+")


@dataclass(frozen=True)
class ValidPython:
    pass


@dataclass(frozen=True)
class InvalidPython:
    message: str


@dataclass(frozen=True)
class SourceFileRoot:
    pass


@dataclass(frozen=True)
class AbsolutePathRoot:
    path: str


@dataclass(frozen=True)
class ParameterRoot:
    name: str


@dataclass(frozen=True)
class ImportedRoot:
    target: str


@dataclass(frozen=True)
class UnrootedPath:
    pass


@dataclass(frozen=True)
class OutsideRepository:
    pass


@dataclass(frozen=True)
class ScanPath:
    root: SourceFileRoot | AbsolutePathRoot | ParameterRoot | ImportedRoot
    parts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanPattern:
    directory: ScanPath | UnrootedPath
    pattern: str
    recursive: bool


@dataclass(frozen=True)
class ScanCall:
    target: str
    arguments: tuple[ScanPath | UnrootedPath, ...]
    keywords: tuple[tuple[str, ScanPath | UnrootedPath], ...]


type SourceBindings = tuple[tuple[str, ScanPath | UnrootedPath], ...]


@dataclass(frozen=True)
class ScanScope:
    name: str
    parameters: tuple[str, ...]
    bindings: SourceBindings
    scans: tuple[ScanPattern, ...]
    calls: tuple[ScanCall, ...]


@dataclass(frozen=True, order=True)
class RepositoryScan:
    directory: str
    pattern: str
    recursive: bool


@dataclass(frozen=True)
class SourceFacts:
    # Relative imports retain their level until resolved from the current path.
    imports: tuple[tuple[int, str, tuple[str, ...]], ...]
    tokens: frozenset[str]
    config_reads: frozenset[str]
    syntax: ValidPython | InvalidPython = ValidPython()
    scan_scopes: tuple[ScanScope, ...] = ()
    fixture_tokens: tuple[tuple[str, frozenset[str]], ...] = ()

    def tokens_for_fixture(self, path: str) -> frozenset[str]:
        for suffix, tokens in self.fixture_tokens:
            if path.endswith(suffix):
                return tokens
        return self.tokens


@dataclass(frozen=True)
class SourceGraph:
    imports: dict[str, set[str]]
    tokens: dict[str, frozenset[str]]
    config_reads: dict[str, frozenset[str]]
    repository_scans: dict[str, frozenset[RepositoryScan]]


def path_tokens(text: str) -> frozenset[str]:
    return frozenset(match.group().removeprefix("./") for match in PATH_TOKEN.finditer(text))


def fixture_texts(text: str, tree: ast.Module) -> Iterator[tuple[str, str]]:
    """Exclude sample imports and sender doubles. Keep other occurrences in the same file."""
    samples: list[ast.expr] = []
    data = bytearray(text, "utf-8")
    offsets = [0]
    for line in data.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))

    def omit(node: ast.expr) -> None:
        if node.end_lineno is not None and node.end_col_offset is not None:
            start = offsets[node.lineno - 1] + node.col_offset
            end = offsets[node.end_lineno - 1] + node.end_col_offset
            data[start:end] = b" " * (end - start)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args:
            function = ast.unparse(node.func)
            first = node.args[0]
            if function == "self.write" and len(node.args) == 2:
                content = node.args[1]
                values = (content.body, content.orelse) if isinstance(content, ast.IfExp) else (content,)
                for value in values:
                    if (isinstance(value, ast.Constant) and isinstance(value.value, str)
                            and value.value.startswith(("from scripts.", "import scripts."))):
                        samples.append(value)
            elif function == "subprocess.CompletedProcess" and ast.unparse(first) == "['send.py']":
                omit(first)
            elif function == "subprocess.TimeoutExpired" and ast.unparse(first) == "'send.py'":
                omit(first)
            elif function in ("patch", "mock.patch") and ast.unparse(first).endswith(".session_send_argv'"):
                for keyword in node.keywords:
                    if keyword.arg == "return_value" and ast.unparse(keyword.value) == "['send.py']":
                        omit(keyword.value)
            elif function == "self.executable" and ast.unparse(first) == "self.bin / 'send.py'":
                omit(first)
            elif function == "mock.patch.object" and len(node.args) == 3 and ast.unparse(node.args[1]) == "'SEND_SCRIPT'":
                if ast.unparse(node.args[2]) == "self.bin / 'send.py'":
                    omit(node.args[2])
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            if (ast.unparse(node.targets[0]) == "self.env['MERGE_CHECKPOINT_SEND']"
                    and ast.unparse(node.value) == "str(self.bin / 'send.py')"):
                omit(node.value)
        elif (isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple)
              and any("self.write(self.bin / name, PY_TOOL_STUB" in ast.unparse(stmt) for stmt in node.body)):
            for item in node.iter.elts:
                if isinstance(item, ast.Constant) and item.value == "send.py":
                    omit(item)
    # Each special path uses the common text with one additional filter.
    common = data.decode()
    if samples:
        for sample in samples:
            omit(sample)
        yield "/test_affected_modules.py", data.decode()
    if 'if name == "send.py":' in common:
        yield "/gate_test_support.py", common.replace('if name == "send.py":', 'if name == "":')
    yield "", common


def scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Visit one lexical scope without entering a nested scope."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from scope_nodes(child)


def scan_path(node: ast.AST, bindings: dict[str, ScanPath | UnrootedPath],
              aliases: dict[str, str]) -> ScanPath | UnrootedPath:
    """Retain a source path without reading or executing source."""
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = ast.unparse(node)
        if name in bindings:
            return bindings[name]
    if isinstance(node, ast.Name) and node.id == "__file__":
        return ScanPath(SourceFileRoot())
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str) and PurePosixPath(node.right.value).is_absolute():
            return ScanPath(AbsolutePathRoot(node.right.value))
        left = scan_path(node.left, bindings, aliases)
        if isinstance(left, ScanPath) and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
            suffix = PurePosixPath(node.right.value)
            return ScanPath(left.root, (*left.parts, *suffix.parts))
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        parent = scan_path(node.value, bindings, aliases)
        if isinstance(parent, ScanPath):
            return ScanPath(parent.root, (*parent.parts, ".."))
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int) and node.slice.value >= 0):
        parent = scan_path(node.value.value, bindings, aliases)
        if isinstance(parent, ScanPath):
            return ScanPath(parent.root, parent.parts + ("..",) * (node.slice.value + 1))
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"resolve", "absolute", "expanduser"}:
            return scan_path(node.func.value, bindings, aliases)
        if ast.unparse(node.func).rsplit(".", 1)[-1] in {"Path", "PurePath", "PurePosixPath"} and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str) and PurePosixPath(first.value).is_absolute():
                result = ScanPath(AbsolutePathRoot(first.value))
            else:
                result = scan_path(first, bindings, aliases)
            for argument in node.args[1:]:
                if not isinstance(result, ScanPath) or not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
                    return UnrootedPath()
                suffix = PurePosixPath(argument.value)
                if suffix.is_absolute():
                    result = ScanPath(AbsolutePathRoot(argument.value))
                else:
                    result = ScanPath(result.root, (*result.parts, *suffix.parts))
            return result
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = ast.unparse(node)
        for alias, target in aliases.items():
            if name == alias or name.startswith(alias + "."):
                return ScanPath(ImportedRoot(target + name.removeprefix(alias)))
    return UnrootedPath()


type ScanNode = ast.Import | ast.ImportFrom | ast.Assign | ast.AnnAssign | ast.Call
type ScopeDefinition = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def source_scan_scopes(definitions: dict[str, tuple[ScopeDefinition, list[ScanNode]]],
                       ls_files_calls: set[ast.Call]) -> tuple[ScanScope, ...]:
    """Resolve each scope after the walk records all definitions."""
    scopes: list[ScanScope] = []
    environments: dict[str, tuple[dict[str, ScanPath | UnrootedPath], dict[str, str]]] = {}
    for name, (definition, nodes) in definitions.items():
        parent = name.rpartition(".")[0]
        inherited, imported = environments.get(parent, ({}, {}))
        bindings = dict(inherited)
        aliases = dict(imported)
        parameters: tuple[str, ...] = ()
        if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
            parameters = tuple(argument.arg for argument in (*definition.args.posonlyargs, *definition.args.args,
                                                             *definition.args.kwonlyargs))
            if parameters and parameters[0] in {"self", "cls"}:
                parameters = parameters[1:]
            bindings.update((parameter, ScanPath(ParameterRoot(parameter))) for parameter in parameters)
        scans: list[ScanPattern] = []
        calls: list[ScanCall] = []
        for node in nodes:
            if isinstance(node, ast.Import):
                aliases.update((alias.asname or alias.name, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = "." * node.level + (node.module or "")
                aliases.update((alias.asname or alias.name, module + ("." if node.module else "") + alias.name)
                               for alias in node.names)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                value = scan_path(node.value, bindings, aliases)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                bindings.update((ast.unparse(target), value) for target in targets
                                if isinstance(target, (ast.Name, ast.Attribute)))
            elif isinstance(node, ast.Call):
                target = ast.unparse(node.func)
                if target.startswith(("self.", "cls.")):
                    target = parent + "." + target.split(".", 1)[1]
                for alias, imported_name in aliases.items():
                    if target == alias or target.startswith(alias + "."):
                        target = imported_name + target.removeprefix(alias)
                        break
                for prefix in (name, parent):
                    if f"{prefix}.{target}".lstrip(".") in definitions:
                        target = f"{prefix}.{target}".lstrip(".")
                        break
                arguments = tuple(scan_path(argument, bindings, aliases) for argument in node.args)
                keywords = tuple((keyword.arg, scan_path(keyword.value, bindings, aliases))
                                 for keyword in node.keywords if keyword.arg is not None)
                if target in definitions or any(isinstance(value, ScanPath) for value in (*arguments, *(item[1] for item in keywords))):
                    calls.append(ScanCall(target, arguments, keywords))
                if isinstance(node.func, ast.Attribute) and node.func.attr in {"glob", "rglob"}:
                    directory = scan_path(node.func.value, bindings, aliases)
                    pattern = node.args[0] if node.args else ast.Constant("*")
                    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
                        scans.append(ScanPattern(directory, pattern.value, node.func.attr == "rglob"))
                    else:
                        scans.append(ScanPattern(directory, "*", True))
                elif target.endswith(".walk") and arguments:
                    scans.append(ScanPattern(arguments[0], "*", True))
                elif node in ls_files_calls:
                    directories = [value for key, value in keywords if key == "cwd"] or list(arguments)
                    if directories:
                        scans.append(ScanPattern(directories[0], "*", True))
        environments[name] = bindings, aliases
        scopes.append(ScanScope(name, parameters, tuple(bindings.items()), tuple(scans), tuple(calls)))
    return tuple(scopes)


class _SourceFactWalk:
    def __init__(self, tree: ast.Module, config_reads: set[str]) -> None:
        self.definitions: dict[str, tuple[ScopeDefinition, list[ScanNode]]] = {"": (tree, [])}
        self.imports_by_depth: dict[int, list[ast.Import | ast.ImportFrom]] = defaultdict(list)
        self.config_calls: list[tuple[ast.expr, str]] = []
        self.ls_files_calls: set[ast.Call] = set()
        self.walk(tree, config_reads)

    def walk(self, tree: ast.Module, config_reads: set[str]) -> None:
        stack: list[tuple[ast.AST, int, str, list[ScanNode] | None, bool] | None] = [
            (tree, 0, "", self.definitions[""][1], False)
        ]
        active_calls: list[ast.Call] = []
        while stack:
            entry = stack.pop()
            if entry is None:
                _ = active_calls.pop()
                continue
            node, depth, name, scope, in_copy_source = entry
            child_depth = depth + 1
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{name}.{node.name}".lstrip(".")
                body: list[ScanNode] = []
                self.definitions[name] = node, body
                # Scans use only the body. Imports and definitions can also occur in other fields.
                fields = list(cast(Iterator[tuple[str, object]], ast.iter_fields(node)))
                for field, value in reversed(fields):
                    children = cast(list[object], value) if isinstance(value, list) else [value]
                    child_scope = body if field == "body" else None
                    for child in reversed(children):
                        if isinstance(child, ast.AST):
                            stack.append((child, child_depth, name, child_scope, in_copy_source))
                continue

            if isinstance(node, ast.Lambda):
                scope = None
            copy_source: ast.expr | None = None
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports_by_depth[depth].append(node)
                if scope is not None:
                    scope.append(node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                if scope is not None:
                    scope.append(node)
            elif isinstance(node, ast.Call):
                if scope is not None:
                    scope.append(node)
                active_calls.append(node)
                # Pop the active call after its children.
                stack.append(None)
                if node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        self.config_calls.append((node.func, first.value))
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "copytree":
                        copy_source = first
            elif isinstance(node, ast.Constant):
                if node.value == "ls-files":
                    self.ls_files_calls.update(active_calls)
                if in_copy_source and node.value == "config":
                    config_reads.add("*")
                continue
            elif isinstance(node, ast.JoinedStr) and any(
                    isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.endswith(".conf")
                    for part in node.values):
                config_reads.add("*")

            for child in reversed(list(ast.iter_child_nodes(node))):
                stack.append((child, child_depth, name, scope, in_copy_source or child is copy_source))


def extract_facts(text: str, path: str) -> SourceFacts:
    tokens = path_tokens(text)
    config_reads = {Path(token).name.removesuffix(".conf") for token in tokens if token.endswith(".conf")}
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as error:
        return SourceFacts((), tokens, frozenset(config_reads), InvalidPython(error.msg))
    walk = _SourceFactWalk(tree, config_reads)
    imports: list[tuple[int, str, tuple[str, ...]]] = []
    conf_modules: set[str] = set()
    conf_functions: set[str] = set()
    # Group the imports by depth to preserve breadth-first order.
    for node in chain.from_iterable(walk.imports_by_depth[depth] for depth in sorted(walk.imports_by_depth)):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name, ()) for alias in node.names)
            conf_modules.update(alias.asname or alias.name for alias in node.names
                                if alias.name in {"conf", "scripts.lib.conf"})
        else:
            imports.append((node.level, node.module or "", tuple(alias.name for alias in node.names)))
            if not node.level and node.module == "scripts.lib":
                conf_modules.update(alias.asname or alias.name for alias in node.names if alias.name == "conf")
            elif not node.level and node.module == "scripts.lib.conf":
                conf_functions.update(alias.asname or alias.name for alias in node.names)
    for function, first in walk.config_calls:
        reader = isinstance(function, ast.Name) and function.id in conf_functions
        if isinstance(function, ast.Attribute):
            parts: list[str] = []
            module = function.value
            while isinstance(module, ast.Attribute):
                parts.append(module.attr)
                module = module.value
            if isinstance(module, ast.Name):
                reader = ".".join((module.id, *reversed(parts))) in conf_modules
        if reader:
            config_reads.add(Path(first).name.removesuffix(".conf"))
    variants: tuple[tuple[str, str], ...] = ()
    if "send.py" in tokens:
        try:
            variants = tuple(fixture_texts(text, tree))
        except RecursionError:
            # Keep all tokens if the filter cannot process a deep expression.
            pass
    fixtures = tuple((suffix, path_tokens(filtered)) for suffix, filtered in variants if filtered != text)
    return SourceFacts(tuple(imports), tokens, frozenset(config_reads),
                       scan_scopes=source_scan_scopes(walk.definitions, walk.ls_files_calls),
                       fixture_tokens=fixtures)


type ExtractionResult = SourceFacts | Exception
type IndexedSource = tuple[int, str, str]


def extract_slice_results(sources: list[IndexedSource]) -> list[tuple[int, ExtractionResult]]:
    results: list[tuple[int, ExtractionResult]] = []
    for index, path, source in sources:
        try:
            result = extract_facts(source, path)
        except Exception as error:
            results.append((index, error))
        else:
            results.append((index, result))
    return results


def extract_slice(connection: Connection) -> None:
    # The parent blocks cancellation while it registers new workers.
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, cancellation.CANCELLATION_SIGNALS)
    with connection:
        try:
            sources = cast(list[IndexedSource], connection.recv())
        except (EOFError, OSError):
            return
        connection.send(extract_slice_results(sources))

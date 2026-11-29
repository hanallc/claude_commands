"""Select tests from imports, recorded reads, folder scans, and script calls.

No source is imported or evaluated. Callers own certification and execution.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
import copy
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import cache
from importlib.metadata import packages_distributions
from io import BytesIO
from pathlib import Path, PurePosixPath
import itertools
import json
import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from typing import cast, override

from scripts.lib import conf
from scripts.test_times.gate_record import (
    ListedDirectory, LocalModuleReadsUnavailable, ModuleReadHistory, ModuleReadRecord, NoConfigReadRecord,
    NoContentReadRecord, NoFolderScanRecord, RecordedConfigReads, RecordedContentReads, RecordedFolderScans,
    RecursiveDirectory, WholeRepository, read_latest_module_reads,
)
from scripts.production.gate_modules import is_test_module
from scripts.style.git_process import GitBlob, parse_status_z, parse_tree_listing, read_batch_blob


@dataclass(frozen=True)
class CertifiedBase:
    commit: str
    at: str


@dataclass(frozen=True)
class NoCertifiedBase:
    pass


@dataclass(frozen=True)
class AffectedSelection:
    base: CertifiedBase
    changed_files: tuple[str, ...]
    modules: tuple[Path, ...]


@dataclass(frozen=True)
class FullSuite:
    reason: str


class GraphError(Exception):
    """Git or source cannot establish a safe dependency graph."""


def git_output(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments],
                            capture_output=True, text=True, errors="replace", check=False)
    if result.returncode:
        raise GraphError(result.stderr.strip() or f"git {' '.join(arguments)} failed")
    return result.stdout


# Bump the extractor version whenever source-fact semantics change.
CACHE_FORMAT_VERSION = 3
EXTRACTOR_VERSION = 22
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


@dataclass(frozen=True, order=True)
class NameFilter:
    """The file names that the code which takes the paths of a scan rejects before it reads a file."""
    excludes: tuple[str, ...] = ()
    keeps: tuple[str, ...] = ()

    def rejects(self, name: str) -> bool:
        return name not in self.keeps and any(fnmatchcase(name, pattern) for pattern in self.excludes)


@dataclass(frozen=True)
class ScanPattern:
    directory: ScanPath | UnrootedPath
    pattern: str
    recursive: bool
    names: NameFilter = NameFilter()
    scratch_tree: bool = False


@dataclass(frozen=True)
class ScanCall:
    target: str
    arguments: tuple[ScanPath | UnrootedPath, ...]
    keywords: tuple[tuple[str, ScanPath | UnrootedPath], ...]
    indirect: bool = False


@dataclass(frozen=True)
class ScanScope:
    name: str
    parameters: tuple[str, ...]
    bindings: tuple[tuple[str, ScanPath | UnrootedPath], ...]
    scans: tuple[ScanPattern, ...]
    calls: tuple[ScanCall, ...]
    defaults: tuple[tuple[str, ScanPath | UnrootedPath], ...] = ()
    class_body: bool = False
    exports: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, order=True)
class RepositoryScan:
    directory: str
    pattern: str
    recursive: bool
    names: NameFilter = NameFilter()


@dataclass(frozen=True)
class SourceFacts:
    # Relative imports retain their level until resolved from the current path.
    imports: tuple[tuple[int, str, tuple[str, ...]], ...]
    tokens: frozenset[str]
    config_reads: frozenset[str]
    syntax: ValidPython | InvalidPython = ValidPython()
    scan_scopes: tuple[ScanScope, ...] = ()


@dataclass(frozen=True)
class SourceGraph:
    imports: dict[str, set[str]]
    tokens: dict[str, frozenset[str]]
    config_reads: dict[str, frozenset[str]]
    repository_scans: dict[str, frozenset[RepositoryScan]]
    imported_test_scans: dict[str, frozenset[RepositoryScan]] = field(default_factory=dict)


def path_tokens(text: str) -> frozenset[str]:
    return frozenset(match.group().removeprefix("./") for match in PATH_TOKEN.finditer(text))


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


type Definition = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
type LoopValues = dict[str, tuple[str, ...]]

# A call in a literal loop gets one copy for each combination of the loop values, up to this count.
# Above the count, the loop names stay unknown and the scan reads the whole repository.
LOOP_VARIANT_LIMIT = 32


def bound_names(node: ast.AST) -> Iterator[str]:
    """Give each name that one node binds, deletes or declares global or nonlocal."""
    match node:
        case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
            yield name
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            yield name
        case (ast.ExceptHandler(name=str() as name) | ast.MatchAs(name=str() as name)
              | ast.MatchStar(name=str() as name) | ast.MatchMapping(rest=str() as name)):
            yield name
        case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
            yield from ((alias.asname or alias.name).split(".")[0] for alias in aliases)
        case ast.Global(names=names) | ast.Nonlocal(names=names):
            yield from names
        case _:
            pass


def literal_strings(node: ast.expr) -> tuple[str, ...] | None:
    """Give the strings of a literal tuple, list or set that holds only string constants."""
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return None
    strings = tuple(element.value for element in node.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str))
    return strings if len(strings) == len(node.elts) else None


def scope_children(node: ast.AST) -> Iterator[ast.AST]:
    """Give the children of a node that run in its scope.

    The body of a nested scope runs later, in its own scope. Its decorators and defaults run now.
    """
    if isinstance(node, ast.Lambda):
        skipped = {id(node.body)}
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        skipped = {id(statement) for statement in node.body}
    else:
        return ast.iter_child_nodes(node)
    return (child for child in ast.iter_child_nodes(node) if id(child) not in skipped)


def scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Visit the nodes of one scope, and the parts of a nested scope that run in it."""
    yield node
    for child in scope_children(node):
        yield from scope_nodes(child)


def scope_constants(definition: Definition, declared: frozenset[str]) -> dict[str, tuple[str, ...]]:
    """Find the names that a scope binds only once, to a literal tuple of strings.

    A tuple cannot change. A nested scope can bind the name only through a name in `declared`,
    which holds every global or nonlocal declaration in the module.
    A class body reads a module name until the class binds it, so a class scope has no constants.
    """
    if isinstance(definition, ast.ClassDef):
        return {}
    counts: Counter[str] = Counter()
    constants: dict[str, tuple[str, ...]] = {}
    for statement in definition.body:
        for node in scope_nodes(statement):
            counts.update(bound_names(node))
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Tuple) and (strings := literal_strings(node.value)) is not None):
                constants[node.targets[0].id] = strings
    # A star import can bind any name.
    return {name: strings for name, strings in constants.items()
            if counts[name] == 1 and name not in declared and not counts["*"]}


COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
STAT_TESTS = frozenset({"is_file", "is_dir", "is_symlink", "exists"})
OPPOSITES: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In}


def name_clause(clause: ast.expr, variable: str, constants: dict[str, tuple[str, ...]]) -> NameFilter | None:
    """Give the names that one clause rejects, or None when the clause is not a known name test.

    A clause is one test, or tests joined with `or`, so it keeps a name when one test keeps it.
    """
    prefix: str | None = None
    suffix: str | None = None
    keeps: list[str] = []
    for test in clause.values if isinstance(clause, ast.BoolOp) and isinstance(clause.op, ast.Or) else [clause]:
        if (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not) and isinstance(test.operand, ast.Call)
                and ast.unparse(test.operand.func) == f"{variable}.name.startswith" and len(test.operand.args) == 1
                and not test.operand.keywords and isinstance(argument := test.operand.args[0], ast.Constant)
                and isinstance(argument.value, str) and re.fullmatch(r"[^*?\[]*", argument.value) and prefix is None):
            prefix = argument.value
        elif (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.NotEq)
                and ast.unparse(test.left) == f"{variable}.suffix" and isinstance(value := test.comparators[0], ast.Constant)
                and isinstance(value.value, str) and re.fullmatch(r"\.[^.*?\[/]+", value.value) and suffix is None):
            suffix = value.value
        elif (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.In)
                and ast.unparse(test.left) == f"{variable}.name"):
            # A named set can change, so only a literal or a tuple constant gives the kept names.
            comparator = test.comparators[0]
            names = constants.get(comparator.id) if isinstance(comparator, ast.Name) else literal_strings(comparator)
            if names is None:
                return None
            keeps.extend(names)
        else:
            return None
    # Path.suffix is empty for a name that only starts with a dot, so a suffix needs one character before it.
    return NameFilter(((prefix or "?") + "*" + (suffix or ""),), tuple(keeps))


def pure_test(test: ast.expr, variable: str, constants: dict[str, tuple[str, ...]]) -> bool:
    """Tell whether a test reads only the name or the file type of the path, and no file."""
    match test:
        case ast.BoolOp(values=values):
            return all(pure_test(value, variable, constants) for value in values)
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            return pure_test(operand, variable, constants)
        case ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr=attribute), args=[], keywords=[]):
            return name == variable and attribute in STAT_TESTS
        case ast.Compare(left=ast.Constant(value=str()), ops=[ast.NotIn()],
                         comparators=[ast.Attribute(value=ast.Name(id=name), attr="parts")]):
            return name == variable
        case _:
            return name_clause(test, variable, constants) is not None


def name_filter(tests: list[ast.expr], variable: str, constants: dict[str, tuple[str, ...]]) -> NameFilter:
    """Keep the name tests that run before the first test that can read a file.

    The tests run in order: each `if` of a comprehension, then each value of an `and`.
    """
    if any(isinstance(node, ast.NamedExpr) for test in tests for node in ast.walk(test)):
        return NameFilter()
    pending = list(reversed(tests))
    excludes: set[str] = set()
    keeps: set[str] = set()
    while pending:
        test = pending.pop()
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            pending.extend(reversed(test.values))
        elif (clause := name_clause(test, variable, constants)) is not None:
            excludes.update(clause.excludes)
            keeps.update(clause.keeps)
        elif not pure_test(test, variable, constants):
            break
    return NameFilter(tuple(sorted(excludes)), tuple(sorted(keeps)))


def negated(test: ast.expr) -> ast.expr:
    """Give the opposite test, and keep the order of its parts."""
    match test:
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            return operand
        case ast.BoolOp(op=ast.And(), values=values):
            return ast.BoolOp(ast.Or(), [negated(value) for value in values])
        case ast.BoolOp(op=ast.Or(), values=values):
            return ast.BoolOp(ast.And(), [negated(value) for value in values])
        case ast.Compare(left=left, ops=[operator], comparators=comparators) if type(operator) in OPPOSITES:
            return ast.Compare(left, [OPPOSITES[type(operator)]()], comparators)
        case _:
            return ast.UnaryOp(ast.Not(), test)


def loop_conditions(body: list[ast.stmt]) -> list[ast.expr]:
    """Give the test that a loop body applies to each path before any other statement."""
    first = body[0]
    if not isinstance(first, ast.If) or first.orelse:
        return []
    if len(first.body) == 1 and isinstance(first.body[0], ast.Continue):
        return [negated(first.test)]
    return [first.test] if len(body) == 1 else []


def consumed_scan(node: ast.expr) -> ast.Call | None:
    """Give the glob call whose paths a loop takes one by one."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"sorted", "list", "tuple"}
            and len(node.args) == 1 and not node.keywords):
        node = node.args[0]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"glob", "rglob"}:
        return node
    return None


def closure_reads(node: ast.AST, name: str) -> bool:
    """Tell whether a lambda or a nested definition in a node reads a name. It can run after the loop."""
    return any(isinstance(scope, NESTED_SCOPES) and any(
        isinstance(child, ast.Name) and child.id == name and isinstance(child.ctx, ast.Load) for child in ast.walk(scope))
        for scope in ast.walk(node))


class ScopeLoops:
    """Visit one scope with the literal loop values around each node, and the name filter of each consumed glob call."""

    def __init__(self, definition: Definition, declared: frozenset[str]) -> None:
        self.definition: Definition = definition
        self.declared: frozenset[str] = declared
        self.known_constants: dict[str, tuple[str, ...]] | None = None
        self.known_loads: Counter[str] | None = None
        self.filters: dict[int, NameFilter] = {}

    def constants(self) -> dict[str, tuple[str, ...]]:
        if self.known_constants is None:
            self.known_constants = scope_constants(self.definition, self.declared)
        return self.known_constants

    def loads(self) -> Counter[str]:
        if self.known_loads is None:
            self.known_loads = Counter(node.id for statement in self.definition.body for node in ast.walk(statement)
                                       if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
        return self.known_loads

    def filter(self, node: ast.For | ast.AsyncFor | ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) -> None:
        """Record the name filter that a loop or a comprehension applies to the paths of its glob call."""
        if isinstance(node, (ast.For, ast.AsyncFor)):
            target = node.target
            if (not isinstance(target, ast.Name) or target.id in self.declared
                    or (scan := consumed_scan(node.iter)) is None or node.orelse):
                return
            # After the loop, the loop name holds the last path, which the filter can reject.
            inside = sum(isinstance(child, ast.Name) and child.id == target.id and isinstance(child.ctx, ast.Load)
                         for child in ast.walk(node))
            if self.loads()[target.id] == inside and not closure_reads(node, target.id):
                self.filters[id(scan)] = name_filter(loop_conditions(node.body), target.id, self.constants())
            return
        for generator in node.generators:
            if (isinstance(generator.target, ast.Name) and generator.target.id not in self.declared
                    and (scan := consumed_scan(generator.iter)) is not None and not closure_reads(node, generator.target.id)):
                self.filters[id(scan)] = name_filter(generator.ifs, generator.target.id, self.constants())

    def inner(self, target: ast.expr, iterable: ast.expr, bound: LoopValues, body: list[ast.stmt]) -> LoopValues:
        """Bind the loop name, unless the loop body binds it again or a global or nonlocal statement names it."""
        targets = {name for node in ast.walk(target) for name in bound_names(node)}
        result = {name: values for name, values in bound.items() if name not in targets}
        values = literal_strings(iterable)
        if values is None and isinstance(iterable, ast.Name):
            values = self.constants().get(iterable.id)
        if (values is not None and isinstance(target, ast.Name) and target.id not in self.declared
                and not any(name == target.id for step in body for node in ast.walk(step) for name in bound_names(node))):
            result[target.id] = values
        return result

    def nodes(self, node: ast.AST, bound: LoopValues, hidden: bool = False) -> Iterator[tuple[ast.AST, LoopValues, bool]]:
        """Visit the nodes of the scope in order. Record the filter of a loop before its glob call.

        The flag is true for a node that cannot read the class body names, such as a later part of a comprehension.
        """
        yield node, bound, hidden
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.filter(node)
            body = self.inner(node.target, node.iter, bound, node.body)
            for child in (node.target, node.iter):
                yield from self.nodes(child, bound, hidden)
            for child in node.body:
                yield from self.nodes(child, body, hidden)
            for child in node.orelse:
                yield from self.nodes(child, bound, hidden)
        elif isinstance(node, COMPREHENSIONS):
            self.filter(node)
            current = bound
            for index, generator in enumerate(node.generators):
                yield from self.nodes(generator.iter, current, hidden)
                if index == 0 and isinstance(self.definition, ast.ClassDef) and not hidden:
                    # Only the first iterable runs in the class body. The other parts read module names.
                    current, hidden = {}, True
                current = self.inner(generator.target, generator.iter, current, [])
                for condition in generator.ifs:
                    yield from self.nodes(condition, current, hidden)
            for part in (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,):
                yield from self.nodes(part, current, hidden)
        else:
            for child in scope_children(node):
                yield from self.nodes(child, bound, hidden)


class LoopValue(ast.NodeTransformer):
    """Replace each loop name with one of its literal values."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values: dict[str, str] = values

    @override
    def visit_Name(self, node: ast.Name) -> ast.expr:
        return ast.Constant(self.values[node.id]) if node.id in self.values and isinstance(node.ctx, ast.Load) else node


def loop_variants(node: ast.Call, bound: LoopValues) -> list[ast.Call]:
    """Give one copy of a call for each combination of the literal loop values that it reads."""
    names = sorted({child.id for child in ast.walk(node) if isinstance(child, ast.Name) and child.id in bound})
    choices = [bound[name] for name in names]
    if not names or math.prod(len(values) for values in choices) > LOOP_VARIANT_LIMIT:
        return [node]
    variants: list[ast.Call] = []
    for values in itertools.product(*choices):
        variant = copy.deepcopy(node)
        _ = LoopValue(dict(zip(names, values))).generic_visit(variant)
        variants.append(variant)
    return variants


# These functions refuse at run time a root that shares files with a checkout, so a call reads no repository file.
SCRATCH_TREE_MODULE = "scripts.lib.scratch_tree_test_support"
SCRATCH_TREE_FUNCTIONS = ("scratch_glob", "scratch_rglob", "scratch_ls_files")
SCRATCH_TREE_SCANS = frozenset(f"{SCRATCH_TREE_MODULE}.{function}" for function in SCRATCH_TREE_FUNCTIONS)
SCRATCH_TREE_PATCH_TARGETS = (
    "CHECKOUTS", "GIT_REDIRECTS", "_refuse_checkout", "_scratch_paths", "_checked_paths", *SCRATCH_TREE_FUNCTIONS,
)


def scratch_tree_names(tree: ast.Module) -> frozenset[str]:
    """Give the names that call the scratch tree functions, and that the module binds to nothing else."""
    imported: set[str] = set()
    bound: set[str] = set()
    module_names: set[str] = set()
    changed_objects: set[str] = set()
    for node in ast.walk(tree):
        # A patch target string can replace the run-time refusal, so the module keeps all its scans.
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and any(name in node.value for name in SCRATCH_TREE_PATCH_TARGETS)):
            return frozenset()
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    return frozenset()
                name = alias.asname or alias.name
                target = f"{node.module}.{alias.name}"
                module = node.level == 0 and target == SCRATCH_TREE_MODULE
                function = node.level == 0 and node.module == SCRATCH_TREE_MODULE and alias.name in SCRATCH_TREE_FUNCTIONS
                if node.level == 0 and (module or SCRATCH_TREE_MODULE.startswith(target + ".")):
                    module_names.add(name + SCRATCH_TREE_MODULE.removeprefix(target))
                (imported if module or function else bound).add(name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # A plain import binds the first package name, so only an `as` name calls the module.
                module = alias.name == SCRATCH_TREE_MODULE
                if module or SCRATCH_TREE_MODULE.startswith(alias.name + "."):
                    module_names.add(alias.asname + SCRATCH_TREE_MODULE.removeprefix(alias.name)
                                     if alias.asname else SCRATCH_TREE_MODULE)
                helper = module and alias.asname is not None
                (imported if helper else bound).add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            changed_objects.add(ast.unparse(node.value))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            bound.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            bound.add(node.rest)
    if module_names & changed_objects:
        return frozenset()
    return frozenset(imported - bound)


def scan_target(target: str, name: str, parent: str, definitions: dict[str, Definition],
                aliases: dict[str, str]) -> tuple[str, bool]:
    """Resolve a reference to a local scope or an imported name."""
    if target.startswith(("self.", "cls.")):
        target = parent + "." + target.split(".", 1)[1]
    imported = False
    for alias, imported_name in aliases.items():
        if target == alias or target.startswith(alias + "."):
            target = imported_name + target.removeprefix(alias)
            imported = True
            break
    for prefix in (name, parent):
        if f"{prefix}.{target}".lstrip(".") in definitions:
            return f"{prefix}.{target}".lstrip("."), imported
    return target, imported


def dotted_name(node: ast.Name | ast.Attribute) -> str:
    """Return a name or an attribute chain that starts with a name."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node.value, (ast.Name, ast.Attribute)) and (parent := dotted_name(node.value)):
        return f"{parent}.{node.attr}"
    return ""


def call_facts(node: ast.Call, name: str, parent: str, definitions: dict[str, Definition],
               bindings: dict[str, ScanPath | UnrootedPath], aliases: dict[str, str], names: NameFilter,
               scratch_tree: frozenset[str]) -> tuple[ScanCall | None, ScanPattern | None]:
    """Give the scope call and the folder scan that one call makes."""
    spelling = (dotted_name(node.func) if isinstance(node.func, (ast.Name, ast.Attribute)) else "") or ast.unparse(node.func)
    head = spelling.split(".", 1)[0]
    target, imported = scan_target(spelling, name, parent, definitions, aliases)
    if target in SCRATCH_TREE_SCANS:
        if head in scratch_tree:
            return None, None
        # A changed guard permits a scan. Keep the scan even when the root is unknown.
        root = next((keyword.value for keyword in node.keywords if keyword.arg == "root"),
                    node.args[0] if node.args else None)
        directory = scan_path(root, bindings, aliases) if root is not None else UnrootedPath()
        return None, ScanPattern(directory, "*", True, scratch_tree=True)
    arguments = tuple(scan_path(argument, bindings, aliases) for argument in node.args)
    keywords = tuple((keyword.arg, scan_path(keyword.value, bindings, aliases))
                     for keyword in node.keywords if keyword.arg is not None)
    call = None
    if (target in definitions or imported
            or any(isinstance(value, ScanPath) for value in (*arguments, *(item[1] for item in keywords)))):
        call = ScanCall(target, arguments, keywords)
    if isinstance(node.func, ast.Attribute) and node.func.attr in {"glob", "rglob"}:
        directory = scan_path(node.func.value, bindings, aliases)
        pattern = node.args[0] if node.args else ast.Constant("*")
        if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
            return call, ScanPattern(directory, pattern.value, node.func.attr == "rglob", names)
        return call, ScanPattern(directory, "*", True, names)
    # A walk through the imported ast module visits a syntax tree, not a folder.
    syntax_walk = target == "ast.walk" and head in aliases and head not in bindings
    if target.endswith(".walk") and arguments and not syntax_walk:
        return call, ScanPattern(arguments[0], "*", True)
    if any(isinstance(part, ast.Constant) and part.value == "ls-files" for part in ast.walk(node)):
        directories = [value for key, value in keywords if key == "cwd"] or list(arguments)
        if directories:
            return call, ScanPattern(directories[0], "*", True)
    return call, None


def source_scan_scopes(tree: ast.Module) -> tuple[ScanScope, ...]:
    """Keep parameters, paths, and scan calls in their lexical scopes."""
    definitions: dict[str, Definition] = {"": tree}
    declared: set[str] = set()

    def definitions_in(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                declared.update(child.names)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}".lstrip(".")
                definitions[name] = child
                definitions_in(child, name)
            else:
                definitions_in(child, prefix)

    definitions_in(tree, "")
    shared = frozenset(declared)
    scratch_tree = scratch_tree_names(tree)
    strings = {node.targets[0].id for node in tree.body
               if isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
               and isinstance(node.value.value, str)} - shared
    scopes: list[ScanScope] = []
    environments: dict[str, tuple[dict[str, ScanPath | UnrootedPath], dict[str, str]]] = {}
    for name, definition in definitions.items():
        parent = name.rpartition(".")[0]
        inherited, imported = environments.get(parent, ({}, {}))
        bindings = dict(inherited)
        aliases = dict(imported)
        parameters: tuple[str, ...] = ()
        defaults: list[tuple[str, ScanPath | UnrootedPath]] = []
        if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = definition.args
            positional = (*arguments.posonlyargs, *arguments.args)
            parameters = tuple(argument.arg for argument in (*positional, *arguments.kwonlyargs))
            if parameters and parameters[0] in {"self", "cls"}:
                parameters = parameters[1:]
            for argument, default in (*zip(positional[len(positional) - len(arguments.defaults):], arguments.defaults),
                                      *zip(arguments.kwonlyargs, arguments.kw_defaults)):
                # A call without the argument cannot scan a None default.
                if default is None or isinstance(default, ast.Constant) and default.value is None:
                    continue
                value = scan_path(default, inherited, imported)
                # A default that names a parameter of an outer function has no known root in a call.
                if isinstance(value, ScanPath) and isinstance(value.root, ParameterRoot):
                    value = UnrootedPath()
                defaults.append((argument.arg, value))
            bindings.update((parameter, ScanPath(ParameterRoot(parameter))) for parameter in parameters)
        scans: list[ScanPattern] = []
        calls: list[ScanCall] = []
        references: set[str] = set()
        parts: set[ast.AST] = set()
        rebound: Counter[str] = Counter()
        loops = ScopeLoops(definition, shared)
        for statement in definition.body:
            for node, bound, hidden in loops.nodes(statement, {}):
                if not name and strings:
                    rebound.update(bound_names(node))
                    if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                        strings.clear()
                if isinstance(node, ast.Call):
                    parts.add(node.func)
                elif isinstance(node, ast.Attribute):
                    parts.add(node.value)
                if isinstance(node, (ast.Name, ast.Attribute)) and node not in parts and (spelling := dotted_name(node)):
                    spelling = spelling.removesuffix(".__dict__")
                    target, imported_ref = scan_target(spelling, name, parent, definitions, aliases)
                    if imported_ref or target in definitions:
                        references.add(target)
                    # A package value can expose a submodule loaded by a dotted import.
                    references.update(target for key, target in aliases.items() if key.startswith(spelling + "."))
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    module = "." * node.level + (node.module or "") if isinstance(node, ast.ImportFrom) else ""
                    prefix = module + ("." if module and not module.endswith(".") else "")
                    for alias in node.names:
                        key = alias.asname or alias.name
                        target = prefix + alias.name
                        if alias.name == "*":
                            references.add(module)
                            if module == SCRATCH_TREE_MODULE:
                                aliases.update((function, prefix + function) for function in SCRATCH_TREE_FUNCTIONS)
                        elif key in aliases and aliases[key] != target:
                            references.add(aliases[key])
                        aliases[key] = target
                elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    value = scan_path(node.value, bindings, aliases)
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    bindings.update((ast.unparse(target), value) for target in targets
                                    if isinstance(target, (ast.Name, ast.Attribute)))
                elif isinstance(node, ast.Call):
                    for variant in loop_variants(node, bound) if bound else [node]:
                        call, scan = call_facts(variant, name, parent, definitions, inherited if hidden else bindings,
                                                aliases, loops.filters.get(id(node), NameFilter()), scratch_tree)
                        if call is not None:
                            calls.append(call)
                        if scan is not None:
                            scans.append(scan)
                elif isinstance(node, ast.Lambda):
                    for value in ast.walk(node.body):
                        if isinstance(value, (ast.Name, ast.Attribute)) and (spelling := dotted_name(value)):
                            target, imported_ref = scan_target(spelling, name, parent, definitions, aliases)
                            if imported_ref or target in definitions:
                                references.add(target)
        environments[name] = bindings, aliases
        calls.extend(ScanCall(target, (), (), indirect=True) for target in sorted(references))
        exports = {key: target for key, target in aliases.items() if key not in bindings} if not name else {}
        exports.update((key, "") for key in sorted(strings) if not name and rebound[key] == 1)
        scopes.append(ScanScope(name, parameters, tuple(bindings.items()), tuple(scans), tuple(calls), tuple(defaults),
                                isinstance(definition, ast.ClassDef), tuple(exports.items())))
    return tuple(scopes)


def extract_facts(text: str, path: str) -> SourceFacts:
    tokens = path_tokens(text)
    config_reads = {Path(token).name.removesuffix(".conf") for token in tokens if token.endswith(".conf")}
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as error:
        return SourceFacts((), tokens, frozenset(config_reads), InvalidPython(error.msg))
    imports: list[tuple[int, str, tuple[str, ...]]] = []
    conf_modules: set[str] = set()
    conf_functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name, ()) for alias in node.names)
            conf_modules.update(alias.asname or alias.name for alias in node.names
                                if alias.name in {"conf", "scripts.lib.conf"})
        elif isinstance(node, ast.ImportFrom):
            imports.append((node.level, node.module or "", tuple(alias.name for alias in node.names)))
            if not node.level and node.module == "scripts.lib":
                conf_modules.update(alias.asname or alias.name for alias in node.names if alias.name == "conf")
            elif not node.level and node.module == "scripts.lib.conf":
                conf_functions.update(alias.asname or alias.name for alias in node.names)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        reader = isinstance(function, ast.Name) and function.id in conf_functions
        if isinstance(function, ast.Attribute):
            parts: list[str] = []
            module = function.value
            while isinstance(module, ast.Attribute):
                parts.append(module.attr)
                module = module.value
            if isinstance(module, ast.Name):
                reader = ".".join((module.id, *reversed(parts))) in conf_modules
        first = node.args[0]
        if reader and isinstance(first, ast.Constant) and isinstance(first.value, str):
            config_reads.add(Path(first.value).name.removesuffix(".conf"))
    # A computed config name or a copied config folder can read any config file.
    if any(isinstance(node, ast.JoinedStr) and any(
            isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.endswith(".conf")
            for part in node.values) for node in ast.walk(tree)):
        config_reads.add("*")
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "copytree" and node.args
                and any(isinstance(part, ast.Constant) and part.value == "config" for part in ast.walk(node.args[0]))):
            config_reads.add("*")
    return SourceFacts(tuple(imports), tokens, frozenset(config_reads), scan_scopes=source_scan_scopes(tree))


def indexed_files(repo: Path) -> tuple[set[str], dict[str, str]]:
    tracked: set[str] = set()
    blobs: dict[str, str] = {}
    for entry in git_output(repo, "ls-files", "--stage", "-z").split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        mode, blob, stage = metadata.split()
        if stage != "0":
            raise GraphError(f"unmerged index entry: {path}")
        tracked.add(path)
        # A symlink's blob hashes its target name, not the text we read through it.
        if mode in {"100644", "100755"}:
            blobs[path] = blob
    return tracked, blobs


def encoded_scan_path(value: ScanPath | UnrootedPath) -> object:
    if isinstance(value, UnrootedPath):
        return None
    match value.root:
        case SourceFileRoot():
            root = ["file"]
        case AbsolutePathRoot(path):
            root = ["absolute", path]
        case ParameterRoot(name):
            root = ["parameter", name]
        case ImportedRoot(target):
            root = ["import", target]
    return [root, value.parts]


def scan_strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(part, str) for part in cast(list[object], value)):
        raise ValueError("invalid scan strings")
    return tuple(cast(list[str], value))


def scan_rows(value: object, length: int) -> list[list[object]]:
    if not isinstance(value, list):
        raise ValueError("invalid scan rows")
    result: list[list[object]] = []
    for row in cast(list[object], value):
        if not isinstance(row, list) or len(cast(list[object], row)) != length:
            raise ValueError("invalid scan row")
        result.append(cast(list[object], row))
    return result


def decoded_scan_path(value: object) -> ScanPath | UnrootedPath:
    if value is None:
        return UnrootedPath()
    root, parts = scan_rows([value], 2)[0]
    names = scan_strings(root)
    origin: SourceFileRoot | AbsolutePathRoot | ParameterRoot | ImportedRoot
    if names == ("file",):
        origin = SourceFileRoot()
    elif len(names) == 2 and names[0] == "absolute":
        origin = AbsolutePathRoot(names[1])
    elif len(names) == 2 and names[0] == "parameter":
        origin = ParameterRoot(names[1])
    elif len(names) == 2 and names[0] == "import":
        origin = ImportedRoot(names[1])
    else:
        raise ValueError("invalid scan root")
    return ScanPath(origin, scan_strings(parts))


def decoded_scan_scopes(value: object) -> tuple[ScanScope, ...]:
    result: list[ScanScope] = []
    for name, parameters, bindings, scans, calls, defaults, class_body, exports in scan_rows(value, 8):
        if not isinstance(name, str) or not isinstance(class_body, bool):
            raise ValueError("invalid scan scope name")
        paths: list[tuple[str, ScanPath | UnrootedPath]] = []
        for key, path in scan_rows(bindings, 2):
            directory = decoded_scan_path(path)
            if not isinstance(key, str):
                raise ValueError("invalid scan binding")
            paths.append((key, directory))
        given: list[tuple[str, ScanPath | UnrootedPath]] = []
        for key, path in scan_rows(defaults, 2):
            if not isinstance(key, str):
                raise ValueError("invalid scan default")
            given.append((key, decoded_scan_path(path)))
        patterns: list[ScanPattern] = []
        for path, pattern, recursive, excludes, keeps, scratch_tree in scan_rows(scans, 6):
            directory = decoded_scan_path(path)
            if not isinstance(pattern, str) or not isinstance(recursive, bool) or not isinstance(scratch_tree, bool):
                raise ValueError("invalid scan pattern")
            patterns.append(ScanPattern(directory, pattern, recursive, NameFilter(scan_strings(excludes), scan_strings(keeps)),
                                        scratch_tree))
        invocations: list[ScanCall] = []
        for target, arguments, keywords, indirect in scan_rows(calls, 4):
            if not isinstance(target, str) or not isinstance(arguments, list) or not isinstance(indirect, bool):
                raise ValueError("invalid scan call")
            named: list[tuple[str, ScanPath | UnrootedPath]] = []
            for key, path in scan_rows(keywords, 2):
                if not isinstance(key, str):
                    raise ValueError("invalid scan keyword")
                named.append((key, decoded_scan_path(path)))
            invocations.append(ScanCall(target, tuple(decoded_scan_path(path) for path in cast(list[object], arguments)),
                                        tuple(named), indirect))
        result.append(ScanScope(name, scan_strings(parameters), tuple(paths), tuple(patterns), tuple(invocations),
                                tuple(given), class_body,
                                tuple((key, target) for key, target in map(scan_strings, scan_rows(exports, 2)))))
    return tuple(result)


def encoded_scan_scopes(scopes: tuple[ScanScope, ...]) -> list[object]:
    return [[scope.name, scope.parameters,
             [[name, encoded_scan_path(path)] for name, path in scope.bindings],
             [[encoded_scan_path(scan.directory), scan.pattern, scan.recursive, scan.names.excludes, scan.names.keeps,
               scan.scratch_tree]
              for scan in scope.scans],
             [[call.target, [encoded_scan_path(path) for path in call.arguments],
               [[name, encoded_scan_path(path)] for name, path in call.keywords], call.indirect] for call in scope.calls],
             [[name, encoded_scan_path(path)] for name, path in scope.defaults],
             scope.class_body, scope.exports] for scope in scopes]


def decoded_facts(value: object) -> SourceFacts:
    if not isinstance(value, dict):
        raise ValueError("invalid source facts")
    row = cast(dict[str, object], value)
    imports, tokens, config_reads = row.get("imports"), row.get("tokens"), row.get("config_reads")
    syntax_error = row.get("syntax_error")
    if (not isinstance(imports, list) or not isinstance(tokens, list)
            or not all(isinstance(token, str) for token in cast(list[object], tokens))
            or not isinstance(config_reads, list)
            or not all(isinstance(name, str) for name in cast(list[object], config_reads))
            or syntax_error is not None and not isinstance(syntax_error, str)):
        raise ValueError("invalid source facts fields")
    decoded: list[tuple[int, str, tuple[str, ...]]] = []
    for item in cast(list[object], imports):
        if not isinstance(item, list) or len(cast(list[object], item)) != 3:
            raise ValueError("invalid source import")
        level, module, names = cast(list[object], item)
        if (not isinstance(level, int) or level < 0 or not isinstance(module, str)
                or not isinstance(names, list)
                or not all(isinstance(name, str) for name in cast(list[object], names))):
            raise ValueError("invalid source import fields")
        decoded.append((level, module, tuple(cast(list[str], names))))
    syntax = InvalidPython(syntax_error) if isinstance(syntax_error, str) else ValidPython()
    return SourceFacts(tuple(decoded), frozenset(cast(list[str], tokens)), frozenset(cast(list[str], config_reads)),
                       syntax, decoded_scan_scopes(row.get("scan_scopes")))


def read_fact_cache(path: Path) -> dict[str, SourceFacts]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(value, dict):
            return {}
        row = cast(dict[str, object], value)
        if row.get("format") != CACHE_FORMAT_VERSION or row.get("extractor") != EXTRACTOR_VERSION:
            return {}
        blobs = row.get("blobs")
        if not isinstance(blobs, dict):
            return {}
        result: dict[str, SourceFacts] = {}
        for blob, facts in cast(dict[str, object], blobs).items():
            result[blob] = decoded_facts(facts)
        return result
    except (OSError, ValueError):
        return {}


def write_fact_cache(path: Path, facts: dict[str, SourceFacts]) -> None:
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        value = {"format": CACHE_FORMAT_VERSION, "extractor": EXTRACTOR_VERSION,
                 "blobs": {blob: {"imports": entry.imports, "tokens": sorted(entry.tokens),
                                  "config_reads": sorted(entry.config_reads),
                                  "scan_scopes": encoded_scan_scopes(entry.scan_scopes),
                                  "syntax_error": entry.syntax.message if isinstance(entry.syntax, InvalidPython) else None}
                           for blob, entry in facts.items()}}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output)
        os.replace(temporary, path)
    except OSError:
        # The cache is optional; inability to persist it cannot change selection.
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def module_dependencies(module: str, tracked: set[str]) -> set[str]:
    parts = module.split(".")
    prefix = "/".join(parts)
    candidates = {f"{prefix}.py", f"{prefix}/__init__.py"}
    candidates.update("/".join(parts[:index]) + "/__init__.py" for index in range(1, len(parts)))
    return candidates & tracked


def revision_files(repo: Path, revision: str) -> dict[str, str]:
    return {path: entry.object for path, entry in parse_tree_listing(git_output(repo, "ls-tree", "-rz", revision)).items()
            if entry.kind == "blob"}


def blob_texts(repo: Path, blobs: set[str]) -> dict[str, str]:
    try:
        result = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                                input=("\n".join(sorted(blobs)) + "\n").encode(), capture_output=True, check=False)
    except OSError as error:
        raise GraphError(str(error)) from error
    if result.returncode:
        raise GraphError(result.stderr.decode("utf-8", errors="replace").strip() or "git cat-file failed")
    replies = BytesIO(result.stdout)
    texts: dict[str, str] = {}
    for blob in sorted(blobs):
        reply = read_batch_blob(replies)
        if not isinstance(reply, GitBlob):
            raise GraphError(f"{blob}: invalid Git blob response")
        texts[blob] = reply.content.decode("utf-8")
    return texts


def dirty_paths(repo: Path) -> set[str]:
    return parse_status_z(git_output(repo, "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all"))


def worktree_files(repo: Path, dirty: set[str]) -> tuple[set[str], dict[str, str]]:
    indexed, blobs = indexed_files(repo)
    paths = {path for path in indexed | dirty if path.endswith(".py")}
    return {path for path in paths if (repo / path).is_file()}, blobs


@dataclass(frozen=True)
class RepositoryDirectory:
    path: str


type ResolvedScanRoot = RepositoryDirectory | UnrootedPath | OutsideRepository


def repository_scan_graph(repo: Path, facts: dict[str, SourceFacts], bare_modules: dict[str, set[str]],
                          graph: SourceGraph | None = None
                          ) -> tuple[dict[str, frozenset[RepositoryScan]], dict[str, frozenset[RepositoryScan]]]:
    """Resolve scoped scans without following imports beyond a called helper."""
    repository_root = repo.resolve()
    scopes = {path: {scope.name: scope for scope in source.scan_scopes} for path, source in facts.items()}
    fixtures: frozenset[str] = (test_only_helpers(graph) | {path for path in facts if is_test_module(path)}
                if graph is not None else frozenset())
    scanners = {path for path in fixtures if any(scope.scans for scope in scopes[path].values())}
    reaches_scan: set[str] = reaching_files(graph.imports, scanners) if graph is not None else set()
    exports = {path: dict(source[""].exports) for path, source in scopes.items() if "" in source}
    class_bodies: dict[tuple[str, str], list[ScanScope]] = defaultdict(list)
    for path, source in scopes.items():
        for scope in source.values():
            if scope.class_body:
                class_bodies[path, scope.name.rpartition(".")[0]].append(scope)
    scratch_sources = {path for path, source in facts.items()
                       if any(scan.scratch_tree for scope in source.scan_scopes for scan in scope.scans)}

    @cache
    def symbols(source: str, target: str) -> tuple[tuple[str, str], ...]:
        level = len(target) - len(target.lstrip("."))
        parts = target.lstrip(".").split(".")
        if level:
            parents = Path(source).parent.parts
            parts = [*parents[:len(parents) - level + 1], *parts]
        bare = tuple((path, ".".join(parts[1:])) for path in sorted(bare_modules.get(parts[0], ()))
                     if parts[0] != "scripts")
        for size in range(len(parts), 0, -1):
            prefix = "/".join(parts[:size])
            found = tuple((path, ".".join(parts[size:]))
                          for path in (prefix + ".py", prefix + "/__init__.py") if path in scopes)
            if found:
                return bare + found
        return bare

    def target_scopes(path: str, name: str, indirect: bool, seen: set[tuple[str, str, bool]]
                     ) -> Iterator[tuple[str, str, bool]]:
        key = path, name, indirect
        if key in seen:
            return
        seen.add(key)
        source = scopes[path]
        guard = path == SCRATCH_TREE_MODULE.replace(".", "/") + ".py"
        if indirect and guard:
            return
        if name and (scope := source.get(name)) is not None:
            yield key
            if scope.class_body and path in reaches_scan:
                yield from ((path, child, False) for child in source if child.startswith(name + "."))
            return
        if path not in reaches_scan or guard:
            return
        first, separator, rest = name.partition(".")
        module_exports = exports.get(path, {})
        if first in module_exports:
            target = module_exports[first]
            if not target:
                return
            if origins := symbols(path, target + separator + rest):
                for origin, member in origins:
                    yield from target_scopes(origin, member, indirect, seen)
                return
        if path not in fixtures:
            return
        whole = path, "", True
        if whole != key and whole in seen:
            return
        seen.add(whole)
        yield from ((path, member, True) for member in source)
        for target in filter(None, module_exports.values()):
            for origin, member in symbols(path, target):
                yield from target_scopes(origin, member, True, seen)

    @cache
    def resolved_scopes(path: str, name: str, indirect: bool) -> tuple[tuple[str, str, bool], ...]:
        return tuple(target_scopes(path, name, indirect, set()))

    def directory(source: str, value: ScanPath | UnrootedPath | OutsideRepository,
                  parameters: dict[str, ResolvedScanRoot], seen: frozenset[tuple[str, str]]) -> ResolvedScanRoot:
        if isinstance(value, (UnrootedPath, OutsideRepository)):
            return value
        origin: ResolvedScanRoot = UnrootedPath()
        match value.root:
            case SourceFileRoot():
                origin = RepositoryDirectory(source)
            case AbsolutePathRoot(path):
                absolute = Path(path).joinpath(*value.parts).resolve()
                try:
                    return RepositoryDirectory(absolute.relative_to(repository_root).as_posix())
                except ValueError:
                    return OutsideRepository()
            case ParameterRoot(name):
                origin = parameters.get(name, OutsideRepository())
            case ImportedRoot(target):
                for path, name in symbols(source, target):
                    key = path, name
                    if key in seen:
                        continue
                    parent, separator, member = name.rpartition(".")
                    scope = scopes[path].get(parent if separator else "")
                    if scope is not None:
                        binding = dict(scope.bindings).get(member)
                        if binding is not None:
                            origin = directory(path, binding, {}, seen | {key})
                            if isinstance(origin, RepositoryDirectory):
                                break
        if isinstance(origin, RepositoryDirectory):
            path = posixpath.normpath(posixpath.join(origin.path, *value.parts))
            if path != ".." and not path.startswith("../") and not path.startswith("/"):
                return RepositoryDirectory(path)
            return OutsideRepository()
        return origin

    examined: set[tuple[str, str, frozenset[tuple[str, ResolvedScanRoot]], bool, bool]] = set()

    def called_scans(source: str, scope: ScanScope, parameters: dict[str, ResolvedScanRoot],
                     follow_imports: bool, seen: frozenset[tuple[str, str]], *,
                     scratch_only: bool = False) -> set[RepositoryScan]:
        key = source, scope.name
        if key in seen:
            return set()
        seen = seen | {key}
        # A parameter that the call does not give takes its default.
        parameters = {**{name: directory(source, value, {}, frozenset()) for name, value in scope.defaults}, **parameters}
        frame = source, scope.name, frozenset(parameters.items()), follow_imports, scratch_only
        if frame in examined:
            return set()
        examined.add(frame)
        result: set[RepositoryScan] = set()
        for scan in scope.scans:
            if scratch_only and not scan.scratch_tree:
                continue
            root = directory(source, scan.directory, parameters, frozenset())
            if isinstance(root, UnrootedPath):
                result.add(RepositoryScan(".", scan.pattern, True, scan.names))
            elif isinstance(root, RepositoryDirectory):
                result.add(RepositoryScan(root.path, scan.pattern, scan.recursive, scan.names))
        for body in class_bodies.get(key, ()):
            result.update(called_scans(source, body, {}, follow_imports, seen, scratch_only=scratch_only))
        for call in scope.calls:
            local = call.target in scopes[source]
            if call.indirect and not (follow_imports and source in reaches_scan):
                continue
            arguments = [directory(source, value, parameters, frozenset()) for value in call.arguments]
            keywords = {name: directory(source, value, parameters, frozenset()) for name, value in call.keywords}
            targets = ((source, call.target),) if local else ()
            target_scratch_only = scratch_only
            if not local and follow_imports:
                imported = symbols(source, call.target)
                if source in reaches_scan:
                    targets = tuple((path, name) for path, name in imported if path in reaches_scan)
                values = (*arguments, *keywords.values())
                if not targets and any(isinstance(value, RepositoryDirectory) for value in values):
                    targets = imported
                elif not targets and scratch_sources and any(
                        isinstance(value, UnrootedPath) for value in values):
                    targets = tuple((path, name) for path, name in imported if path in scratch_sources)
                    target_scratch_only = True
            for target_path, target_name in targets:
                for path, name, unknown in resolved_scopes(target_path, target_name, call.indirect):
                    callee = scopes[path][name]
                    bound: dict[str, ResolvedScanRoot] = {**dict(zip(callee.parameters, arguments)), **keywords}
                    if unknown:
                        bound = dict.fromkeys(callee.parameters, UnrootedPath())
                    result.update(called_scans(path, callee, bound, follow_imports and (local or path in reaches_scan),
                                               seen, scratch_only=target_scratch_only))
        return result

    direct: dict[str, frozenset[RepositoryScan]] = {}
    imported_test_scans: dict[str, frozenset[RepositoryScan]] = {}
    for path, source in scopes.items():
        examined.clear()
        module = source.get("")
        eager: set[RepositoryScan] = called_scans(path, module, {}, True, frozenset()) if module is not None else set()
        if is_test_module(path):
            imported_test_scans[path] = frozenset(eager)
            for scope in source.values():
                if scope.name and not scope.class_body:
                    eager.update(called_scans(path, scope, {}, True, frozenset()))
        direct[path] = frozenset(eager)
    return direct, imported_test_scans


def graph_for_files(repo: Path, paths: set[str], blobs: dict[str, str], dirty: set[str],
                    cached: dict[str, SourceFacts], *, worktree: bool
                    ) -> SourceGraph:
    bare_modules: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        name = Path(path).parent.name if Path(path).name == "__init__.py" else Path(path).stem
        bare_modules[name].add(path)
    sources = sorted(paths)
    missing = {blobs[path] for path in sources if path in blobs and blobs[path] not in cached}
    texts = blob_texts(repo, missing) if not worktree and missing else {}
    external = set(sys.stdlib_module_names) | set(packages_distributions())
    graph: dict[str, set[str]] = {}
    tokens: dict[str, frozenset[str]] = {}
    config_reads: dict[str, frozenset[str]] = {}
    scan_facts: dict[str, SourceFacts] = {}
    for path in sources:
        blob = blobs.get(path) if path not in dirty else None
        facts = cached.get(blob) if blob is not None else None
        if facts is None:
            text = (repo / path).read_text(encoding="utf-8") if worktree else texts[blobs[path]]
            facts = extract_facts(text, path)
            if blob is not None:
                cached[blob] = facts
        if isinstance(facts.syntax, InvalidPython) and is_test_module(path):
            raise SyntaxError(f"{facts.syntax.message} ({path})")
        tokens[path] = facts.tokens
        config_reads[path] = facts.config_reads
        scan_facts[path] = facts
        dependencies: set[str] = set()
        for level, module, names in facts.imports:
            if level:
                parents = Path(path).parent.parts
                module = ".".join((*parents[:len(parents) - level + 1], *module.split("."))).rstrip(".")
            for imported in (module, *(f"{module}.{name}" for name in names)):
                root = imported.split(".")[0]
                if root == "scripts" or root and root not in external:
                    imported_paths = module_dependencies(imported, paths)
                    if root != "scripts":
                        imported_paths.update(bare_modules.get(root, set()))
                    dependencies.update(imported_paths)

        dependencies.discard(path)
        graph[path] = dependencies
    result = SourceGraph(graph, tokens, config_reads, {})
    scans, imported_tests = repository_scan_graph(repo, scan_facts, bare_modules, result)
    result.repository_scans.update(scans)
    result.imported_test_scans.update(imported_tests)
    return result


def latest_module_reads() -> ModuleReadHistory | LocalModuleReadsUnavailable:
    """Read the latest evidence from all hosts."""
    return read_latest_module_reads()


def changed_path_parents(repo: Path, changed: set[str], base_paths: set[str]) -> set[str]:
    """Include parents only for added and removed paths."""
    directories = {"."}
    for path in base_paths:
        directories.update(parent.as_posix() for parent in Path(path).parents)
    parents: set[str] = set()
    for path in changed:
        if path in base_paths and os.path.lexists(repo / path):
            continue
        parent = Path(path).parent
        while parent.as_posix() not in directories:
            parent = parent.parent
        parents.add(parent.as_posix())
        parent = Path(path).parent
        while parent != Path(".") and not (repo / parent).is_dir():
            parent = parent.parent
        parents.add(parent.as_posix())
    return parents


def scans_changed_paths(scans: RecordedFolderScans, changed: set[str], parents: set[str]) -> bool:
    for folder in scans.folders:
        match folder:
            case WholeRepository():
                return True
            case ListedDirectory(path):
                if path in parents:
                    return True
            case RecursiveDirectory(prefix):
                if any(path == prefix or path.startswith(prefix + "/") for path in changed):
                    return True
    return False


def retain_facts(cache_path: Path | None, cached: dict[str, SourceFacts],
                 before: set[str], blobs: set[str]) -> None:
    current = {blob: facts for blob, facts in cached.items() if blob in blobs}
    if cache_path is not None and current.keys() != before:
        write_fact_cache(cache_path, current)


def source_blobs(paths: set[str], blobs: dict[str, str]) -> set[str]:
    return {blob for path, blob in blobs.items() if path in paths}


def dependency_graph(repo: Path, *, state_dir: Path | None = None
                     ) -> tuple[dict[str, set[str]], dict[str, frozenset[str]]]:
    dirty = dirty_paths(repo)
    paths, blobs = worktree_files(repo, dirty)
    cache_path = state_dir / "affected-module-facts.json" if state_dir is not None else None
    cached = read_fact_cache(cache_path) if cache_path is not None else {}
    before = set(cached)
    result = graph_for_files(repo, paths, blobs, dirty, cached, worktree=True)
    retain_facts(cache_path, cached, before, source_blobs(paths | dirty, blobs))
    return result.imports, result.tokens


def folder_names_of(paths: set[str]) -> dict[str, set[str]]:
    folder_names: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        parent = str(Path(path).parent)
        if parent != ".":
            folder_names[parent].add(Path(path).name)
    return folder_names


def names_path(tokens: frozenset[str], source: str, paths: set[str],
               folder_names: dict[str, set[str]]) -> bool:
    """Match a complete path, or a file name with its folder."""
    if tokens & paths:
        return True
    parent = str(Path(source).parent)
    return any(tokens & names and (parent == folder or Path(folder).name in tokens)
               for folder, names in folder_names.items())


def importers_by_file(imports: dict[str, set[str]]) -> defaultdict[str, set[str]]:
    """Give the files that import each file directly."""
    importers: defaultdict[str, set[str]] = defaultdict(set)
    for source, dependencies in imports.items():
        for dependency in dependencies:
            importers[dependency].add(source)
    return importers


def reaching_files(imports: dict[str, set[str]], changed: set[str]) -> set[str]:
    """Give the changed files and each file that imports one, directly or through other files.

    One walk over the reversed graph gives the answer for all tests at once.
    """
    importers = importers_by_file(imports)
    found = set(changed)
    pending = list(changed)
    while pending:
        for importer in importers.get(pending.pop(), set()) - found:
            found.add(importer)
            pending.append(importer)
    return found


def test_only_helpers(graph: SourceGraph) -> frozenset[str]:
    """Return the non-test modules that only test modules and other test-only helpers import.

    A module that nothing imports, or whose text holds the `__main__` token, is production code.
    A module that production code imports is production code too.
    A `*_test_support.py` module is always a test-only helper, so no current selection drops.
    """
    importers = importers_by_file(graph.imports)
    supports = {path for path in graph.imports if path.endswith("_test_support.py")}
    helpers = supports | {path for path in importers
                          if not is_test_module(path) and "__main__" not in graph.tokens.get(path, frozenset())}
    while production := {path for path in helpers - supports
                         if any(not is_test_module(importer) and importer not in helpers for importer in importers[path])}:
        helpers -= production
    return frozenset(helpers)


def fixture_sources(imports: dict[str, set[str]], helpers: frozenset[str], path: str) -> set[str]:
    """Include the imported test modules and test-only helpers, and what they import of the same kind."""
    pending = [path]
    seen: set[str] = set()
    while pending:
        source = pending.pop()
        if source in seen:
            continue
        seen.add(source)
        pending.extend(dependency for dependency in imports.get(source, set())
                       if dependency in helpers or is_test_module(dependency))
    return seen


def names_changed_file(graph: SourceGraph, sources: set[str], changed: set[str],
                       folder_names: dict[str, set[str]]) -> bool:
    """Match the paths that a fixture names."""
    return any(names_path(graph.tokens.get(source, frozenset()), source, changed, folder_names)
               for source in sources)


def declared_scan_roots(repo: Path, modules: Sequence[Path], words: Sequence[str]) -> dict[str, frozenset[str]]:
    """Validate declared repository paths for live gate modules."""
    live_modules = {module.relative_to(repo).as_posix() for module in modules
                    if is_test_module(module.name) and module.is_file()}
    roots: dict[str, set[str]] = defaultdict(set)
    for word in words:
        if word.count(":") != 1:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected exactly one ':'")
        module, folder = word.split(":")
        module_path, folder_path = PurePosixPath(module), PurePosixPath(folder)
        if not module.endswith(".py") or module_path.is_absolute() or ".." in module_path.parts:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected a relative test module path")
        module_name = f"scripts/{module_path.as_posix()}"
        if module_name not in live_modules:
            raise ValueError(f"invalid scan_roots entry {word!r}: test module is not a live gate module")
        if not folder or folder_path.is_absolute() or ".." in folder_path.parts:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected a relative repository path")
        if not (repo / folder_path).exists():
            raise ValueError(f"invalid scan_roots entry {word!r}: repository path does not exist")
        roots[module_name].add(folder_path.as_posix())
    return {module: frozenset(folders) for module, folders in roots.items()}


def scans_repository_changes(graph: SourceGraph, sources: set[str], changed: set[str],
                             module: str, declarations: dict[str, frozenset[str]]) -> bool:
    """Use declared paths when present, or retain inferred scan evidence."""
    if module in declarations:
        return any(PurePosixPath(path).is_relative_to(folder)
                   for folder in declarations[module] for path in changed)
    for source in sources:
        scans = (graph.repository_scans.get(source, frozenset()) if source == module
                 else graph.imported_test_scans.get(source, graph.repository_scans.get(source, frozenset())))
        for scan in scans:
            for path in changed:
                try:
                    relative = PurePosixPath(path).relative_to(scan.directory)
                except ValueError:
                    continue
                pattern = "**/" + scan.pattern if scan.recursive else scan.pattern
                if relative.full_match(pattern) and not scan.names.rejects(relative.name):
                    return True
    return False


def is_script(repo: Path, path: str) -> bool:
    """A non-Python file under scripts/ that ends in .sh or has an execute bit."""
    return (path.startswith("scripts/") and not path.endswith(".py")
            and (path.endswith(".sh") or os.access(repo / path, os.X_OK)))


def calls_script(tokens: frozenset[str], caller: str, targets: set[str],
                 folder_names: dict[str, set[str]]) -> bool:
    """Shell calls also prefix a full path or a sibling name with a variable."""
    if names_path(tokens, caller, targets, folder_names):
        return True
    siblings = folder_names.get(str(Path(caller).parent), set())
    names = {Path(target).name for target in targets}
    for token in tokens:
        _, slash, name = token.rpartition("/")
        if slash and name in names and (name in siblings
                                        or any(token.endswith(f"/{target}") for target in targets)):
            return True
    return False


def script_callers(repo: Path, candidates: set[str], changed: set[str]) -> set[str]:
    """Return the changed scripts and every script that calls one, directly or through others."""
    found = {path for path in changed if is_script(repo, path)}
    if not found:
        return found
    scripts = {path: path_tokens((repo / path).read_text(encoding="utf-8", errors="replace"))
               for path in candidates if is_script(repo, path) and (repo / path).is_file()}
    pending = set(found)
    while pending:
        folder_names = folder_names_of(pending)
        pending = {caller for caller, tokens in scripts.items()
                   if caller not in found and calls_script(tokens, caller, pending, folder_names)}
        found |= pending
    return found


def select_affected(repo: Path, base: CertifiedBase | NoCertifiedBase,
                    modules: Sequence[Path], dirty: set[str], *,
                    state_dir: Path | None = None) -> AffectedSelection | FullSuite:
    try:
        settings = conf.read("gate")
        declarations = declared_scan_roots(repo, modules, settings.values().get("scan_roots", "").split())
        candidates = {base.commit: base} if isinstance(base, CertifiedBase) else {}
        for branch in settings.words("landing_branches"):
            ancestor = subprocess.run(["git", "-C", str(repo), "merge-base", "HEAD",
                                       f"refs/remotes/origin/{branch}"],
                                      capture_output=True, text=True, check=False)
            if ancestor.returncode:
                continue
            commit = ancestor.stdout.strip()
            if commit not in candidates:
                at = git_output(repo, "show", "-s", "--format=%cI", commit).strip()
                candidates[commit] = CertifiedBase(commit, at)
        if not candidates:
            return FullSuite("no certified base")
        differences: list[tuple[CertifiedBase, set[str]]] = []
        for candidate in candidates.values():
            changes = git_output(repo, "diff", "--name-only", "-z", "--no-renames", candidate.commit, "HEAD")
            differences.append((candidate, set(changes.split("\0")) - {""}))
        base, committed_changes = min(differences, key=lambda item: len(item[1]))
        changed = committed_changes | dirty
        recorded = latest_module_reads()
        if isinstance(recorded, LocalModuleReadsUnavailable):
            return FullSuite("local module read snapshot unavailable")
        paths, blobs = worktree_files(repo, dirty)
        cache_path = state_dir / "affected-module-facts.json" if state_dir is not None else None
        cached = read_fact_cache(cache_path) if cache_path is not None else {}
        before = set(cached)
        graph = graph_for_files(repo, paths, blobs, dirty, cached, worktree=True)
        config_paths = {path for path in changed if path.startswith("config/") and path.endswith(".conf")}
        configs = {Path(path).name.removesuffix(".conf") for path in config_paths}
        known_configs = recorded.known_modules.get("config_reads", frozenset())
        known_folders = recorded.known_modules.get("folder_scans", frozenset())
        known_contents = recorded.known_modules.get("content_reads", frozenset())
        content_changes = {path for path in changed if not path.startswith("config/")}
        check_folder_history = bool(changed and known_folders)
        base_blobs = revision_files(repo, base.commit) if check_folder_history else {}
        scanned_parents: set[str] = changed_path_parents(repo, changed, set(base_blobs)) if check_folder_history else set()
        retained = source_blobs(paths | dirty, blobs)
        python = {path for path in changed if path.endswith(".py")}
        removed = {path for path in python if not (repo / path).is_file()}
        old_graph: dict[str, set[str]] = {}
        if removed:
            old_blobs = base_blobs if check_folder_history else revision_files(repo, base.commit)
            old_paths = {path for path in old_blobs if path.endswith(".py")}
            old_graph = graph_for_files(repo, old_paths, old_blobs, set(), cached, worktree=False).imports
            retained.update(source_blobs(old_paths, old_blobs))
        retain_facts(cache_path, cached, before, retained)
        folder_stems: dict[str, set[str]] = defaultdict(set)
        for source in python:
            if not is_test_module(source):
                folder_stems[str(Path(source).parent)].add(Path(source).stem)
        named = changed | script_callers(repo, set(blobs) | dirty, changed)
        folder_names = folder_names_of(named)
        helpers = test_only_helpers(graph)
        # A removed file has no edges in the current graph, so the base graph gives its importers.
        reaching = reaching_files(graph.imports, changed) | reaching_files(old_graph, removed)
        selected: list[Path] = []
        no_reads = ModuleReadRecord(NoConfigReadRecord(), NoFolderScanRecord(), NoContentReadRecord())
        for module in modules:
            path = module.relative_to(repo).as_posix()
            reads = recorded.positive_reads.get(path, no_reads)
            sources = fixture_sources(graph.imports, helpers, path)
            static_configs = {name for source in sources for name in graph.config_reads.get(source, frozenset())}
            config_reads = reads.config_reads
            config_changed = bool(configs) and (path not in known_configs
                or isinstance(config_reads, RecordedConfigReads) and bool(config_reads.stems & configs)
                or bool(static_configs & configs) or "*" in static_configs
                or isinstance(reads.content_reads, RecordedContentReads) and bool(reads.content_reads.paths & config_paths))
            folder_changed = check_folder_history and path not in declarations and (path not in known_folders
                or isinstance(reads.folder_scans, RecordedFolderScans)
                and scans_changed_paths(reads.folder_scans, changed, scanned_parents))
            content_changed = bool(content_changes) and bool(known_contents) and (path not in known_contents
                or isinstance(reads.content_reads, RecordedContentReads) and bool(reads.content_reads.paths & content_changes))
            if (path in reaching or names_changed_file(graph, sources, named, folder_names)
                    or scans_repository_changes(graph, sources, changed, path, declarations)
                    or config_changed or folder_changed or content_changed):
                selected.append(module)
                continue
            stems = folder_stems.get(str(Path(path).parent), set())
            if stems:
                text = module.read_text(encoding="utf-8")
                if any(re.search(rf"\b{re.escape(stem)}\b", text) for stem in stems):
                    selected.append(module)
        return AffectedSelection(base, tuple(sorted(changed)), tuple(selected))
    except (GraphError, OSError, ValueError, SyntaxError) as error:
        return FullSuite(f"graph error: {error}")

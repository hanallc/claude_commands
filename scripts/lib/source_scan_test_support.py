"""Share one walk of each parsed module across the source scans."""

import ast
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from functools import lru_cache
import gc
from typing import cast

from scripts.lib.ast_walk import walk_nodes


@contextmanager
def repository_scan() -> Generator[None]:
    """Keep only the current file. Avoid repeated cycle checks on the acyclic syntax trees."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        module_nodes.cache_clear()
        parse_module.cache_clear()
        if enabled:
            gc.enable()


@lru_cache(maxsize=1)
def parse_module(source: str | bytes, filename: str, version: tuple[int, int] | None = None) -> ast.Module:
    """Share a parse only when the source, diagnostic path and grammar match."""
    return ast.parse(source, filename=filename, feature_version=version)


@lru_cache(maxsize=1)
def module_nodes(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Give the nodes of ast.walk in its order. The scans of one file read the same tree, so it is walked once."""
    return tuple(walk_nodes(tree))


def selected_nodes(tree: ast.Module, kinds: set[type[ast.stmt | ast.expr]]) -> Iterator[ast.AST]:
    """Visit selected statements and expressions in ast.walk order. Names and constants have no such children."""
    pending: list[ast.AST] = [tree]
    for node in pending:
        kind = type(node)
        if kind in kinds:
            yield node
        if kind is ast.Name or kind is ast.Constant or not node._fields:
            continue
        for field in node._fields:
            value: object = getattr(node, field, None)
            if isinstance(value, ast.AST):
                pending.append(value)
            elif isinstance(value, list):
                for child in cast(list[object], value):
                    if isinstance(child, ast.AST):
                        pending.append(child)

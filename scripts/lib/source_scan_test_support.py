"""Share one walk of each parsed module across the source scans."""

import ast
from collections.abc import Generator
from contextlib import contextmanager
from functools import lru_cache
import gc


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
    return tuple(ast.walk(tree))

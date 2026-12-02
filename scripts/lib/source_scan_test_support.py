"""Share one walk of each parsed module across the source scans."""

import ast
from functools import lru_cache


@lru_cache(maxsize=1)
def module_nodes(tree: ast.AST) -> tuple[ast.AST, ...]:
    """Give the nodes of ast.walk in its order. The scans of one file read the same tree, so it is walked once."""
    return tuple(ast.walk(tree))

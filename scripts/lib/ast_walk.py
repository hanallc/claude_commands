"""Visit syntax nodes in the field order that Python uses."""

import ast
from typing import cast


def append_children(node: ast.AST, pending: list[ast.AST]) -> None:
    """Append only the direct children, in field order."""
    for field in node._fields:
        value: object = getattr(node, field, None)
        if isinstance(value, ast.AST):
            pending.append(value)
        elif isinstance(value, list):
            for child in cast(list[object], value):
                if isinstance(child, ast.AST):
                    pending.append(child)


def child_nodes(node: ast.AST) -> list[ast.AST]:
    children: list[ast.AST] = []
    append_children(node, children)
    return children


def walk_nodes(tree: ast.AST) -> list[ast.AST]:
    """Visit each level in ast.walk order. The same list holds the result and the pending nodes."""
    nodes = [tree]
    for node in nodes:
        append_children(node, nodes)
    return nodes

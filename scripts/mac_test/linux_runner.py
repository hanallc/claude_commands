"""Read tool versions and add a skip filter to nextest words."""

from __future__ import annotations


def normalize_tool_version(value: str) -> str:
    """Keep each nonempty version line in one common form."""
    return ' '.join(line.strip() for line in value.splitlines() if line.strip())


def nextest_words_with_skip(
    words: tuple[str, ...], skip_expression: str, *, insert_filter: bool = False
) -> tuple[str, ...]:
    if not skip_expression:
        return words
    updated = list(words)
    boundary = updated.index("--") if "--" in updated else len(updated)
    for index, word in enumerate(updated[:boundary]):
        if not insert_filter and word != '-E':
            continue
        if word in ("-E", "--filter-expr", "--filterset"):
            if index + 1 >= boundary:
                return words
            updated[index + 1] = f"({updated[index + 1]}) & not ({skip_expression})"
            return tuple(updated)
        for prefix in ("--filter-expr=", "--filterset=", "-E=", "-E"):
            if word.startswith(prefix) and word != prefix:
                updated[index] = f"{prefix}({word[len(prefix):]}) & not ({skip_expression})"
                return tuple(updated)
    if insert_filter:
        updated[boundary:boundary] = ["-E", f"not ({skip_expression})"]
    return tuple(updated)

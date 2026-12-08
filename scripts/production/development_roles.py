"""Identify staff roles reserved for development."""


def is_test_role(name: str) -> bool:
    return name.startswith("i1716-")

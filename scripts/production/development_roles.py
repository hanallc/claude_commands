"""Identify staff roles reserved for development."""
from typing import Literal

BaseKind = Literal["showrunner", "unit", "worker", "producer", "session"]
TestKind = Literal["test_producer", "test_showrunner", "test_unit", "test_worker"]
TEST_KINDS: tuple[TestKind, ...] = ("test_producer", "test_showrunner", "test_unit", "test_worker")


def is_test_kind(kind: BaseKind | TestKind) -> bool:
    return kind in TEST_KINDS


def base_kind(kind: BaseKind | TestKind) -> BaseKind:
    match kind:
        case "test_producer":
            return "producer"
        case "test_showrunner":
            return "showrunner"
        case "test_unit":
            return "unit"
        case "test_worker":
            return "worker"
        case _:
            return kind


def is_test_role(name: str) -> bool:
    return name.startswith("i1716-")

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


def staff_kind(kind: BaseKind, *, test: bool) -> BaseKind | TestKind:
    if not test:
        return kind
    match kind:
        case "producer":
            return "test_producer"
        case "showrunner":
            return "test_showrunner"
        case "unit":
            return "test_unit"
        case "worker":
            return "test_worker"
        case _:
            return kind


def document_job_caller_kind(kind: BaseKind | TestKind) -> bool:
    """Check the staff kind for a document job caller."""
    return base_kind(kind) in ("producer", "showrunner", "unit")


def is_test_role(name: str) -> bool:
    return name.startswith("i1716-")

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


def document_job_admits(kind: BaseKind | TestKind) -> bool:
    """Check whether this staff kind can start a fresh document job."""
    return document_job_caller_kind(kind) and (is_test_kind(kind) or live_document_jobs_enabled())


def _true_or_false(value: str) -> bool:
    if value not in ("true", "false"):
        raise ValueError("expected true or false")
    return value == "true"


def new_roles_open() -> bool:
    """Read new_open with its host override and the committed-value recovery.

    Raises conf.Unusable, which names the key, when no usable value exists.
    """
    from scripts.lib import conf

    return conf.read("design_roles").value("new_open", _true_or_false)


def live_document_jobs_enabled() -> bool:
    """Open fresh jobs only for a usable "false". An unusable value keeps the held route."""
    from scripts.lib import conf

    try:
        return not new_roles_open()
    except (OSError, conf.Unusable):
        return False


def is_test_role(name: str) -> bool:
    return name.startswith("i1716-")

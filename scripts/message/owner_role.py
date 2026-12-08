"""The owner for whom a session runs a step: its role, and the text for an owner not recorded."""
from enum import StrEnum

OWNER_NOT_RECORDED = "owner not recorded"


class OwnerRole(StrEnum):
    """The role of the owner for whom a session runs a step."""

    UNKNOWN = "unknown"
    SHOWRUNNER = "showrunner"
    UNIT = "unit"

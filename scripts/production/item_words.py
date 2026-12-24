"""Define the saved states, marks and types of List items."""

from enum import StrEnum


class ItemState(StrEnum):
    NEW = "New"
    # List 1103: the item has an owner and a place in that owner's queue.
    QUEUED = "Queued"
    WORKING = "Working"
    ANSWERED = "Answered"
    SCHEDULED = "Scheduled"
    DELIVERED = "Delivered"
    CLOSED = "Closed"


class ItemMark(StrEnum):
    NEEDS_ME = "Needs me"
    WAITING_ON_QUESTION = "Waiting on question"
    NEW_ANSWER = "New answer"
    BLOCKED = "Blocked"
    PAUSED = "Paused"


class ItemType(StrEnum):
    """Item 941: each item has exactly one type."""

    BUG = "Bug"
    ENHANCEMENT = "Enhancement"
    FEATURE = "Feature"
    INVESTIGATION = "Investigation"
    PROPOSAL = "Proposal"
    QUESTION = "Question"
    TASK = "Task"
    PLAN = "Plan"
    SCHEDULED = "Scheduled"


class WorkStep(StrEnum):
    DESIGN = "design"
    WRITING = "writing"
    REVIEWING = "reviewing"
    TESTING = "testing"
    MERGING = "merging"
    PROVING = "proving"
    INVESTIGATING = "investigating"
    REPORTING = "reporting"
    TASK_WORKING = "task_working"

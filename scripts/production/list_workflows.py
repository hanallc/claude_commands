"""Group List types by the rules for their work."""
from enum import StrEnum

from scripts.production.list_records import OFFERED_TYPES, ItemType
from scripts.production.list_settings import Model


class Workflow(StrEnum):
    CODE = "code"
    STUDY = "study"
    TASK = "task"
    QUESTION = "question"
    PLAN = "plan"


def workflow(kind: ItemType) -> Workflow:
    match kind:
        case ItemType.BUG | ItemType.ENHANCEMENT | ItemType.FEATURE:
            return Workflow.CODE
        case ItemType.INVESTIGATION | ItemType.PROPOSAL:
            return Workflow.STUDY
        case ItemType.TASK | ItemType.SCHEDULED:
            return Workflow.TASK
        case ItemType.QUESTION:
            return Workflow.QUESTION
        case ItemType.PLAN:
            return Workflow.PLAN


STUDY_TYPES = frozenset(kind for kind in ItemType if workflow(kind) is Workflow.STUDY)
QUEUE_BUTTON_TYPES = frozenset(kind for kind in ItemType if workflow(kind) in (Workflow.CODE, Workflow.STUDY))
DESIGN_TYPES = frozenset(kind for kind in ItemType if workflow(kind) in (Workflow.CODE, Workflow.PLAN))


def offered_types(model: Model) -> tuple[ItemType, ...]:
    return (*OFFERED_TYPES, ItemType.SCHEDULED) if model is Model.NEW else OFFERED_TYPES

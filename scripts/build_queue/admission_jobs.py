"""Job and List item records shared by command readers and the admission wire."""

from dataclasses import dataclass
import re
from typing import Literal, TypedDict


@dataclass(frozen=True)
class StepJob:
    """The job that the command runs.

    For integrate, unit names the checkpoint's unit. Other jobs test the caller's unit.
    """
    step: str
    unit: str = ""
    branch: str = ""
    modules: int = 0


@dataclass(frozen=True)
class GateJobNotRecorded:
    """The step has no recorded gate job."""


GATE_JOB_NOT_RECORDED = GateJobNotRecorded()

# A hand command that passed its model check (scripts/production/hand_made.py).
HAND_MADE = StepJob("hand-made")


VerifyVerb = Literal["check", "test", "lint", "doc", "example", "build", "final"]
VERIFY_VERBS: tuple[VerifyVerb, ...] = ("check", "test", "lint", "doc", "example", "build", "final")


@dataclass(frozen=True)
class VerifyCall:
    """The verify call identifies one step in its plan."""
    verb: VerifyVerb
    call: str
    position: int
    total: int


@dataclass(frozen=True)
class NotVerifyCall:
    """This step does not belong to a verify call."""


VerifyStep = VerifyCall | NotVerifyCall


ItemSource = Literal["SUBMITTED", "DELIVERY_RECORD", "PHASE", "STANDING", "MISSING"]


class ItemPayload(TypedDict):
    """The List item fields sent to a guest."""

    item: str
    source: ItemSource


@dataclass(frozen=True)
class ItemRecord:
    """The List item and its source in a saved job record."""

    item: str
    source: ItemSource

    def __post_init__(self) -> None:
        if self.source == "STANDING" and not self.item:
            return
        if self.source == "MISSING":
            if self.item:
                raise ValueError("A List item with source MISSING must be empty.")
        elif re.fullmatch(r"L[1-9][0-9]*", self.item) is None:
            raise ValueError("Use --item L<number> to name the List item.")

    @classmethod
    def from_source(cls, item: str, source: str) -> "ItemRecord":
        """Read the List item and source sent by the submitting process."""
        if item == "MISSING" and source in ("STANDING", "MISSING"):
            return cls("", source)
        if source in ("SUBMITTED", "DELIVERY_RECORD", "PHASE", "STANDING"):
            return cls(item, source)
        raise ValueError("The List item source is invalid.")

    def payload(self) -> ItemPayload:
        """Send the List item to a guest."""
        return {"item": self.item, "source": self.source}


class FirstStepRefused(RuntimeError):
    """The command did not receive permission to take a copy."""

    def __init__(self, reason: str, exit_code: int = 2) -> None:
        super().__init__(reason)
        self.exit_code: int = exit_code

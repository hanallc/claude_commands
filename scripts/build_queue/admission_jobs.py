"""Job records shared by command readers and the admission wire."""

from dataclasses import dataclass
from typing import Literal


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

# merge_checkpoint.py sets the production merge branch here for each test it runs (List 2532).
MERGE_LINE_TEST_ENV = "BUILDLOG_MERGE_LINE_TEST"


@dataclass(frozen=True)
class MergeLineTest:
    """The step tests a checkpoint merge into the merge branch of a production, in any repository."""
    branch: str


@dataclass(frozen=True)
class NotMergeLineTest:
    """The step is not a merge test."""


NOT_MERGE_LINE_TEST = NotMergeLineTest()
MergeTest = MergeLineTest | NotMergeLineTest

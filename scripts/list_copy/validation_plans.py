"""The operations of the Plan: the design field, the line numbers, the approval and the counted state."""
from __future__ import annotations

from base64 import b64decode
from dataclasses import dataclass, replace

from scripts.list_copy.validation_actions import (
    PRODUCER, BrokenWrite, Click, Operation, Part, Press, Together, Tool, Type, WriteFile,
    add, close, deliver, start, update,
)
from scripts.production.list_records import ItemType
from scripts.production.plan_press import ApprovalButton

EAST = "plans-east"
WEST = "plans-west"
PLAN_TOOL = "scripts/direct/plan_tool.py"
PICTURE_TOOL = "scripts/review_links/images.py"
MOCKUPS_PAGE = "/console/images.html"
PICTURE = "{file:plans-picture}.png"
# One white point.
PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg==")
NOW: ApprovalButton = "Work on now"
QUEUE: ApprovalButton = "Add to queue"

COUNTED = "plans.counted"
SEQUENCE = "plans.sequence"
STUDY = "plans.study"


@dataclass(frozen=True)
class Line:
    """One line of a plan document. A new line has no number."""
    item: str
    new: bool = False
    owner: str = EAST
    after: str = ""
    task: str = "Validate"
    result: str = "The check passes."

    @property
    def text(self) -> str:
        number = "" if self.new else f" {{number:{self.item}}}"
        after = f"item {{number:{self.after}}}" if self.after else "none"
        return (f"### Item{number} — {self.task} the {self.item} item\n\n"
                + f"**Owner:** {self.owner}\n**After:** {after}\n\n{self.result}\n")


def document(plan: str) -> str:
    return f"{{file:{plan.replace('.', '-')}}}.md"


def written(plan: str, lines: tuple[Line, ...]) -> tuple[WriteFile]:
    return (WriteFile(document(plan), "\n".join((f"# The document of {plan}\n", *(line.text for line in lines)))),)


def save_command(plan: str, run: str = "") -> Tool:
    """Number the new lines and link the document. A run also ends its design work."""
    end = ("--run", run) if run else ()
    return Tool(PRODUCER, ("save", "--plan", document(plan), "--item", plan, *end), program=PLAN_TOOL)


def save(row: str, plan: str, *lines: Line, run: str = "") -> Operation:
    """Write the document of the Plan and save it."""
    return Operation(row, (plan,), save_command(plan, run), tuple(line.item for line in lines if line.new),
                     files=written(plan, lines))


def approve(row: str, plan: str, button: ApprovalButton, *lines: Line) -> Operation:
    """Write a new revision of the document and approve it."""
    numbered = dict.fromkeys(line.item for line in lines if not line.new)
    press = Press(f'button[name="action"][value="approve-plan"][data-choice="{button}"]')
    return Operation(row, (plan, *numbered), press, files=written(plan, lines))


def stopped(operation: Operation, path: str) -> Operation:
    """Stop the operation at its write of this file."""
    assert isinstance(operation.action, (Tool, Press))
    return replace(operation, action=BrokenWrite(operation.action, path))


def with_count(operation: Operation) -> Operation:
    """Read the page of the Plan too. Its count changes, but its record does not."""
    return replace(operation, items=(*operation.items, COUNTED))


def turn_into(row: str, item: str, target: ItemType) -> Operation:
    """Open the menu of the item and press the type."""
    return Operation(row, (item,), Press(f'button[name="action"][value="turn-into"][data-target="{target.value}"]',
                                         before=(Click("button[data-work-item-toggle]"),)))


def design_take(item: str, owner: str) -> Tool:
    return Tool(owner, ("design-take", "--id", item, "--run", "{run}"))


PLAN_DESIGN = (
    # The add command does not offer the type Plan. The turn gives the Plan to its producer.
    add("design.1.add", ItemType.ENHANCEMENT, EAST, item=COUNTED),
    turn_into("design.1", COUNTED, ItemType.PLAN),
    Operation("design.3", (COUNTED,), Together(design_take(COUNTED, PRODUCER))),
    Operation("design.4", (COUNTED,), Tool(PRODUCER, (
        "design-restart", "--id", COUNTED, "--ended", "{run:design.3}", "--run", "{run}",
    ))),
    update("design.7", COUNTED, "--owner", WEST),
    # The old run links its document, but the design stays "needed".
    save("design.7.old", COUNTED, run="{run:design.4}"),
    Operation("design.5.take", (COUNTED,), design_take(COUNTED, WEST)),
    Operation("design.5", (COUNTED,), Tool(WEST, (
        "register", "--image", PICTURE, "--title", "Open the Plan and see its items.", "--owner", WEST,
        "--phase", "plans", "--list-item", COUNTED, "--design-run", "{run:design.5.take}",
    ), program=PICTURE_TOOL), files=(WriteFile(PICTURE, PNG),)),
    Operation("design.6", (COUNTED,), Press(
        'article[data-owner="{role:plans-west}"] button[name="action"][value="feedback"]',
        before=(Type('article[data-owner="{role:plans-west}"] textarea[name="feedback"]', "Make a new picture."),),
        page=MOCKUPS_PAGE,
    )),
)

FIRST = Line("plans.first")
SECOND = Line("plans.second")
STUDY_LINE = Line(STUDY, task="Investigate")
KEPT = Line("plans.kept")
REMOVED = Line("plans.removed")
RESERVED = Line("plans.reserved")
SCHEDULED = Line("plans.scheduled")
LINES_AND_COUNT = (
    approve("counted.5", COUNTED, QUEUE),
    save("rule12.1", COUNTED, replace(FIRST, new=True), replace(REMOVED, new=True), replace(SECOND, new=True),
         replace(KEPT, new=True)),
    approve("rule12.8", COUNTED, QUEUE, FIRST, SECOND),
    with_count(start("counted.1", FIRST.item, EAST)),
    with_count(close("counted.2", FIRST.item)),
    with_count(close("counted.4", SECOND.item)),
    # The stopped save uses a number. The next save gives the line a new number.
    replace(stopped(save("rule12.11", COUNTED, FIRST, replace(STUDY_LINE, new=True), SECOND), document(COUNTED)),
            makes=(RESERVED.item,)),
    save("rule12.3", COUNTED, FIRST, replace(STUDY_LINE, new=True), SECOND),
    approve("rule12.5", COUNTED, QUEUE, FIRST, STUDY_LINE, SECOND),
    # The proof is a report, so the page can turn the study into an Enhancement.
    with_count(deliver("counted.3", STUDY, "~/.claude/docs/as-built/list-copy.md")),
    approve("counted.6", COUNTED, QUEUE, FIRST, STUDY_LINE, SECOND, KEPT),
    approve("rule12.2", COUNTED, QUEUE, replace(KEPT, result="The check passes two times."), FIRST, STUDY_LINE, SECOND),
    approve("rule12.7", COUNTED, QUEUE, KEPT),
    approve("rule12.9", COUNTED, QUEUE, KEPT, Line("plans.unnumbered", new=True)),
    # The removed line comes back. The server repeats the interrupted press after the obstacle is gone.
    stopped(approve("rule12.6.stopped", COUNTED, QUEUE, KEPT, REMOVED), "{record:plans.removed}"),
    approve("rule12.10", COUNTED, QUEUE, RESERVED, RESERVED),
    # This is the revision of the interrupted approval.
    approve("rule12.6", COUNTED, QUEUE, KEPT, REMOVED),
    add("rule12.4.add", ItemType.TASK, EAST, "--state", "Scheduled", "--start", "2031-01-01T12:00:00+00:00",
        "--do", "Check the time.", item=SCHEDULED.item),
    approve("rule12.4", COUNTED, QUEUE, KEPT, SCHEDULED),
)

READY = Line("plans.ready")
UNOWNED = Line("plans.unowned", owner="none")
WAITING = Line("plans.waiting", after=READY.item)
LATER = Line("plans.later", after=READY.item)
ACTIVE_OR_DONE = (READY, SCHEDULED, STUDY_LINE, FIRST)
APPROVAL = (
    # No List tool makes a Plan with the design "ready". This Plan gets its document first and stays "needed".
    add("design.1a.add", ItemType.ENHANCEMENT, EAST, item=SEQUENCE),
    turn_into("design.1a.turn", SEQUENCE, ItemType.PLAN),
    save("design.1a", SEQUENCE, replace(READY, new=True), replace(UNOWNED, new=True),
         Line(WAITING.item, new=True), Line(LATER.item, new=True)),
    approve("approval.4.queue", SEQUENCE, QUEUE, READY),
    approve("approval.5.queue", SEQUENCE, QUEUE, WAITING, LATER),
    approve("approval.3.queue", SEQUENCE, QUEUE, UNOWNED),
    approve("approval.5.now", SEQUENCE, NOW, LATER, WAITING),
    approve("approval.3.now", SEQUENCE, NOW, UNOWNED),
    approve("approval.4.now", SEQUENCE, NOW, READY),
    # The two Plans approve the same lines, one with each button.
    approve("approval.1.now", SEQUENCE, NOW, *ACTIVE_OR_DONE),
    approve("approval.1.queue", COUNTED, QUEUE, *ACTIVE_OR_DONE),
    # The study becomes a New Enhancement with the design "needed".
    turn_into("design.2.turn", STUDY, ItemType.ENHANCEMENT),
    approve("approval.2.now", SEQUENCE, NOW, STUDY_LINE),
    approve("approval.2.queue", COUNTED, QUEUE, STUDY_LINE),
    close("counted.7", COUNTED),
)

MOCKUP_DESIGN = (
    Operation("design.8.take", (STUDY,), design_take(STUDY, EAST)),
    Operation("design.8", (STUDY,), Tool(EAST, (
        "question", STUDY, "--words", "Which color does the page use?", "--work", "waits", "--request", "{run}",
    ))),
    Operation("design.2", (STUDY,), Press('button[name="action"][value="choose-mockup"][data-choice="none"]')),
    Operation("design.9", (STUDY,), Press('button[name="action"][value="add-to-queue"]')),
)

PART = Part("plans", (EAST, WEST), (*PLAN_DESIGN, *LINES_AND_COUNT, *APPROVAL, *MOCKUP_DESIGN))

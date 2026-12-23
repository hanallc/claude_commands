"""The roles, items and ordered actions of the List validation."""
from dataclasses import dataclass

from scripts.list_copy.validation_result import NotBuilt
from scripts.production.list_records import ItemType

PRODUCER = "validation-producer"
FIRST = "validation-east"
SECOND = "validation-west"


@dataclass(frozen=True)
class Tool:
    role: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class Refusal(Tool):
    reason: str


@dataclass(frozen=True)
class FileQuestion:
    recipient: str
    words: str


@dataclass(frozen=True)
class AnswerQuestion(Tool):
    """Use the reply command that Studio sent to the recipient."""


@dataclass(frozen=True)
class MoveUp:
    owner: str


@dataclass(frozen=True)
class Press:
    selector: str


@dataclass(frozen=True)
class Operation:
    name: str
    items: tuple[str, ...]
    action: Tool | Press | MoveUp | FileQuestion | NotBuilt


def missing(table: str, step: str, rows: str) -> tuple[Operation, ...]:
    return tuple(Operation(f"{table}.{row}", (), NotBuilt(step)) for row in rows.split())


def add(row: str, kind: ItemType, owner: str, *fields: str) -> Operation:
    name = kind.name.lower()
    return Operation(row, (name,), Tool(PRODUCER, (
        "add", "--source", "validation", "--title", f"Validate the {name} item", "--item-type", kind.value,
        "--owner", owner, "--next-step", "Read the item.", "--done-when", "The check passes.", *fields,
    )))


def update(row: str, item: str, *fields: str) -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, ("update", "--id", item, *fields)))


def after(row: str, item: str, predecessor: str, *fields: str) -> Operation:
    return Operation(row, (item, predecessor), Tool(PRODUCER, (
        "update", "--id", item, "--blocked-by", f"{predecessor}:Delivered", *fields,
    )))


def start(row: str, item: str, owner: str) -> Operation:
    return Operation(row, (item,), Tool(owner, ("start", item, "--eta", "No ETA yet")))


def deliver(row: str, item: str, proof: str = "The check passed.") -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, (
        "deliver", "--id", item, "--source", "nate", "--how", "Read the result.",
        "--where", "The List page.", "--proof", proof,
    )))


def close(row: str, item: str) -> Operation:
    return Operation(row, (item,), Tool(PRODUCER, (
        "close", "--id", item, "--source", "nate", "--words", "The result is correct.",
    )))


def press(button: str, item: str, value: str) -> Operation:
    return Operation(f"buttons.{button}", (item,), Press(f'button[name="action"][value="{value}"]'))


OPERATIONS = (
    add("design.1b", ItemType.ENHANCEMENT, SECOND),
    update("rules.1", "enhancement", "--owner", FIRST),
    add("workflow.task.add", ItemType.TASK, FIRST),
    update("rules.7", "task", "--title", "Validate the same Task."),
    Operation("states.queued", ("enhancement",), Tool(FIRST, ("queue", "enhancement"))),
    Operation("workflow.task.queue", ("task",), Tool(FIRST, ("queue", "task"))),
    Operation("rules.2", ("task", "enhancement"), MoveUp(FIRST)),
    update("marks.needs_me.set", "task", "--mark", "Needs me", "--needs-me-sentence", "Choose a title."),
    update("marks.needs_me.remove", "task", "--clear-mark", "Needs me"),
    update("marks.new_answer.set", "task", "--mark", "New answer"),
    update("marks.new_answer.remove", "task", "--clear-mark", "New answer"),
    update("marks.paused.set", "task", "--mark", "Paused"),
    update("marks.paused.remove", "task", "--clear-mark", "Paused"),
    after("marks.blocked.set", "task", "enhancement", "--mark", "Blocked"),
    update("marks.blocked.remove", "task", "--clear-mark", "Blocked", "--blocked-by"),
    after("after.add", "enhancement", "task"),
    Operation("after.cycle", ("task", "enhancement"), Refusal(PRODUCER, (
        "update", "--id", "task", "--blocked-by", "enhancement:Delivered",
    ), "the_list: dependencies must not form a cycle")),
    update("after.remove", "enhancement", "--blocked-by"),
    add("workflow.feature.add", ItemType.FEATURE, SECOND),
    start("states.working", "feature", SECOND),
    after("take.4.wait", "task", "feature", "--mark", "Blocked"),
    deliver("take.4", "feature"),
    close("workflow.feature", "feature"),
    after("rules.3", "enhancement", "task", "--mark", "Blocked"),
    deliver("after.delivered", "task"),
    close("workflow.task", "task"),
    deliver("states.delivered", "enhancement"),
    close("workflow.enhancement", "enhancement"),

    add("states.new", ItemType.BUG, SECOND),
    Operation("after.closed.add", ("predecessor",), Tool(PRODUCER, (
        "add", "--source", "validation", "--title", "Check the prerequisite", "--item-type", "Task",
        "--owner", FIRST, "--next-step", "Read the item.", "--done-when", "The check passes.",
    ))),
    after("after.closed.wait", "bug", "predecessor", "--mark", "Blocked"),
    close("after.closed", "predecessor"),
    deliver("workflow.bug", "bug"),
    press("not_fixed", "bug", "not works"),
    deliver("workflow.bug.again", "bug"),
    press("works", "bug", "works"),

    add("workflow.investigation.add", ItemType.INVESTIGATION, SECOND),
    start("workflow.investigation.start", "investigation", SECOND),
    deliver("workflow.investigation", "investigation", "~/.claude/docs/as-built/list-copy.md"),
    press("close", "investigation", "remove"),
    add("workflow.proposal", ItemType.PROPOSAL, SECOND, "--requested-by", "nate"),
    start("workflow.proposal.start", "proposal", SECOND),
    deliver("workflow.proposal.deliver", "proposal", "~/.claude/docs/as-built/list-copy.md"),
    close("states.closed", "proposal"),

    Operation("workflow.question", ("question",), FileQuestion(PRODUCER, "Which color does the check use?")),
    Operation("states.answered", ("question",), AnswerQuestion(PRODUCER, ("answer-question", "--text", "The check uses blue."))),
    press("mark_read", "question", "read"),

    Operation("states.scheduled", ("timer",), Tool(PRODUCER, (
        "add", "--source", "validation", "--title", "Check the timer", "--item-type", "Task",
        "--owner", FIRST, "--state", "Scheduled", "--start", "2030-02-01T12:00:00+00:00",
        "--do", "Check the time.", "--next-step", "Read the clock.", "--done-when", "The time is correct.",
    ))),

    *missing("marks", "19", "waiting_on_question.set waiting_on_question.remove"),
    *missing("workflow", "20", "scheduled"),
    *missing("workflow", "22", "plan"),
    *missing("rules", "23", "4"),
    *missing("rules", "18", "5"),
    *missing("rules", "26", "6"),
    *missing("rules", "24", "8"),
    *missing("readiness", "23", "owner marks after missing cycle not_before"),
    *missing("result", "23", "1 2 3 4 5 5a 6 7 8 9 10 11"),
    *missing("take", "23", "1 3"),
    *missing("take", "18", "2 5"),
    *missing("wake", "23", "1 2 3 4 5 6 7 8 9 10"),
    *missing("design", "18", "1 2 3 4 5 6 7 9"),
    *missing("design", "22", "1a"),
    *missing("design", "19", "8"),
    *missing("rule12", "22", "1 2 3 4 5 6 7 8 9 10 11"),
    *missing("approval", "22", "1 2 3 4 5"),
    *missing("counted", "22", "1 2 3 4 5 6 7"),
    *missing("found_work", "19", "add_to_this_item deny new_item_work_on_now new_item_add_to_queue"),
    *missing("steps", "21", "design writing reviewing testing merging proving investigating reporting task_working"),
    *missing("buttons", "18", "work_on_now add_to_queue"),
    *missing("buttons", "19", "ask_question_back turn_into"),
    *missing("buttons", "20", "turn_into_enhancement turn_into_bug"),
)

"""The base part of the List validation, and the order of all the parts."""
from scripts.list_copy import validation_flow as flow
from scripts.list_copy import validation_plans as plans
from scripts.list_copy import validation_work as work
from scripts.list_copy.validation_actions import (
    PRODUCER, AnswerQuestion, FileQuestion, MoveUp, Operation, Part, Refusal, Tool,
    add, after, close, deliver, press, start, update,
)
from scripts.production.list_records import ItemType

FIRST = "validation-east"
SECOND = "validation-west"

BASE = Part("base", (FIRST, SECOND), (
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
))

# The report has this order of parts: base, work, plans, flow.
PARTS = (BASE, work.PART, plans.PART, flow.PART)
OPERATIONS = tuple(operation for part in PARTS for operation in part.operations)

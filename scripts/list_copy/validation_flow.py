"""The flow part of the List validation: steps, buttons, found work, marks, workflows and rules."""
from datetime import timedelta

from scripts.lib import conf
from scripts.list_copy.validation_actions import (
    KEEPER, PRODUCER, AnswerQuestion, FileQuestion, OldStep, Operation, Part, Press, Refusal, RestartPages,
    RestoreFile, Tool, Type, WriteFile, add, close, deliver, press, start, turn_into, update,
)
from scripts.production.list_records import FoundWorkAnswer, ItemType, WorkStep

EAST = "flow-east"
WEST = "flow-west"
STAFF_PROGRAM = "scripts/production/staff.py"
STEP_PROGRAM = "scripts/direct/item_steps.py"
REPORT = "~/.claude/docs/as-built/list-copy.md"
PLAN_FILE = "{file:flow-plan}"
WORKFLOW_FILE = str(conf.directory() / "workflow.conf")
WORK_ON_NOW = 'button[name="action"][value="work-on-now"]'


def step(row: str, item: str, owner: str, name: WorkStep, tool: str, event: str = "{run}",
         started: str = "{at:+0h}") -> Operation:
    """Use the writer that each step tool uses. The tool name is that of the real caller."""
    return Operation(row, (item,), Tool(owner, (f"{{item:{item}}}", name.value, event, started, tool, "director"), program=STEP_PROGRAM))


def find_work(row: str, item: str, owner: str, recommended: FoundWorkAnswer) -> Operation:
    return Operation(row, (item,), Tool(owner, (
        "found-work", item, "--title", f"Correct the {recommended.value} example", "--words", "The example has an error.",
        "--done-when", "The example is correct.", "--item-type", ItemType.BUG.value,
        "--recommend", f"{recommended.value}: the error is small.", "--request", "{run}",
    )))


def answer_found_work(row: str, item: str, question: str, answer: FoundWorkAnswer,
                      makes: tuple[str, ...] = ()) -> Operation:
    return Operation(row, (item,), Press(
        f'form[data-agent-reply="{question}"] button[value="answer-question"][data-answer="{answer.value}"]'), makes=makes)


def answered_question(row: str, item: str) -> tuple[Operation, ...]:
    return (
        Operation(f"{row}_file", (item,), FileQuestion(PRODUCER, f"Which color does {item} use?")),
        Operation(f"{row}_answer", (item,), AnswerQuestion(PRODUCER, ("--text", "It uses blue."))),
    )


PART = Part("flow", (EAST, WEST), (
    add("buttons.work_on_now.add", ItemType.ENHANCEMENT, EAST, item="flow.code"),
    press("work_on_now", "flow.code", "work-on-now"),
    add("rules.5.add", ItemType.BUG, EAST, item="flow.second"),
    Operation("rules.5", ("flow.second", "flow.code"), Press(WORK_ON_NOW)),

    Operation("marks.waiting_on_question.set", ("flow.second",), Tool(EAST, (
        "question", "flow.second", "--words", "Which file has the example?", "--work", "waits", "--request", "{run}",
    ))),
    Operation("buttons.ask_question_back", ("flow.second",), Press(
        'form[data-agent-reply="W1"] button[value="question"]',
        before=(Type('form[data-agent-reply="W1"] textarea[name="words"]', "Which examples are there?"),), sends=True)),
    Operation("buttons.ask_question_back.answer", ("flow.second",), Tool(EAST, (
        "answer", "flow.second", "--question", "Q1", "--text", "There are two examples.",
    ))),
    Operation("marks.waiting_on_question.remove", ("flow.second",), Press(
        'form[data-agent-reply="W1"] button[value="answer-question"][data-answer="words"]',
        before=(Type('form[data-agent-reply="W1"] textarea[name="words"]', "Use the first example."),))),

    # A key that is not in the file keeps its word from the repository.
    Operation("rules.8", (), WriteFile(
        WORKFLOW_FILE, "workflow.code.shown=Changes\nstates.working.shown=In progress\n")),
    # A page read after a change of an item shows the new word of its state.
    update("rules.8.show", "flow.second", "--latest-status", "The example is open."),
    Operation("rules.8.restore", (), RestoreFile(WORKFLOW_FILE)),

    # Start Design from Writing and Reporting from Investigating.
    step("steps.design", "flow.code", EAST, WorkStep.DESIGN, "validation"),
    step("steps.writing", "flow.code", EAST, WorkStep.WRITING, "pass_record"),
    step("steps.reviewing", "flow.code", EAST, WorkStep.REVIEWING, "pass_record"),
    step("steps.writing.repeated", "flow.code", EAST, WorkStep.WRITING, "pass_record", event="{run:steps.writing}"),
    step("steps.testing", "flow.code", EAST, WorkStep.TESTING, "detached_runs"),
    step("steps.writing.late", "flow.code", EAST, WorkStep.WRITING, "pass_record", started="{at:-3h}"),
    step("steps.merging", "flow.code", EAST, WorkStep.MERGING, "checkpoint"),
    # This time is the time of steps.merging. The event that the List saves last is the shown step.
    step("steps.testing.equal", "flow.code", EAST, WorkStep.TESTING, "detached_runs", started="{at:-1h}"),
    step("steps.proving", "flow.code", EAST, WorkStep.PROVING, "change_review", event="change:{run}:1"),
    Operation("steps.reviewing.restart", (), RestartPages()),
    step("steps.reviewing.restarted", "flow.code", EAST, WorkStep.REVIEWING, "pass_record"),

    find_work("found_work.add_to_this_item.ask", "flow.code", EAST, FoundWorkAnswer.ADD),
    answer_found_work("found_work.add_to_this_item", "flow.code", "W1", FoundWorkAnswer.ADD),
    # The answer started count 2. This event names count 1, so the List drops it.
    Operation("steps.testing.old_count", ("flow.code",), OldStep("flow.code", WorkStep.TESTING, "{at:+0h}", 1)),
    find_work("found_work.deny.ask", "flow.code", EAST, FoundWorkAnswer.DENY),
    answer_found_work("found_work.deny", "flow.code", "W2", FoundWorkAnswer.DENY),
    find_work("found_work.new_item_work_on_now.ask", "flow.code", EAST, FoundWorkAnswer.START),
    answer_found_work("found_work.new_item_work_on_now", "flow.code", "W3", FoundWorkAnswer.START, ("flow.found_now",)),
    find_work("found_work.new_item_add_to_queue.ask", "flow.code", EAST, FoundWorkAnswer.QUEUE),
    answer_found_work("found_work.new_item_add_to_queue", "flow.code", "W4", FoundWorkAnswer.QUEUE, ("flow.found_later",)),
    turn_into("buttons.turn_into.enhancement_plan", "flow.code", ItemType.PLAN),

    add("steps.investigating.add", ItemType.PROPOSAL, WEST, "--requested-by", "nate", item="flow.study"),
    start("steps.investigating", "flow.study", WEST),
    step("steps.reporting", "flow.study", WEST, WorkStep.REPORTING, "validation"),
    find_work("found_work.add_to_this_item.study_ask", "flow.study", WEST, FoundWorkAnswer.ADD),
    answer_found_work("found_work.add_to_this_item.study", "flow.study", "W1", FoundWorkAnswer.ADD),
    turn_into("buttons.turn_into.proposal_plan", "flow.study", ItemType.PLAN),
    add("buttons.turn_into.investigation_add", ItemType.INVESTIGATION, WEST, item="flow.new_study"),
    turn_into("buttons.turn_into.investigation_plan", "flow.new_study", ItemType.PLAN),

    add("steps.task_working", ItemType.TASK, WEST, item="flow.task"),
    add("buttons.add_to_queue.add", ItemType.BUG, WEST, item="flow.top"),
    press("add_to_queue", "flow.top", "add-to-queue"),
    add("rules.4.add", ItemType.BUG, WEST, item="flow.next"),
    Operation("rules.4.queue", ("flow.next",), Tool(WEST, ("queue", "flow.next"))),
    add("rules.4.follow", ItemType.TASK, WEST, "--blocked-by", "flow.top:Delivered", item="flow.after"),
    # The tool ends with 0. The item stays Queued.
    Operation("rules.4.second", ("flow.next", "flow.top"),
              Refusal(WEST, ("take", "flow.next"), "not taken: Queued nothing")),
    Operation("rules.4", ("flow.top", "flow.next"), Tool(WEST, ("take", "flow.top"))),
    deliver("rules.4.task", "flow.top"),

    # The pause program uses this write. The program itself needs a live session.
    Operation("rules.6", ("flow.task", "flow.next"), Tool(PRODUCER, (
        "set-hold", WEST, "--state", "paused", "--record",
        '{{"since": "{at:+0h}", "by": "validation-producer", "why": "The validation pauses this role."}}',
    ), program=STAFF_PROGRAM)),
    Operation("rules.6.resume", ("flow.task", "flow.next"), Tool(
        PRODUCER, ("set-hold", WEST, "--state", "active"), program=STAFF_PROGRAM)),

    # The copied List can have scheduled work that is due. Read it before the two items of this part exist.
    Operation("workflow.scheduled.scan", (), Tool(KEEPER, ("fire-scheduled", "--interval-seconds", "60"))),
    add("workflow.scheduled.add", ItemType.SCHEDULED, WEST, "--state", "Scheduled", "--start", "{at:+2h}",
        "--do", "Check the time.", item="flow.once"),
    add("workflow.scheduled.repeat", ItemType.SCHEDULED, WEST, "--state", "Scheduled", "--start", "{at:+1h}",
        "--do", "Check the time.", "--repeat", "FREQ=DAILY;COUNT=2", item="flow.daily"),
    Operation("workflow.scheduled", ("flow.once", "flow.daily"), Tool(
        KEEPER, ("fire-scheduled", "--interval-seconds", "60"))),
    deliver("workflow.scheduled.deliver", "flow.once"),
    close("workflow.scheduled.close", "flow.once"),
    deliver("workflow.scheduled.return", "flow.daily"),
    # The next run is one day after the first run.
    Operation("workflow.scheduled.again", ("flow.daily",), Tool(
        KEEPER, ("fire-scheduled", "--interval-seconds", "60")), later=timedelta(hours=20)),
    deliver("workflow.scheduled.end", "flow.daily"),

    # The add command does not offer the type Plan. A Plan starts from "Turn into".
    *answered_question("buttons.turn_into.plan", "flow.plan"),
    turn_into("buttons.turn_into", "flow.plan", ItemType.PLAN),
    Operation("workflow.plan.write", (), WriteFile(PLAN_FILE, (
        "# The flow plan\n\n### Item — Show the result of the plan\n\n"
        "**Owner:** {role:flow-east}\n**After:** none\n\nThe page shows the result.\n"))),
    Operation("workflow.plan.save", ("flow.plan",), Tool(PRODUCER, (
        "save", "--plan", PLAN_FILE, "--item", "flow.plan",
    ), program="scripts/direct/plan_tool.py"), makes=("flow.member",)),
    Operation("workflow.plan.approve", ("flow.plan",), Press(
        'button[name="action"][value="approve-plan"][data-choice="Work on now"]')),
    deliver("workflow.plan.deliver", "flow.member"),
    close("workflow.plan", "flow.plan"),

    *answered_question("buttons.turn_into.task", "flow.task_question"),
    turn_into("buttons.turn_into.task", "flow.task_question", ItemType.TASK),
    *answered_question("buttons.turn_into.bug", "flow.bug_question"),
    turn_into("buttons.turn_into.bug", "flow.bug_question", ItemType.BUG),
    *answered_question("buttons.turn_into.enhancement", "flow.enhancement_question"),
    turn_into("buttons.turn_into.enhancement", "flow.enhancement_question", ItemType.ENHANCEMENT),

    *answered_question("buttons.turn_into.investigation", "flow.investigation_question"),
    turn_into("buttons.turn_into.investigation", "flow.investigation_question", ItemType.INVESTIGATION),
    start("buttons.turn_into_enhancement.start", "flow.investigation_question", PRODUCER),
    deliver("buttons.turn_into_enhancement.deliver", "flow.investigation_question", REPORT),
    turn_into("buttons.turn_into_enhancement", "flow.investigation_question", ItemType.ENHANCEMENT),
    *answered_question("buttons.turn_into.proposal", "flow.proposal_question"),
    turn_into("buttons.turn_into.proposal", "flow.proposal_question", ItemType.PROPOSAL),
    start("buttons.turn_into_bug.start", "flow.proposal_question", PRODUCER),
    deliver("buttons.turn_into_bug.deliver", "flow.proposal_question", REPORT),
    turn_into("buttons.turn_into_bug", "flow.proposal_question", ItemType.BUG),

    update("workflow.description", "flow.task", "--description", "Check the color of the saved page."),
    # The producer owns the Plan and receives Tell.
    Operation("buttons.tell", ("flow.new_study",), Press(
        'button[name="action"][value="tell"]',
        before=(Type('[data-feedback-form] textarea[name="words"]', "Use blue for the check."),), sends=True)),
))

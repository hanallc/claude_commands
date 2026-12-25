"""The operations of the work read: readiness, the result table, the takes and the "not before" wake."""
from __future__ import annotations

import json
from datetime import timedelta

from scripts.list_copy.validation_actions import (
    KEEPER, PRODUCER, AnswerQuestion, FailedSend, FileQuestion, Operation, Part, Press, Refusal, RestoreFile,
    Together, Tool, WriteFile, add, after, deliver, start, turn_into, update,
)
from scripts.production import queue_order, staff
from scripts.production.list_records import ItemType

EAST = "work-east"
WEST = "work-west"
REPORT = "~/.claude/docs/as-built/list-copy.md"
FIRE = Tool(KEEPER, ("fire-scheduled", "--interval-seconds", "60"))
EAST_ORDER = str(queue_order.path(staff.StaffId("{role:work-east}")))
PLAN_DOCUMENT = "{file:work-plan}.md"
NO_DELAY = timedelta(0)
# The item is Working after the first take. The tool then ends with 0 and does nothing.
TAKEN = Refusal(EAST, ("take", "work.ready"), "not taken: Working continue")


def queue(row: str, item: str, owner: str) -> Operation:
    return Operation(row, (item,), Tool(owner, ("queue", item)))


def take(row: str, item: str, owner: str) -> Operation:
    return Operation(row, (item,), Tool(owner, ("take", item)))


def read_queue(row: str, item: str, owner: str, later: timedelta = NO_DELAY) -> Operation:
    return Operation(row, (item,), Tool(owner, ("queue", "--owner", owner)), later=later)


def owner_update(row: str, item: str, owner: str, *fields: str) -> Operation:
    return Operation(row, (item,), Tool(owner, ("update", "--id", item, *fields)))


def fire(row: str, *items: str, later: timedelta = NO_DELAY) -> Operation:
    """Run one turn of the scheduled job."""
    return Operation(row, items, FIRE, later=later)


def page_button(row: str, item: str, value: str, choice: str = "") -> Operation:
    selector = f'button[name="action"][value="{value}"]'
    return Operation(row, (item,), Press(selector + (f'[data-choice="{choice}"]' if choice else "")))


def saved_record(row: str, item: str, owner: str, blocked_by: str) -> Operation:
    """Write a Queued Enhancement with After links that the List tools refuse."""
    title, next_step, done_when = f"Validate the {item} item", "Read the item.", "The check passes."
    role, producer = f"{{role:{owner}}}", f"{{role:{PRODUCER}}}"
    moment = "{at:-1h}"
    fields = {
        "id": f"{{item:{item}}}", "number": f"{{number:{item}}}", "title": title, "owner": role, "producer": producer,
        "unit": "", "state": "Queued", "next_check": "", "eta": "No ETA yet", "eta_kind": "time or status",
        "unread_since": "", "parked_until": "", "blocked_by": blocked_by, "related_to": "[]", "reviews": "[]",
        "tags": "[]", "marks": "[]", "requested_by": "nate", "opened": moment, "updated": moment, "closed": "",
        "closing_words": "", "item_type": ItemType.ENHANCEMENT.value,
        "next_step_length": str(len(next_step)), "latest_status_length": "0", "evidence_length": "0",
        "done_when_length": str(len(done_when)),
    }
    header = "".join(f"{key}: {json.dumps(value)}\n" for key, value in fields.items())
    # A doubled brace is a real brace of the JSON line.
    added = (f'- {{{{"time": "{moment}", "source": "validation", "action": "Added", "fields": {{{{"title": "{title}", '
             + f'"owner": "{role}", "producer": "{producer}", "state": "Queued", '
             + '"eta": {{"value": "No ETA yet", "kind": "time or status"}}, '
             + f'"next_step": "{next_step}", "latest_status": ""}}}}}}}}')
    text = (f"---\n{header}---\n\n## Next step\n\n{next_step}\n\n## Latest status\n\n\n\n## Evidence\n\n"
            + f"\n\n## Done when\n\n{done_when}\n\n## Log\n\n{added}")
    return Operation(row, (item,), WriteFile(f"{{record:{item}}}", text))


def restored_record(row: str, item: str) -> Operation:
    return Operation(row, (item,), RestoreFile(f"{{record:{item}}}"))


READINESS = (
    add("readiness.add", ItemType.ENHANCEMENT, EAST, item="work.ready"),
    queue("readiness.ready", "work.ready", EAST),
    update("readiness.owner", "work.ready", "--owner", "Not recorded"),
    update("readiness.owner.again", "work.ready", "--owner", EAST),

    Operation("readiness.marks.question", ("work.ready",), Tool(EAST, (
        "question", "work.ready", "--words", "Which size does the item use?", "--work", "waits", "--request", "{run}",
    ))),
    Operation("readiness.marks.question.remove", ("work.ready",), Tool(EAST, (
        "question-withdraw", "work.ready", "--question", "W1", "--reason", "The size is known.",
    ))),
    # Each update sets the next mark and clears the last one.
    update("readiness.marks.needs_me", "work.ready", "--mark", "Needs me", "--needs-me-sentence", "Choose a size."),
    update("readiness.marks.paused", "work.ready", "--mark", "Paused", "--clear-mark", "Needs me"),
    add("readiness.after.add", ItemType.ENHANCEMENT, WEST, item="work.before"),
    after("readiness.marks.blocked", "work.ready", "work.before", "--mark", "Blocked", "--clear-mark", "Paused"),
    # The mark goes and the link stays.
    update("readiness.after", "work.ready", "--clear-mark", "Blocked"),
    update("readiness.after.remove", "work.ready", "--blocked-by"),

    # The List tool refuses a missing item and a cycle. Thus a saved record shows each one.
    saved_record("readiness.missing", "work.ready", EAST, '[[999999, "Delivered"]]'),
    restored_record("readiness.missing.restore", "work.ready"),
    after("readiness.cycle.after", "work.before", "work.ready"),
    saved_record("readiness.cycle", "work.ready", EAST, '[[{number:work.before}, "Delivered"]]'),
    restored_record("readiness.cycle.restore", "work.ready"),
    update("readiness.cycle.remove", "work.before", "--blocked-by"),

    update("readiness.not_before", "work.ready", "--not-before", "{at:+3h}"),
    read_queue("readiness.not_before.passed", "work.ready", EAST, later=timedelta(hours=3)),
)

RESULTS = (
    Operation("result.1", ("work.question",), FileQuestion(PRODUCER, "Which size does the check use?")),
    Operation("result.1.answer", ("work.question",), AnswerQuestion(PRODUCER, (
        "answer-question", "--text", "The check uses the small size.",
    ))),

    add("result.4", ItemType.TASK, EAST, "--state", "Scheduled", "--start", "2031-01-01T12:00:00+00:00",
        "--do", "Check the time.", item="work.timer"),

    add("result.5.add", ItemType.BUG, EAST, item="work.held"),
    update("result.5", "work.held", "--mark", "Paused"),
    update("result.5.remove", "work.held", "--clear-mark", "Paused"),
    start("result.6", "work.held", EAST),
    update("result.5.working", "work.held", "--mark", "Needs me", "--needs-me-sentence", "Choose a color."),

    add("result.5a.add", ItemType.TASK, EAST, item="work.style"),
    Operation("result.5a", ("work.style",), Tool(PRODUCER, ("tag", "--id", "work.style", "--add", "style team"))),
    update("result.5a.held", "work.style", "--mark", "Paused"),

    add("result.11.empty", ItemType.ENHANCEMENT, EAST, item="work.next"),
    queue("result.7", "work.next", EAST),
    Operation("result.7.second", ("work.next",), Refusal(EAST, ("take", "work.next"), "not taken: Queued nothing")),
    Operation("result.7.order", ("work.ready", "work.next"), WriteFile(EAST_ORDER, "This is not a queue order.\n")),
    Operation("result.7.order.restore", ("work.ready", "work.next"), RestoreFile(EAST_ORDER)),
    after("result.8", "work.next", "work.before"),

    # A study that turns into an Enhancement is a New item with the design field "needed".
    add("result.9.add", ItemType.INVESTIGATION, EAST, item="work.design"),
    deliver("result.9.deliver", "work.design", REPORT),
    turn_into("result.9", "work.design", ItemType.ENHANCEMENT),
    Operation("result.10", ("work.design",), Tool(EAST, ("design-take", "--id", "work.design", "--run", "{run}"))),
    page_button("result.11", "work.design", "choose-mockup", "none"),

    add("result.3.add", ItemType.ENHANCEMENT, EAST, item="work.plan"),
    turn_into("result.3.turn", "work.plan", ItemType.PLAN),
    # The turn gives the Plan to its producer.
    Operation("result.3.take", ("work.plan",), Tool(PRODUCER, ("design-take", "--id", "work.plan", "--run", "{run}"))),
    Operation("result.11.ready", ("work.plan",), Tool(
        PRODUCER, ("save", "--plan", PLAN_DOCUMENT, "--item", "work.plan", "--run", "{run:result.3.take}"),
        program="scripts/direct/plan_tool.py",
    ), makes=("work.member",), files=(WriteFile(PLAN_DOCUMENT, (
        "# The work plan\n\n### Item — Validate the member item\n\n"
        + f"**Owner:** {EAST}\n**After:** none\n\nThe check passes.\n"
    )),)),
    Operation("result.3", ("work.plan", "work.member"), Press(
        'button[name="action"][value="approve-plan"][data-choice="Add to queue"]')),
)

TAKES = (
    Operation("take.1", ("work.ready",), Together(TAKEN)),
    Operation("take.3", ("work.ready",), TAKEN),

    page_button("take.2.needed", "work.design", "choose-mockup", "first"),
    Operation("take.2", ("work.design",), Together(Refusal(
        EAST, ("design-take", "--id", "work.design", "--run", "{run}"),
        "the_list: {item:work.design} design is started {run} at {at:+0h}.",
    ))),

    page_button("take.5", "work.next", "work-on-now"),
    queue("take.5.queue", "work.next", EAST),
    update("take.5.pause", "work.next", "--mark", "Paused"),
    page_button("take.5.paused", "work.next", "work-on-now"),

    # The predecessor of the other owner ends here.
    deliver("result.2", "work.before"),
)

WAKES = (
    # The first turn also handles the due records of the copied List.
    fire("wake.1.scan"),
    add("wake.1.add", ItemType.ENHANCEMENT, WEST, item="work.wake"),
    queue("wake.1.queue", "work.wake", WEST),
    update("wake.1.time", "work.wake", "--not-before", "{at:+2h}"),
    fire("wake.1.before", "work.wake"),
    fire("wake.1", "work.wake"),

    update("wake.4.time", "work.wake", "--not-before", "{at:+3h}"),
    page_button("wake.4.start", "work.wake", "work-on-now"),
    fire("wake.4", "work.wake", later=timedelta(hours=1)),
    queue("wake.4.queue", "work.wake", WEST),
    fire("wake.4.queued", "work.wake"),

    owner_update("wake.5.time", "work.wake", WEST, "--not-before", "{at:+6h}"),
    owner_update("wake.5.move", "work.wake", WEST, "--not-before", "{at:+1h}"),
    fire("wake.5", "work.wake"),

    owner_update("wake.6.time", "work.wake", WEST, "--not-before", "{at:+9h}"),
    owner_update("wake.6.remove", "work.wake", WEST, "--not-before", "none"),
    fire("wake.6", "work.wake"),

    update("wake.7.time", "work.wake", "--not-before", "{at:+3h}"),
    update("wake.7.owner", "work.wake", "--owner", EAST),
    fire("wake.7", "work.wake", later=timedelta(hours=1)),

    update("wake.3.owner", "work.wake", "--owner", "Not recorded", "--not-before", "{at:+1h}"),
    fire("wake.3", "work.wake"),
    update("wake.3.given", "work.wake", "--owner", WEST),
    fire("wake.3.again", "work.wake"),

    update("wake.8.time", "work.wake", "--not-before", "{at:+1h}"),
    fire("wake.8", "work.wake", later=timedelta(hours=5)),

    add("wake.2.add", ItemType.ENHANCEMENT, EAST, item="work.ahead"),
    after("wake.2.after", "work.wake", "work.ahead", "--not-before", "{at:+1h}"),
    fire("wake.2", "work.wake", "work.ahead"),
    deliver("wake.2.ready", "work.ahead"),

    # The cutover can give an item an old run time as its earliest start.
    update("wake.9.time", "work.wake", "--not-before", "{at:-1h}"),
    fire("wake.9", "work.wake"),

    update("wake.10.time", "work.wake", "--not-before", "{at:+1h}"),
    Operation("wake.10.failed", ("work.wake",), FailedSend(
        FIRE, error="the_list: {item:work.wake}: FAILED: outbox of the sealed copy")),
    fire("wake.10", "work.wake"),
    fire("wake.10.again", "work.wake"),
    take("wake.10.take", "work.wake", WEST),
)

PART = Part("work", (EAST, WEST), (*READINESS, *RESULTS, *TAKES, *WAKES))

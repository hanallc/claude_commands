"""Say the result of each Plan item, and complete the Plan press with these words."""

from collections.abc import Callable, Mapping, Sequence

from scripts.lib import conf
from scripts.production import list_records, plan_press, staff, the_list, work_read, workflow
from scripts.production.list_records import ItemState, ListSummary
from scripts.review_links import review_submissions


def _titled(numbers: Sequence[int], items: Mapping[int, ListSummary]) -> str:
    """Name items in the form that the page uses: "#5 Draft the plan and #6 Read the proof"."""
    settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
    limit = settings.whole("max_chars.plan_result_title")
    names = [f"#{number} {review_submissions.submission_title(items[number].title, limit=limit)}"
             if number in items else f"#{number}" for number in numbers]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"


def _prefix(button: plan_press.ApprovalButton) -> str:
    return "Did not start" if button == "Work on now" else "Not added"


def _has_work_buttons(item: ListSummary) -> bool:
    return (not isinstance(item.owner, list_records.UnassignedOwner)
            and the_list.allows_work_buttons(item.keeper, item))


def _unchanged(reason: str, item: ListSummary | None, button: plan_press.ApprovalButton,
               definition: workflow.Definition) -> str:
    if reason in (ItemState.WORKING, ItemState.QUEUED):
        return "No change"
    prefix = _prefix(button)
    if reason == "No owner":
        return f"{prefix}: it has no owner."
    state = ItemState(reason)
    text = f"{prefix}: it is {definition.word(state)}."
    if state is ItemState.NEW and item is not None and _has_work_buttons(item):
        return f"{text} Press {definition.word(workflow.Button(button))} on the item."
    if state is ItemState.SCHEDULED:
        return f"{text} It starts at its time."
    return text


def results(approval: plan_press.PlanApprovalResult, items: Mapping[int, ListSummary],
            members: staff.StaffSnapshot, after: Callable[[ListSummary], str], *,
            complete: bool, definition: workflow.Definition,
            button: plan_press.ApprovalButton, producer: str) -> dict[int, str]:
    moved = {line.number for line in approval.lines if isinstance(line.result, plan_press.Moved)}
    owners = {item.owner for item in items.values() if complete and item.number in moved
              and not isinstance(item.owner, list_records.UnassignedOwner)}
    ranks = {row.item.number: row.place for owner in owners
             for row in the_list.owner_queue(owner, items.values(), members) if row.place is not None}
    words: dict[int, str] = {}
    for line in approval.lines:
        match line.result:
            case plan_press.Started():
                word = "Started"
            case plan_press.Moved():
                rank = ranks.get(line.number)
                item = items.get(line.number)
                if rank is not None and item is not None:
                    word = f"Rank {rank}" + after(item)
                else:
                    # The owner can take the item before the press completes.
                    word = definition.word(ItemState.QUEUED if item is None else item.state)
            case plan_press.Unchanged(reason):
                word = _unchanged(reason, items.get(line.number), button, definition)
            case plan_press.Refused():
                word = f"{_prefix(button)}: {producer} must repair this item."
            case plan_press.Failed():
                continue
        words[line.number] = word
    return words


def finish(keeper: staff.StaffId, identity: str, press: plan_press.OpenPress,
           approval: plan_press.PlanApprovalResult, members: staff.StaffSnapshot, producer: staff.StaffId) -> None:
    scan = the_list.list_folder_projections(keeper)
    items = {row.number: row.summary for row in scan.rows}
    work = work_read.prepare(items.values())

    def after(item: ListSummary) -> str:
        numbers = tuple(number for number in work.after[item.number]
                        if work.states.get(number) not in (ItemState.DELIVERED, ItemState.CLOSED))
        return ". After " + _titled(numbers, items) if numbers else ""

    texts = results(approval, items, members, after, complete=not (scan.unindexed or scan.unreadable),
                    definition=workflow.read(), button=press.button,
                    producer=members.page_name(producer, "the producer"))
    plan_press.write(keeper, identity, plan_press.CompletePress(
        press.request, press.button, press.revision, press.lines, press.replaced, press.for_producer, texts, the_list.now(),
        earlier=press.earlier))

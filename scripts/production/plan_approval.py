"""Apply one Plan revision to the List in document order."""

import hashlib
import sys
from collections.abc import Callable
from dataclasses import replace

from scripts.direct import plan_sequence
from scripts.lib import atomic_file, file_lock
from scripts.lib.user_zone import user_zone
from scripts.production import list_records, list_settings, list_workflows, queue_order, readiness, record_store, staff, the_list, work_read
from scripts.production.list_records import (
    FieldChange, ItemMark, ItemState, ItemType, ListError, ListItem, PlanApproved, UnassignedOwner,
)
from scripts.production import plan_press, plan_results
from scripts.production.plan_press import (
    ApprovalButton as ApprovalButton, ButtonResult as ButtonResult, Failed as Failed, LineResult as LineResult,
    Moved as Moved, PlanApprovalResult as PlanApprovalResult, ProducerLine as ProducerLine, Refused as Refused, Started as Started,
    Unchanged as Unchanged, approved_text as approved_text,
)


_LINE_FAULTS = (ValueError, OSError, staff.StaffRefused)
type LineFault = Callable[[int, Exception], ButtonResult]

# The last error of each place, by request.
_printed: dict[str, dict[str, str]] = {}


def print_error(request: str, place: str, error: Exception) -> None:
    """Print an error of a press. A repeat prints it again only when it changes."""
    # A failed write can name a new temporary file each time, so its error number identifies it.
    fault = f"{type(error).__name__} {error.errno}" if isinstance(error, OSError) and error.errno else repr(error)
    printed = _printed.setdefault(request, {})
    if printed.get(place) != fault:
        printed[place] = fault
        print(f"review-links {place}: {error!r}", file=sys.stderr)


def _can_end_by_itself(error: BaseException) -> bool:
    """Find a file, lock or time limit error. A refusal can name one as its cause."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, OSError):
            return True
        cause = cause.__cause__
    return False


def save_producer_notice(keeper: staff.StaffId, identity: str, lines: tuple[ProducerLine, ...],
                         request: str) -> list_records.PageFeedback | the_list.NoPageRequest:
    """Keep the first list of corrections for this request."""
    if list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.OLD:
        return the_list.NoPageRequest.ABSENT
    plan = list_records.load(keeper, identity)
    key = request + "-words"
    saved = the_list.feedback_requests(plan).get(key)
    if saved is not None:
        return saved
    if not lines:
        return the_list.NoPageRequest.ABSENT
    count = "1 line needs" if len(lines) == 1 else f"{len(lines)} lines need"
    words = [f"Plan item {plan.number}: {count} a change."]
    for line in lines:
        title = line.title.splitlines()[0] if line.title else ""
        words.append(f"- {title}: {line.reason}")
    words.append("Correct the plan or the item. If you change the plan, save it with plan_tool.py save.")
    message = "\n".join(words)
    # The mark gives the List timer each repeat. Set here, it adds no person and no note about an open choice.
    notice = list_records.PageFeedback(key, message, action="action-words", form_words=message, typed_words=True,
                                       recipient=plan.producer, origin=list_records.PageNoticeOrigin.STUDIO)
    return the_list.save_feedback(keeper, identity, notice)


def _maker(number: int, revision: str) -> str:
    return f"plan {number}, revision {revision}"


def _after_words(line: plan_sequence.PlanLine) -> str:
    return "\n".join(f"After item {entry}" if isinstance(entry, int) else f'After "{entry.title}"' for entry in line.after)


_STAYS_BLOCKED = ("The next step changed, so the item stays Blocked. "
                  "Remove Blocked from the item if it waits for nothing else.")


def _blocked_from_plan(plan: ListItem, item: ListItem) -> bool:
    return ItemMark.BLOCKED in item.marks and bool(item.log) and item.log[0].source.startswith(_maker(plan.number, ""))


def _first_words(item: ListItem) -> str:
    """Give the After words that the press put in the next step of a new item."""
    added = item.log[0].what
    return added.fields.get("next_step", "") if isinstance(added, FieldChange) else ""


def _keeps_first_wait(plan: ListItem, item: ListItem) -> bool:
    """Find an item that is Blocked for After words that a different next step replaced."""
    if not _blocked_from_plan(plan, item):
        return False
    words = _first_words(item)
    # A press that emptied the next step ended the first wait. A later mark has a different cause.
    ended = any(entry.source.startswith(_maker(plan.number, "")) and isinstance(entry.what, FieldChange)
                and entry.what.fields.get("next_step") == "" for entry in item.log[1:])
    return bool(words) and item.next_step != words and not ended


def _removed_links(plan: ListItem, item: ListItem, revision: str) -> set[int]:
    """Give the After links that a person removed after this revision acted. The revision does not write them again."""
    approved = next((entry.time for entry in plan.log
                     if isinstance(entry.what, PlanApproved) and entry.what.revision == revision), None)
    links: set[int] = set()
    removed: set[int] = set()
    acted = False
    for entry in item.log:
        acted = acted or entry.source == _maker(plan.number, revision) or approved is not None and entry.time > approved
        if isinstance(entry.what, FieldChange) and "blocked_by" in entry.what.fields:
            present = {link.number for link in entry.what.fields["blocked_by"]
                       if link.condition == list_records.AFTER_CONDITION}
            if acted:
                removed |= links - present
            links = present
    return removed


def _make(keeper: staff.StaffId, plan: ListItem, number: int, line: plan_sequence.PlanLine, source: str,
          members: staff.StaffSnapshot, problems: list[ProducerLine]) -> bool:
    identity = f"L{number}"
    exists = record_store.saved_path_exists(list_records.item_store(keeper).path(identity))
    if exists:
        item = list_records.load(keeper, identity)
        if not item.log or item.log[0].source != source:
            parent = the_list.add_to_plan(keeper, identity, plan.number, source=source)
            if parent != plan.number:
                problems.append(ProducerLine(line.title, f"Item {number} is part of Plan {parent} and stays there."))
            return False

    owner: list_records.ItemOwner = UnassignedOwner.NOT_RECORDED
    if line.owner is not None:
        member = members.resolve_member_reference(line.owner)
        if isinstance(member, staff.StaffRow):
            owner = member.id
        else:
            problems.append(ProducerLine(line.title, f'Owner "{line.owner}" is {member.value}.'))
    if not exists:
        kind = the_list.approved_type(line.title)
        if kind not in list_workflows.QUEUE_BUTTON_TYPES:
            kind = ItemType.ENHANCEMENT
        changes: the_list.ItemChanges = {"state": ItemState.QUEUED, "part_of": plan.number,
                                         "producer": plan.producer, "item_type": kind}
        if line.after:
            # The owner cannot start the item before the press writes its links.
            changes.update(the_list.wait_for_words(_after_words(line)))
        _ = the_list.add(keeper, line.title, owner=owner, source=source, number=the_list.ReservedNumber(number), changes=changes)
    return True


def _links(line: plan_sequence.PlanLine, titles: dict[str, list[int]],
           problems: list[ProducerLine]) -> tuple[int, ...]:
    """Give the After numbers, or none when a title has no item."""
    numbers: list[int] = []
    for entry in line.after:
        if isinstance(entry, int):
            numbers.append(entry)
        elif len(matches := titles.get(entry.title, [])) == 1:
            numbers.append(matches[0])
        elif entry.title in titles and not matches:
            problems.append(ProducerLine(line.title, f'After names "{entry.title}", which has no item number.'))
    return tuple(numbers) if len(numbers) == len(line.after) else ()


def _ready(keeper: staff.StaffId, item: ListItem) -> bool:
    """Apply the readiness rule of the owner's queue to the item and the items before it."""
    records = {item.number: item}
    work = work_read.prepare(records.values())
    read = {item.number}
    store = list_records.item_store(keeper)
    while pending := {link for number in read for link in work.after.get(number, ())} - read:
        read |= pending
        records = the_list.wait_befores(keeper, pending) | records
        for number in pending - records.keys():
            if record_store.saved_path_exists(store.path(f"L{number}")):
                # An item that exists but does not load is a fault, not a wait.
                _ = list_records.load(keeper, f"L{number}")
        work = work_read.prepare(records.values())
    return isinstance(readiness.readiness(item, work.states, work.after, item.not_before, the_list.now(), user_zone()),
                      readiness.Ready)


class _NotReady(ListError):
    def __init__(self, item: ListItem) -> None:
        super().__init__(item.id)
        self.item: ListItem = item


def _button(keeper: staff.StaffId, item: ListItem, made: bool, button: ApprovalButton, request: str,
            queues: dict[staff.StaffId, list[int]]) -> ButtonResult:
    # The retry form reads a 32-digit hexadecimal nonce before the notice suffix.
    nonce = hashlib.sha256(f"{request}-{item.id}".encode()).hexdigest()[:32]
    retry = (button == "Work on now" and item.state is ItemState.WORKING
             and isinstance(the_list.action_words_notice(item, nonce), list_records.PageFeedback))
    if not retry:
        if item.state is not ItemState.QUEUED:
            return Unchanged(item.state.value)
        if button == "Add to queue" and not made:
            return Unchanged(item.state.value)
        if isinstance(item.owner, UnassignedOwner):
            return Unchanged("No owner")
        if button == "Add to queue" or not _ready(keeper, item):
            queues.setdefault(item.owner, []).append(item.number)
            return Moved()

    def check(current: ListItem) -> None:
        if (current.state is not ItemState.QUEUED or isinstance(current.owner, UnassignedOwner)
                or not _ready(keeper, current)):
            raise _NotReady(current)

    try:
        started = the_list.work_on_now(keeper, item.id, nonce, check=check)
    except _NotReady as error:
        current = error.item
        if current.state is not ItemState.QUEUED:
            return Unchanged(current.state.value)
        if isinstance(current.owner, UnassignedOwner):
            return Unchanged("No owner")
        queues.setdefault(current.owner, []).append(current.number)
        return Moved()
    except _LINE_FAULTS as error:
        if _can_end_by_itself(error):
            raise
        # The start is saved before the item leaves the queue. A fault in the queue does not undo the start.
        notice = the_list.action_words_notice(list_records.load(keeper, item.id), nonce)
        if isinstance(notice, list_records.PageFeedback):
            print_error(request, f"Plan start of item {item.number}", error)
            return Started(notice.request)
        raise
    notice = the_list.action_words_notice(started, nonce)
    if isinstance(notice, list_records.PageFeedback):
        return Started(notice.request)
    return Unchanged(started.state.value)


def _place(keeper: staff.StaffId, owner: staff.StaffId, numbers: list[int], button: ApprovalButton,
           results: dict[int, ButtonResult], order_in_plan: tuple[int, ...],
           queues: dict[staff.StaffId, list[int]], redirected: set[int], fault: LineFault) -> list[int]:
    identities: list[str] = []
    arrivals = redirected.intersection(numbers)
    arrived: set[str] = set()
    redirected.difference_update(numbers)
    try:
        with queue_order.locked(owner):
            for number in numbers:
                try:
                    item = list_records.load(keeper, f"L{number}")
                except _LINE_FAULTS as error:
                    results[number] = fault(number, error)
                    continue
                if item.state is not ItemState.QUEUED:
                    results[number] = Unchanged(item.state.value)
                elif isinstance(item.owner, UnassignedOwner):
                    results[number] = Unchanged("No owner")
                elif item.owner != owner:
                    # Release this queue before taking the lock for the current owner.
                    queues.setdefault(item.owner, []).append(number)
                    redirected.add(number)
                else:
                    identities.append(item.id)
                    if number in arrivals:
                        arrived.add(item.id)
            if not identities:
                return [number for number in numbers if number not in redirected]
            # The owner change put an arrived item last. Place it again in Plan order.
            order = tuple(entry for entry in queue_order.read(owner) if entry not in arrived)
            if button == "Work on now":
                # Keep each saved item in place. Insert new items after the nearest earlier item in this queue.
                moving = set(identities)
                placed = set(order) - moving
                top: list[str] = []
                following: dict[str, list[str]] = {}
                group = top
                for number in order_in_plan:
                    identity = f"L{number}"
                    if identity in moving:
                        group.append(identity)
                    elif identity in placed and isinstance(results.get(number), Moved):
                        group = []
                        following[identity] = group
                if following:
                    entries = top.copy()
                    for identity in order:
                        if identity in placed:
                            entries.append(identity)
                            entries.extend(following.get(identity, ()))
                    changed = tuple(entries)
                else:
                    changed = queue_order.on_top(order, tuple(top))
            else:
                placed = set(order)
                changed = order
                missing: list[str] = []
                for number in order_in_plan:
                    identity = f"L{number}"
                    if identity not in placed:
                        if identity in identities:
                            missing.append(identity)
                        continue
                    if not isinstance(results.get(number), Moved):
                        continue
                    for earlier in missing:
                        changed = queue_order.before(changed, earlier, identity)
                    missing.clear()
                changed = (*changed, *missing)
            if changed != order:
                queue_order.write(owner, changed)
    except _LINE_FAULTS as error:
        for number in numbers:
            if number not in redirected and isinstance(results[number], Moved):
                results[number] = fault(number, error)
    return [number for number in numbers if number not in redirected]


def _start_notice_waits(keeper: staff.StaffId, line: LineResult) -> bool:
    if not isinstance(line.result, Started):
        return False
    try:
        notice = the_list.feedback_requests(list_records.load(keeper, f"L{line.number}")).get(line.result.notice)
    except (ValueError, OSError):
        # The delivery reads the item again.
        return True
    return notice is not None and notice.state == "pending"


def approve(keeper: staff.StaffId, identity: str, text: str, button: ApprovalButton, request: str) -> PlanApprovalResult:
    """Apply the button to a Plan revision. The caller holds List admission."""
    document = plan_sequence.read(text)
    revision = document.revision
    plan = list_records.load(keeper, identity)
    problems = [ProducerLine(line.text, line.reason) for line in document.unread_lines]
    problems.extend(ProducerLine(problem.title, problem.reason) for problem in plan_sequence.order_problems(document))
    lines: dict[int, plan_sequence.PlanLine] = {}
    repeated: set[int] = set()
    titles: dict[str, list[int]] = {}
    for line in document.lines:
        numbers = titles.setdefault(line.title, [])
        if line.number is None:
            problems.append(ProducerLine(line.title, "No item number."))
        else:
            numbers.append(line.number)
            if line.number not in lines:
                lines[line.number] = line
            elif line.number in repeated:
                problems.append(ProducerLine(line.title, f"More than one line has item {line.number}."))
            else:
                # order_problems already reports the first repeat.
                repeated.add(line.number)

    if list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.OLD:
        unchanged = tuple(LineResult(n, line.title, False, Unchanged("The new model is off.")) for n, line in lines.items())
        return PlanApprovalResult(revision, unchanged, tuple(problems), False)

    for number, line in lines.items():
        # A Plan ends after its items, so an item that waits for its own Plan never starts.
        after = tuple(entry for entry in line.after if entry != plan.number and (isinstance(entry, int) or
                      set(titles.get(entry.title, [plan.number] if entry.title == plan.title else [])) != {plan.number}))
        if after != line.after:
            problems.append(ProducerLine(line.title, f"After names item {plan.number}, which is this Plan. "
                                                     + "The item does not wait for it."))
            lines[number] = replace(line, after=after)

    target = plan_press.path(keeper, identity)
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(target.with_suffix(".lock")):
        previous = plan_press.read(keeper, identity)
        replaced: tuple[str, ...] = ()
        earlier: tuple[LineResult, ...] = ()
        if not isinstance(previous, plan_press.NoPress):
            if request in previous.replaced:
                return PlanApprovalResult(revision, (), (), True)
            if previous.request == request:
                if isinstance(previous, plan_press.CompletePress):
                    return PlanApprovalResult(previous.revision, previous.lines, previous.for_producer, True,
                                              previous.earlier)
                return _apply(keeper, plan, previous, lines, titles, problems)
            replaced = (*previous.replaced, previous.request)
            _ = _printed.pop(previous.request, None)
            earlier = tuple(row for row in (*previous.earlier, *previous.lines) if _start_notice_waits(keeper, row))
        atomic_file.write_text_atomic(approved_text(keeper, revision), text)
        press = plan_press.OpenPress(request, button, revision, (), replaced, tuple(problems), earlier=earlier)
        plan_press.write(keeper, identity, press)
        return _apply(keeper, plan, press, lines, titles, problems)


def _apply(keeper: staff.StaffId, plan: ListItem, press: plan_press.OpenPress,
           lines: dict[int, plan_sequence.PlanLine], titles: dict[str, list[int]],
           problems: list[ProducerLine]) -> PlanApprovalResult:
    revision, request, button = press.revision, press.request, press.button
    saved = {line.number: line for line in press.lines}
    source = _maker(plan.number, revision)
    members = staff.snapshot()
    made = {line.number for line in press.lines if line.made}
    results = {line.number: line.result for line in press.lines}

    def fault(number: int, error: Exception) -> ButtonResult:
        print_error(request, f"Plan item {plan.number}, item {number}", error)
        if _can_end_by_itself(error):
            return Failed(str(error))
        words = "Did not start." if button == "Work on now" else "Not added to the queue."
        problems.append(ProducerLine(lines[number].title, f"{words} {' '.join(str(error).split())}"))
        return Refused()

    for number, line in lines.items():
        if number in saved:
            continue
        try:
            if _make(keeper, plan, number, line, source, members, problems):
                made.add(number)
        except _LINE_FAULTS as error:
            results[number] = fault(number, error)

    for number, line in lines.items():
        befores = _links(line, titles, problems)
        if number in results:
            continue
        try:
            item = list_records.load(keeper, f"L{number}")
            if item.state not in the_list.UNSTARTED_STATES:
                continue
            if len(befores) != len(line.after):
                # The producer already has a line for the title. A new item keeps its place and stays Blocked.
                if not _blocked_from_plan(plan, item):
                    results[number] = Refused()
                continue
            # An earlier press can leave a link open too. A new item stays Blocked until this write.
            hold = _first_words(item) if _blocked_from_plan(plan, item) else ""
            missing = set(befores) - set(the_list.after_numbers(item)) - _removed_links(plan, item, revision)
            if hold or missing:
                item = the_list.wait_after(keeper, item.id, tuple(before for before in befores if before in missing), "",
                                           source=source, hold=hold, unstarted_only=True)
            if _keeps_first_wait(plan, item):
                problems.append(ProducerLine(line.title, _STAYS_BLOCKED))
        except _LINE_FAULTS as error:
            # The next repeat can still make the item that the link needs.
            waits = any(isinstance(results.get(before), Failed) for before in befores)
            results[number] = Failed(str(error)) if waits else fault(number, error)

    def for_producer() -> tuple[ProducerLine, ...]:
        # A repeat finds some of the saved problems again.
        return (*problems, *(issue for issue in press.for_producer if issue not in problems))

    def checkpoint(numbers: list[int]) -> None:
        for number in numbers:
            if not isinstance(results[number], Failed):
                saved[number] = LineResult(number, lines[number].title, number in made, results[number])
        plan_press.write(keeper, plan.id, replace(press, for_producer=for_producer(),
                                                  lines=tuple(saved[n] for n in lines if n in saved)))

    queues: dict[staff.StaffId, list[int]] = {}
    redirected: set[int] = set()
    for number in lines:
        if number in results:
            if number not in saved and isinstance(results[number], Refused):
                checkpoint([number])
            continue
        try:
            item = list_records.load(keeper, f"L{number}")
            results[number] = _button(keeper, item, number in made, button, request, queues)
        except _LINE_FAULTS as error:
            results[number] = fault(number, error)
        if isinstance(results[number], (Started, Unchanged, Refused)):
            checkpoint([number])
    while queues:
        owner = next(iter(queues))
        numbers = queues.pop(owner)
        settled = _place(keeper, owner, numbers, button, results, tuple(lines), queues, redirected, fault)
        if settled:
            checkpoint(settled)

    entries = tuple(LineResult(n, line.title, n in made, results[n]) for n, line in lines.items())
    result = PlanApprovalResult(revision, entries, for_producer(), len(saved) == len(lines), press.earlier)
    if result.approved:
        try:
            _ = the_list.record_plan_approval(keeper, plan.id, PlanApproved(revision, button))
            plan_results.finish(keeper, plan.id, replace(press, for_producer=result.for_producer, lines=entries), result, members,
                                plan.producer)
        except (OSError, ValueError) as error:
            print_error(request, f"Plan item {plan.number}", error)
            return replace(result, approved=False)
        _ = _printed.pop(request, None)
    return result

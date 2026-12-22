# sneezy: the work read and the cutover

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 23A, 23B, 27A, 27B, 29 and 31 of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`

## Source

2026-12-22 17:03 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-sneezy.md and do its steps in order.

## Delegation Context

- **Project:** the List in the Claude commands repository. This unit makes the work read, the owner move tool and the cutover tool.
- **Project started:** 2026-12-22T10:17:35.623+00:00
- **Stack:** Python 3.13, `unittest`, `basedpyright` with zero errors and zero warnings.
- **Layout:** `scripts/production/` (records, List operations, model modules), `scripts/review_links/` (pages), `scripts/list_stop/`, `scripts/list_copy/`, `config/`, `docs/as-built/`.
- **Key files:**
  - `scripts/production/list_records.py` — `ListItem`, `ListSummary`, `ItemState`, `ItemMark`, `ItemType`, `item_type`, `is_question_type`, `shown_step`, the design types and `NotBeforePassed`.
  - `scripts/production/readiness.py` — `readiness(...) -> Ready | NotReady`, the reason types and `HOLDING_MARKS`. No phase copies its rules.
  - `scripts/production/plan_state.py` — `counted(plan, items) -> PlanCount`.
  - `scripts/production/the_list.py` — `owner_queue`, `start_item`, `after_links`, `after_numbers`, `_start_followers`, `follow_start`, `follow_scheduled`, `_scheduled_check`, `fire_scheduled`, `_fire_scheduled_item`, `_send_assignment_notice`.
  - `scripts/production/queue_order.py` — the order of the queue of each owner, and its lock.
  - `scripts/production/list_settings.py` — `read_model(folder)` gives `Model.OLD` or `Model.NEW`; `write_model`.
  - `scripts/list_stop/list_stop.py` — `list_stop(name)`, `back_up`, `start_change`, `start_check`, `switch`, `recover`, `release`.
- **Test lanes:** none. Each Python test is beside its source, as `test_<module>.py`.
- **Focused test:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite>/<file>.py`. Run one test at a time.
- **Type check:** `basedpyright <changed Python files>`. The footer reads `0 errors, 0 warnings, 0 notes`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`. Commit the candidate and merge main first.
- **Invariants:**
  - The model switch stays off on the real List until Phase 9. With the switch off, no phase changes a record, a page or a send. Source: plan version 7, section 5, Stage 4.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A new thing that nate sees gets one dark desktop picture before its code. The path goes to workqueue. Source: `unit-rules.md`.
  - A new record field or log form needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
  - `unit_queue.py`, `unit_queue_map.py` and `unit_queue_list.py` belong to sleepy. This plan calls them. Source: `split.md`, section 4.
  - Lock order: the unit queue file, the List admission, one record. Source: `docs/as-built/list-stop.md`.
- **Source plan:** "plan version 7" is `/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md`. The phases that name one of its tables use the table as the Spec.
- **Fresh facts:** Phases 2 to 9 use code of other units that is not on main. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts and copies the named tables into the Work Order.

## Phases

### Phase 1 — The calculation of the work read (step 23A)  · status: done

#### As-built

`work_read` gives each open item of one owner one `WorkRow`: the case, the action of the owner, the place in the queue, the reasons and the present step. It is pure: it reads no file and no clock, takes no lock and sets no mark. No page and no command uses it.

```python
def work_read(owner: staff.StaffId, items: Iterable[ListItem], *, order: tuple[str, ...],
              now: datetime, zone: tzinfo, style_items: frozenset[int] = frozenset(),
              ) -> tuple[WorkRow, ...]
```

- `WorkRow` has `item`, `state`, `case`, `action`, `place: int | NoPlace`, `reasons` and `step`. `state` is the counted state for a Plan.
- A Question, an Answered item, and a Delivered or Closed item give no row.
- The top ready item has TAKE. Each ready Task with an After link also has TAKE, at each place (nate, Dec 5).
- A held or not ready item keeps its place. A Plan has no place and is never a take.
- A mark of `HOLDING_MARKS` comes before style work and each other action. "New answer" does not hold an item.
- The rows are in this order: Working, Queued by place, Scheduled, New.

The section "Work read" of `docs/as-built/the-list.md` gives the full behavior.

**Files:**
- `scripts/production/work_read.py` — the calculation and its types
- `scripts/production/test_work_read.py` — its tests, with items in memory
- `docs/as-built/the-list.md` — the section "Work read"
- `docs/as-built/staff-accessors.md` — the row of `work_read.py`

**Binds later work:** `items` must hold the whole List, also the items of other owners and the Closed ones. The Plan counts and the After links need them. `order` is `queue_order.read(owner)`.

**Gotchas:** an After link to a Plan must use the counted state, because the stored state of a Plan can be old. Each new module that imports `staff` needs a row in `docs/as-built/staff-accessors.md`, also for a type only.

**Ruled out:** a public approval test in `plan_state.py`: `plan_state.counted` already gives the stored state for a Plan with no approval.

### Phase 2 — The plan of changes of the cutover (step 29, calculation)  · status: todo

**Depends on:** none. Outside this plan: the first step of each workflow (step 21B of happy) on main.

#### Work Order

**Goal:** one pure function gives the changes of the cutover, and one gives the faults of a result. No command uses them.

**Spec:**
Make `scripts/production/cutover_plan.py`. It reads no file, takes no lock and reads no clock. It imports `follow_scheduled` and `AFTER_CONDITION` from `the_list.py`, and `first_step` and `record` from `step_events.py`.

```python
class ChangeReason(Enum):
    FIRST_STEP, AFTER_RUN, LINK_MARK

@dataclass(frozen=True)
class PlannedChange:
    before: ListItem
    after: ListItem
    reasons: tuple[ChangeReason, ...]   # in the order of ChangeReason

class FaultKind(Enum):
    CHANGE_NOT_MADE, UNPLANNED_CHANGE, RECORD_LOST, RECORD_ADDED, OWNER_CHANGED, RUN_KEPT, STEP_MISSING

@dataclass(frozen=True)
class Fault:
    number: int
    kind: FaultKind

def plan_changes(items: Iterable[ListItem], moment: datetime) -> tuple[PlannedChange, ...]
def faults(before: Iterable[ListItem], changes: Iterable[PlannedChange], after: Iterable[ListItem]) -> tuple[Fault, ...]
```

The row LINK_MARK depends on the answer of nate about the Blocked mark (see Phase 5, point 5). It is one function, `_blocked_by_links_only`. On a no, this row goes.

1. `plan_changes` gives one change for each record that a row matches, in the order of the item number. It gives nothing for each other record. Each row that matches applies.

   | Record in the stop | Change | Reason |
   | --- | --- | --- |
   | A Working item, `first_step` gives a step, and `shown_step` gives none | A `StepStarted` with that step, in the present Working count of the item | FIRST_STEP |
   | `follow_scheduled` gives a run, and the item is not a Task | Queued, `not_before` equal to the run time, and no schedule | AFTER_RUN |
   | A Queued item with a Blocked mark that came from After links only (rule 2) | The Blocked mark goes. The links stay. | LINK_MARK |

2. The mark came from After links only when both facts are true. First, `blocked_by` is not empty and each condition is `AFTER_CONDITION`. Second, no words came with the present mark. The log stores all marks when one mark changes, so find the entry that added Blocked: the marks entry before it does not have Blocked, or there is none. If that entry or a later one is an "Updated" entry that holds Blocked and also `next_step`, it names other work in words, so the mark stays (workqueue, Dec 22). A Blocked mark with no link stays. If no entry holds the mark, the first fact decides.
3. Each change writes its log entry with `moment` and the source "the List cutover". The event ID of a step is `cutover-<item number>-<working count>`, so the function gives the same result each time.
4. A Working Question has no step and gets no change. `is_question_type` tells what a Question is. No change names an owner, a design field, another mark or the Unit value.
5. Use `step_events.first_step`. Do not make a second table of steps.
6. `faults` gives each difference from cutover step 5: a planned change that is not made; a record outside the plan that is different (two schedules are the same only when `schedule_fields` gives the same value, because equal times can have different zones); a record that is lost or added; an owner that is different; a non-Task item that keeps an After run; a Working item with a first step in its workflow and no shown step.
7. A second run on the changed records gives no change.

**Files:**
- `scripts/production/cutover_plan.py` — new module
- `scripts/production/test_cutover_plan.py` — each row, each type, a Working Question, a Task with an After run, each fault and a second run. For the mark: an After link alone, a mark set with words in the next step, a link with another condition, and a mark with no link

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/cutover_plan.py`
- `test` — opens as `impl`: `scripts/production/test_cutover_plan.py`

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `production/test_cutover_plan.py` passes, and the affected gate of the Delegation Context passes. A search finds no import of `cutover_plan` outside its test.

### Phase 3 — The work read in use (step 23A, connection)  · status: done

**Depends on:** Phase 1, and `1e875d5bb1` of happy (steps 18, 19, 20 and 21B), which this branch holds.

#### Work Order

**Goal:** with the model switch on, the queue read gives the work read with its reasons, an owner takes its work with one write, and the end of a wait starts only a Task.

**Spec:**
1. Make `scripts/production/owner_work.py`. It holds the read and the take. It calls `the_list.py`; `the_list.py` imports it only inside the command functions.
   - `read(owner) -> tuple[WorkRow, ...]` reads the whole List with `list_records.scan_list_records` (as `the_list.py queue --owner` does today), the order file, the user zone and the clock. Then it calls `work_read.work_read`. It is the one place that makes this call. It passes no style items: sleepy changes that later.
   - `take(keeper, identity, owner, *, source) -> Taken | NotTaken` is the take: one write, Queued to Working. `Taken` holds the saved item. `NotTaken` holds the present `WorkRow`, or tells that the item is not in the work of this owner.
2. The take:
   - It reads the work before it takes the List write lock, because one read of the whole List takes seconds. It goes on only when the row has the action TAKE.
   - Under the lock it reads the item again. If the item is not the item of the read, it writes nothing and does the read again.
   - It uses the start path of `the_list.start_item`: the ETA, the first step, the Working count and the queue order file. Add one optional argument to `start_item` for the expected item. Do not copy the start.
   - The log names the owner role (`source`) and the time.
   - In each other case it writes nothing. So a second take, or one of two takers at the same time, finds a Working item and starts nothing. This is the rule of the take in plan version 7, section 2. It is a result and not an error.
3. The commands:
   - `the_list.py queue --owner <staff id> [--json]` stays the one command that reads a queue. With `Model.NEW` it gives the work read. The JSON keeps its present keys (`id`, `title`, `state`, `place`, `work_group`, `mark`, `top`) and gets `action` and `reasons`. `action` is the name of the `WorkAction` in lower case with hyphens. `reasons` is the list of the reason texts. The text form gets the same two facts as columns at the end.
   - `the_list.py take <item>` takes for the caller. It prints `L<n> Working`, or `not taken: ` with the state, the action and the reasons. Both exit with 0.
   - The org chart keeps `owner_queue` and `queue_json` as they are. Phase 5 connects the pages.
4. The end of a wait, with `Model.NEW`. Put the rule in the new pure module `scripts/production/followers.py`. The direct path, a removed link and the job of Phase 4 use it.
   - `wait_end(item, befores) -> datetime | NoWaitEnd` gives the moment when the last After link of the item ended, if the item waited at that moment and no one handled that end. `befores` holds the items of the links. The four conditions are:
     1. The item has links. Each link of a Task counts, with any condition. An item of another type has only After links. Each item before is done (`the_list.before_done`). The end is the latest "done" moment of these items.
     2. The "done" moment of an item is the start of its present unbroken time in Delivered or Closed, from the state changes in its log. So a Close after Delivered makes no new end. If the log has no such change, use the `closed` time.
     3. The item waited: it was in its wait before the end. The last change of its links, and the last change of its state to Queued, are not later than the end. A Working item waited only if it has the mark of its link (point 5).
     4. No `PageFeedback` with the action `follower-start` in the log of the item has a time at or after the end.
   - The result of an end, by the type and the state of the follower:
     - A Task in Queued starts at once, or becomes Scheduled when it has a start delay. This is as today.
     - Each other Queued item stays Queued.
     - A Working item that waited becomes Queued and goes to the end of the queue of its owner.
     - A New item stays New: it waits for the button of nate. It gets no message.
   - A start delay on an item that is not a Task becomes `not_before`: the moment of the change plus the delay. The start delay becomes 0.
   - The owner gets the "ready" message one time for each end. Use the saved notice of today: `PageFeedback` with the action `follower-start`, saved in the same write as the result, then sent by `deliver_start_notice`. For a Queued item that changes in no other way, the write adds only this notice. The words are those of today. The last sentence is "The item is Queued." and, with a `not_before` in the future, "It can start at <time with zone>."
   - A Queued item that still has a mark of `HOLDING_MARKS` after the change gets no message and no notice in its log. A Task that starts always gets its message. The end stays not handled, so the job of Phase 4 sends the message when the mark goes. An item with no owner has the same result.
   - A repeat of a close, or of the delivery of a Task, uses the same rule, so it handles an end that a stop lost and sends no second message. A second delivery of another type is refused, as today. The job of Phase 4 handles that end.
5. The mark of a wait is one function in `followers.py`: `wait_marks(marks, *, waits: bool) -> frozenset[ItemMark]`. Each place that today adds or removes `Blocked` because of a link calls it: `_wait_after`, `follow_start`, `_settle_task` and the end of a wait. It keeps the rule of today: a link adds Blocked, and the end of the wait removes it. A waiting Task gets no Blocked mark with `Model.NEW`, as today. nate decides on picture 58b70436ccc2 if a link sets no mark. Phase 5 holds that proposal. No other code of this phase knows the rule.
6. A removed After link follows the same rule (`_drop_after`): when the item waited and no open link is left, the result of point 4 is in the same write as the removal. When the last After link goes, the start delay becomes 0 first, as today. When the item is held at the removal, no message goes later: the queue read shows the item as ready.
7. "Work on now" starts the item at once, also when it is not ready. `start_item` removes the Paused mark today. With `Model.NEW` it also removes the mark of the wait with `wait_marks`, so that the started item is not held. A later end of that link does not move the Working item.
8. Move `AFTER_CONDITION` from `the_list.py` to `list_records.py`. `the_list.py`, `work_read.py` and `followers.py` use that one name. The copy of the text "Delivered" and its comment in `work_read.py` go.
9. `NotBefore.text` in `readiness.py` gives the zone after the time, for example "Not before Dec 23 09:00 +07".
10. With `Model.OLD`, each read, page, start, message and JSON text is as before.

**Files:**
- `scripts/production/owner_work.py` — new module: the read and the take
- `scripts/production/followers.py` — new module: the end of a wait, its result and the mark rule
- `scripts/production/the_list.py` — the two commands, `start_item`, `_start_followers`, `_drop_after`, `_wait_after` and the saved notice
- `scripts/production/list_records.py` — `AFTER_CONDITION`
- `scripts/production/work_read.py` — the import of `AFTER_CONDITION`
- `scripts/production/readiness.py` — the zone in the text
- `docs/as-built/the-list.md` — the take, the commands and the end of a wait
- `docs/as-built/staff-accessors.md` — one row for each new module that imports `staff`
- `scripts/production/test_owner_work.py` — new: the read, the take and the two commands
- `scripts/production/test_followers.py` — new: the end of a wait, in memory and with saved records
- `scripts/production/test_list_workflows.py`, `scripts/production/test_readiness.py`, `scripts/production/test_the_list.py` — the changed expectations
- `scripts/production/test_work_read.py` — the zone in one text
- `scripts/review_links/list_page.py` — the page log does not show a sent start message

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — the production modules and the two documents; hub: `scripts/production/the_list.py`
- `test` — opens as `impl`: the five test modules, from the Spec

**State:** List records and queue order files. No new record field and no new log form.

**Constraints from prior phases:** Phase 1 gives `WorkRow`, `WorkCase` and `WorkAction`. A role never calculates readiness, place or reason itself. Give the calculation the whole List: it counts the state of each Plan from its member items, and After links use that counted state. A test under `Model.NEW` that expects the start of a follower that is not a Task must change to the result of point 4. A test under `Model.OLD` must not change.

**Acceptance gate:** the five test modules pass, and the affected gate of the Delegation Context passes. The tests prove: the action and the reasons in the JSON; two takers of one item make one start; an item that changes between the read and the lock is read again; a delivered item starts only a Task; one end sends one message, also after a repeat; a stop after the save and before the send loses no message; a held follower gets no message; a removed link; a start delay; a New follower; "Work on now" on a waiting item; and the queue JSON of `Model.OLD` with no change.

### Phase 4 — The "not before" wake (step 23B)  · status: todo

**Depends on:** Phase 3

#### Work Order

**Goal:** when the "not before" time T of a Queued item passes, the scheduled job sends its owner the "ready" message one time. The job also handles an end of a wait that a stop lost.

**Spec:**
1. `_scheduled_check` also gives T for a Queued item that has an owner, a `not_before` T and no `NotBeforePassed(T)` in its log. The header field `scheduled_check` keeps its form, so the scan reads no more files than today. Only the new model writes `not_before`, so this input has no effect with `Model.OLD`.
2. An item whose T passes while it has no owner gets no message and no entry. When an owner is given, the check becomes due.
3. The job sends "Item N can start" with `_send_assignment_notice` and the once key `not-before:N:T`. The send runs outside the List write lock. The answer "skipped" counts as sent. The message goes also when a mark or an After link still holds the item (case 2 of the table).
4. After the send, the job writes `NotBeforePassed(T)` in the log, under the List write lock. It first reads the item again: if T changed, it writes no entry.
5. A failed send writes no entry, so the next turn sends again. One failed item stops no other item. The sends use the time budget that the scheduled sends have today.
6. The item stays Queued. The wake takes no work and changes no mark.
7. `the_list.py update <item> --not-before <time|none>` sets, moves or removes the time. `none` stores a time equal to the moment of the removal. The value needs a zone, as the other times of this command do.
8. The cases, from plan version 7, section 2:

   | # | Case | Result |
   | --- | --- | --- |
   | 1 | T passes; the item is Queued and has an owner | The "ready" message, then the entry. |
   | 2 | T passes; an After link or a mark still holds the Queued item | The same as case 1. The end of the other wait sends its own message. |
   | 3 | T passes; the Queued item has no owner | No message and no entry. When an owner is given, the next turn does case 1. |
   | 4 | The item leaves Queued before T | Nothing. If it comes back to Queued after T, case 1. |
   | 5 | T moves to T2 | An entry for T does not count for T2. Case 1 at T2. |
   | 6 | The time is removed | Case 1 at the next turn. |
   | 7 | The owner changes before T | At T, the new owner gets the message. |
   | 8 | The job does not run at T | The next turn does case 1. |
   | 9 | The cutover makes the item Queued with a T that is past | The first turn does case 1. |
   | 10 | A sealed copy | The message goes to the outbox. |

9. The job repairs an end of a wait that a stop lost (gap A of `/home/natepiano/rust/hanadocs/showrunners/workqueue/lost-owner-messages.md`). Today `_change` saves the done item, and then `_start_followers` runs. The two closes of a Question have the same gap. If the process stops between the two, nothing starts the followers.
   - With `Model.NEW`, each turn finds each item that can wait (`followers.py`: a Task with any link, another type with only After links, no Question), and calls the operation of Phase 3, point 4 for it. That operation decides if there is an end to handle, so there is one rule. A held item that lost its mark gets its message here.
   - Find the candidates from the headers that the scan reads (`state`, `blocked_by`). Read no second file for an item with no link, or with an item before that is not done. When the time limit cuts the scan, the next turn does the repair.
   - An end before the switch to the new model gets no message and starts nothing. `list_settings.write_model` stores the moment of the change to `Model.NEW` as `since` in `.model.json`, beside `model`. The repair handles only an end after `since`. With no `since` it handles nothing. The direct path does not use `since`.
10. An item before that is a Plan is done when its counted state is Delivered or Closed (`plan_state.counted`). Its "done" moment is the latest one of its member items. No single save tells that a Plan is done, so the job handles this end at its next turn.

**Files:**
- `scripts/production/not_before.py` — new module: the due time, the once key and the words
- `scripts/production/test_not_before.py` — new: the ten cases, a failed send, a repeated key, and a time that changes during the send
- `scripts/production/followers.py`, `scripts/production/test_followers.py` — the Plan as an item before, and the repair of a lost end
- `scripts/production/the_list.py` — the check, the job, the update option and the call of the repair
- `scripts/production/list_settings.py` — `since`; its test is in `test_followers.py`
- `docs/as-built/the-list.md` — the wake and the repair

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — the production modules and the document
- `test` — opens as `impl`: the two test modules

**State:** the log of List records, `since` in `.model.json`, and one sent message for each T and each end of a wait.

**Constraints from prior phases:** Phase 3 writes `not_before` for a start delay and holds the rule for the end of a wait in `followers.py`. The owner takes the item only with `owner_work.take`.

**Acceptance gate:** the two test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy with an idle scripted role, the message is in the outbox one time, the item stays Queued, and the role takes it at its read. A test stops the process between the close of an item and its followers, for a normal close and for each of the two closes of a Question. The next turn starts the Task one time and sends the "ready" message one time. A second turn does nothing. An end before `since` gives no message.

### Phase 5 — The work read on the pages (step 23A, pages)  · status: todo

**Depends on:** Phase 3. Outside this plan: step 22B of happy (the page of a Plan) on main.

**Pending decision: two pictures wait for nate.** Picture `13156b99ff33` is the column Rank. Picture `58b70436ccc2` is the Blocked mark of an item that waits only for other items. Write no page code of these looks before his answer. workqueue sends the answer.

#### Work Order

**Goal:** the List page and the org chart show the rank and the reason of the work read, and the mark rule follows the answer of nate.

**Spec:**
1. The List page gets the column "Rank" after Owner (nate, Dec 22: "should be its own sortable column"). The proposed look is `/session/sneezy/workqueue-sneezy-phase-3/rank/after.png`, picture `13156b99ff33`.
   - The value is `WorkRow.place`: one number, from 1, in the queue of one owner. Only a Queued item has it. It keeps it with a Paused or Blocked mark, and while it waits for another item. Each other item has an empty cell.
   - The column sorts with the sort control of the other columns. Equal ranks are in the order of the owner names. Items with no rank come last in both directions.
   - Small text under the state gives "Ready" or the reason. It replaces the line "Waits for items".
   - Write no page code of this look before nate approves the picture. Merge the change of happy to the same table first (workqueue, Dec 22).

   Each owner can have an item of rank 1. Rank 1 is not always the next start: the owner takes the first ready item. Each time on the page has its zone; `NotBefore.text` gives it. The page calculates from `ListSummary`: add the design value and `not_before` to it, and let the calculation accept summaries. The page reads no item log.
2. The org chart uses the work read in place of `owner_queue`. When no caller of `owner_queue` and `queue_json` is left for the new model, the two old functions stay only for `Model.OLD`.
3. `ListSummary` gets `part_of`, the design value, `not_before` and the shown step. `work_read` accepts summaries. `owner_work.read` then reads the saved List projection and not each record: a full read takes about 7 seconds of processor time today.
4. With `Model.OLD`, each page is as before.
5. **Proposal, not settled:** an After link alone sets no Blocked mark. The three rules depend on a yes. The change is in `followers.wait_marks` and in condition 3 of `followers.wait_end`.

   A Blocked mark on a Queued item then means that the item also waits for work that has no item (workqueue, Dec 22). The words are in its next step. So when the last After link of a Queued item ends:
   - A Blocked mark stays. The item is not ready, and no "ready" message goes. The owner removes the mark when the other work is done.
   - The same is true for a Task: with this mark it does not start.
   - A Working item that got the mark from its link loses the mark and becomes Queued.

   On a no, the rule of Phase 3 stays, and the row LINK_MARK of Phase 2 goes.

**Files:**
- `scripts/production/work_read.py`, `scripts/production/test_work_read.py` — summaries
- `scripts/production/list_records.py`, `scripts/production/the_list.py` — the facts of `ListSummary` and the List projection
- `scripts/production/owner_work.py`, `scripts/production/test_owner_work.py` — the read from the projection
- `scripts/production/followers.py`, `scripts/production/test_followers.py` — the mark rule
- `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page.py` — the column Rank and the reason
- `scripts/review_links/org_chart.py` — the queue rows
- `docs/as-built/the-list.md` — the page

**Workers:** 2 writers — split by module. `test` opens as `impl` because the pages and the List operations are independent.
- `impl` — `scripts/production/` files and the document; hub: `scripts/production/work_read.py`
- `test` — opens as `impl`: `scripts/review_links/` files

**State:** the List projection cache.

**Constraints from prior phases:** Phase 3 gives `owner_work.read` and `followers.py`. No page calculates readiness, place or reason itself.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on: each row of both tables for a unit, a showrunner and a producer. The page shows the approved look. With the switch off, the page HTML and the queue JSON are the same as before.

### Phase 6 — The mapping of an owner move (step 27A)  · status: todo

**Depends on:** Phase 4, Phase 5. Outside this plan: 5B, 22B, 25 and 26B on main.

#### Work Order

**Goal:** a command writes the mapping file of one owner. It shows each old entry with its result, and it changes no List record and no old source.

**Spec:**
1. The command reads the old sources of the owner: the unit queue, the plan files, the "-next" files, the add-on lists, and the open items whose Unit value names this owner (`owner_report.py`).
2. Each entry has the mark of its owner, "keep" or "drop", with a reason for each drop (nate, decision 2). An entry with no mark is listed as "not reviewed".
3. The class of each entry comes from the two tables of plan version 7, "The owner move": the queue entries of step 4 and the add-on entries of step 4. The first row that matches gives the result.
4. A plan becomes a Plan item, or a container is converted with the operation of step 22B. A style team gets one style item, and no item for a ticket.
5. The mapping stores enough of each source entry to find a changed or new entry in Phase 7.
6. Prove that each writer of a unit queue follows the work source: add, done, clear and the rename of the After links. Phase 3 of sleepy makes this read (`unit_queue_map.read`). A writer that does not follow it is a fault of `unit_queue.py`: send it to workqueue for sleepy.

**Files:**
- `scripts/production/owner_mapping.py` — new module and command
- `scripts/production/test_owner_mapping.py` — each class of both tables, a style team, and an entry with no mark
- `docs/as-built/the-list.md` — the mapping

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/owner_mapping.py`, the document
- `test` — opens as `impl`: `scripts/production/test_owner_mapping.py`

**State:** the mapping file, outside the List.

**Constraints from prior phases:** `owner_move.py` on main is an older tool with a different job. Do not change it and do not use its name.

**Acceptance gate:** `production/test_owner_mapping.py` passes, and the affected gate of the Delegation Context passes. On a sealed copy, the mapping of item 1103 and of one owner lists each source entry one time, and no store of the copy is different after the run.

### Phase 7 — The owner move and its recovery (step 27B)  · status: todo

**Depends on:** Phase 6

#### Work Order

**Goal:** the tool moves the work of one owner to the List in one List stop, with one way back before the release.

**Spec:**
1. Follow the six rows of the owner move table of plan version 7. The tool takes the lock of the unit queue file of the owner, then starts the List stop.
2. In the stop, the tool reads the old sources again. If a queue entry or an add-on entry is new or changed since the review, it writes nothing and releases.
3. It makes the items, the links, the marks and the Plan items. Then it writes the first queue map with `unit_queue_map.save(owner, rows)`. That file is the work source, so the setting and the map cannot disagree.
4. It changes no old source.
5. The report gives the result of each entry and each difference from the mapping. simone reads it and says "release" or "restore".
6. A restore gives back the old data. After a tool that died, `list_stop.py recover` acts by the state.
7. A late answer of a showrunner is recorded as the plan says. It makes no item and starts no work.

**Files:**
- `scripts/production/owner_transfer.py` — new module and command
- `scripts/production/test_owner_transfer.py` — a failure at each row, a changed entry, a second run, a late answer and a style team
- `scripts/list_stop/list_stop.py`, `scripts/list_stop/test_list_stop.py` — only if the stop needs a change
- `docs/as-built/the-list.md` — the move and its recovery

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/owner_transfer.py`, `scripts/list_stop/list_stop.py`, the document
- `test` — opens as `impl`: the two test files

**State:** List records, queue order files, the queue map, the List stop state and its backup.

**Constraints from prior phases:** Phase 6 gives the mapping and its classes. This phase does not calculate a class again; it applies the same function to the entries that it reads in the stop.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, with item 1103 and one owner: a failure at each row and then a recovery gives the old data; and each case of the table "Queue operations that wait during an owner move" ends as the table says after a release and after a restore.

### Phase 8 — The cutover tool (step 29)  · status: todo

**Depends on:** Phase 2, Phase 7. Outside this plan: 16, 17, 24, 25, 26B and 28B on main.

#### Work Order

**Goal:** one command runs the cutover on a sealed copy, measures each part and can restore at each state before the release.

**Spec:**
1. The command runs rows 2 to 7 of the table "The cutover, step by step" of plan version 7: stop, backup, change, check, switch, release. It uses `list_stop` for the stop, the backup, the restore and the state file. It makes no second backup form.
2. The change is `cutover_plan.plan_changes`. The tool writes the plan of changes to a file before it applies it. The report names each item that loses a Blocked mark (`LINK_MARK`), with its next step.
3. The check is `cutover_plan.faults` on the stopped source and the result. simone reads it and says "release" or "restore".
4. The switch is `list_settings.write_model(folder, Model.NEW)`. A restore puts the old value back.
5. The programs that run a long time restart on both machines after the switch, and again after a restore from that state. The tool prints the handover facts and the read checks of row 6.
6. If the main checkout of a machine moved from the revision of row 1, the tool restores.
7. The tool prints the time of each part, the total stop and the restore time. The Go request of step 30 needs these numbers.
8. The runbook gives each command of rows 1 to 8, who runs it, and its way back.

**Files:**
- `scripts/production/cutover.py` — new command
- `scripts/production/test_cutover.py` — a failure at each state, a restore after the switch, a tool that dies, and a machine that moved
- `docs/plans/workqueue-cutover-runbook.md` — the runbook

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/cutover.py`, the runbook
- `test` — opens as `impl`: `scripts/production/test_cutover.py`

**State:** List records, the model switch, the List stop state and its backup, and the programs that run a long time.

**Constraints from prior phases:** Phase 2 gives the changes and the faults. The switch goes on only in this command.

**Acceptance gate:** `production/test_cutover.py` passes, and the affected gate of the Delegation Context passes. Two runs one after the other on fresh sealed copies have no fault. Each Working Question is the same after each run. The times of each part are recorded.

### Phase 9 — The cutover (step 31)  · status: todo

**Depends on:** Phase 8. Outside this plan: the report of step 30.

#### Work Order

**Pending decision: the second approval of nate**

Actual problem:
The cutover changes the real List. It needs the second approval of nate after the report of step 30.

What exists now:
- The model switch is off.

What should change:
- workqueue tells this unit when the approval exists.

Recommendation:
Do not dispatch this phase before that message.

**Goal:** the real List runs the new model.

**Spec:**
1. Follow the runbook of Phase 8, rows 1 to 8. Change no code in this phase.
2. simone checks and says "release" or "restore". nate gets one line at the start and one line with the result.
3. After the release, a fault is repaired forward (nate, decision 6).

**Files:**
- `docs/as-built/the-list.md` — the model is on

**Workers:** 1 writer — the unit director runs the cutover; the worker changes only the document.
- `impl` — `docs/as-built/the-list.md`

**State:** the real List, the model switch, the List stop and its backup.

**Constraints from prior phases:** Phase 8 gives the command, the runbook and the measured times.

**Acceptance gate:** each check of rows 5 and 6 passes on the real List, simone says "release", and the daily follow-up runs.

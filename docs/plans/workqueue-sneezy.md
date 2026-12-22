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
  - The model switch stays off on the real List until Phase 8. With the switch off, no phase changes a record, a page or a send. Source: plan version 7, section 5, Stage 4.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A new thing that nate sees gets one dark desktop picture before its code. The path goes to workqueue. Source: `unit-rules.md`.
  - A new record field or log form needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
  - `unit_queue.py`, `unit_queue_map.py` and `unit_queue_list.py` belong to sleepy. This plan calls them. Source: `split.md`, section 4.
  - Lock order: the unit queue file, the List admission, one record. Source: `docs/as-built/list-stop.md`.
- **Source plan:** "plan version 7" is `/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md`. The phases that name one of its tables use the table as the Spec.
- **Fresh facts:** Phases 2 to 8 use code of other units that is not on main. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts and copies the named tables into the Work Order.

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

The row LINK_MARK depends on the answer of nate about the Blocked mark (see Phase 3, point 5). It is one function, `_blocked_by_links_only`. On a no, this row goes.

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

### Phase 3 — The work read in use (step 23A, connection)  · status: todo

**Depends on:** Phase 1. Outside this plan: step 18 (the design take) and step 22B of happy (the approval, the conversion and the page of a Plan) on main.

#### Work Order

**Goal:** with the model switch on, the queue read, the page and the agent tools use one work read, and an owner takes its work with one write.

**Spec:**
1. `the_list.work_read(owner) -> tuple[WorkRow, ...]` reads the List, the order file, the user zone and the clock, and calls the calculation. The agent tools of step 26B call it.
2. `the_list.take(keeper, identity, *, source)` is the take: one write under the List write lock, Queued to Working. It reads the item again under the lock and takes it only when the work read of that moment gives TAKE. The log names the owner role and the time. In each other case it writes nothing and gives the present `WorkRow`. So a second take finds a Working item and starts nothing. This is the rule of the take in plan version 7, section 2, not a new refusal.
3. The commands `the_list.py work [--owner <staff id>] [--json]` and `the_list.py take <item>` give these two operations to a role.
4. The design take is the operation of step 18. The work read only names it.
5. The old automatic start goes for each type except a Task. When the items before an item are Delivered or Closed, a Task starts at once. Each other item stays Queued or becomes Queued, its After wait ends, and its owner gets the "ready" message one time. A start delay on an item that is not a Task becomes `not_before`: the moment plus the delay. A Task keeps its Scheduled start. A removed link follows the same rule.
   **Proposal, not settled:** nate decides if an After link alone sets no Blocked mark (`/session/sneezy/workqueue-sneezy-phase-3/after-items/after.png`). The three rules below depend on a yes. Keep the mark rule in one function, so that it can go either way.

   A Blocked mark on a Queued item means that the item also waits for work that has no item (workqueue, Dec 22). The words are in its next step. So when the last After link of a Queued item ends:
   - A Blocked mark stays. The item is not ready, and no "ready" message goes. The owner removes the mark when the other work is done.
   - The same is true for a Task: with this mark it does not start.
   - A Working item that got the mark from its link loses the mark and becomes Queued.

   The "ready" message has a once key that names the item and this end of the wait: the item that ended last and the moment of its end. Phase 4 uses the same key to send a message that a stop lost.
6. "Work on now" starts the item at once, also when it is not ready. On a Paused item the pause goes and the owner starts (nate, decision 4). Use the action of step 18, and add only the part that it does not have.
7. `owner_queue`, `queue_json` and the org chart use the work read. The JSON keeps its present keys and gets `action` and `reasons`.
8. The List page gets the column "Rank" after Owner (nate, Dec 22: "should be its own sortable column"). The proposed look is `/session/sneezy/workqueue-sneezy-phase-3/rank/after.png`.
   - The value is `WorkRow.place`: one number, from 1, in the queue of one owner. Only a Queued item has it. It keeps it with a Paused or Blocked mark, and while it waits for another item. Each other item has an empty cell.
   - The column sorts with the sort control of the other columns. Equal ranks are in the order of the owner names. Items with no rank come last in both directions.
   - Small text under the state gives "Ready" or the reason. It replaces the line "Waits for items".
   - Write no page code of this look before nate approves the picture. Merge the change of happy to the same table first (workqueue, Dec 22).

   Each owner can have an item of rank 1. Rank 1 is not always the next start: the owner takes the first ready item. Each time on the page has its zone, for example "Not before Dec 23 09:00 +07": `NotBefore.text` in `readiness.py` gives it. The page calculates from `ListSummary`: add the design value and `not_before` to it, and let the calculation accept summaries. The page reads no item log.
9. With `Model.OLD`, each read, page, start and message is as before.
10. Move `AFTER_CONDITION` from `the_list.py` to `list_records.py`. `work_read.py`, `cutover_plan.py` and `the_list.py` use that one name. The copy of the text "Delivered" in `work_read.py` goes.

**Files:**
- `scripts/production/work_read.py`, `scripts/production/test_work_read.py` — summaries
- `scripts/production/the_list.py`, `scripts/production/test_the_list.py` — `owner_queue`, the take, the followers and the two commands
- `scripts/production/list_records.py` — the two facts in `ListSummary`, and `AFTER_CONDITION`
- `scripts/production/cutover_plan.py` — the import of `AFTER_CONDITION`, if Phase 2 is on main
- `scripts/production/readiness.py`, `scripts/production/test_readiness.py` — the zone in the "Not before" text
- `scripts/production/queue_order.py` — only if the take needs it
- `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page.py` — the column Rank and the reason
- `scripts/review_links/org_chart.py` — the queue rows
- `docs/as-built/the-list.md` — the take, the commands and the start of a follower

**Workers:** 2 writers — split by module. `test` opens as `impl` because the page and the List operations are independent.
- `impl` — `scripts/production/` files and the document; hub: `scripts/production/work_read.py`
- `test` — opens as `impl`: `scripts/review_links/` files

**State:** List records, queue order files and the List projection cache.

**Constraints from prior phases:** Phase 1 gives `WorkRow`, `WorkCase` and `WorkAction`. A role never calculates readiness, place or reason itself. Give the calculation the whole List, not only the items of the owner: it counts the state of each Plan, of each owner, from the member items, and After links use that counted state.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on: each row of both tables for a unit, a showrunner and a producer; two takers at the same time make one start; a delivered item starts only a Task. `test_the_list.py` has one test for each of the three Blocked rules of point 5. With the switch off, the page HTML and the queue JSON are the same as before.

### Phase 4 — The "not before" wake (step 23B)  · status: todo

**Depends on:** Phase 3

#### Work Order

**Goal:** when the "not before" time T of a Queued item passes, the scheduled job sends its owner the "ready" message one time.

**Spec:**
1. With `Model.NEW`, `_scheduled_check` also gives T for a Queued item that has an owner, a `not_before` T and no `NotBeforePassed(T)` in its log. The header field `scheduled_check` keeps its form, so the scan reads no more files than today.
2. An item whose T passes while it has no owner gets no message and no entry. When an owner is given, the check becomes due.
3. The job sends "Item N can start" with `_send_assignment_notice` and the once key `not-before:N:T`. The send runs outside the List write lock. The answer "skipped" counts as sent.
4. After the send, the job writes `NotBeforePassed(T)` in the log, under the List write lock. It first reads the item again: if T changed, it writes no entry for the new time.
5. A failed send writes no entry, so the next turn sends again.
6. The item stays Queued. The wake takes no work and changes no mark.
7. A removal of the time is stored as a time equal to the moment of the removal.
8. The ten cases are the wake table of plan version 7, section 2.
9. The scheduled job also repairs an end of a wait that a stop lost (workqueue, Dec 22; gap A of `/home/natepiano/rust/hanadocs/showrunners/workqueue/lost-owner-messages.md`). Today `_change` saves the done item, and then `_start_followers` runs. The two closes of a Question have the same gap. If the process stops between the two, nothing starts the followers. So the job finds each Queued item whose last After link ended and whose end was not handled:
   - A Task starts, as in Phase 3, point 5.
   - Each other item gets its "ready" message, one time for each end of a wait, with the once key of Phase 3.
   - A holding mark has the effect that Phase 3, point 5 gives. The job sends nothing for that item.
   - An item whose wait ended before the cutover gets no message.
   The job uses the same function as the direct path, so there is one rule. A new log form or record field for this needs a format release: report it to workqueue first.

**Files:**
- `scripts/production/not_before.py` — new module: the due time and the once key
- `scripts/production/test_not_before.py` — the ten cases, a failed send, a repeated key and a time that changes during the send
- `scripts/production/the_list.py`, `scripts/production/test_the_list.py` — the check, the job, the removal and the repair of a lost end of a wait
- `docs/as-built/the-list.md` — the wake

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/not_before.py`, `scripts/production/the_list.py`, the document
- `test` — opens as `impl`: `scripts/production/test_not_before.py`

**State:** the log of List records, and one sent message for each T.

**Constraints from prior phases:** Phase 3 writes `not_before` for a start delay. The owner takes the item only with `the_list.take`.

**Acceptance gate:** `production/test_not_before.py` and `production/test_the_list.py` pass, and the affected gate of the Delegation Context passes. On a sealed copy with an idle scripted role, the message is in the outbox one time, the item stays Queued, and the role takes it at its read. `test_the_list.py` stops the process between the close of an item and its followers, for a normal close and for each of the two closes of a Question. The next turn of the job starts the Task one time and sends the "ready" message one time. A second turn does nothing. An item whose wait ended before the cutover gets no message.

### Phase 5 — The mapping of an owner move (step 27A)  · status: todo

**Depends on:** Phase 4. Outside this plan: 5B, 22B, 25 and 26B on main.

#### Work Order

**Goal:** a command writes the mapping file of one owner. It shows each old entry with its result, and it changes no List record and no old source.

**Spec:**
1. The command reads the old sources of the owner: the unit queue, the plan files, the "-next" files, the add-on lists, and the open items whose Unit value names this owner (`owner_report.py`).
2. Each entry has the mark of its owner, "keep" or "drop", with a reason for each drop (nate, decision 2). An entry with no mark is listed as "not reviewed".
3. The class of each entry comes from the two tables of plan version 7, "The owner move": the queue entries of step 4 and the add-on entries of step 4. The first row that matches gives the result.
4. A plan becomes a Plan item, or a container is converted with the operation of step 22B. A style team gets one style item, and no item for a ticket.
5. The mapping stores enough of each source entry to find a changed or new entry in Phase 6.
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

### Phase 6 — The owner move and its recovery (step 27B)  · status: todo

**Depends on:** Phase 5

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

**Constraints from prior phases:** Phase 5 gives the mapping and its classes. This phase does not calculate a class again; it applies the same function to the entries that it reads in the stop.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, with item 1103 and one owner: a failure at each row and then a recovery gives the old data; and each case of the table "Queue operations that wait during an owner move" ends as the table says after a release and after a restore.

### Phase 7 — The cutover tool (step 29)  · status: todo

**Depends on:** Phase 2, Phase 6. Outside this plan: 16, 17, 24, 25, 26B and 28B on main.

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

### Phase 8 — The cutover (step 31)  · status: todo

**Depends on:** Phase 7. Outside this plan: the report of step 30.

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
1. Follow the runbook of Phase 7, rows 1 to 8. Change no code in this phase.
2. simone checks and says "release" or "restore". nate gets one line at the start and one line with the result.
3. After the release, a fault is repaired forward (nate, decision 6).

**Files:**
- `docs/as-built/the-list.md` — the model is on

**Workers:** 1 writer — the unit director runs the cutover; the worker changes only the document.
- `impl` — `docs/as-built/the-list.md`

**State:** the real List, the model switch, the List stop and its backup.

**Constraints from prior phases:** Phase 7 gives the command, the runbook and the measured times.

**Acceptance gate:** each check of rows 5 and 6 passes on the real List, simone says "release", and the daily follow-up runs.

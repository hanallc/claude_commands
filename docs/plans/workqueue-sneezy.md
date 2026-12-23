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

### Phase 2 — The plan of changes of the cutover (step 29, calculation)  · status: done

#### As-built

`cutover_plan.py` calculates the changes of the cutover and the faults of a result. It reads no file, takes no lock and reads no clock.

```python
# cutover_plan.py
def plan_changes(items: Iterable[ListItem], moment: datetime) -> tuple[PlannedChange, ...]
def faults(before: Iterable[ListItem], changes: Iterable[PlannedChange], after: Iterable[ListItem]) -> tuple[Fault, ...]
# step_events.py
def first_step_for_item(item: ListItem) -> WorkStep | NoStep
```

| Record in the stop | Change | Reason |
| --- | --- | --- |
| A Working item with a first step in its workflow and no shown step | A `StepStarted` with that step, in the present Working count | `FIRST_STEP` |
| An item with an After run that is not a Task | Queued, `not_before` equal to the run time, and no schedule | `AFTER_RUN` |
| A Queued item with a Blocked mark that came from After links only | The Blocked mark goes. The links stay. | `LINK_MARK` |
| A New Question to nate | Working | `QUESTION_WORKING` |

- `QUESTION_WORKING` writes no log entry. Each other row writes one, with the source "the List cutover".
- The event ID of a step is `cutover-<item number>-<working count>`. A second run on the changed records gives no change.
- `step_events.first_step_for_item` is the one rule for a first step.
- Two schedules are the same only when `schedule_fields` gives the same value. Equal times can have different zones.
- `LINK_MARK` merges with the mark rule of Phase 5.

**Files:**
- `scripts/production/cutover_plan.py`, `scripts/production/test_cutover_plan.py` — the changes and the faults
- `scripts/production/step_events.py`, `scripts/production/test_step_events.py` — the first step of an item

**Binds later work:** the change runs before the model switch. With the new model, the daily question migration also changes a New Question to Working, and it writes a log entry.

### Phase 3 — The work read in use (step 23A, connection)  · status: done

#### As-built

With the model switch on, `the_list.py queue --owner` gives the work read, an owner takes its work with one write, and the end of a wait starts only a Task. With `Model.OLD`, each read, page, start, message and JSON text is as before.

```python
# owner_work.py
def read(owner: staff.StaffId, *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED) -> tuple[WorkRow, ...]
def take(keeper: staff.StaffId, identity: str, owner: staff.StaffId, *, source: str) -> Taken | NotTaken
# followers.py
def wait_marks(marks: frozenset[ItemMark], *, waits: bool) -> frozenset[ItemMark]
def wait_end(item: ListItem, befores: Iterable[ListItem] | Mapping[int, ListItem]) -> datetime | NoWaitEnd
```

- `owner_work.read` is the one place that calls `work_read.work_read` with the List, the order file, the zone and the clock.
- `take` reads outside the List write lock. It starts the item with `the_list.start_item(..., expected=<item of the read>)`. If the item changed, `StartItemChanged` makes it read again. Two takers of one item make one start.
- `the_list.py take <item>` prints `L<n> Working`, or `not taken: ` with the state, the action and the reasons. The queue JSON has the added keys `action` and `reasons`.
- `followers.py` is pure and holds the full rule for the end of a wait. A Task waits for each link. An item of another type waits only when it has only After links.
- At the end of a wait, a Queued Task starts, or becomes Scheduled with a start delay. Another Queued item stays Queued. A Working item that waited becomes Queued, at the end of the queue. A New item stays New.
- The result and the notice (`PageFeedback`, action `follower-start`) are in one write. `deliver_start_notice` sends the notice after it. One end gives one message.
- A start delay of an item that is not a Task becomes `not_before`.
- A removed After link follows the same rule in the write of the removal. "Work on now" removes the mark of the wait.

**Files:**
- `scripts/production/owner_work.py` — the read, the take and the output of the two commands
- `scripts/production/followers.py` — the end of a wait, its result and the mark rule
- `scripts/production/the_list.py` — the two commands, `start_item`, `_start_followers`, `_drop_after`, `_wait_after`
- `scripts/production/list_records.py` — `AFTER_CONDITION`; `the_list.py` gives it too
- `scripts/production/readiness.py` — the zone in "Not before <time>"
- `scripts/review_links/list_page.py` — the page log hides a sent start message
- `scripts/production/test_owner_work.py`, `scripts/production/test_followers.py` — their tests
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the behavior and the accessor rows

**Binds later work:** `followers.wait_marks` is the one function that adds or removes the Blocked mark of a link. A held item gets no message at the end of its wait, and the end stays not handled. `wait_end` finds an end only when no `follower-start` notice has a time at or after it. The rule reads the log, so it needs full records.

**Gotchas:** a full read of the List takes about 7 seconds of processor time, so no lock is held during it. A waiting Task has no Blocked mark with `Model.NEW`. A second delivery of an item that is not a Task is refused, so it repairs no lost end. `Reopened` ends the "done" time of an item.

**Ruled out:** a message when the last link of a held item is removed: the queue read shows the item as ready. A shared Plan check in `_settle_task`: it reads only the stored Plan state, so the take keeps its exception.

### Phase 4 — The "not before" wake (step 23B)  · status: done

#### As-built

With the model switch on, the scheduled job sends the owner "Item N can start" one time when the "not before" time T of a Queued item passes. The job also handles an end of a wait that a stop lost. With `Model.OLD`, no item gets this time, and the job repairs nothing.

```python
# not_before.py
def pending(item: ListItem) -> Timestamp
def wake(store, item: ListItem, moment: datetime, *, send, save, clock) -> None
# followers.py
def done_since(item: ListItem, moment: Timestamp = NoTimestamp.UNSET) -> datetime | NoWaitEnd
def link_done(number: int, befores: Mapping[int, ListItem]) -> bool
class WaitScan:  # collect(number, fields), candidates() -> set[int]
# plan_state.py
def approved(plan: ListItem) -> bool
def was_delivered(item: ListItem, moment: Timestamp = NoTimestamp.UNSET) -> bool
# list_settings.py
def read_since(folder: Path) -> list_records.Timestamp
```

- `_scheduled_check` includes T for a Queued item that has an owner and no `NotBeforePassed(T)`. An item with no owner waits until it gets one.
- The send runs outside the List write lock, with the key `not-before:N:T`. Then the job reads the item again and writes `NotBeforePassed(T)` only if T is the same. A failed send leaves the time due.
- The wake changes no state and no mark. A mark or an open After link does not stop the message.
- `the_list.py update <item> --not-before <time|none>` is for nate, the producer and the owner. The help and the refusals name it only with the new model. `none` stores the time of the edit.
- The switch to `Model.NEW` stores its moment as `since`. The repair handles only an end after `since`. The direct path does not use `since`.
- With `since`, `fire_scheduled` first reads all headers. Then one loop does the due check of an item and the repair of its wait, each in its own time limit. The next turn continues an interrupted loop.
- The repair uses the rule of the direct path, `_start_follower`. A second turn does nothing.
- A Plan is done when its counted state is Delivered or Closed. The end is the latest completion of its members. For a Closed Plan, the count at the close applies.
- A pending `follower-start` notice makes the item due. The job sends it with its saved key.
- `owner_work.take` reads the work again when a dependency of a Task opened (`TaskWaiting`).

**Files:**
- `scripts/production/not_before.py`, `scripts/production/test_not_before.py` — the wake, and its cases with a sealed copy
- `scripts/production/followers.py`, `scripts/production/test_followers.py` — the end of a Plan, the header scan and the repair
- `scripts/production/the_list.py` — the scheduled turn, the option and the cache of the Plan members
- `scripts/production/list_settings.py` — `since`
- `scripts/production/plan_state.py` — the approval and the delivery of a member
- `scripts/production/work_read.py`, `scripts/production/test_work_read.py` — each link of a Task counts
- `scripts/production/owner_work.py` — the second read of a take
- `scripts/production/unrouted_alert.py` — a send obeys the operation deadline
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the behavior and the accessor row

**Binds later work:** `since` is in `.model.json`, and a second write of `Model.NEW` keeps it. `plan_state.approved` and `plan_state.was_delivered` give the facts of a Plan that a summary needs.

**Gotchas:** a Plan with an unreadable header or member stays open for the check. In the sealed box, start Python by its real path: the gate on AWS mounts its tools on `/run/current-system/sw/bin`, and the box does not show them.

**Ruled out:** a repair of a record whose saved header is older than this rule: a record gets its new header at its next save. A check for a damaged `since` value.

### Phase 5 — The work read on the pages (step 23A, pages)  · status: todo

**Depends on:** Phase 3. Outside this plan: step 22B of happy (the page of a Plan) on main.

nate approved the three pictures: `13156b99ff33` (the column Rank), `58b70436ccc2` (an item that waits for other items shows Queued, not Blocked) and `dd37eef8f656` (the part "Scheduled" of the org chart). The summaries and the org chart are on main. The column Rank and the mark rule are on branch `sneezy-blocked`. This phase is done when that branch is on main.

#### Work Order

**Goal:** the List page and the org chart show the rank and the reason of the work read, and an After link alone sets no Blocked mark.

**Spec:**
1. The List page gets the column "Rank" after Owner (nate, Dec 22: "should be its own sortable column"). The look is picture `13156b99ff33`.
   - The value is `WorkRow.place`: one number, from 1, in the queue of one owner. Only a Queued item has it. It keeps it with a Paused or Blocked mark, and while it waits for another item. Each other item has an empty cell.
   - The column sorts with the sort control of the other columns. Equal ranks are in the order of the owner names. Items with no rank come last in both directions.
   - Small text under the state gives "Ready" or the reason. It replaces the line "Waits for items".
   - The open, linked and Closed rows, the filters and the updates in the browser use the same column order (`list_page.py`: cells, sort values and headers are in three places).
   - `record_table.py` reverses the whole comparison for the descending order. Keep the empty ranks last and the owner names in their order there.
   - A Queued item with no owner is not in `work_read`. Its reason comes from `readiness`, and it has no rank.

   Each owner can have an item of rank 1. Rank 1 is not always the next start: the owner takes the first ready item. Each time on the page has its zone; `NotBefore.text` gives it. The page calculates from `ListSummary`: add the design value and `not_before` to it, and let the calculation accept summaries. The page reads no item log.
2. The org chart uses the work read in place of `owner_queue`, in `queues` and in `fragment`. It counts the rows that the work read returns. Today it filters three states and counts records first, so it loses Scheduled items, members of other owners and the counted state of a Plan. A Plan has no rank. When no caller of `owner_queue` and `queue_json` is left for the new model, the two old functions stay only for `Model.OLD`.
3. `ListSummary` gets `part_of`, the design value, `not_before` and the shown step. It also gets three facts that need the log or the full record: the Plan was approved, the item was delivered before, and the item is a Question (also an old one with no recorded type). `plan_state.counted` and `work_read` accept summaries and records with one calculation. An older List projection that lacks the facts is built again. happy adds some of these facts: use them. `owner_work.read` then reads the saved List projection and not each record: a full read takes about 7 seconds of processor time today. The take keeps its guarantee: it gives `start_item` the full `ListItem` of its read as `expected`, never a summary.
4. With `Model.OLD`, each page is as before.
5. An After link alone sets no Blocked mark (nate, picture `58b70436ccc2`). A Working item that gets an After link becomes Queued at place 1. The change starts in `followers.wait_marks` and in condition 3 of `followers.wait_end`. Also check each place that reads the mark as a sign of a wait: `has_wait_mark`, `finish`, `_settle_task`, `follow_start`, the link and mark edits, "Work on now", the edit that puts a Working follower at the end of the queue, and the repair of a lost end (`followers.WaitScan` and `_start_follower`).

   A Blocked mark on a Queued item then means that the item also waits for work that has no item (workqueue, Dec 22). The words are in its next step. So when the last After link of a Queued item ends:
   - A Blocked mark stays. The item is not ready, and no "ready" message goes. The owner removes the mark when the other work is done.
   - The same is true for a Task: with this mark it does not start.

   The cutover removes each old mark that came from links only (`LINK_MARK` of Phase 2). The report names each item that loses it, with its next step.

**Files:**
- `scripts/production/work_read.py`, `scripts/production/test_work_read.py` — summaries
- `scripts/production/list_records.py`, `scripts/production/the_list.py` — the facts of `ListSummary` and the List projection
- `scripts/production/owner_work.py`, `scripts/production/test_owner_work.py` — the read from the projection
- `scripts/production/followers.py`, `scripts/production/test_followers.py` — the mark rule
- `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page.py` — the column Rank and the reason
- `scripts/review_links/org_chart.py`, `scripts/review_links/test_org_chart.py` — the queue rows and the counts
- `scripts/review_links/record_table.py`, `scripts/review_links/test_record_table.py` — the sort with empty ranks last
- `scripts/review_links/test_list_page_rows.py`, `scripts/review_links/test_list_page_firefox.py` — the rows and the sort
- `scripts/production/plan_state.py`, `scripts/production/test_plan_state.py` — the count from summaries
- `scripts/production/test_the_list.py`, `scripts/production/test_list_workflows.py` — the projection and the mark rule
- `docs/as-built/the-list.md` — the page

**Workers:** 2 writers — split by module. `test` opens as `impl` because the pages and the List operations are independent.
- `impl` — `scripts/production/` files and the document; hub: `scripts/production/work_read.py`. It writes the new summary fields and row types first, and tells `test` on the board.
- `test` — opens as `impl`: `scripts/review_links/` files

**State:** the List projection cache.

**Constraints from prior phases:** Phase 3 gives `owner_work.read` and `followers.py`. No page calculates readiness, place or reason itself. Phase 4 makes `plan_state.approved` and `plan_state.was_delivered` public: the new facts of `ListSummary` have the same meaning. An approved Plan is one with a `PlanApproved` entry, or with a saved state other than New or Closed. For a Task, `work_read` counts each link, with any condition. The scheduled job reads the headers itself (`followers.WAIT_FIELDS`), so a changed name of `state`, `blocked_by` or `part_of` changes that scan too.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on: each row of both tables for a unit, a showrunner and a producer. The page shows the approved look. The command, the List page and the org chart give the same rows for one owner, and no page reads a full record. With the switch off, the page HTML and the queue JSON are the same as before.

### Phase 6 — The mapping of an owner move (step 27A)  · status: done

#### As-built

sleepy built this phase in its own plan (workqueue, Dec 23). `owner_mapping.py` reads the old sources of one owner and writes the mapping file. It changes no List record and no old source.

**Files:**
- `scripts/production/owner_mapping.py`, `scripts/production/test_owner_mapping.py` — the commands `read`, `mark` and `show`
- `docs/as-built/the-list.md` — the behavior

### Phase 7 — The owner move and its recovery (step 27B)  · status: done

#### As-built

sleepy built this phase in its own plan (workqueue, Dec 23). `owner_transfer.py` moves the reviewed work of one owner in one List stop. `release` ends the stop, and `restore` gives back the old data. `answer` records a late answer.

**Files:**
- `scripts/production/owner_transfer.py`, `scripts/production/test_owner_transfer.py` — the commands `run`, `answer`, `release` and `restore`
- `docs/as-built/the-list.md` — the behavior

### Phase 8 — The cutover tool (step 29)  · status: done

#### As-built

One command stops the List, saves a backup, applies the plan of Phase 2, checks the records, switches the model and restarts both servers. The stop stays until `release` or `restore`.

```python
# cutover.py
def run(revision: str, report: Path, programs: Programs) -> int
def release() -> int
def restore(programs: Programs) -> int
class Programs(Protocol):  # restart(), facts(), check_pages()
```

- `plan.json` holds each change with its reasons and its old and new values. The tool writes it before it changes a record.
- `report.md` gives the count of each `ChangeReason`, which includes `QUESTION_WORKING`. It also gives the faults, the program facts and the time of each part.
- A fault before the switch restores the backup. A fault after the switch also restarts both servers. A different revision on a machine is such a fault.
- `restore` always restarts both servers. After a release it changes no data.
- `Programs` is the connection to the real machines. The proof gives a local server in its place.
- A List command that waited for the stop reads the model after the wait.
- `cutover_proof.py` runs the cutover on a sealed copy. It proves the changes, the restore with extra keys and with no model file, and the sends after a release.
- The proof expects each Working Question to stay the same. A New Question to nate becomes Working.

**Files:**
- `scripts/production/cutover.py`, `scripts/production/test_cutover.py` — the command
- `scripts/production/cutover_proof.py` — the proof on a sealed copy
- `scripts/production/the_list.py`, `scripts/production/test_the_list.py` — the model of a command that waited
- `docs/plans/workqueue-cutover-runbook.md` — the commands, the persons and the measured times

**Binds later work:** `cutover.py run` needs the exact revision of main. A commit on main during the cutover causes a restore.

### Phase 9 — The cutover (step 31)  · status: todo

**Depends on:** Phases 5 and 8. Outside this plan: the report of step 30, and the change of dopey that reads the queue order files from the backup during a stop.

#### Work Order

**Pending decision: the second approval of nate**

Actual problem:
The cutover changes the real List. It needs the second approval of nate after the report of step 30.

What exists now:
- The model switch is off.

What should change:
- workqueue tells this unit when the approval exists.

Recommendation:
Do not dispatch this phase before that message. Do not start the cutover before workqueue confirms that the change of dopey is on main.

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

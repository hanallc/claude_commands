# happy: the model on the List page

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 21A, 6B, 21B, 22A (counted state), 22B and 25 of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`

## Source

2026-12-22 11:15 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/happy.md and do its steps in order. Start with step 4 (read only) and step 21A.

## Delegation Context

- **Project:** the List in the Claude commands repository. This unit connects the new work model to the List records and the List page.
- **Project started:** 2026-12-22T04:39:27.593+00:00
- **Stack:** Python 3.13, `unittest`, `basedpyright` with zero errors and zero warnings, and the browser script inside `list_page.py`.
- **Layout:** `scripts/production/` (records, List operations, model modules), `scripts/review_links/` (pages and server), `config/` (settings), `docs/as-built/`.
- **Key files:**
  - `scripts/production/list_records.py` — the record types, the reader and the checks. `StepStarted`, `PlanApproved`, `shown_step`, `ListItem.working_count` and `ListItem.part_of` are on main.
  - `scripts/production/the_list.py` — List operations and the save. `_log_content` writes `StepStarted` and `PlanApproved`.
  - `scripts/production/list_settings.py` — `read_model(folder)` gives the model switch, `Model.OLD` or `Model.NEW`.
  - `scripts/production/workflow.py`, `config/workflow.conf` — the definition of the shown words.
  - `scripts/production/readiness.py` — the readiness of a Queued item. No phase changes it.
  - `scripts/review_links/list_page.py`, `scripts/review_links/serve.py` — the List page and the server.
- **Test lanes:** none. Each Python test is beside its source, as `test_<module>.py`.
- **Focused test:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite>/<file>.py`, for example `production/test_step_events.py`. Run one test at a time.
- **Type check:** `basedpyright <changed Python files>`. The footer reads `0 errors, 0 warnings, 0 notes`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`. Commit the candidate and merge main first.
- **Invariants:**
  - The model switch stays off on the real List. With the switch off, no phase changes a record, a page or a send. Source: plan version 7, section 5, Stage 4.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A new thing that nate sees gets one dark desktop picture before its code. The path goes to workqueue. Source: `unit-rules.md`.
  - A new record field or log form needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
- **Fresh facts:** Phases 2 to 4 and 6 to 9 change files that sdlc steps 5B, 12, 18, 19 and 20 also change. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts of the phase.

## Phases

### Phase 1 — Step events (step 21A)  · status: done

#### As-built

`scripts/production/step_events.py` has three pure functions on `ListItem`. It reads no file and takes no lock. No page and no command uses it.

- `record(item, event, *, source, moment) -> ListItem` adds a `StepStarted` to the end of the log. When the log already has the event id, it returns the same `item` object. It accepts an event with an old count or an earlier start time. It does not change `updated` or `unread_since`.
- `working_count(before, after) -> int` gives the count to store. An `after` that is not Working keeps the count of `before`. An entry into Working, or a change of the type, gives the count of `before` plus one. Each other change keeps the count of `after`.
- `begin_again(item) -> ListItem` adds one to the count of a Working item. It does not change another item.

**Files:**
- `scripts/production/step_events.py` — the three functions
- `scripts/production/test_step_events.py` — repeated, late, equal-time and old-count events, each count rule, a close and a reopen, and a restart

**Binds later work:** `list_records.shown_step` is the only calculation of the shown step. `working_count` is the only rule for the count. A type change together with `begin_again` adds one, not two.

**Gotchas:** compare the type with `list_records.item_type`, not with the field `item_type`. A report and a question give their own type.

### Phase 2 — The page words come from the definition (step 6B)  · status: done

**Depends on:** none. Outside this plan: 5B and step 20 on main.

#### Work Order

**Goal:** each state, mark and type word on the pages comes from `config/workflow.conf`, and each page stays the same.

**Spec:**
1. `workflow.read()` gives a `Definition`. `Definition.shown(section, key)` gives one word. Read the definition one time for each page build. Do not read it for each row.
2. Replace the word of `ItemState`, `ItemMark` and `ItemType` only where a page shows it as text. In `list_page.py` these are the state badge, the mark pills, the type icon with its label, the type filter, the state note and the Turn into menu.
3. Keep the fixed `.value` in each stored record, `data-` attribute, form value, search key, script map and command argument.
4. The key of a member is its name in lowercase: `ItemMark.NEEDS_ME` gives `needs_me`.
5. This unit alone changes the shared record reader and save in this phase. Change them only when a page word needs it. In that case, add the file and its test file to **Files** and to the worker `impl` before the dispatch.
6. `/session/unit-board/L1103/6b_start.diff` shows an early idea. It calls `workflow.words`, which main does not have. Do not apply it.

**Files:**
- `scripts/production/workflow.py` — the words of the three enumerations for one page build
- `scripts/production/test_workflow.py` — tests
- `scripts/review_links/list_page.py` — the shown words
- `scripts/review_links/test_list_page.py` — tests
- `docs/as-built/the-list.md` — the source of the words

**Workers:** 1 writer + 1 tester — the page code is one file, so one writer has it.
- `impl` — `scripts/production/workflow.py`, `scripts/review_links/list_page.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_workflow.py`, `scripts/review_links/test_list_page.py`: a changed shown word is on the page, and each fixed value stays

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `scripts.production.test_workflow` and `scripts.review_links.test_list_page` pass, and the affected gate of the Delegation Context passes. On one sealed copy, the HTML of each List page is the same before and after the change. A changed word in the `workflow.conf` of the copy shows on the page.

### Phase 3 — The List writes the count and the steps (step 21B, records)  · status: done

**Depends on:** Phase 1. Outside this plan: step 20 and the List functions of step 22A on main.

#### Work Order

**Goal:** with the model switch on, each entry into Working starts a new count, and a tool can record a step.

**Spec:**
1. With `list_settings.Model.NEW`, each write that changes an item stores `step_events.working_count(before, after)`. With `Model.OLD`, the count does not change.
2. The entries into Working on the step 20 branch are `_change_locked`, `_prepare_scheduled_runs`, `_start_fields`, the Not fixed verdict and the reopen. Connect the common write, so that a new entry cannot miss the count. A write that does not go through `_change_locked` calls the same function.
3. Commit `70c25a9e62` of step 22A adds one to the count in `_start_item`, also with the switch off. The count has one source, `step_events`. If that line is on main, remove it in this phase.
4. The start of the work records the first step in the same write. The first step comes from `list_workflows.workflow(kind)`: code gives `WRITING`, study gives `INVESTIGATING`, task gives `TASK_WORKING`. Question and plan give no step.
5. The found-work answer "Add it to this item" calls `begin_again` and records the return step. A code item returns to `WRITING`. A Task with code work returns to `WRITING`, and a Task with no code work returns to `TASK_WORKING`. A study item returns to `INVESTIGATING`. The log shows why.
   Call `begin_again` only when the shown step is after the return step. When the item already shows the return step, the count stays and the log shows the reason.
6. `the_list.record_step(keeper, identity, event: StepStarted, *, source) -> ListItem` is the one write path for a tool. It is one write under the List write lock. The tool makes the event id and the start time once and uses them again for a retry. The agent tools of step 26 call it. This phase adds no command.
7. A step write does not set the unread mark, and it does not send a message.

**Files:**
- `scripts/production/the_list.py` — the connection in the common write, the start and `record_step`
- `scripts/production/step_events.py` — the first step and the return step
- `scripts/production/test_step_events.py` — tests of the two steps
- `scripts/production/test_the_list.py` — tests of the connection
- `docs/as-built/the-list.md` — the count and the steps

**Workers:** 1 writer + 1 tester — the connection is in one file.
- `impl` — `scripts/production/the_list.py`, `scripts/production/step_events.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_step_events.py`, `scripts/production/test_the_list.py`: each entry into Working with the switch on and off, a repeated event after a restart, each found-work return through the common write, which adds exactly one, and an answer for an item that already shows the return step, which adds nothing

**State:** List records: the `working_count` field and `Step started` log entries, only with the model switch on.

**Constraints from prior phases:** `step_events.record` gives the same object for a repeated event id. `step_events.working_count` is the only rule for the count. `list_records.shown_step` is the only calculation of the shown step.

**Acceptance gate:** `scripts.production.test_step_events` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy with real histories, 20 units record steps at the same time; the report gives the lock time. The same run sends a repeated event, a late event and an event with an old count, and it repeats an event after a restart. The shown step stays correct in each case. With the switch off, a start, a close and a reopen write the same record as before.

### Phase 4 — The List page shows the step (step 21B, page)  · status: done

**Depends on:** Phase 2, Phase 3

#### Work Order

**Goal:** with the model switch on, a Working item shows its step on the List page.

**Spec:**
1. First look for an approved picture that shows the same control, and use the same control. Before the code, make one dark desktop picture and send its path to workqueue. simone looks at it. The code follows the approved picture.
2. The List projection calls `list_records.shown_step` and stores the result in `ListSummary`. The page reads the summary and calculates no step. An item with no step shows only its state.
3. The word comes from `steps.<step>.shown` in `config/workflow.conf`, through the reader of `workflow.py`.
4. A page build reads no item log.
5. With `Model.OLD`, the HTML does not change.

**Files:**
- `scripts/production/workflow.py` — the `steps` section
- `scripts/production/test_workflow.py` — its tests
- `scripts/production/list_records.py` — the shown step in `ListSummary`
- `scripts/production/the_list.py` — the shown step in the List projection
- `scripts/review_links/list_page.py` — the step on the row and in the item panel
- `scripts/review_links/test_list_page.py` — tests
- `docs/as-built/the-list.md` — the display

**Workers:** 1 writer + 1 tester — the summary and the page change together.
- `impl` — `scripts/production/workflow.py`, `scripts/production/list_records.py`, `scripts/production/the_list.py`, `scripts/review_links/list_page.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_workflow.py`, `scripts/review_links/test_list_page.py`: each step word, an item with no step, a new step after the page read the older summary, and the switch off

**State:** the List projection cache

**Constraints from prior phases:** Phase 2 gives one word reader for each page build. Phase 3 writes the count and the steps only with the switch on.

**Acceptance gate:** `scripts.production.test_workflow` and `scripts.review_links.test_list_page` pass, and the affected gate of the Delegation Context passes. A browser picture from a sealed copy with the switch on agrees with the approved picture. With the switch off, the page HTML is the same as before.

### Phase 5 — The counted state of a Plan (step 22A)  · status: done

#### As-built

`scripts/production/plan_state.py` calculates what the List shows for a Plan. It is pure and has no write. No page and no command uses it.

- `counted(plan: ListItem, items: Iterable[ListItem]) -> PlanCount` counts only the items whose `part_of` is the number of the plan.
- `PlanCount` is frozen and has `state`, `needs_me`, `closed` and `total`. Its property `text` gives "7 of 19 closed", or "0 of 0" for a plan with no items.
- A plan is approved when its log has a `PlanApproved` entry, or when its stored state is not New. A New plan, and a Closed plan, keep their stored state.
- An item is open when it is not Delivered and not Closed. The old state Answered is open.

| Items of an approved plan | State |
| --- | --- |
| One or more items Working | Working |
| No item Working, one or more open | Queued |
| No open item, one or more was delivered | Delivered |
| One or more items, no open item, none was delivered | Queued, with `needs_me` |
| No items | Queued, with no mark |

**Files:**
- `scripts/production/plan_state.py` — the calculation
- `scripts/production/test_plan_state.py` — each row of the table, and a New plan with no approval

**Binds later work:** nothing stores the counted state, and nothing closes a plan by itself. "Was delivered" comes from the item log or from the stored state Delivered, so a later Close does not erase it.

### Phase 6 — The approval of a Plan (step 22B, service)  · status: done

**Depends on:** Phase 3, Phase 5. Outside this plan: the List functions of step 22A, and `scripts/direct/plan_sequence.py` of step 26A with the owner of each line.

#### Work Order

**Goal:** one operation approves a revision of a plan document, makes the missing items and applies nate's button to each line.

**Spec:**
Make `scripts/production/plan_approval.py` with `approve(keeper, identity, text, button, request) -> PlanApprovalResult`. `button` is "Work on now" or "Add to queue".

1. `plan_sequence.read(text)` gives the lines, the numbers, the lines with no number, the repeated numbers, the owner of each line and the revision. The revision is the SHA-256 of the text.
2. Use this order:
   1. Save a copy of the text under the revision.
   2. Make each missing item. Its first log entry names the revision, so a second run knows the items that this approval made.
   3. Write the "after item N" links. A line can follow a later line, so each item exists before the first link.
   4. Do the button on each line, in the order of the lines.
   5. Write `PlanApproved(revision, button)` in the log of the Plan. A stop before this write leaves the revision not approved, so the buttons stay.
3. Make a missing item with `the_list.add(..., number=ReservedNumber(N))`: Queued, and `part_of` the Plan. Its owner is the owner that its line names. A line with no owner makes an item with `UnassignedOwner`.
4. Start an item with `the_list.start_item`. Change a queue place with `queue_order` under the lock of its owner. Lock order: the queue file, the List admission, one record.
5. The result has one entry for each line: made, started, moved, no change with the reason, or the error. It lists the lines of cases 9 and 10 for the producer.
6. The operation never removes a mark and never takes back started work. A second run gives the same result.

The cases of rule 12:

| # | Case | Result |
| --- | --- | --- |
| 1 | A new result line is saved | The plan tool reserves number N and writes "item N" in the line in the same save. |
| 2 | A line moves, or its text changes, in a later revision | Number N stays. Item N, if it exists, does not change. |
| 3 | A line is added between two lines | It gets a new number (case 1). No other line changes its number. |
| 4 | An item is made before the approval (rule 5) | It is item N of its line. The approval finds item N and makes nothing. |
| 5 | The approval of revision V ("Work on now" or "Add to queue") | For each line of V whose item N is missing: make item N, Queued, "part of" the plan (rule 5). Then the button acts on the item of each line of V, made or not, by the table "The approval buttons". |
| 6 | The same approval runs again, or stops in the middle and runs again | Case 5 again. No item is made twice, because the key is the number. The approval buttons table gives the same result again: an item that the first run started is Working (no change), and an item that it put on top is on top. |
| 7 | nate approves a later revision V2 | Case 5 on V2. Lines of V that are not in V2 keep their items; the producer closes or keeps each one, and the plan never moves them (rule 8). |
| 8 | A line is removed before its item exists | Number N stays reserved and has no item. This is a gap in the numbering, as gaps exist today. |
| 9 | A line has no number at the approval (an edit outside the plan tool) | The approval makes no item for that line and lists it in its result for the producer. The producer saves through the plan tool (case 1); the item comes with nate's next approval. |
| 10 | Two lines name the same number | The approval makes item N once and lists the second line for the producer. |
| 11 | The plan tool stops between the reservation and the save of the line | Number N stays reserved and unused (case 8). The next save gives the line a new number. |

The approval buttons. After case 5, nate's button acts on the item of each line of the approved revision. The first row that matches gives the result. "Ready" is the readiness table of section 2.

| Item of a line at the approval | "Work on now" (decision 7, choice A) | "Add to queue" |
| --- | --- | --- |
| Working, Scheduled, Delivered, Closed or Answered | No change | No change |
| New | No change. It waits for nate's button on the item, as each New item does. | No change |
| Queued, with no owner | No change. It shows the reason "No owner". | No change |
| Queued and ready | The item action "Work on now" (section 2, rules of the take, point 5): its owner starts it at once. | Made by this approval: after the other Queued items of its owner, in the order of the lines. Else no change. |
| Queued and not ready | It goes before each other Queued item of its owner, in the order of the lines. Its marks and links stay. When it becomes ready, its owner takes it first, because it is on top, unless nate drags it. | As the row above. |

The contract of the approval:

- **Who and when.** nate presses the button on the Plan. The page shows at once that the approval runs, and then its result for each line (List 3134).
- **What is stored.** The items, their states and the queue order of each owner, each under its lock as today. The Plan's log names the revision and the button.
- **On a failure.** The page shows at once the lines that are done and the error. nate presses the button again; case 6 makes this safe.
- **The way back.** nate drags the order or pauses an item, as for each item. Work that started is not taken back, as with "Work on now" on one item.
- The plan button never removes a mark. Decision 4 applies only to "Work on now" on the item itself.

**Files:**
- `scripts/production/plan_approval.py` — new module
- `scripts/production/test_plan_approval.py` — the 11 cases, each button row with both buttons, a line that follows a later line, a line with no owner, and a stop after each write
- `scripts/production/queue_order.py` — one operation that puts several items on top in their order
- `scripts/production/the_list.py` — `part_of` in `ItemChanges`, and one write of `PlanApproved`
- `docs/as-built/the-list.md` — the approval

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/plan_approval.py`, `scripts/production/queue_order.py`, `scripts/production/the_list.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_plan_approval.py`, from the two tables

**State:** List records, queue order files, and one stored copy of each approved plan text.

**Constraints from prior phases:** Phase 3 counts each start, so this module does not change the count. Phase 5 calculates the state of the Plan, so this module stores no Plan state.

**Acceptance gate:** `scripts.production.test_plan_approval` passes, and the affected gate of the Delegation Context passes. On a sealed copy, an approval that stops after each write and runs again gives the result of one full run, with no second item.

### Phase 7 — A container becomes a Plan (step 22B, conversion)  · status: done

**Depends on:** Phase 5, Phase 6. Outside this plan: step 19 on main.

#### Work Order

**Goal:** "Turn into" makes a Plan from a Question, an Investigation, a Proposal or an Enhancement, and a sequence that exists can go into a Plan.

**Spec:**
1. Use the Turn into menu and `the_list.turn_into` of step 19. The item keeps its number. Add no second menu.
2. The owner of the Plan becomes the producer of the item. The items keep their owners, their states and their queue places.
3. A Plan that is made from a sequence that exists is not New. The conversion stores Queued, so `plan_state.counted` counts its items at once.
4. A Plan that is made from an item with no sequence is stored as New, also when the item was Working or Queued. Its design field is "needed".
5. The conversion writes `part_of` on each item of the sequence. A stop in the middle and a second run give the same result.
6. A Plan never moves its items. The close of a Plan leaves its items as they are.
7. The numbers of the items go into the plan document through the plan tool of step 26. This phase gives the numbers in their order and writes no document.
8. No conversion runs by itself. The owner move of step 27 calls this operation.

**Files:**
- `scripts/production/the_list.py` — the Plan target of the conversion
- `scripts/production/test_the_list.py` — tests of the conversion
- `docs/as-built/the-list.md` — the conversion

**Workers:** 1 writer + 1 tester — the conversion is one operation.
- `impl` — `scripts/production/the_list.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_the_list.py`: each source type, with a sequence and without one, a stop in the middle, and a second run

**State:** List records: the type, the owner and `part_of`.

**Constraints from prior phases:** `plan_state.counted` is the only calculation of the Plan state. It counts a Queued Plan from its items, so this phase does not change it. Phase 6 makes items with `part_of`.

**Acceptance gate:** `scripts.production.test_the_list` passes, and the affected gate of the Delegation Context passes. On a sealed copy, the conversion of a real container changes no state, owner or place of its items.

### Phase 8 — The Plan on the List page (step 22B, page)  · status: done

**Depends on:** Phase 4, Phase 6, Phase 7

#### Work Order

**Goal:** with the model switch on, nate sees the count of a Plan, approves a New Plan and sees the result of each line at once.

**Spec:**
1. First look for an approved picture that shows the same control, and use the same control. Before the code, make one dark desktop picture: a New Plan with its buttons, an approved Plan with its count, and the result of each line. Send its path to workqueue.
2. A New Plan has the buttons "Work on now", "Add to queue" and "Close". Each word comes from the `buttons` section of `config/workflow.conf`, through the reader of `workflow.py`.
   "Work on now" and "Add to queue" show while the revision of the document is not the last approved revision of the Plan. So they stay after a stop, after a page load, and for a later revision.
3. An approved Plan shows the state, the mark and the count of `plan_state.counted`.
   Add `part_of`, "was delivered" and "approved" to `ListSummary` in the List projection. Then `counted` calculates from the summaries at each page build, and a page build reads no item log. A changed item needs no write to its Plan.
4. The press shows at once that the approval runs. The page then shows the result of each line. On a failure, it shows the lines that are done and the error. nate presses the button again.
5. `serve.py` gets one route. The route calls `plan_approval.approve` with the text of the revision that the page showed, and it uses the request id of the page for a repeat. The route follows the List stop, as each other List action does.
6. The page never decides a state or a result. An item with no owner shows the reason "No owner".
7. The producer of the Plan gets one message that lists the lines with no number and the repeated numbers of the approval. Use the List delivery that exists. A repeated request sends no second message.

**Files:**
- `scripts/production/workflow.py` — the `buttons` section
- `scripts/production/test_workflow.py` — its tests
- `scripts/production/list_records.py` — the Plan facts in `ListSummary`
- `scripts/production/plan_state.py` — `counted` on summaries
- `scripts/production/test_plan_state.py` — its tests
- `scripts/production/the_list.py` — the Plan facts in the List projection, and the message to the producer
- `scripts/review_links/list_page.py` — the buttons, the count and the results
- `scripts/review_links/serve.py` — the approval route
- `scripts/review_links/test_list_page.py` — tests of the page
- `scripts/review_links/test_serve_plan_approval.py` — tests of the route
- `docs/as-built/the-list.md` — the Plan on the page

**Workers:** 1 writer + 1 tester — the page and its route change together.
- `impl` — `scripts/production/workflow.py`, `scripts/production/plan_state.py`, `scripts/production/list_records.py`, `scripts/production/the_list.py`, `scripts/review_links/list_page.py`, `scripts/review_links/serve.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_workflow.py`, `scripts/production/test_plan_state.py`, `scripts/review_links/test_list_page.py`, `scripts/review_links/test_serve_plan_approval.py`: both buttons, a repeated request, a failure in the middle and then a page load, a later revision, a renamed button that keeps its stored value, the message to the producer, a member that closes or moves to another Plan, and the switch off

**State:** the List projection cache, and the held List requests of the server, through the List stop of 5B.

**Constraints from prior phases:** `plan_approval.approve` is safe to repeat and gives one result for each line. `plan_state.counted` gives the state, the mark and the count. The words come from the page word reader.

**Acceptance gate:** `scripts.production.test_workflow`, `scripts.production.test_plan_state`, `scripts.review_links.test_list_page` and `scripts.review_links.test_serve_plan_approval` pass, and the affected gate of the Delegation Context passes. In the browser of a sealed copy, the page shows each row of the counted state table, with "0 of 0" and with all items closed without delivery. Both buttons work, and a press during a List stop applies one time after the release. With the switch off, the page HTML is the same as before.

### Phase 9 — The owner alone (step 25, page and work read)  · status: done

**Depends on:** Phase 8. Outside this plan: step 23B on main.

#### Work Order

**Goal:** with the model switch on, the page and the work read use only the owner, and no Unit value is shown.

**Spec:**
1. With `Model.NEW`, the List page shows no Unit field and no Unit change in the item history. The filters, the search and the queue do not use it.
2. The work read of step 23 selects by the owner. Correct each other read that selects by the Unit value.
3. The record keeps its Unit value until step 34. Remove no field and no writer.
4. nate can drag each item of a queue to each place. Remove each refusal of a drag. The removal follows rule 2 of the model in plan version 7: "nate drags freely. No drag is refused."
5. With `Model.OLD`, nothing changes.

**Files:**
- `scripts/review_links/list_page.py` — the Unit display and the drag
- `scripts/production/the_list.py` — the reads that select by the Unit value
- `scripts/review_links/test_list_page.py` — tests of the page
- `scripts/production/test_the_list.py` — tests of the reads
- `docs/as-built/the-list.md` — the owner rule

**Workers:** 2 writers — split by module. `test` opens as `impl` because the two parts are independent.
- `impl` — `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page.py`, `docs/as-built/the-list.md`
- `test` — opens as `impl`: `scripts/production/the_list.py`, `scripts/production/test_the_list.py`
- Each writer tests an item whose Unit value names another unit, a Unit value that names no row, and an empty Unit value, with the switch on and off.

**State:** none

**Constraints from prior phases:** the Plan page of Phase 8 shows no Unit value.

**Acceptance gate:** `scripts.review_links.test_list_page` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on, no page shows a Unit value and each drag is saved.

### Phase 10 — The owner report (step 25, report)  · status: done

#### As-built

`scripts/production/owner_report.py` reports what the Unit value of each open item means. It writes no record, changes no owner and proposes none.

- `UnitMeaning` is a `StrEnum`: `EMPTY`, `OWNER`, `OWN_PRODUCTION`, `OTHER_UNIT` and `NOT_RESOLVED`.
- `resolve(value, owner, record) -> UnitMatch` tries the staff ID, then the current name of the owner, then the current name of a unit. When two units have the name, the unit whose parent is the owner is correct. Else the value is not resolved. A former name does not resolve.
- `owner_report(items, record) -> OwnerReport` gives `counts` for each meaning. It gives `entries` for the last three meanings, by producer and then by item number.
- The command `~/.claude/scripts/lib/py scripts/production/owner_report.py` prints the counts, then the entries of each producer with the Next step.

**Files:**
- `scripts/production/owner_report.py` — the module and its command
- `scripts/production/test_owner_report.py` — each meaning, the order of the entries, and items 1142, 1154 and 2576
- `docs/as-built/the-list.md` — the section "Owner report"

**Binds later work:** an item is open when it is not Delivered and not Closed. The producer reads the report and decides the owner. No owner changes by itself.

**Ruled out:** a report that reads the meaning of the Next step. The Next step is free text.

### Phase 11 — The other pages read the words from the file (step 6B, second part)  · status: done

**Depends on:** Phase 2

#### Work Order

**Goal:** each console page except the Review page shows each List state, mark and type with the word from `config/workflow.conf`.

**Spec:**
1. New item dialog (`new_item_dialog.py`). `KINDS` names the `ItemType` member in place of the label text. `render_dialog` reads the definition one time and takes the `title` and the `aria-label` of each type button from `definition.word(...)`, escaped for HTML. The form values, `data-kind` and the icons do not change. Keep three fields in each `KINDS` row and the form value first, because `test_serve_new_items.py` reads them.
2. Console (`console.py`). The phone link "Needs me" takes its word from the mark `needs_me`, escaped for HTML. `render` reads the definition one time and replaces a marker, as it does for the other markers.
3. Org chart script (`studio_page.py`, `list_page.py`). `orgPart` makes a queue part at a press and shows the fixed state as its heading. The heading must show the word of the definition. Make `ORG_SCRIPT` a function that takes the JavaScript expression of the heading. `list_script` passes `pill_text('state')`. `data-org-part` and `ORG_PARTS` keep the fixed value.
4. Search on the List page (`list_page.py`). The search text of a state and of a mark comes from the shown word, in Python (`eligible`) and in the browser (`stateSearchText`, `markSearchText`). The keys stay the fixed values. A search for the shown word finds the item. Pass the definition that the page build already read.
5. Messages that the browser shows (`new_item_dialog.py`, `review_submissions.py`, `serve.py`, `list_question_delivery.py`). Each message below takes its state or type word from `workflow.read().word(...)` at the place that makes the message:
   - "The Bug page data exceeds its size limit." and "Send page state from a console Bug dialog."
   - "Send the instruction, start, and repeat for a Scheduled item."
   - "This draft ID is for Scheduled. Start a new draft for this item type."
   - "Cannot file the Proposal on the List: …"
   - the "Studio Delivered pill", "Delivered token" and "Delivered item keys" messages
   - "Scheduled run logs are unavailable." and "Could not confirm the Scheduled save. …"
   - "Ask the question while the item is Working."
6. With the present file, each page has the same bytes as before.
7. These words stay fixed: stored titles such as "Feature: …", log lines on stderr, messages to agents, the status words of a page ("Paused", "Live"), alert states, `data-` attributes, form values and record keys.
8. The For you page shows no state, mark or type word. Do not change it. Do not change the Review page (`review_page.py`), `the_list.py`, `list_records.py`, `org_chart.py` or `workflow.py`.
9. Add no check, no guard and no refusal.

**Files:**
- `scripts/review_links/new_item_dialog.py` — the type buttons and three messages
- `scripts/review_links/console.py` — the phone link
- `scripts/review_links/studio_page.py` — the script of the org chart
- `scripts/review_links/list_page.py` — the call of that script and the search text
- `scripts/review_links/review_submissions.py` — two messages
- `scripts/review_links/serve.py` — the messages of the Delivered pill and of the Scheduled runs
- `scripts/review_links/list_question_delivery.py` — one message
- `scripts/review_links/test_new_item_dialog.py` — tests
- `scripts/review_links/test_console.py` — tests
- `scripts/review_links/test_list_page.py` — tests

**Workers:** 1 writer + 1 tester
- `impl` — the seven production files
- `test` — the three test files. With a private configuration folder that changes words: the type buttons of the dialog, the phone link, the heading in the script of the org chart, and a List search for a changed state word and a changed mark word (Python side). Extend the tests of Phase 2 where they cover the same behavior.

**State:** none

**Constraints from prior phases:** Phase 2 gives `workflow.read()`, `Definition.word()`, `workflow.FIXED`, and `list_script(definition)` with its helper `pill_text`. `pill_text` returns the expression unchanged when no word differs. Tests of Phase 2 use `CONF_DIR` for a private folder.

**Acceptance gate:** the three test modules pass. The affected gate passes after the merge of main. On a sealed copy the pages are the same before and after, and changed words show.

**Director's notes:**
- This phase continues on the Phase 2 commit `949f9e2866`. Do not merge main.
- Read `~/.claude/docs/console_pages.md` before you change a page.
- No existing test changes its expected text.
- Do not change the plan document or a file in `docs/as-built`.

### Phase 12 — The List index holds the step and the Plan facts (steps 21B and 22B, records)  · status: done

**Depends on:** Phase 3, Phase 5, Phase 6, Phase 7. Phases 4 and 8 depend on it.

#### Work Order

**Goal:** a List page can show the step of an item and the count of a Plan from the saved index, with no read of an item log.

**Spec:**
1. `ListSummary` holds the shown step, `part_of`, "was delivered while it is part of a Plan" and "the Plan is approved".
2. The build of a saved row calculates these facts one time, from the full record.
3. `plan_state.counted` accepts the summaries and gives the same result as with the full items.
4. The index version becomes 8. The first start after the change reads the rows of versions 6 and 7 and makes no row again without a reason.
5. No page changes.

**Files:**
- `scripts/production/list_records.py` — the facts in `ListSummary`, and `shown_step` on a summary
- `scripts/production/plan_state.py` — `counted` on summaries
- `scripts/production/the_list.py` — the facts in the saved row, and version 8
- `scripts/production/test_plan_state.py` — tests
- `scripts/production/test_the_list.py` — tests
- `scripts/production/fixtures/list_rows/rows.json` — the saved example rows
- `docs/as-built/the-list.md` — the facts in the index

**Workers:** 1 writer + 1 tester — the summary and the count change together.
- `impl` — `scripts/production/list_records.py`, `scripts/production/plan_state.py`, `scripts/production/the_list.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_plan_state.py`, `scripts/production/test_the_list.py`, `scripts/production/fixtures/list_rows/rows.json`

**State:** the List index, which the List can make again from the records.

**Constraints from prior phases:** Phase 5 gives the counted state. Phase 6 and Phase 7 write `part_of`. Phase 3 writes the steps only with the switch on.

**Acceptance gate:** `scripts.production.test_plan_state` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy, the first read of the index after the change makes no row again for an item with no step, no Plan approval and no `part_of`, and each count from the summaries equals the count from the full items.

### Phase 13 — The List saves the approval of a Plan from the page (step 22B, action)  · status: done

**Depends on:** Phase 6, Phase 12. Phase 8 depends on it.

#### Work Order

**Goal:** a List page action approves one revision of a Plan, sends each start message and gives the result of each line.

**Spec:**
1. The List action `approve-plan` calls `plan_approval.approve` with the text of the revision that the form names. The text comes from the saved copy `plan_approval.approved_text(keeper, revision)`.
2. The action uses the path of the other List actions: the form token, the hold for Undo, the List stop and the repeat with the same request.
3. The action sends the saved start message of each item that the approval started.
4. The producer of the Plan gets one message that lists the lines of `for_producer`. A repeated request sends no second message.
5. The reply gives the result of each line, also when a line failed.
6. No page shows the action. Phase 8 adds the buttons after nate's answer.

**Files:**
- `scripts/production/plan_approval.py` — the saved message to the producer
- `scripts/review_links/list_page.py` — the action, its form fields, its delivery and its reply
- `scripts/production/test_plan_approval.py` — tests of the message
- `scripts/review_links/test_list_page_plan_approval.py` — tests of the action
- `docs/as-built/the-list.md` — the action

**Workers:** 1 writer + 1 tester — the message and the action change together.
- `impl` — `scripts/production/plan_approval.py`, `scripts/review_links/list_page.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_plan_approval.py`, `scripts/review_links/test_list_page_plan_approval.py`

**State:** the items, the queue order and the Plan log, through `plan_approval.approve`, and one message in the log of the Plan.

**Constraints from prior phases:** `plan_approval.approve` is safe to repeat with the same request and gives one result for each line. A Working item gives its saved notice again only for the same request.

**Acceptance gate:** `scripts.production.test_plan_approval` and `scripts.review_links.test_list_page_plan_approval` pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on, one request makes the items and saves the messages one time, a second run of the same request adds nothing, and a request that a List stop held applies one time after the release.

### Phase 14 — A Plan names its document (step 26, link)  · status: done

**Depends on:** Phase 6 and commit e20790ed4c of sleepy. Phase 8 and `plan_tool.py save` of sleepy use it.

#### Work Order

**Goal:** a Plan item holds the path of its document, and one function reads it.

**Spec:**
1. `plan_document.document(plan)` gives the full path of the document on this machine, or `NoDocument.ABSENT`.
2. `plan_document.save_document(keeper, identity, document, run)` saves the path in `record_details["plan"]["document"]`. The saved text starts at the home folder (`~/...`), because both machines read the item.
3. The same List write changes the design field to "ready" when it still names the run. When it names another run or no run, the design stays and the path is saved.
4. A repeat changes nothing. Other keys in `record_details` stay.
5. No real item gets the field before workqueue writes that the handover facts of e20790ed4c are complete.

**Files:**
- `scripts/production/plan_document.py` — the read and the save
- `scripts/production/the_list.py` — the write beside `finish_design`
- `scripts/production/test_plan_document.py` — the tests
- `docs/as-built/the-list.md` — the field and its two functions

**Workers:** 1 writer + 1 tester — the module and its tests are separate files.
- `impl` — `scripts/production/plan_document.py`, `scripts/production/the_list.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_plan_document.py`

**State:** the header `record_details` and the design field of one Plan item.

**Constraints from prior phases:** `list_design.finish` holds the rule of the design. `new_records.RecordDetails` is a dictionary by record key.

**Acceptance gate:** `scripts.production.test_plan_document` and `scripts.production.test_record_details` pass, and the affected gate of the Delegation Context passes.

### Phase 15 — The save commit  · status: done

**Depends on:** the questions tip of sleepy, joined as `c228790712` of sneezy. It joins the last questions hash before its gate.

#### Work Order

**Goal:** a save that the server stored always finishes. When a message or an approval does not finish in one hour, the producer of the item gets one alert.

**Spec:** `/session/happy/workqueue-happy-phase-15/implementation_prompt.md` holds the full Spec of both workers.

**Workers:** 1 writer + 1 tester — the server code and its tests are separate files.
- `impl` — the files in `/session/happy/workqueue-happy-phase-15/implementation_paths.txt`
- `test` — the files in `/session/happy/workqueue-happy-phase-15/test_paths.txt`

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes.

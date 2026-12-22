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

**Depends on:** none

#### Work Order

**Goal:** one module records a step event once and calculates the Working count of an item. No page and no command uses it.

**Spec:**
Make `scripts/production/step_events.py`. It has pure functions on `ListItem`. It reads no file and takes no lock.

1. `record(item: ListItem, event: StepStarted, *, source: str, moment: datetime) -> ListItem` is the log adapter.
   - When the log has a `StepStarted` with the same `event_id`, return the same `item` object.
   - Else return the item with one more `ItemChange(moment, event, source)` at the end of its log.
   - An event with an older count, or with an earlier start time, also goes into the log. It is not refused.
   - Do not change `updated` or `unread_since`. A step is no news for nate.
2. `working_count(before: ListItem, after: ListItem) -> int` gives the count to store in `after`. The first row that matches gives the result:

   | Case | Count |
   | --- | --- |
   | `after` is not Working | `before.working_count` |
   | `before` is not Working | `before.working_count + 1` |
   | The type that `list_records.item_type` gives changed | `before.working_count + 1` |
   | Any other change | `after.working_count` |

3. `begin_again(item: ListItem) -> ListItem` adds one to the count of a Working item. It returns an item that is not Working with no change. Found work that returns the item to an earlier step uses it.

   The last row of the table keeps this increase when the common write stores the count. All other code leaves the count of `after` as it was in `before`. A type change together with `begin_again` adds one, not two.

The shown step has one calculation: `list_records.shown_step`. It is on main. Do not copy it and do not move it. Its rule: the event with the latest start time in the current Working count gives the step. With equal start times, the event that the log wrote last gives the step. An item that is not Working has no step.

Write `scripts/production/test_step_events.py`. Use in-memory items, as `scripts/production/test_readiness.py` does. Test each case through `record` and then `shown_step`:

- a repeated event id, with the same step and with a different step;
- a late event: it is written last and has an earlier start time;
- two events with equal start times;
- an event with an old count;
- each row of the count table;
- `begin_again` on a Working item and on an item that is not Working;
- `working_count(item, begin_again(item))` gives one more than the count of `item`;
- a close and a reopen: the step of the old count is not shown;
- a restart: save the item in the test List of `test_the_list.TheListTests`, load it, and send the same event again. The log keeps one event.

**Files:**
- `scripts/production/step_events.py` — new module
- `scripts/production/test_step_events.py` — its tests

**Workers:** 1 writer + 1 tester — split by file. The Spec gives each signature.
- `impl` — `scripts/production/step_events.py`
- `test` — `scripts/production/test_step_events.py`, from the Spec alone

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `scripts.production.test_step_events` and `scripts.production.test_list_format` pass, and the affected gate of the Delegation Context passes. A search finds no import of `step_events` outside its test.

### Phase 2 — The page words come from the definition (step 6B)  · status: todo

**Depends on:** none. Outside this plan: 5B and step 20 on main.

#### Work Order

**Goal:** each state, mark and type word on the pages comes from `config/workflow.conf`, and each page stays the same.

**Spec:**
1. `workflow.read()` gives a `Definition`. `Definition.shown(section, key)` gives one word. Read the definition one time for each page build. Do not read it for each row.
2. Replace the word of `ItemState`, `ItemMark` and `ItemType` only where a page shows it as text. In `list_page.py` these are the state badge, the mark pills, the type icon with its label, the type filter, the state note and the Turn into menu.
3. Keep the fixed `.value` in each stored record, `data-` attribute, form value, search key, script map and command argument.
4. The key of a member is its name in lowercase: `ItemMark.NEEDS_ME` gives `needs_me`.
5. This unit alone changes the shared record reader and save in this phase. Change them only when a page word needs it.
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

### Phase 3 — The List writes the count and the steps (step 21B, records)  · status: todo

**Depends on:** Phase 1. Outside this plan: step 20 on main.

#### Work Order

**Goal:** with the model switch on, each entry into Working starts a new count, and a tool can record a step.

**Spec:**
1. With `list_settings.Model.NEW`, each write that changes an item stores `step_events.working_count(before, after)`. With `Model.OLD`, the count does not change.
2. The entries into Working on the step 20 branch are `_change_locked`, `_prepare_scheduled_runs`, `_start_fields`, the Not fixed verdict and the reopen. Connect the common write, so that a new entry cannot miss the count. A write that does not go through `_change_locked` calls the same function.
3. Commit `70c25a9e62` of step 22A adds one to the count in `_start_item`, also with the switch off. The count has one source, `step_events`. If that line is on main, remove it in this phase.
4. The start of the work records the first step in the same write. The first step comes from `list_workflows.workflow(kind)`: code gives `WRITING`, study gives `INVESTIGATING`, task gives `TASK_WORKING`. Question and plan give no step.
5. The found-work answer "Add it to this item" calls `begin_again` and records the return step. A code item returns to `WRITING`. A Task with code work returns to `WRITING`, and a Task with no code work returns to `TASK_WORKING`. A study item returns to `INVESTIGATING`. The log shows why.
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
- `test` — `scripts/production/test_step_events.py`, `scripts/production/test_the_list.py`: each entry into Working with the switch on and off, a repeated event after a restart, and each found-work return through the common write, which adds exactly one

**State:** List records: the `working_count` field and `Step started` log entries, only with the model switch on.

**Constraints from prior phases:** `step_events.record` gives the same object for a repeated event id. `step_events.working_count` is the only rule for the count. `list_records.shown_step` is the only calculation of the shown step.

**Acceptance gate:** `scripts.production.test_step_events` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy with real histories, 20 units record steps at the same time; the report gives the lock time. With the switch off, a start, a close and a reopen write the same record as before.

### Phase 4 — The List page shows the step (step 21B, page)  · status: todo

**Depends on:** Phase 2, Phase 3

#### Work Order

**Goal:** with the model switch on, a Working item shows its step on the List page.

**Spec:**
1. First look for an approved picture that shows the same control, and use the same control. Before the code, make one dark desktop picture and send its path to workqueue. simone looks at it. The code follows the approved picture.
2. The page calls `list_records.shown_step`. An item with no step shows only its state.
3. The word comes from `steps.<step>.shown` in `config/workflow.conf`, through the reader of `workflow.py`.
4. The list row reads `ListSummary`, not the full log. Add the shown step to the summary in the List projection, so that a page build reads no item log.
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
- `test` — `scripts/production/test_workflow.py`, `scripts/review_links/test_list_page.py`: each step word, an item with no step, and the switch off

**State:** the List projection cache

**Constraints from prior phases:** Phase 2 gives one word reader for each page build. Phase 3 writes the count and the steps only with the switch on.

**Acceptance gate:** `scripts.production.test_workflow` and `scripts.review_links.test_list_page` pass, and the affected gate of the Delegation Context passes. A browser picture from a sealed copy with the switch on agrees with the approved picture. With the switch off, the page HTML is the same as before.

### Phase 5 — The counted state of a Plan (step 22A)  · status: todo

**Depends on:** none

#### Work Order

**Goal:** one calculation gives the state, the mark and the count of an approved Plan from its items.

**Spec:**
Make `scripts/production/plan_state.py`. It has pure functions and no write.

- `counted(plan: ListItem, items: Iterable[ListItem]) -> PlanCount` is the one public function. It keeps only the items whose `part_of` is the number of the plan.
- `PlanCount` is a frozen dataclass with four fields: `state: ItemState`, `needs_me: bool`, `closed: int` and `total: int`. `closed` counts only the items with the state Closed.
- Its property `text` gives `<closed> of <total> closed`, for example "7 of 19 closed". A plan with no items gives "0 of 0".
- `needs_me` is true only for the row "One or more items, no open item, and no item was delivered".
- An item with the stored state Delivered was delivered, also when its log has no such entry.
- A New plan, and a plan that nate closed, keep their stored state.
- A plan is approved when its log has a `PlanApproved` entry, or when its stored state is not New.
- Nothing stores the counted state. Nothing closes a plan by itself.
- "Was delivered" comes from the log: a `FieldChange` whose `state` is Delivered.

The table of plan version 7, section 4:

The counted state after approval. An item is "open" when it is New, Queued, Working or Scheduled. Delivered and Closed items are "finished". "Was delivered" is read from the item's log, so a later Close does not erase it.

| Items of the plan | Plan shows |
| --- | --- |
| One or more items Working | Working |
| No item Working, one or more open | Queued (a Scheduled item counts as open) |
| No open item, and one or more items was delivered | Delivered; nate closes it |
| One or more items, no open item, and no item was delivered (each was closed without delivery) | Queued, with the mark Needs me. nate closes the plan. Nothing closes it automatically (decision 5). |
| No items yet | Queued, with "0 of 0" and no mark, until its producer adds an item (decision 5). |
| A new item is added to a Delivered plan | The plan counts again from its items |
| nate closes the plan | Closed; its items stay as they are |

**Files:**
- `scripts/production/plan_state.py` — new module
- `scripts/production/test_plan_state.py` — one test for each row of the table

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/plan_state.py`
- `test` — `scripts/production/test_plan_state.py`, from the table alone

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `scripts.production.test_plan_state` passes with each row of the table, and the affected gate of the Delegation Context passes.

### Phase 6 — The approval of a Plan (step 22B, service)  · status: todo

**Depends on:** Phase 5. Outside this plan: the List functions of step 22A, and `scripts/direct/plan_sequence.py` of step 26A, on main.

#### Work Order

**Goal:** one operation approves a revision of a plan document, makes the missing items and applies nate's button to each line.

**Spec:**
Make `scripts/production/plan_approval.py` with `approve(keeper, identity, text, button, request) -> PlanApprovalResult`. `button` is "Work on now" or "Add to queue".

1. `plan_sequence.read(text)` gives the lines, the numbers, the lines with no number, the repeated numbers and the revision. The revision is the SHA-256 of the text.
2. Save a copy of the text first, under the revision. Then write `PlanApproved(revision, button)` in the log of the Plan. Then process each line in order.
3. Make a missing item with `the_list.add(..., number=ReservedNumber(N))`: Queued, `part_of` the Plan, with the "after item N" links of its line.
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
| Working, Scheduled, Delivered or Closed | No change | No change |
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
- `scripts/production/test_plan_approval.py` — the 11 cases, each button row with both buttons, and a stop after each write
- `scripts/production/queue_order.py` — one operation that puts several items on top in their order

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/plan_approval.py`, `scripts/production/queue_order.py`
- `test` — `scripts/production/test_plan_approval.py`, from the two tables

**State:** List records, queue order files, and one stored copy of each approved plan text.

**Constraints from prior phases:** Phase 3 counts each start, so this module does not change the count. Phase 5 calculates the state of the Plan, so this module stores no Plan state.

**Acceptance gate:** `scripts.production.test_plan_approval` passes, and the affected gate of the Delegation Context passes. On a sealed copy, an approval that stops after each write and runs again gives the result of one full run, with no second item.

### Phase 7 — A container becomes a Plan (step 22B, conversion)  · status: todo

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
- `scripts/production/plan_state.py` — a Plan that came from a sequence
- `scripts/production/test_plan_state.py` — its tests
- `scripts/production/test_the_list.py` — tests of the conversion
- `docs/as-built/the-list.md` — the conversion

**Workers:** 1 writer + 1 tester — the conversion is one operation.
- `impl` — `scripts/production/the_list.py`, `scripts/production/plan_state.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_plan_state.py`, `scripts/production/test_the_list.py`: each source type, with a sequence and without one, and a second run

**State:** List records: the type, the owner and `part_of`.

**Constraints from prior phases:** `plan_state.counted` is the only calculation of the Plan state. Phase 6 makes items with `part_of`.

**Acceptance gate:** `scripts.production.test_plan_state` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy, the conversion of a real container changes no state, owner or place of its items.

### Phase 8 — The Plan on the List page (step 22B, page)  · status: todo

**Depends on:** Phase 4, Phase 6, Phase 7

#### Work Order

**Goal:** with the model switch on, nate sees the count of a Plan, approves a New Plan and sees the result of each line at once.

**Spec:**
1. First look for an approved picture that shows the same control, and use the same control. Before the code, make one dark desktop picture: a New Plan with its buttons, an approved Plan with its count, and the result of each line. Send its path to workqueue.
2. A New Plan has the buttons "Work on now", "Add to queue" and "Close". Each word comes from the definition.
3. An approved Plan shows the state, the mark and the count of `plan_state.counted`.
4. The press shows at once that the approval runs. The page then shows the result of each line. On a failure, it shows the lines that are done and the error. nate presses the button again.
5. `serve.py` gets one route. The route calls `plan_approval.approve` with the text of the revision that the page showed, and it uses the request id of the page for a repeat. The route follows the List stop, as each other List action does.
6. The page never decides a state or a result.

**Files:**
- `scripts/review_links/list_page.py` — the buttons, the count and the results
- `scripts/review_links/serve.py` — the approval route
- `scripts/review_links/test_list_page.py` — tests of the page
- `scripts/review_links/test_serve_plan_approval.py` — tests of the route
- `docs/as-built/the-list.md` — the Plan on the page

**Workers:** 1 writer + 1 tester — the page and its route change together.
- `impl` — `scripts/review_links/list_page.py`, `scripts/review_links/serve.py`, `docs/as-built/the-list.md`
- `test` — `scripts/review_links/test_list_page.py`, `scripts/review_links/test_serve_plan_approval.py`: both buttons, a repeated request, a failure in the middle, and the switch off

**State:** the held List requests of the server, through the List stop of 5B.

**Constraints from prior phases:** `plan_approval.approve` is safe to repeat and gives one result for each line. `plan_state.counted` gives the state, the mark and the count. The words come from the page word reader.

**Acceptance gate:** `scripts.review_links.test_list_page` and `scripts.review_links.test_serve_plan_approval` pass, and the affected gate of the Delegation Context passes. In the browser of a sealed copy, both buttons work, and a press during a List stop applies one time after the release. With the switch off, the page HTML is the same as before.

### Phase 9 — The owner alone (step 25, page and work read)  · status: todo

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

**State:** none

**Constraints from prior phases:** the Plan page of Phase 8 shows no Unit value.

**Acceptance gate:** `scripts.review_links.test_list_page` and `scripts.production.test_the_list` pass, and the affected gate of the Delegation Context passes. On a sealed copy with the switch on, no page shows a Unit value and each drag is saved.

### Phase 10 — The owner report (step 25, report)  · status: todo

**Depends on:** none

#### Work Order

**Goal:** a read only report gives each producer the open items whose Unit value names another unit than the owner.

**Spec:**
Make `scripts/production/owner_report.py`. It reads the List and the staff file and writes no record.

1. `UnitMeaning` is a `StrEnum` with one member for each result: `EMPTY`, `OWNER`, `OWN_PRODUCTION`, `OTHER_UNIT` and `NOT_RESOLVED`. They are rows 1 to 5 of the table. Row 6 is no result: a name that a unit and a worker have resolves to the unit.
2. `resolve(value: str, owner: ItemOwner, record: staff.StaffSnapshot) -> UnitMatch` gives the meaning and the staff row. Try the staff ID first, then the owner's current name, then the current name of a unit. When two units have the name, the unit whose parent is the owner is correct. With no such unit, the value is not resolved.
3. `OWN_PRODUCTION`: the parent of the unit is the owner. `OTHER_UNIT`: each other staff row. The report does not read the meaning of the Next step. The producer reads it and decides.
4. `owner_report(items: Iterable[ListItem], record: staff.StaffSnapshot) -> OwnerReport` is a pure function. `OwnerReport.counts` has the count of each `UnitMeaning`. `OwnerReport.entries` has one entry for each item of rows 3 to 5, in the order of the producer and then of the item number. Each entry has the item number, the title, the producer, the owner, the Unit value, the `UnitMatch` and the Next step.
5. An open item is an item that is not Delivered and not Closed.
6. The command `~/.claude/scripts/lib/py scripts/production/owner_report.py` reads the records with `list_records.scan_list_records()` and the staff file with `staff.snapshot()`. It prints the counts, then the entries under the name of each producer.
7. The report changes no owner and proposes none.

| # | Unit value of an open item | Count on Dec 19 | In the owner report | What the cutover does |
| --- | --- | --- | --- | --- |
| 1 | Empty | 1,057 | No | Nothing |
| 2 | Names the owner, by staff ID or by current name | 769 | No | Nothing |
| 3 | Names a unit of the owner's production; the owner is the showrunner (item 1154) | 70 | Yes, with the Next step | Nothing. The showrunner keeps the item and gives the work to its unit, as today (section 4, "What changes in the tools", point 5). |
| 4 | Names a unit outside the owner's production (item 1142), or a unit that the Next step does not name as the next worker (item 2576) | 4 | Yes, with the Next step | Nothing |
| 5 | Names no row of the staff file: an old name or free text | 10 | Yes, as "not resolved" | Nothing |
| 6 | A name that two rows have (a unit and a worker) | In rows 3 and 4 | As its unit row; the writer stores only unit names (`the_list.py:2848-2850`) | Nothing |

**Files:**
- `scripts/production/owner_report.py` — new module and its command
- `scripts/production/test_owner_report.py` — one test for each row, and the cases of items 1142, 1154 and 2576 as in-memory items
- `docs/as-built/the-list.md` — the report

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/owner_report.py`, `docs/as-built/the-list.md`
- `test` — `scripts/production/test_owner_report.py`, from the table

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `scripts.production.test_owner_report` passes, and the affected gate of the Delegation Context passes. On a sealed copy of the real records, the counts of the five meanings add up to the number of open items, and items 1142, 1154 and 2576 are in the report when they are open. On Dec 22 the unit of each of the three is in the production of its owner, so the meaning is `OWN_PRODUCTION`. The owner of each item is the same before and after the run.

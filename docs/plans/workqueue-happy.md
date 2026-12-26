# happy: the model on the List page

> **Status: IMPLEMENTED — all phases are on main.** List 1103: steps 21A, 6B, 21B, 22A (counted state), 22B and 25 of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`

## Source

2026-12-22 11:15 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-happy.md and do its steps in order. Start with step 4 (read only) and step 21A.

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
  - The real List uses the new model. With `Model.OLD`, no phase changes a record, a page or a send.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A new thing that nate sees gets one dark desktop picture before its code. The path goes to workqueue. Source: `unit-rules.md`.
  - A new record field or log form needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
- **Fresh facts:** Phases 2 to 4 and 6 to 9 change files that sdlc steps 5B, 12, 18, 19 and 20 also change. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts of the phase.

## Phases

### Phase 1 — Step events (step 21A)  · status: done

#### As-built

`scripts/production/step_events.py` has three pure functions on `ListItem`. It reads no file and takes no lock. `the_list.py` uses it in each write that can start work.

- `record(item, event, *, source, moment) -> ListItem` adds a `StepStarted` to the end of the log. When the log already has the event id, it returns the same `item` object. It accepts an event with an old count or an earlier start time. It does not change `updated` or `unread_since`.
- `working_count(before, after) -> int` gives the count to store. An `after` that is not Working keeps the count of `before`. An entry into Working, or a change of the type, gives the count of `before` plus one. Each other change keeps the count of `after`.
- `begin_again(item) -> ListItem` adds one to the count of a Working item. It does not change another item.

**Files:**
- `scripts/production/step_events.py` — the three functions
- `scripts/production/test_step_events.py` — repeated, late, equal-time and old-count events, each count rule, a close and a reopen, and a restart

**Binds later work:** `list_records.shown_step` is the only calculation of the shown step. `working_count` is the only rule for the count. A type change together with `begin_again` adds one, not two.

**Gotchas:** compare the type with `list_records.item_type`, not with the field `item_type`. A report and a question give their own type.

### Phase 2 — The page words come from the definition (step 6B)  · status: done

#### As-built

The List pages and the org chart show each state, mark and type with its word from `config/workflow.conf`.

- `workflow.read() -> Definition` reads the words. `Definition.word(member)` gives the word of an `ItemState`, an `ItemMark` or an `ItemType`. A missing or blank live word uses the word of the repository file.
- `workflow.FIXED` holds the fixed `.value` of each member and reads no file.
- A page build reads the definition one time and passes it to the functions that make the text.
- Records, `data-` attributes, form values, search keys and command arguments keep the fixed values.

**Files:** `scripts/production/workflow.py`, `scripts/review_links/list_page.py`, `scripts/review_links/org_chart.py`. The section "List pages" of `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** `item_log` has the default `workflow.FIXED`. A call that shows its text must pass the definition.

### Phase 3 — The List writes the count and the steps (step 21B, records)  · status: done

#### As-built

With `list_settings.Model.NEW`, each entry into Working starts a new count and records the first step in the same write. A type change in Working does the same.

- `step_events.transition` and `step_events.created` add the count and the step. `first_step(kind)` follows the workflow of the type.
- `the_list.record_step(keeper, identity, event, *, source) -> ListItem` is the write path for a tool. It writes nothing for a repeated event ID, an item that is not Working, or an event with a different count.
- The found-work answer "Add it to this item" gives a return step. A return from a later step adds one to the count.

**Files:** `scripts/production/step_events.py`, `scripts/production/the_list.py`. `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** a new write that can move an item into Working outside `_change_locked` must call `_work_change` or `created`. Else the item gets no count and no first step. A tool must use the same event ID and start time for a retry.

### Phase 4 — The List page shows the step (step 21B, page)  · status: done

#### As-built

With the new model, a Working item shows the word of its step on the List page. An item with no step shows only its state.

- The published page reads `ListSummary.step`. For a full record, the page calls `list_records.shown_step`.
- The word comes from the `steps` section of `config/workflow.conf`.

**Files:** `scripts/review_links/list_page.py`, `scripts/production/workflow.py`, `scripts/production/list_records.py`. `docs/as-built/the-list.md` holds the present rules.

### Phase 5 — The counted state of a Plan (step 22A)  · status: done

#### As-built

`scripts/production/plan_state.py` calculates what the List shows for a Plan. It is pure and has no write. The List page and the work read use it.

- `counted(plan: ListItem | ListSummary, items: Iterable[ListItem | ListSummary]) -> PlanCount` counts only the items whose `part_of` is the number of the plan.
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

#### As-built

`scripts/production/plan_approval.py` applies one button, "Work on now" or "Add to queue", to one revision of a plan document. The revision is the SHA-256 of the exact text.

- `approve` is the only entry. The caller holds the List admission. With the old model, it writes nothing.
- The approved text stays at `<state root>/<keeper>/approved-plans/<revision>.md`.
- A repeat of the same request keeps each saved result and starts nothing a second time. `scripts/production/plan_press.py` holds the last press and its results.
- A line that cannot finish does not stop the other lines. The producer of the Plan gets the lines that need a correction.

**Files:** `scripts/production/plan_approval.py`, `scripts/production/plan_press.py`, `scripts/production/queue_order.py`, `scripts/production/the_list.py`. The section "Plan approval" of `docs/as-built/the-list.md` holds the order of the writes and the result of each line.

**Gotchas:** a changed line end gives a different revision.

### Phase 7 — A container becomes a Plan (step 22B, conversion)  · status: done

#### As-built

`the_list.make_plan(keeper, identity, items, request) -> ListItem` makes a Plan from an item and puts a sequence of items into it. The item keeps its number.

- With no items, the Plan is New and belongs to its producer. With items, each item gets `part_of`, and the last write stores the Plan as Queued.
- Each item keeps its state, its owner and its queue place. An After link of an item to its own Plan is removed, with the reason in the log.
- After a stop, the same call continues.
- `scripts/production/item_words.py` holds `ItemState`, `ItemMark` and `ItemType`, so the List records and the New item dialog have no import cycle.

**Files:** `scripts/production/the_list.py`, `scripts/production/item_words.py`. The section "Turn into" of `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** give the item numbers. `make_plan` does not find them from the After links. It writes no plan document.

### Phase 8 — The Plan on the List page (step 22B, page)  · status: done

#### As-built

With the new model, the List page shows a Plan with its counted state, its Needs me mark and its count, for example "7 of 19 closed". The open Plan lists its items, its buttons and the result of each line.

- `scripts/review_links/plan_panel.py` builds the panel. `plan_state.counted` calculates from the summaries, so a changed item needs no write to its Plan.
- "Work on now" and "Add to queue" show while `plan_document.awaits_press` is true. That is a revision that no press and no owner move saved.
- The press uses the signed List action `approve-plan`. It has no route of its own in `serve.py`. The server repeats a press that is still open, also after a restart.
- An open press gives one alert to the producer of the Plan after `save.receipt_alert_minutes`.

**Files:** `scripts/review_links/plan_panel.py`, `scripts/review_links/list_page.py`, `scripts/production/plan_press.py`, `scripts/production/plan_state.py`. The section "Plan approval" of `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** `plan_panel._revision` controls when an open panel refreshes. A new fact in the panel needs a place in it.

### Phase 9 — The owner alone (step 25, page and work read)  · status: done

#### As-built

With the new model, the queue and the work read select items by the owner alone, and the item log shows a Unit value with the label "Owner". The record keeps its Unit value.

- `queue_move.complete_order` adds the Queued items without a saved place to the end of the order before a drag. So each drag on the Org chart is saved.
- `the_list.move_before` accepts two items in different List folders.
- A Plan has no place in the queue and no grip.

**Files:** `scripts/production/queue_move.py`, `scripts/production/the_list.py`, `scripts/review_links/org_chart.py`, `scripts/review_links/list_page.py`. The section "Work queue" of `docs/as-built/the-list.md` and the section "Org chart view" of `docs/as-built/review-links.md` hold the present rules.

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

#### As-built

The New item dialog, the console, the org chart script, the List search and the messages of the server use the words of `config/workflow.conf`. The stored values and form values stay fixed.

- `list_page.search_labels(definition) -> SearchLabels` gives the search text of each state and mark to Python and to the browser. A search for the shown word finds the item.
- `studio_page.org_script(heading)` takes the JavaScript expression of the heading.
- A message reads its word at the place that makes the message.

**Files:** `scripts/review_links/new_item_dialog.py`, `scripts/review_links/console.py`, `scripts/review_links/studio_page.py`, `scripts/review_links/list_page.py`, `scripts/review_links/review_submissions.py`, `scripts/review_links/serve.py`, `scripts/review_links/list_question_delivery.py`.

### Phase 12 — The List index holds the step and the Plan facts (steps 21B and 22B, records)  · status: done

#### As-built

A saved List row holds the step and the Plan facts. A page can show a step or count a Plan with no read of an item log.

- `ListSummary` has `step`, `part_of`, `delivered_in_plan` and `plan_approved`.
- `plan_state.saved_work_facts(item) -> SavedWorkFacts` calculates the facts from the full record. `plan_state.approved`, `was_delivered` and `counted` accept a `ListItem` or a `ListSummary` and give the same result.
- `_LIST_PROJECTION_VERSION` in `the_list.py` is the version of the saved row. The reader uses an older row again only when its record shows that no fact is missing.

**Files:** `scripts/production/list_records.py`, `scripts/production/plan_state.py`, `scripts/production/the_list.py`. `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** a new fact in the saved row needs a new version and a rule for the older rows. A summary keeps an earlier delivery only for an item of a Plan.

### Phase 13 — The List saves the approval of a Plan from the page (step 22B, action)  · status: done

#### As-built

The List action `approve-plan` in `scripts/review_links/list_page.py` approves one revision of a Plan.

- The form has the usual List fields and `revision`. `words` is "Work on now" or "Add to queue".
- The action reads the text from `plan_approval.approved_text`, so the page saves the text that it shows before the press.
- It sends the saved start message of each started item and one message to the producer. A failed send does not stop the next send. A repeat sends only the messages that are not sent.

**Files:** `scripts/review_links/list_page.py`, `scripts/production/plan_approval.py`. The section "Plan approval" of `docs/as-built/the-list.md` holds the present rules.

### Phase 14 — A Plan names its document (step 26, link)  · status: done

#### As-built

`scripts/production/plan_document.py` saves and reads the path of the document of a Plan, in `record_details["plan"]["document"]`.

- `document(plan)` gives the full path on this machine, or `NoDocument.ABSENT`. It does not check that the file exists.
- `save_document` saves `~/...` for a path in the home folder. It keeps each `..`, because its removal after a link folder can name another file.
- `the_list.link_document` does the write. It sets the design to ready only when the design is started and names the run.

**Files:** `scripts/production/plan_document.py`, `scripts/production/the_list.py`. The section "Plan approval" of `docs/as-built/the-list.md` holds the present rules.

**Gotchas:** `link_document` does not check the item type. The caller gives a Plan.

### Phase 15 — The save commit  · status: done

#### As-built

A save that the server stored always finishes. The server repeats the stored request, also after a restart. When a message or a save stays open for `save.receipt_alert_minutes`, the producer of the item gets one alert.

- `scripts/review_links/send_hold.py` holds the stored requests and their tries. `scripts/review_links/save_receipts.py` holds what an interrupted action finished.
- `scripts/review_links/receipt_alert.py` checks the open saves and the messages without a receipt, and sends the alert.

**Files:** the three files above, and `scripts/review_links/serve.py`, `scripts/review_links/change_page.py` and `config/review_links.conf`. The sections "Save log and recovery" and "Receipts for held saves" of `docs/as-built/review-links.md` hold the present rules.

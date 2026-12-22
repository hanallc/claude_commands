# sleepy: plans and agent commands

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 22A (the List functions), 26A, 26B, 27A, 27B, 32, 33, 34A and 34B of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`, `docs/as-built/showrunner-automation.md`

## Source

2026-12-22 16:47 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-sleepy.md and do its steps in order.

## Delegation Context

- **Project:** the agent side of the List in the Claude commands repository. This unit makes the plan tool, the unit queue commands and the agent start read their work from the List.
- **Project started:** 2026-12-22T09:55:35.863+00:00
- **Stack:** Python 3.13, `unittest`, `basedpyright` with zero errors and zero warnings, and Markdown command files.
- **Layout:** `scripts/production/` (List operations, unit queue), `scripts/direct/` (plan tools), `scripts/berth/` (Work Order reader), `scripts/hooks/` (session hooks), `scripts/style/` (style tickets), `commands/`, `docs/`.
- **Key files:**
  - `scripts/production/the_list.py` — List operations. `_change_locked` is the common write. `_wait_after`, `_link_edit`, `queue_item` and `start_item` are on main.
  - `scripts/production/list_records.py` — the record types. `QueueDone(row)` is on main.
  - `scripts/production/unit_queue.py` — `/unit:queue`. Its writers hold the queue file lock, then List admission.
  - `scripts/production/queue_order.py` — the queue order of each owner.
  - `scripts/list_stop/admission.py` — `operation()` and `@admitted`.
  - `scripts/direct/plan_history.py` — `MARKDOWN_FENCE_PATTERN` and the phase reader.
- **Test lanes:** none. Each Python test is beside its source, as `test_<module>.py`. The Work Order tests are in `scripts/berth/tests/`.
- **Build:** none. Python has no build step.
- **Test:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite>/<file>.py`. Run one test at a time.
- **Lint:** `basedpyright <changed Python files>`. The footer reads `0 errors, 0 warnings, 0 notes`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`. Commit the candidate and merge main first.
- **Invariants:**
  - The model switch stays off on the real List. No owner has a queue map before its move, so each command works as before until then. Source: plan version 7, section 5, Stage 4.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - Lock order: the unit queue lock, List admission, the queue order lock, the List lock. Source: `docs/as-built/list-stop.md` and `queue_item`.
  - A new record field or log form needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
  - A change of a work folder or its name changes the cleanup of ended work in the same commit. Source: plan version 7, "Rules for each step".
- **Fresh facts:** Phases 5 to 14 use code that other units have not written. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts of the phase.

## Phases

The owner move of steps 27A and 27B came to this unit on Dec 23. It has Phases 9 and 10. The old Phases 9, 10, 11 and 12 are now Phases 11, 12, 13 and 14.

### Phase 1 — The four List functions (step 22A)  · status: done

#### As-built

`scripts/production/the_list.py` has four functions for a unit queue whose entries are List items.

- `reserve_numbers(keeper, count) -> tuple[ReservedNumber, ...]` reserves item numbers in order, with no item. A number that gets no item stays unused.
- `add(..., number=ReservedNumber(n))` makes the item with that number. It refuses a number that was not reserved and a number whose item exists.
- `wait_after(keeper, identity, befores, words, *, source) -> ListItem` saves all After links in one write. A link alone sets no Blocked mark on a Queued item. Words for work with no item always go into the next step and set the Blocked mark. A repeat writes no log entry. A circle is refused.
- `end_queue_row(keeper, identity, row, end, *, owner, made, source) -> ListItem` writes the `QueueDone(row)` entry and the item change together. `QueueRowEnd.OPENED` starts the owner's Queued item. `QueueRowEnd.REMOVED` closes a New or Queued item that the row made and the owner still owns.
- `queue_row_ended(item, row) -> bool` tells if the item has the entry of the row.

A start does not change `working_count`; `step_events.py` owns that count. When only the entry is added, the item keeps its fields and its unread mark.

**Files:**
- `scripts/production/the_list.py` — the functions
- `scripts/production/test_the_list.py` — their tests
- `docs/as-built/the-list.md` — what the functions do

**Binds later work:** The names and signatures above. Words always set the Blocked mark, also on a Queued item with a link.

**Gotchas:** A stop between the close of an item and the start of its followers leaves the followers Blocked. Each close of an item has this gap. Step 23A removes the automatic start.

**Ruled out:** A second start of the followers in the retry of `end_queue_row`: it can start an item too early.

### Phase 2 — The reader of a sequenced plan, with the owner (step 26A)  · status: done

#### As-built

`scripts/direct/plan_sequence.py` is a pure module that reads a plan document as a sequence of List items.

- `read(text) -> SequencedPlan` raises no error. The result has `text`, `lines`, `unread_lines`, `revision` (the SHA-256 of the text), `numbers`, `without_number` and `repeated_numbers`.
- `PlanLine` has `number: int | None`, `title`, `after: tuple[int | LineTitle, ...]`, `owner: str | None` and `body`.
- A line starts with `### Item — <title>` or `### Item <number> — <title>`. It has exactly one `**After:**` line. It can have one `**Owner:** <staff name>` line. No owner line and `**Owner:** none` both give `None`.
- `unread_lines` holds each line that does not follow the form, as `UnreadLine(text, reason)`, in document order. Two owner lines, or an empty owner, make a line unread. The good lines stay in `lines`.
- `order_problems(plan) -> tuple[OrderProblem, ...]` lists each repeated number, each After title that does not name exactly one good line, and each line that comes before the work that it waits for. `OrderProblem` has `title` and `reason`.
- `SequencedPlan.with_numbers(numbers) -> str` gives the new numbers in line order and changes After titles to item numbers. It keeps the text of an unread line, the owner line, and a title that names no single good line.

**Files:**
- `scripts/direct/plan_sequence.py` — the reader
- `scripts/direct/test_plan_sequence.py` — its tests

**Binds later work:** `plan_tool.py save` prints `unread_lines` and `order_problems` for the producer. It does not refuse them. The reader does not look for an owner name in the staff records; the approval does that.

**Gotchas:** Text in a code fence is not read. An After list must match the form as a whole. If it does not, the line is unread, so `with_numbers` cannot change it.

**Ruled out:** A refusal of a bad line (`PlanError`, `check_order`): simone ruled that a bad line is listed and not refused.

### Phase 3 — The unit queue commands act on the List (step 26A)  · status: done

#### As-built

`/unit:queue` acts on List items for an owner that has a queue map. Each other owner keeps its old queue file.

- `unit_queue_map.map_path(owner) -> Path` names the map `<staff id>.list.json`. `read(owner) -> tuple[QueueRow, ...] | WorkSource` gives the rows, or `WorkSource.OLD` with no map file. `save(owner, rows)` writes the map, and its first write moves the work source to the List.
- `QueueRow.item` is a `NamedItem` (it existed before the row), a `MadeItem` (the row made it; it can be pending), or `NotMoved.DROPPED`.
- `unit_queue_list.run(command, owner, rows, words, after) -> list[str]` does one command. An add that makes an item is three writes: the pending row, the item, its place. Each command first finishes a pending row and removes stale places from the queue order.
- An add resolves its `--after` work before it reserves a number, so a reference that fails leaves no row.
- `unit_queue.py` reads the work source after the queue lock and the List admission are held. `show` for an owner with no map takes neither. `rename_dependencies` passes over each map and each owner that has one.

**Files:**
- `scripts/production/unit_queue.py` — the command, and the choice of the work source
- `scripts/production/unit_queue_map.py` — the map
- `scripts/production/unit_queue_list.py` — the commands on the List
- `scripts/production/test_unit_queue_list.py`, `scripts/production/test_unit_queue.py` — their tests
- `commands/unit/queue.md`, `docs/as-built/showrunner-automation.md`, `docs/as-built/list-stop.md` — the commands, the map file and the admission of `show`

**Binds later work:** A map file is the only sign that the work source is the List. `unit_queue_map.read` needs the queue lock and the List admission. The item of a phase of another unit comes from `work_record.read` on its work folder.

**Gotchas:** The `phase_started` event has no item. `docs/as-built/staff-accessors.md` must name each new program that reads the staff file.

**Ruled out:** `admission.operation()` directly in `unit_queue.py`: `@admitted` also permits a sandbox that cannot write the state folder.

### Phase 4 — The plan tool and the plan commands (step 26A)  · status: done

#### As-built

`scripts/direct/plan_tool.py` gives a sequenced plan its List numbers, and the plan commands know the format.

- `format` prints `sequenced` when the owner of the session has a queue map file, else `phased`. It tests only that the file exists.
- `show --plan <document>` prints the revision and each line, with its owner or "no owner".
- `save --plan <document>` works in place, under List admission. It reserves one number for each line that has none and writes the numbers. It compares the text again directly before the rename. If the text changed, it reads the text again and uses the reserved numbers first. It does not write a document with no new line.
- `save` refuses no text. It prints one line for each problem: a repeated number, a number with no item, a line before the work that it waits for, an After title that names no single line, and a line that does not follow the form.
- `save` changes only a missing number and an After title that names one line. It makes both changes also when the line has another problem.
- `plan_sequence.UnreadLine` is `(text, reason, number)`, so a new line never gets the number of an unread line. An After field with no title to change keeps its exact text.
- `scripts/berth/work_order.py` accepts `### Item <number>` as it accepts `### Phase <number>`. It ignores each heading in a code fence.

**Files:**
- `scripts/direct/plan_tool.py`, `scripts/direct/test_plan_tool.py` — the command and its tests
- `scripts/direct/plan_sequence.py`, `scripts/direct/test_plan_sequence.py` — the number of an unread line
- `scripts/berth/work_order.py`, `scripts/berth/tests/test_work_order.py` — the Item heading
- `docs/direct_plan_format.md` — the sections "Sequenced plan" and "Save"
- `docs/direct/compose_work_order.md` — the item as the phase id
- `commands/plan/phase_review.md`, `commands/plan/shrink.md`, `commands/plan/to_as_built.md`, `commands/plan/to_phased_plan.md`, `commands/unit/direct.md` — the sequenced format
- `docs/as-built/staff-accessors.md` — the row of the plan tool

**Binds later work:** An item starts with `--item L<number>` and no `--plan-doc`. The recorder reads only Phase headings from a plan document. Existing phased plans keep their format.

**Gotchas:** A number with no item is normal before the approval of the plan. A reserved number that no line uses stays unused. Link a new document to its item after the save.

**Ruled out:** A save from a second file with a revision argument (`--from`, `--revision`): the in-place form replaced it. A lock for two saves of one document at one moment: the compare before the rename is the approved form.

### Phase 5 — A role takes its work from the List (step 26B)  · status: todo

**Depends on:** Phase 3, Phase 4. Outside this plan: steps 22B and 23B on main.

#### Work Order

**Goal:** an owner whose work source is the List reads its next work from the work read at each start, resume and compaction.

**Spec:**
1. Use the work read of step 23. Do not calculate readiness, place or reason a second time. Its interface is final (workqueue, 2026-12-22, step 23A):
   - `work_read(owner, items, *, order, now, zone, style_items=frozenset()) -> tuple[WorkRow, ...]`.
   - `WorkRow` has `item`, `state`, `case`, `action`, `place` (the rank from 1, or `NoPlace.NOT_IN_QUEUE`), `reasons` and `step`.
   - `WorkCase`: `PLAN`, `SCHEDULED`, `HELD`, `STYLE`, `WORKING`, `READY`, `NOT_READY`, `DESIGN_NEEDED`, `DESIGN_STARTED`, `WAITS_FOR_BUTTON`.
   - `WorkAction`: `NOTHING`, `CONTINUE`, `TAKE`, `TAKE_STYLE_TICKETS`, `TAKE_DESIGN`, `CONTINUE_DESIGN`.
   - Give the whole List in `items`, because the count of a Plan needs its member items. `order` is the queue order of the owner.
   - The function is pure. It reads no file and no clock, and it sets no mark.
   - Step 23B of sneezy gives `owner_work.read(owner)` and `owner_work.take(…)` in `scripts/production/owner_work.py` (workqueue, 2026-12-22). Use them, not `the_list.work_read`. `the_list.py queue --owner` stays the one read command.
2. At a start, a resume and a compaction, the session text of a moved owner shows its work read. Rows and actions are those of the work read tables of plan version 7, section 2.
3. A role reads the List again when it gets the "ready" message or the "given to you" message.
4. The unit director takes its item with the take of step 23. The start sets Working and its first step. The review pass sets Reviewing, the test gate sets Testing, the checkpoint sets Merging, and the live proof sets Proving. Each tool calls `the_list.record_step` of step 21B with one event id and one start time, also for a retry. No agent types a step.
5. `unit_phases.py` and `stop-direct-continue.py` use the work read when the work source is the List. With no map file they read the old queue, as on main.
6. An owner with no map file sees no change.
7. No record field marks a style item, so `work_read` gets their numbers in `style_items`. One place of this phase makes the call for each reader. It gives an empty set until Phase 8.
8. A sequenced plan starts its item with `start-phase --phase-id <number> --item L<number>` and no `--plan-doc`. Give this form in each document that shows the start command. The recorder refuses `--plan-doc` for a document that has only Item headings.
9. A step event needs the item of its phase. `pass_record.py` writes the events and does not name the item. `work.json` of the phase has it. Connect the review, test gate, checkpoint and live proof events to `the_list.record_step` with that item. When step 21B is on main, the planning run before the dispatch names each remaining program that starts a test gate or a live proof.
10. A checkpoint of a sequenced plan writes no `status: done`. The recorder keeps the end of the phase, and the List keeps the state of the item. The checkpoint, `finish-phase` and the next launch do not wait for the delivery. The shrink of an item waits until the List shows it as Delivered or Closed.

**Files:**
- `scripts/hooks/session-start-direct-resume.py`, `scripts/hooks/staff_start.py`, `scripts/hooks/showrunner-compaction.py` — the work read at a start, a resume and a compaction
- `scripts/hooks/stop-direct-continue.py` — the reader of the queue
- `scripts/production/unit_phases.py` — the unit table
- `scripts/production/test_unit_phases.py` — its tests
- `commands/unit/direct.md` — the take and the read after a message
- `scripts/direct/progress_history.py`, `scripts/direct/pass_record.py` — the step events with their item
- `scripts/direct/test_progress_history.py` — the start with `--item`, a retry, a restart, and a checkpoint before the delivery
- `docs/direct/launch_implementation.md`, `docs/direct/no_worker_mode.md` — the start command of an item
- `commands/unit/checkpoint.md`, `docs/direct/phase_end.md`, `docs/direct/run_phase_review.md` — the checkpoint, the end and the shrink of an item
- `docs/as-built/staff-accessors.md` — each new program that reads the staff file
- `docs/as-built/showrunner-automation.md` — the source of the work

**Workers:** 1 writer + 1 tester — the hooks and the table share one reader.
- `impl` — the hooks, `scripts/production/unit_phases.py`, `scripts/direct/progress_history.py`, `scripts/direct/pass_record.py`, the documents
- `test` — `scripts/production/test_unit_phases.py`, `scripts/direct/test_progress_history.py` and the tests of the hooks, with and without a map file

**State:** List records: the take and the step events of a moved owner.

**Constraints from prior phases:** a map file is the only sign that the work source is the List. `unit_queue_map.read` needs the queue lock and the admission. Phase 4 made the item number the phase id, and `docs/direct/compose_work_order.md` has the start rule.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, the scripted role with a map file takes its top ready item at a start, continues it after a restart and a compaction, and starts nothing that is not ready. A role with no map file gives the same text as before. A retry and a restart write each step one time, on the correct item. A checkpoint passes while its item waits for the delivery.

### Phase 6 — Found work is a question (step 26B)  · status: done

#### As-built

A moved owner asks nate about found work with `the_list.py found-work`. An owner that did not move keeps its "-next" file and its add-on list.

- The section "Found work" of `docs/direct_plan_format.md` has the full rule: the question, the four answers, the removal question and the late showrunner answer. Each other document names the condition and points to it. `plan_tool.py format` gives the condition: `sequenced` means that the owner moved, also when its plan has phases.
- The director continues its work after the question. It makes no item and adds no result before the answer. The same `--request` gives the same question.
- Only the owner or the producer can ask on an item. For another item, the director asks on its own item and names the target.
- A late showrunner answer goes into the mapping file, and into the log of the item when the director owns it and it is open. It makes no item and starts no work.
- `the_list.wait_for_words` holds the rule "words for work with no item go into the next step and set the Blocked mark". `wait_after` and `ListQueue._make_item` call it.
- An add to a unit queue always gives a Queued item at the end of the queue (`add(…, from_unit_queue=True)`). The owner takes a Task in queue order. A Task with an open After link starts at once when its item is done. A Task made outside a unit queue keeps its three starts.
- `ListQueue.after_work` leaves out Delivered and Closed items. If all the items are done, the entry gets no link, no mark and no words.
- A queue entry with a Proposal title gets the type Enhancement, because only nate can request a Proposal.

**Files:**
- `docs/direct_plan_format.md` — the section "Found work"
- `docs/direct/compose_work_order.md`, `docs/direct/run_phase_review.md`, `docs/direct/authorization.md`, `docs/production_format.md` — the condition
- `commands/unit/add_ons.md`, `commands/unit/direct.md`, `commands/plan/phase_review.md` — the condition
- `scripts/production/the_list.py`, `scripts/production/unit_queue_list.py` — the wait and the queue entry
- `scripts/production/test_the_list.py`, `scripts/production/test_unit_queue_list.py`, `scripts/production/test_list_workflows.py` — their tests
- `docs/as-built/the-list.md` — the queue entry and the Task

**Binds later work:** Phase 13 removes the "before the move" text from the eight documents. The answer of nate to picture 58b70436ccc2 changes only `wait_for_words`.

**Gotchas:** A satisfied After link on a queued Task starts the Task at the next write of the done item. The end of a linked item clears a Blocked mark that words set. A repeat of the same words does not set the mark again.

### Phase 7 — The showrunner follows the queue order (step 26B)  · status: todo

**Depends on:** Phase 5, Phase 6

#### Work Order

**Goal:** a showrunner gives work in the queue order of each owner whose work source is the List.

**Spec:**
1. In `commands/showrunner/produce.md`, the rule "New work goes to whichever unit can start it soonest" stops for a moved owner. The owner takes its top ready item.
2. The showrunner runs independent ready items in parallel.
3. The showrunner adds no found work by itself. It asks the found-work question.
4. An owner that did not move keeps the present rule until Phase 13.
5. The "Designs and add-ons" rule of `produce.md` lets the showrunner settle an add-on. For a moved owner this stops: nate answers the found-work question. A late answer to an old add-on goes to the director, who records it by the section "Found work" of `docs/direct_plan_format.md`.

**Files:**
- `commands/showrunner/produce.md` — the order of the work
- `docs/as-built/showrunner-automation.md` — the same rule

**Workers:** 1 writer — one rule in two documents.
- `impl` — both files

**State:** none

**Constraints from prior phases:** Phase 5 gives the work read of an owner. Phase 6 gives the found-work question.

**Acceptance gate:** the affected gate of the Delegation Context passes. Each sentence of `produce.md` about new work and add-ons agrees with the rule.

### Phase 8 — The style item and its count (step 26B)  · status: todo

**Depends on:** Phase 5

#### Work Order

**Goal:** a style team has one Working item on the List that shows the count of its tickets.

**Spec:**
1. One tool makes the style item of a team: a Task of the team, Working. A second run finds the item and makes no other.
2. The style tools write the count (open, merged, dropped) on the item at each ticket assignment, merge and drop. The count comes from the style ledger. `scripts/style/style_ledger.py` owns the three changes (`ticket_assign` and `assign_refill_ticket`, `ticket_merge`, `ticket_drop`), also for a direct command. Write the count after the ledger change is saved. A failed count write does not undo the ledger change; the next change writes the full count.
3. Row 5a of the work read sends the team to its style list.
4. No List item is made for a ticket. The style list, and the tools that select, restart and publish a ticket, do not change.
5. A ticket folder keeps its name `style-<n>` with an empty `item` in its `work.json`.
6. A team with no style item sees no change.
7. `style_item_numbers() -> frozenset[int]` in `scripts/style/style_item.py` gives the numbers of the style items of all teams. The one call of `work_read` from Phase 5 uses it in place of the empty set. Test that the work read of a team with a style item gives `WorkCase.STYLE` and `WorkAction.TAKE_STYLE_TICKETS`.

**Files:**
- `scripts/style/style_item.py` — new module: the item and its count
- `scripts/style/test_style_item.py` — its tests
- `scripts/style/style_ledger.py` — the calls at an assignment, a merge and a drop
- `scripts/style/style_plan.py` — the style item at the start of a team
- `docs/as-built/staff-accessors.md` — the new module, if it reads the staff file
- `scripts/production/unit_phases.py` — the `style_items` argument of the work read, if Phase 5 makes the call there
- `docs/direct/style_unit.md` — the style item

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/style/style_item.py`, `scripts/style/style_ledger.py`, `scripts/style/style_plan.py`, `scripts/production/unit_phases.py`, the documents
- `test` — `scripts/style/test_style_item.py`, from the Spec: an assignment, a merge and a direct drop each change the count

**State:** the style item of each team on the List.

**Constraints from prior phases:** Phase 5 connects the work read to the start of a role, with an empty set of style items.

**Acceptance gate:** `style/test_style_item.py` passes, and the affected gate of the Delegation Context passes. On a sealed copy, a ticket is selected, restarted after a stop of the session and merged; the count follows, and no List item exists for the ticket.

### Phase 9 — The mapping of an owner move (step 27A)  · status: todo

**Depends on:** Phase 5, Phase 6, Phase 7, Phase 8, and step 26 (the plan document link). Outside this plan: steps 22B and 25.

#### Work Order

**Goal:** a command writes the mapping file of one owner. It shows each old entry with its result, and it changes no List record and no old source.

**Spec:**
1. `owner_mapping.py read <owner>` reads the old sources of the owner:
   - the unit queue file (`unit_queue.read_items`)
   - the plans: the live document of the staff row, and each plan that a run of this owner names, when it has a phase that is not done
   - the "-next" file beside each of these plans
   - the add-on list `next_items_pending.md` in the work folder of the open run
   - the open List items whose Unit value names this owner while another role owns them (`owner_report.owner_report`)

   `--plan <path>` and `--add-ons <path>` add a source that the staff record does not name. The mapping lists a recorded source file that does not exist as "not found".
2. Each entry has a review. `NOT_REVIEWED` is a value of its own. The owner marks an entry with `owner_mapping.py mark <owner> <entry> keep|drop`. A drop has a reason (nate, decision 2).
3. A keep can also give facts that the words do not hold. For a queue entry: the List item that holds the work, "proof is not finished", and the sentence for nate when the entry waits for his approval. For an add-on: its action (add or remove), its answer, its target, the entry or item with the same work, and the recommendation for the question. For a plan: the item that holds the sequence, and the item of a phase.
4. `classify` is one pure function. It gives the result of an entry from the entry, its review and the List. The tables "The queue entries of step 4" and "The add-on entries of step 4" of plan version 7 (/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md) are the rule. A drop is always "not moved". For an add-on entry, the first row that matches gives the result. For a queue entry, the item comes from the first row or from the row "valid work with no item"; the proof, approval and After rows add to that item.
5. A "-next" line that is kept becomes a Proposal, New.
6. A plan becomes a Plan item, or the item that holds the sequence is converted with `the_list.make_plan`. Each phase that is not done is one result line. It uses its List item when one exists. A done phase gets no item. The standing plan of a style team gives the one style item of the team, and no Plan and no line.
7. The mapping stores for each entry: the source, the order, the words, the After words, the review and the result. The key of an entry comes from its source, its words, its After words and its place among equal entries. Thus a changed or new entry has a key that the mapping does not hold.
8. A second `read` keeps the review of each unchanged entry. It reports each entry that is new, changed or gone.
9. `owner_mapping.py show <owner>` prints the mapping for its reader: counts first, then each entry with its mark and its result in one line.
10. Prove that each writer of a unit queue follows the work source: add, done, clear and the rename of the After links. Correct `unit_queue.py` if one does not.

**Files:**
- `scripts/production/owner_mapping.py` — new module and command
- `scripts/production/test_owner_mapping.py` — each row of both tables, a style team, an entry with no mark, a changed entry
- `docs/as-built/the-list.md` — the mapping
- `docs/as-built/staff-accessors.md` — the row of the new module

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/owner_mapping.py`, the documents
- `test` — `scripts/production/test_owner_mapping.py`

**State:** the mapping file `<owner staff ID>.json` in `~/.local/state/owner-move`. `OWNER_MOVE_STATE_DIR` names another folder. It is outside the List and outside the stores of the List stop, so a restore keeps it.

**Constraints from prior phases:** `owner_move.py` is an older tool with a different job. Do not change it and do not use its name. `unit_queue_list.ListQueue` has the rules that find the item of an entry and the work of an After reference (`_named_item`, `after_work`). Use these rules; make no second copy.

**Acceptance gate:** `production/test_owner_mapping.py` passes, and the affected gate of the Delegation Context passes. On a sealed copy, the mapping of item 1103 and of one owner lists each source entry one time, and no store of the copy is different after the run.

### Phase 10 — The owner move and its recovery (step 27B)  · status: todo

**Depends on:** Phase 9

#### Work Order

**Goal:** the tool moves the work of one owner to the List in one List stop, with one way back before the release.

**Spec:**
1. Follow the six rows of the table "The owner move" of plan version 7 (/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md). Where the table names morty, read simone. `owner_transfer.py run <owner>` takes the lock of the unit queue file of the owner, then the List stop and its backup.
2. In the stop, the tool reads the old sources again. If a queue entry or an add-on entry is new or changed since the review, or has no mark, it writes nothing and releases. It prints these entries, and the owner reviews them.
3. It makes the items, the After links, the Blocked and Needs me marks, the questions and the Plan items. It uses the result that `owner_mapping.classify` gives for the entries as it reads them now.
4. For each Plan, it writes a new sequenced document beside the old plan, with the name `<plan stem>-list.md`. The head of the old plan and the text of each phase that is not done go into it. Each line has its item number, its Owner and its After line. `plan_document` links it to the Plan item. The old plan does not change. The backup names the new file, so a restore removes it.
5. It writes the first queue map with `unit_queue_map.save(owner, rows)` as its last write: one row for each entry of the queue file, in the old order. `made` is true only when that entry made the item, because `clear` acts on it. An item that existed keeps its place, and the new Queued items follow in the old order. The map file is the work source, so the setting and the map cannot disagree.
6. It changes no old source.
7. The report is a file and a print: the result of each entry, each difference from the mapping, the new items, and the dropped entries with their reasons. No item is made twice, and the work read of the owner runs. The stop is then "switched", and the List waits.
8. `owner_transfer.py release <owner>` and `owner_transfer.py restore <owner>` end the stop after simone reads the report. The tool holds the lock of the queue file from the stop to its end. After a tool that died, `list_stop.py recover` acts by the state.
9. `owner_transfer.py answer <owner> <entry> --text "<answer>"` records a late answer of a showrunner. With an open question, the answer goes on that question as a note, and the answer of nate decides. With no question, it goes into the mapping, and into the log of the item that holds the work. It makes no item and starts no work.
10. A style team gets its one style item from `scripts/style/style_item.py`, and no item for a ticket.

**Files:**
- `scripts/production/owner_transfer.py` — new module and command
- `scripts/production/test_owner_transfer.py` — a failure at each row, a changed entry, a second run, a late answer, a style team, and each case of the table "Queue operations that wait during an owner move"
- `scripts/list_stop/list_stop.py`, `scripts/list_stop/test_list_stop.py` — only if the stop needs a change
- `scripts/style/style_item.py` — a call that makes the style item inside the stop
- `docs/as-built/the-list.md` — the move and its recovery
- `docs/as-built/staff-accessors.md` — the row of the new module

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/production/owner_transfer.py`, `scripts/list_stop/list_stop.py`, `scripts/style/style_item.py`, the documents
- `test` — the two test files

**State:** List records, queue order files, the queue map, the new plan documents, the List stop state and its backup.

**Constraints from prior phases:** Phase 9 gives the mapping and `classify`. This phase calculates no class of its own.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, with item 1103 and one owner: a failure at each row and then a recovery gives the old data; and each case of the table "Queue operations that wait during an owner move" ends as the table says after a release and after a restore.

### Phase 11 — The first owner move (step 32)  · status: todo

**Depends on:** Phase 5, Phase 6, Phase 7, Phase 8, Phase 10. Outside this plan: step 31, and the check of the owner mapping by nate.

#### Work Order

**Goal:** item 1103 and one representative owner work from the List.

**Spec:**
1. Use `owner_mapping.py` and `owner_transfer.py` of Phases 9 and 10. Do each row of the table "The owner move" of plan version 7. Where the table names morty, read simone.
2. Each owner first reads its queue entries and add-on entries, and marks each one "keep" or "drop" with a reason.
3. nate checks one or two plans in the mapping before the write.
4. A List stop starts only when nate is here and workqueue says so.
5. Item 1103 becomes the Plan item of this project.
6. Move the work folder rule and the ended work cleanup together, if a folder changes.

**Files:**
- `docs/as-built/showrunner-automation.md` — the owners that work from the List

**Workers:** 1 writer — the move is an operation; the director runs it.
- `impl` — the document, and each repair that the move needs

**State:** List records, queue order files, queue map files, and the List stop state with its backup.

**Constraints from prior phases:** a map file changes the work source. After the release, a fault is repaired forward and no backup is restored.
- The owner is stopped for its move. The move does not detect a write to an old plan after the backup.
- `owner_transfer.py run <owner>` leaves the List stopped. Read the report, then use `release <owner>` or `restore <owner>`.
- An unmarked queue entry, an ended container, a question with no item or an existing `<plan stem>-list.md` gives "needs review". The move then writes nothing.
- If the tool dies, `list_stop.py recover` gives back the old data. Then run the move again.
- `owner_transfer.py answer <owner> <entry> --text "<answer>"` saves an answer that comes after the mapping.

**Acceptance gate:** the report gives each entry its result, and no item is made twice. The representative owner takes its next work from the List and brings one full item from start to Delivered.

### Phase 12 — The other owner moves (step 33)  · status: todo

**Depends on:** Phase 11

#### Work Order

**Goal:** each other owner works from the List.

**Spec:**
1. Move one owner at a time, with the procedure of Phase 11.
2. A style team gets its one style item. Its tickets stay in its style list.
3. Keep one list of the owners: moved, next, and not moved.

**Files:**
- `docs/as-built/showrunner-automation.md` — the owners that work from the List

**Workers:** 1 writer — the moves are operations; the director runs them.
- `impl` — the document, and each repair that a move needs

**State:** as in Phase 11, for each owner.

**Constraints from prior phases:** Phase 11 proves the procedure on one owner.

**Acceptance gate:** each owner that is not a style team completes one full item after its move. The item of a style team stays Working until the team is retired. Each style team selects and merges one ticket, its count follows, and no item exists for the ticket.

### Phase 13 — The old work sources stop (step 34A)  · status: todo

**Depends on:** Phase 12

#### Work Order

**Goal:** no tool writes or reads a unit queue file, a "-next" file, an add-on list or a phased plan.

**Spec:**
1. Remove `/unit:queue`, `/unit:add_ons`, the "-next" files, `next_items_pending.md` and the phased plan format.
2. An add-on list goes only when each of its entries has a recorded result in a move report.
3. Keep the style list and each part of the phase tools and the style tools that a ticket uses.
4. Count the paths where an agent files a Proposal, and close each one. Only nate asks for a Proposal.
5. Correct each document that names a removed source.
6. `plan_tool.py` imports `unit_queue_map` for `format`. Remove that import, the `format` command and the format choice in each plan command. Each new plan is sequenced. Keep `show`, `save`, and the lines that `save` prints for the producer.
7. The tickets of a style team keep their `### Phase` headings. Thus `work_order.py` and `plan_history.py` keep the phase grammar and the fence reader that tickets and `plan_sequence.py` use. Remove only what serves a phased plan of a usual owner.
8. `docs/as-built/staff-accessors.md` has a row for each of the three removed queue programs, for the two owner move programs and for `plan_tool.py`. Remove or correct these rows.
9. Remove `owner_mapping.py` and `owner_transfer.py` after the last owner has moved. Keep each move report.

**Files:**
- `scripts/production/unit_queue.py`, `scripts/production/unit_queue_list.py`, `scripts/production/unit_queue_map.py` — removed, with their tests
- `scripts/production/owner_mapping.py`, `scripts/production/owner_transfer.py` — removed, with their tests and `publish_in_stop` of `scripts/style/style_item.py`, because they read old sources
- `scripts/production/unit_phases.py`, `scripts/hooks/stop-direct-continue.py`, `scripts/agents/shutdown.py`, `scripts/production/merge_checkpoint.py`, `scripts/production/proposals_table.py` — no read of an old source
- `commands/unit/queue.md`, `commands/unit/add_ons.md` — removed
- `scripts/direct/plan_tool.py`, `scripts/direct/test_plan_tool.py` — no format choice
- `scripts/berth/work_order.py`, `scripts/direct/plan_history.py`, `scripts/berth/tests/test_work_order.py`, `scripts/direct/test_plan_sequence.py` — the grammar that tickets and sequenced plans use
- `scripts/style/style_plan.py`, `scripts/style/test_style_plan.py` — the restart of a ticket
- `commands/plan/to_phased_plan.md`, `commands/plan/shrink.md`, `commands/plan/to_as_built.md` — one format for a new plan
- `docs/as-built/staff-accessors.md` — the rows of the removed programs
- `commands/unit/direct.md`, `commands/unit/checkpoint.md`, `commands/plan/phase_review.md`, `docs/direct_plan_format.md`, `docs/direct/compose_work_order.md`, `docs/direct/run_phase_review.md` — no old source
- `config/list_stop.conf`, `config/list_copy.conf` — no unit queue store

**Workers:** 2 writers — split by programs and documents. `test` opens as `impl`.
- `impl` — the Python files, their tests and the config
- `test` — opens as `impl`: the commands and the documents

**State:** the removal of the old source files, after the yes of nate for each removal kind.

**Constraints from prior phases:** each owner has a map file and a move report. Phase 4 made `plan_tool.py`, and its tests for unused numbers and for the producer lines stay.

**Acceptance gate:** the affected gate of the Delegation Context passes. A search finds no supported writer of a retired source. A style team selects a ticket, restarts it and merges it. The Work Order reader accepts a sequenced plan and a ticket plan.

### Phase 14 — The old model stops (step 34B)  · status: todo

**Depends on:** Phase 13

#### Work Order

**Goal:** the List has one model, with no switch, no work source setting and no Unit field.

**Spec:**
1. First show the four facts: each owner has moved; no supported writer of a retired source is left; no recovery needs the old code; and the handover facts for the release.
2. Remove the old model behavior, the model switch, the source settings, the Unit field of the record, and the compatibility for old sources.
3. The end of the daily scan of step 37 is not one of the facts.
4. The `only.list` row of `config/list_stop.conf` selects `.model.json` and `.sources` for the backup. Remove both with the settings, and correct the test that requires them.

**Files:**
- `scripts/production/list_settings.py`, `scripts/production/list_records.py`, `scripts/production/the_list.py` — the old model and the Unit field
- `scripts/review_links/list_page.py` — the old model on the page
- `scripts/production/test_the_list.py`, `scripts/production/test_list_format.py`, `scripts/review_links/test_list_page.py` — their tests
- `docs/as-built/the-list.md` — one model
- `config/list_stop.conf`, `scripts/list_stop/test_list_stop.py` — no model setting and no source setting in the backup

**Workers:** 1 writer + 1 tester — the record and its readers change together.
- `impl` — the programs, the config and the document
- `test` — the four test files

**State:** List records: the Unit field goes.

**Constraints from prior phases:** Phase 13 leaves no writer of an old source.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, a style team selects a ticket, restarts it after a stop of the session and merges it; the count follows; its ended folder is removed by its `end` time; and no List item exists for the ticket.

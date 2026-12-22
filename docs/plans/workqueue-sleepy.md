# sleepy: plans and agent commands

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 22A (the List functions), 26A, 26B, 32, 33, 34A and 34B of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`, `docs/as-built/showrunner-automation.md`

## Source

2026-12-22 16:47 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/sleepy.md and do its steps in order.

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
- **Fresh facts:** Phases 5 to 12 use code that other units have not written. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts of the phase.

## Phases

### Phase 1 — The four List functions (step 22A)  · status: done

**Depends on:** none

#### Work Order

**Goal:** the List can reserve numbers, make an item with a reserved number, link an item after others in one write, and end a unit queue row in one write.

**Spec:**
Cherry-pick commit `70c25a9e62` onto the current branch. Keep the names `ReservedNumber`, `reserve_numbers`, `wait_after`, `QueueRowEnd`, `queue_row_ended` and `end_queue_row`. Then make these corrections:

1. In `_start_item`, remove the two lines that add 1 to `working_count`. A start does not change the count in this phase. The module `step_events.py` owns the count, and the model switch is off.
2. Correct the new tests of that commit that expect a count of 1 or 2. `test_queue_row_end_by_state_owner_and_origin` expects the count that the item had. `test_queue_row_start_keeps_the_eta_and_counts_each_start_once` keeps its ETA check, expects no change of the count, and gets a name that says so.
3. Do not change `test_list_format.py`. In `test_actions`, the start is the first of 12 actions on one item, and each later action checks the same `working_count`. The 12 failures probably have this one cause. Run the module after correction 1. If a check still fails, find its cause and report it.

Behavior to keep:
- `add` with a `ReservedNumber` refuses a number that was not reserved and a number whose item exists. Each other check of `add` stays.
- `wait_after` sets no Blocked mark on a Queued item for a link. Words for work with no item always set the Blocked mark, also on a Queued item with a link. A repeat writes no log entry. A circle is refused.
- `end_queue_row` writes the `QueueDone(row)` entry and the item change together. A row that has its entry changes nothing, also when two calls run at the same time. A retry repairs the queue order.
- When only the entry is added, the item keeps its fields and its unread mark.

**Files:**
- `scripts/production/the_list.py` — the four functions, and the start rules in `_start_item`
- `scripts/production/test_the_list.py` — their tests
- `docs/as-built/the-list.md` — what the functions do

**Workers:** 1 writer — the code exists, and the corrections are small.
- `impl` — `scripts/production/the_list.py`, `scripts/production/test_the_list.py`, `docs/as-built/the-list.md`

**State:** List records, the item number reservation, and the queue order files. No command calls the functions yet.

**Constraints from prior phases:** none

**Acceptance gate:** `production/test_the_list.py` and `production/test_list_format.py` pass, and the affected gate of the Delegation Context passes. A start writes the same record as on main.

### Phase 2 — The reader of a sequenced plan, with the owner (step 26A)  · status: done

**Depends on:** none

#### Work Order

**Goal:** one pure module reads a plan document that is a sequence of List items, and gives the owner of each line.

**Spec:**
Take `scripts/direct/plan_sequence.py` from commit `a897fe2e50`. Take no other file of that commit. Then add the owner:

1. A line can have one line `**Owner:** <staff name>` below its heading, for example `**Owner:** sleepy`. It is the current staff name of the role that does the work.
2. `PlanLine` gets the field `owner: str | None`. The value is the name as written, without spaces at its ends.
3. A line with no `**Owner:**` line, and a line with `**Owner:** none`, give `None`. Both are valid.
4. The reader does not look for the name in the staff records. The approval does that.
5. An `**Owner:**` line inside a code fence is not read, as for `**After:**`. A result with two `**Owner:**` lines goes to `unread_lines`, because the owner is not clear.
6. `with_numbers` does not change the owner line.
7. One bad line does not stop the reader. `read` raises no error. A line that does not follow the form goes to `SequencedPlan.unread_lines: tuple[UnreadLine, ...]`, in the order of the document. `UnreadLine` has `text` (the heading and the body, as in the document) and `reason` (one sentence that names the correct form). The good lines before and after it stay in `lines`.
8. `order_problems(plan) -> tuple[OrderProblem, ...]` replaces `check_order`. `OrderProblem` has `title` and `reason`. It lists each repeated number, each After title that does not name exactly one good line, and each line that comes before the work that it waits for. It raises no error. It lists all problems, not only the first.
9. `with_numbers` keeps the text of a bad line. It also keeps an After title that does not name exactly one good line, with its quotes.
10. Remove `PlanError`, because nothing raises it.

The rest of the module stays. simone ruled on 2026-12-22 that a bad line is listed for the producer and not refused. `read` keeps this form: `read(text)` gives a `SequencedPlan` with `revision` (the SHA-256 of the text), `lines`, `numbers`, `without_number` and `repeated_numbers`.

**Files:**
- `scripts/direct/plan_sequence.py` — new module
- `scripts/direct/test_plan_sequence.py` — tests: an owner, no owner, `none`, an owner in a fence, two owners, a bad line between two good lines, each order problem, and the numbers and After entries

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/direct/plan_sequence.py`
- `test` — `scripts/direct/test_plan_sequence.py`, from the Spec alone

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `direct/test_plan_sequence.py` passes, and the affected gate of the Delegation Context passes. A search finds no import of `plan_sequence` outside its test.

### Phase 3 — The unit queue commands act on the List (step 26A)  · status: todo

**Depends on:** Phase 1

#### Work Order

**Goal:** `/unit:queue` acts on List items for an owner that has a queue map, and works as before for each other owner.

**Spec:**
Take the change of commit `ee42a7a875`. Do not take the draft commit `ff8cbbc762`. Main changed `unit_queue.py` after that commit (step 5B), so connect it by hand:

1. `unit_queue_map.py` holds the map `<staff id>.list.json`. No map file means the old queue file.
2. `unit_queue_list.py` does each command on the List. An add is three writes: the pending row, the item, its place. Each command first finishes a pending row.
3. Keep `@admitted` for the code that runs under admission. Do not use `admission.operation()` directly in `unit_queue.py`: `@admitted` also permits a sandbox that cannot write the state folder.
4. Read the work source only after the queue lock and the admission are held.
5. `show` for an owner with no map file reads the queue with no lock and no admission, as on main. `show` for an owner with a map takes both, because it can finish a pending row.
6. `rename_dependencies` passes over each `.list.json` file and each owner that has a map.
7. In `docs/as-built/list-stop.md`, correct the sentence about `unit_queue show`.

**Files:**
- `scripts/production/unit_queue.py` — the connection
- `scripts/production/unit_queue_map.py` — new module
- `scripts/production/unit_queue_list.py` — new module
- `scripts/production/test_unit_queue_list.py` — its tests
- `scripts/production/test_unit_queue.py` — `show` with no map takes no lock
- `commands/unit/queue.md` — the commands after the move
- `docs/as-built/showrunner-automation.md` — the map file
- `docs/as-built/list-stop.md` — admission of `show`

**Workers:** 1 writer — the code and its tests exist; the work is one connection.
- `impl` — all files of this phase

**State:** the queue map file, List records, queue order files, and the item number reservation.

**Constraints from prior phases:** Phase 1 gives `reserve_numbers`, `ReservedNumber`, `wait_after`, `end_queue_row` and `queue_row_ended`. A start does not change `working_count`.

**Acceptance gate:** `production/test_unit_queue_list.py`, `production/test_unit_queue.py` and `list_stop/test_list_stop.py` pass, and the affected gate of the Delegation Context passes. With no map file, each command writes the same file as on main.

### Phase 4 — The plan tool and the plan commands (step 26A)  · status: todo

**Depends on:** Phase 1, Phase 2, Phase 3

#### Work Order

**Goal:** `plan_tool.py` saves a sequenced plan with List numbers, and the plan commands know the format.

**Spec:**
Take the rest of commit `a897fe2e50`: `plan_tool.py`, its tests, the Work Order reader and the documents. Then:

1. `plan_tool.py save --plan <document>` works in place. The agent changes the document with its own edit tool first. The command reads the document, reserves one number for each line that has none, and writes the numbers. Remove `--from` and `--revision`. The command runs under List admission. simone approved this form on 2026-12-22.
   - The write makes a new file and renames it (`atomic_file.write_text_atomic`). Compare the text again directly before the rename.
   - If the text changed, read it again and repeat. Use the reserved numbers first. Reserve more only if the new text needs more. A number that stays over is case 8 of rule 12.
   - A document with no new line is not written.
2. `plan_tool.py show` prints the owner of each line, or "no owner".
3. In "Sequenced plan" of `docs/direct_plan_format.md`, add `**Owner:**` to the form of a result and to its rules. A result with no owner is valid. Its item then has no owner, and the page shows "No owner".
4. Leave out the text about the `found-work` command, because main does not have it. This is the "Found work" section, and each sentence in `phase_review.md`, `add_ons.md` and `direct.md` that names it. Phase 6 adds that text.
5. `scripts/berth/work_order.py` accepts `### Item <number>` as it accepts `### Phase <number>`.
6. `save` refuses no text. It saves in each case, and it prints one line for the producer for each of these: a repeated number, a number that was never reserved or has no item, a line before the work that it waits for, an After title that names no single line, and a line that does not follow the form. The text of such a line stays as it is. The text for a number with no item says that this is normal before the approval. If the save cannot keep a line, send workqueue the cause and one real example.
7. In `docs/direct_plan_format.md`, say when to link a new document to its item: after the command. A line with no number is case 9 of rule 12 until the command runs.

**Files:**
- `scripts/direct/plan_tool.py` — new command
- `scripts/direct/test_plan_tool.py` — cases 1 to 4 and 8 to 11 of rule 12, and the owner in `show`
- `scripts/berth/work_order.py` — the Item heading
- `scripts/berth/tests/test_work_order.py` — its test
- `docs/direct_plan_format.md` — the section "Sequenced plan"
- `docs/direct/compose_work_order.md` — the item as the phase id
- `commands/plan/phase_review.md`, `commands/plan/shrink.md`, `commands/plan/to_as_built.md`, `commands/plan/to_phased_plan.md`, `commands/unit/direct.md` — the sequenced format

**Workers:** 1 writer — the code exists; the documents and the tool must agree.
- `impl` — all files of this phase

**State:** the plan document and the item number reservation.

**Constraints from prior phases:** Phase 1 gives `reserve_numbers`. Phase 2 gives `plan_sequence` with `PlanLine.owner`. Phase 3 gives `unit_queue_map.read`, which `plan_tool.py format` uses.

**Acceptance gate:** `direct/test_plan_tool.py`, `direct/test_plan_sequence.py` and the Work Order tests pass, and the affected gate of the Delegation Context passes. `plan_tool.py format` prints `phased` for each owner with no map file. A phased plan validates as before.

### Phase 5 — A role takes its work from the List (step 26B)  · status: todo

**Depends on:** Phase 3, Phase 4. Outside this plan: steps 22B and 23B on main.

#### Work Order

**Goal:** an owner whose work source is the List reads its next work from the work read at each start, resume and compaction.

**Spec:**
1. Use the work read of step 23 (`work_read(owner)`). Do not calculate readiness, place or reason a second time.
2. At a start, a resume and a compaction, the session text of a moved owner shows its work read. Rows and actions are those of the work read tables of plan version 7, section 2.
3. A role reads the List again when it gets the "ready" message or the "given to you" message.
4. The unit director takes its item with the take of step 23. The start sets Working and its first step. The review pass sets Reviewing, the test gate sets Testing, the checkpoint sets Merging, and the live proof sets Proving. Each tool calls `the_list.record_step` of step 21B with one event id and one start time, also for a retry. No agent types a step.
5. `unit_phases.py` and `stop-direct-continue.py` use the work read when the work source is the List. With no map file they read the old queue, as on main.
6. An owner with no map file sees no change.
7. `work_read(owner, items, ..., style_items)` needs the numbers of the style items, because no record field marks a style item. One place of this phase makes this call for each reader. It gives an empty set until Phase 8. The other names of the call come from step 23B.

**Files:**
- `scripts/hooks/session-start-direct-resume.py`, `scripts/hooks/staff_start.py`, `scripts/hooks/showrunner-compaction.py` — the work read at a start, a resume and a compaction
- `scripts/hooks/stop-direct-continue.py` — the reader of the queue
- `scripts/production/unit_phases.py` — the unit table
- `scripts/production/test_unit_phases.py` — its tests
- `commands/unit/direct.md` — the take and the read after a message
- `docs/as-built/showrunner-automation.md` — the source of the work

**Workers:** 1 writer + 1 tester — the hooks and the table share one reader.
- `impl` — the hooks, `scripts/production/unit_phases.py`, the documents
- `test` — `scripts/production/test_unit_phases.py` and the tests of the hooks, with and without a map file

**State:** List records: the take and the step events of a moved owner.

**Constraints from prior phases:** a map file is the only sign that the work source is the List. `unit_queue_map.read` needs the queue lock and the admission.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, the scripted role with a map file takes its top ready item at a start, continues it after a restart and a compaction, and starts nothing that is not ready. A role with no map file gives the same text as before.

### Phase 6 — Found work is a question (step 26B)  · status: todo

**Depends on:** Phase 4. Outside this plan: step 19 on main.

#### Work Order

**Goal:** the director of a sequenced plan asks found work as a question on its item, and writes no "-next" file and no add-on list.

**Spec:**
1. Use the `the_list.py found-work` command of step 19. Read its arguments on main. Do not add a second command.
2. Add the "Found work" section that Phase 4 left out, with the arguments of the command on main.
3. The director continues its work after the question. It makes no item and adds no result before the answer.
4. A proposal to remove planned work is a usual question on the item of its target.
5. A phased plan keeps its "-next" file and its add-on list until Phase 11.

**Files:**
- `docs/direct_plan_format.md` — the section "Found work"
- `docs/direct/compose_work_order.md`, `docs/direct/run_phase_review.md` — found work of a sequenced plan
- `commands/unit/add_ons.md`, `commands/unit/direct.md`, `commands/plan/phase_review.md` — the same

**Workers:** 1 writer — one rule in six documents.
- `impl` — all files of this phase

**State:** none

**Constraints from prior phases:** Phase 4 gives the section "Sequenced plan". A sequenced plan starts only after the owner move.

**Acceptance gate:** the affected gate of the Delegation Context passes. On a sealed copy, the scripted role asks one found-work question, runs the same command again, and the item has one question and keeps its state.

### Phase 7 — The showrunner follows the queue order (step 26B)  · status: todo

**Depends on:** Phase 5, Phase 6

#### Work Order

**Goal:** a showrunner gives work in the queue order of each owner whose work source is the List.

**Spec:**
1. In `commands/showrunner/produce.md`, the rule "New work goes to whichever unit can start it soonest" stops for a moved owner. The owner takes its top ready item.
2. The showrunner runs independent ready items in parallel.
3. The showrunner adds no found work by itself. It asks the found-work question.
4. An owner that did not move keeps the present rule until Phase 11.

**Files:**
- `commands/showrunner/produce.md` — the order of the work
- `docs/as-built/showrunner-automation.md` — the same rule

**Workers:** 1 writer — one rule in two documents.
- `impl` — both files

**State:** none

**Constraints from prior phases:** Phase 5 gives the work read of an owner. Phase 6 gives the found-work question.

**Acceptance gate:** the affected gate of the Delegation Context passes. Each sentence of `produce.md` about new work agrees with the rule.

### Phase 8 — The style item and its count (step 26B)  · status: todo

**Depends on:** Phase 5

#### Work Order

**Goal:** a style team has one Working item on the List that shows the count of its tickets.

**Spec:**
1. One tool makes the style item of a team: a Task of the team, Working. A second run finds the item and makes no other.
2. The style tools write the count (open, merged, dropped) on the item at each ticket assignment, merge and drop. The count comes from the style ledger.
3. Row 5a of the work read sends the team to its style list.
4. No List item is made for a ticket. The style list, and the tools that select, restart and publish a ticket, do not change.
5. A ticket folder keeps its name `style-<n>` with an empty `item` in its `work.json`.
6. A team with no style item sees no change.
7. `style_item_numbers() -> frozenset[int]` in `scripts/style/style_item.py` gives the numbers of the style items of all teams. The one call of `work_read` from Phase 5 uses it in place of the empty set. Test that the work read of a team with a style item gives row 5a.

**Files:**
- `scripts/style/style_item.py` — new module: the item and its count
- `scripts/style/test_style_item.py` — its tests
- `scripts/style/style_plan.py` — the calls at an assignment, a merge and a drop
- `scripts/production/unit_phases.py` — the `style_items` argument of the work read, if Phase 5 makes the call there
- `docs/direct/style_unit.md` — the style item

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `scripts/style/style_item.py`, `scripts/style/style_plan.py`, `scripts/production/unit_phases.py`, `docs/direct/style_unit.md`
- `test` — `scripts/style/test_style_item.py`, from the Spec

**State:** the style item of each team on the List.

**Constraints from prior phases:** Phase 5 connects the work read to the start of a role, with an empty set of style items.

**Acceptance gate:** `style/test_style_item.py` passes, and the affected gate of the Delegation Context passes. On a sealed copy, a ticket is selected, restarted after a stop of the session and merged; the count follows, and no List item exists for the ticket.

### Phase 9 — The first owner move (step 32)  · status: todo

**Depends on:** Phase 5, Phase 6, Phase 7, Phase 8. Outside this plan: step 31, and the check of the owner mapping by nate.

#### Work Order

**Goal:** item 1103 and one representative owner work from the List.

**Spec:**
1. Use the owner move tool of step 27. Do each row of the table "The owner move" of plan version 7. Where the table names morty, read simone.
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

**Acceptance gate:** the report gives each entry its result, and no item is made twice. The representative owner takes its next work from the List and brings one full item from start to Delivered.

### Phase 10 — The other owner moves (step 33)  · status: todo

**Depends on:** Phase 9

#### Work Order

**Goal:** each other owner works from the List.

**Spec:**
1. Move one owner at a time, with the procedure of Phase 9.
2. A style team gets its one style item. Its tickets stay in its style list.
3. Keep one list of the owners: moved, next, and not moved.

**Files:**
- `docs/as-built/showrunner-automation.md` — the owners that work from the List

**Workers:** 1 writer — the moves are operations; the director runs them.
- `impl` — the document, and each repair that a move needs

**State:** as in Phase 9, for each owner.

**Constraints from prior phases:** Phase 9 proves the procedure on one owner.

**Acceptance gate:** each owner completes one full item after its move. Each style team selects and merges one ticket, its count follows, and no item exists for the ticket.

### Phase 11 — The old work sources stop (step 34A)  · status: todo

**Depends on:** Phase 10

#### Work Order

**Goal:** no tool writes or reads a unit queue file, a "-next" file, an add-on list or a phased plan.

**Spec:**
1. Remove `/unit:queue`, `/unit:add_ons`, the "-next" files, `next_items_pending.md` and the phased plan format.
2. An add-on list goes only when each of its entries has a recorded result in a move report.
3. Keep the style list and each part of the phase tools and the style tools that a ticket uses.
4. Count the paths where an agent files a Proposal, and close each one. Only nate asks for a Proposal.
5. Correct each document that names a removed source.

**Files:**
- `scripts/production/unit_queue.py`, `scripts/production/unit_queue_list.py`, `scripts/production/unit_queue_map.py` — removed, with their tests
- `scripts/production/unit_phases.py`, `scripts/hooks/stop-direct-continue.py`, `scripts/agents/shutdown.py`, `scripts/production/merge_checkpoint.py`, `scripts/production/proposals_table.py` — no read of an old source
- `commands/unit/queue.md`, `commands/unit/add_ons.md` — removed
- `commands/unit/direct.md`, `commands/unit/checkpoint.md`, `commands/plan/phase_review.md`, `docs/direct_plan_format.md`, `docs/direct/compose_work_order.md`, `docs/direct/run_phase_review.md` — no old source
- `config/list_stop.conf`, `config/list_copy.conf` — no unit queue store

**Workers:** 2 writers — split by programs and documents. `test` opens as `impl`.
- `impl` — the Python files, their tests and the config
- `test` — opens as `impl`: the commands and the documents

**State:** the removal of the old source files, after the yes of nate for each removal kind.

**Constraints from prior phases:** each owner has a map file and a move report.

**Acceptance gate:** the affected gate of the Delegation Context passes. A search finds no supported writer of a retired source. A style team selects a ticket, restarts it and merges it.

### Phase 12 — The old model stops (step 34B)  · status: todo

**Depends on:** Phase 11

#### Work Order

**Goal:** the List has one model, with no switch, no work source setting and no Unit field.

**Spec:**
1. First show the four facts: each owner has moved; no supported writer of a retired source is left; no recovery needs the old code; and the handover facts for the release.
2. Remove the old model behavior, the model switch, the source settings, the Unit field of the record, and the compatibility for old sources.
3. The end of the daily scan of step 37 is not one of the facts.

**Files:**
- `scripts/production/list_settings.py`, `scripts/production/list_records.py`, `scripts/production/the_list.py` — the old model and the Unit field
- `scripts/review_links/list_page.py` — the old model on the page
- `scripts/production/test_the_list.py`, `scripts/production/test_list_format.py`, `scripts/review_links/test_list_page.py` — their tests
- `docs/as-built/the-list.md` — one model

**Workers:** 1 writer + 1 tester — the record and its readers change together.
- `impl` — the programs and the document
- `test` — the three test files

**State:** List records: the Unit field goes.

**Constraints from prior phases:** Phase 11 leaves no writer of an old source.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, a style team selects a ticket, restarts it after a stop of the session and merges it; the count follows; its ended folder is removed by its `end` time; and no List item exists for the ticket.

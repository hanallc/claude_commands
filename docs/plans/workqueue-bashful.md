# bashful: the new pages and the validation

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 24, 17 and 30 of the work queue.
> **As-built disposition: amend** — `docs/as-built/review-links.md`, `docs/as-built/the-list.md`, `docs/as-built/list-copy.md`

## Source

2026-12-22 16:48 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-bashful.md and do its steps in order.

## Delegation Context

- **Project:** the List in the Claude commands repository. This unit makes the workflow page, the Sequence view and the validation of the new work model.
- **Project started:** 2026-12-22T09:56:05.490+00:00
- **Stack:** Python 3.13, `unittest`, `basedpyright` with zero errors and zero warnings, plain HTML, CSS and browser script in Python strings, `bwrap` and headless Firefox for the sealed copy.
- **Layout:** `scripts/review_links/` (pages and server), `scripts/production/` (records, List operations, model modules), `scripts/list_copy/` (sealed copy), `config/` (settings), `docs/as-built/`.
- **Key files:**
  - `config/workflow.conf` — the definition: `states`, `marks`, `steps`, `types`, `workflow.<name>`, `buttons`, `found_work`, `rules`. Each entry has a `.shown` word.
  - `scripts/production/workflow.py` — `read()` gives the shown words of states, marks and types only. The unit happy changes it (branch `origin/happy-p2`).
  - `scripts/review_links/serve.py` — the page server. `do_GET` sends each fixed path to its page; the Settings route (`settings_page.PAGE_PATH`) is a short example with a Content-Security-Policy. The unit grumpy owns this file.
  - `scripts/review_links/page_frame.py` — `icon_svg(name)` reads one icon from `scripts/review_links/lucide/`. Each icon that `workflow.conf` names is there.
  - `scripts/review_links/list_page.py` — `SequenceGroup` (2578), `sequence_html` (2602), `sequence_add_button` (2679), `ListLinks.group` (2441), the Sequence style (6567 to 6606 and 6687 to 6696) and the Sequence script (12273 to 12284 and 12378 to 12630).
  - `scripts/list_copy/box.py`, `inside.py`, `proof.py`, `list_copy.py` — the copy, the box, the scripted role, the page server and browser of the box, the proof of the seal.
  - `docs/as-built/list-copy.md` — how to use a sealed copy.
  - `/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md` — the source plan. Section 2 holds the model, section 4 the Plan tables, section 5 step 30.
- **Test lanes:** none. Each Python test is beside its source, as `test_<module>.py`.
- **Focused test:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite>/<file>.py`, for example `review_links/test_workflow_page.py`. Run one test at a time.
- **Type check:** `basedpyright <changed Python files>`. The footer reads `0 errors, 0 warnings, 0 notes`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`. Commit the candidate and merge main first.
- **Invariants:**
  - The model switch stays off on the real List. Source: `unit-rules.md`.
  - A proof writes only to a fresh sealed copy. Source: `unit-rules.md`.
  - Add no check, guard or refusal without the yes of nate. Source: `unit-rules.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A thing that nate sees and that no approved picture shows is a question for workqueue. Source: `brief-bashful.md`.
  - A new record field needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
- **Fresh facts:** Phases 5 to 8 use code that other units have not merged. Before the dispatch of each one, merge main and run `/plan:to_phased_plan` on this file.

## Phases

### Phase 1 — The workflow page (step 24)  · status: done

#### As-built

`/console/workflow.html` shows the workflows of `config/workflow.conf` as tabs, boxes, a flow chart and one example item that moves step by step. The console menu shows it as Workflows, after Studio.

- `workflow_page.read()` returns a `Definition`. Each request reads the file again. A missing or blank key uses the repository value. A read error gives a 503 answer with one sentence.
- Each `Scenario` holds `Event` rows. An event stores its actor (`you`, `agent` or `list`), its place and its mark. Model words are placeholders with fixed names, such as `{buttons.add_to_queue}`.
- The page loads no library and has the same dark colors in each console theme. Below 1400 pixels it scrolls sideways.
- The address part is `#<workflow>/<scenario>/<step>`. The first step is zero.
- The page has the shared heading, with the owner and the New item button.

**Files:**
- `scripts/review_links/workflow_page.py`, `scripts/review_links/test_workflow_page.py` — the reader, the scenarios, the page and the tests
- `scripts/review_links/serve.py`, `scripts/review_links/page_frame.py` — the route and the owner page
- `config/console.conf`, `scripts/review_links/console.py`, `scripts/review_links/lucide/workflow.svg` — the menu entry
- `scripts/list_copy/proof.py` — the operation that renames a word and reads it on the page
- `scripts/list_copy/inside.py` — `failure_detail`, the reason of a failed tool
- `docs/as-built/review-links.md` — the page and its address

**Binds later work:** a tool that fails in the sealed copy gives its own reason through `failure_detail`.

**Gotchas:** the page server sends a pending message again only at its start. A failed send check in the sealed copy restarts the server.

**Ruled out:** three.js, because only the older mockup uses it; an actor that the page guesses from the text of an event.

### Phase 2 — The validation run and its four-part record (step 30a, frame)  · status: done

#### As-built

`list_copy.py validate --report <folder>` runs a fixed list of operations on a fresh sealed copy and writes `report.json`. `list_copy.py compare <approved folder> <new folder>` prints each operation and part that is different, and returns 1 for a difference.

- `validation_list.OPERATIONS` is the table. An `Operation` holds one `Tool` command of a scripted role or one `Press` in the box browser.
- The run makes one producer and two units, and its own test items. A result names them, never a number or a staff ID.
- Each `OperationResult` has four parts: the changed record fields, the new outbox lines, the work read of each role, and what the page of each changed item shows. Page words have their fixed names from `config/workflow.conf`.
- A part that main cannot give is `NotBuilt(step)`. The report lists it as `not built` with its step. Only a failed operation makes `validate` return 1.
- A read failure names its part. The other parts and the later operations continue.
- The clock starts at noon UTC on January 1, 2030. Each operation starts one hour after the last one. `box.set_clock` writes the offset, and `stand_ins/clock/usercustomize.py` applies it to `time.time()` and `datetime.now()` of each Python process. The browser uses the same offset.

**Files:**
- `scripts/list_copy/validation.py` — the run in the box and the four parts
- `scripts/list_copy/validation_list.py` — the roles and the operations
- `scripts/list_copy/validation_result.py` — the result form, its names and the comparison
- `scripts/list_copy/stand_ins/clock/usercustomize.py`, `scripts/list_copy/box.py` — the clock
- `scripts/list_copy/list_copy.py` — the commands `validate` and `compare`
- `scripts/list_copy/test_validation.py` — the tests
- `docs/as-built/list-copy.md` — the commands, the report and the clock

**Binds later work:** the forms of `Operation`, `OperationResult` and `NotBuilt`; the comparison ignores the revision.

**Gotchas:** monotonic time stays real, so time limits work. A projection repeats its item, so the report gives only its name and a change mark. A failed notice can follow a successful save.

### Phase 3 — The operations that main has (step 30a, first part)  · status: todo

**Depends on:** Phase 2

#### Work Order

**Goal:** the fixed list has each workflow, mark and button of the plan tables that main can run.

**Spec:**
1. Take the operations from sections 2 and 4 of the source plan. Make one operation for each row or value, with the name `<table>.<row>`.
2. This phase has: the design field table, the marks (set and removed), the study, task and question workflows, the found-work answers, the "after item N" links and the buttons of `config/workflow.conf`.
3. List each row of these tables in `validation_list.py`, also when main cannot run it. Such a row has the value `not built` and names its step.
4. Each page action is a real press in the box browser. Each agent action is a tool command of a scripted role.
5. When a table and main give different results, do not change the table or main. Report the difference to workqueue with the operation name.

**Files:**
- `scripts/list_copy/validation_list.py` — the operations
- `scripts/list_copy/validation.py` — new kinds of action, if an operation needs one
- `scripts/list_copy/test_validation.py` — each table row has one operation or one `not built` entry

**Workers:** 1 writer + 1 tester — the operations are one table.
- `impl` — `validation_list.py`, `validation.py`
- `test` — `test_validation.py`: the coverage of each table row

**State:** only files in the sealed copy and the report folder

**Constraints from prior phases:** Phase 2 fixes the form of an operation and of a result.

**Acceptance gate:** `list_copy/test_validation.py` passes, the type check is clean and the affected gate passes. Two runs give equal results. The report names each `not built` row and its step.

### Phase 4 — The Sequence view (step 17)  · status: todo

**Depends on:** Phase 1. Outside this plan: step 13 and the release of step 14F for the merge; Phase 4 of happy for the step control.

#### Work Order

**Goal:** an item that is part of a sequence shows it as in the approved picture `a63419d2475f`.

**Spec:**
1. The picture is http://100.103.14.30:8765/images/a63419d2475f/image.png. Its source is `/home/natepiano/rust/hanadocs/morty/mockups/work-queue/sequence-view.html`. The three notes below its frame explain the picture to nate. They are not part of the view.
2. The four rules of the source plan, section 4: completed items collapse to the left into one stack with a count; the view scrolls up and down and left and right; each step has its color; an item of a sequence shows that sequence when nate opens it.
3. `sequence_view.py` replaces `sequence_html`, `SequenceGroup`, their style and their script in `list_page.py`. Remove the old code in the same change. `list_page.py` keeps only the calls.
4. A completed step has only Delivered or Closed items. The first step that is not completed has "now" in its label. One press shows the completed steps; one more press hides them.
5. The heading shows the place of the item, the plan (`ListItem.part_of`) and its count. The count comes from the counted state of happy (`plan_state.py`). With no plan, the heading shows only the place.
6. The step beside "Working" is the control of happy (Phase 4 of happy). Do not make a second one. An item with no step shows only its state.
7. The view opens with the current item in sight. A change of the page keeps the scroll place and the opened stack.
8. The controls are as in the approved picture `9860053ad40a` (nate, Dec 22): http://100.103.14.30:8765/images/9860053ad40a/image.png. Its source is `/session/worktree-43/workqueue-bashful-phase-1/pictures/sequence-view-controls.html`.
   - The type icon and the ETA are always on the card. Each time has its zone, for example "ETA today 21:00 +07". An item with no ETA shows "No ETA yet".
   - The start delay is on the card of the opened item, and on an item that has a delay.
   - Unlink shows on pointer hover and on keyboard focus of a card.
   - Two + buttons show on pointer hover and on keyboard focus of a step. The + in the label adds an item in parallel. The + on the arrow adds an item after the step.

**Files:**
- `scripts/review_links/sequence_view.py` — new: the view, its style and its script
- `scripts/review_links/test_sequence_view.py` — new: tests
- `scripts/review_links/list_page.py` — the old Sequence goes; the calls stay
- `scripts/review_links/test_list_page*.py` — the tests of the old Sequence move or change
- `docs/as-built/the-list.md` — the Sequence view

**Workers:** 1 writer + 1 tester — the move out of `list_page.py` is one change.
- `impl` — `sequence_view.py`, `list_page.py`, `docs/as-built/the-list.md`
- `test` — `test_sequence_view.py` and the Sequence tests of `test_list_page*.py`: the stack, its count and its two presses, a sequence with no completed step, one with only completed steps, a missing item, a held unlink, a keyboard user

**State:** none

**Constraints from prior phases:** none from this plan. The merge goes between two steps of happy on `list_page.py`.

**Acceptance gate:** `review_links/test_sequence_view.py` and the List page tests pass, the type check is clean and the affected gate passes. A browser picture from a sealed copy, with a long sequence, agrees with `a63419d2475f`. Each Sequence control that stays works in the box browser.

### Phase 5 — The move of the proposals (step 14D)  · status: todo

**Depends on:** none in this plan. Outside this plan: the general move tool (`origin/grumpy-p12`) for the start; `record_details` and the new record form of sleepy, and the release of step 14C, for the merge.

#### Work Order

**Goal:** the proposal records move into their List items with one tool run, and each writer uses the item when the route says "moved".

**Spec:**
1. `/home/natepiano/rust/hanadocs/showrunners/workqueue/proposal-move-contract.md` is the specification. Its tables of destinations, fields, history, old links and writers are the acceptance list.
2. Add the row `Family.PROPOSALS` to `FAMILY_MOVES` in `family_move.py`. Use the general tool of grumpy. Do not make a second move tool.
3. The stop makes the map, and the move uses only this map. A record that changes after the map stops the move before the first write. The route changes at the release only.
4. Each writer in section 6 of the contract finds the item by the old key and writes to `record_details` or to the item. No writer changes a proposal file after the move.
5. The creation of new records belongs to sleepy. Changes to `serve.py` and `review_actions.py` go to grumpy as text.
6. The move changes no title, state, type, owner, producer, queue place, mark or updated time. It sends no message.
7. The proof runs the full move on a fresh sealed copy, stops it at the first item write, at the last item write and at the route change, and restores each time.

**Files:**
- `scripts/production/family_move.py` — the row for the proposals
- `scripts/production/proposal_move.py` — new: read, compare, join and save of one proposal
- `scripts/production/proposal_issue.py` — the writers
- `scripts/review_links/decision_items.py` — the writers of the List part
- `scripts/review_links/decision_store.py` — the store of an answer
- `scripts/style/style_proposals.py` — the style decisions
- `scripts/production/new_records.py` — the form of the proposal details
- `scripts/production/the_list.py` — `_record_decision` only
- `scripts/production/family_move_proof.py` — the connection to the proof of the family
- `scripts/production/proposal_move_proof.py` — new: the actions of this family on a sealed copy
- `scripts/production/test_proposal_move.py` — new: tests, one for each writer with the route at "moved"
- `commands/next.md` — the changed commands
- `commands/issue.md` — the changed commands
- `commands/unit/direct.md` — the changed commands
- `commands/showrunner/proposal.md` — the changed commands
- `commands/showrunner/nightly.md` — the changed commands
- `docs/direct/final_gate_commit.md` — the changed commands
- `docs/style_production.md` — the changed commands
- `docs/as-built/style-showrunner.md` — the changed commands
- `docs/as-built/the-list.md` — the move of the proposals

**Workers:** 1 writer + 1 tester — the move and its writers share one record form.
- `impl` — the tool files and the documents
- `test` — `test_proposal_move.py` and the changed expectations of the present proposal tests

**State:** on the real List nothing before the live stop. Proofs use a sealed copy.

**Constraints from prior phases:** none from this plan.

**Acceptance gate:** the tests pass, the type check is clean, the affected gate passes, and the proof passes on a sealed copy. An independent review compares the contract with the code. The commit goes to simone before Dec 24, 06:00 +07. The live stop is planned for Dec 24, 14:00 +07.

### Phase 6 — The move of the efficiency lines (step 14E)  · status: todo

**Depends on:** Phase 5. Outside this plan: the release of step 14D for the merge.

#### Work Order

**Goal:** the ledger lines of the nightly review move into their List items, and the nightly review works with List items when the route says "moved".

**Spec:**
1. `/home/natepiano/rust/hanadocs/showrunners/workqueue/efficiency-move-contract.md` is the specification. Its tables are the acceptance list.
2. Add the row `Family.EFFICIENCY` to `FAMILY_MOVES`. Use the parts of Phase 5 that fit both families.
3. The move makes exactly one new item, for line 35. Lines 6, 7 and 34 stay stored, and their old links show the stored line read only.
4. Each writer in section 6 of the contract uses the item. `candidates.py next` keeps the order of gain. `candidates.py outcome` accepts `L<n>` and the old `E<n>`.
5. The creation of new records belongs to sleepy. The read-only view of a stored line is in `serve.py`: grumpy gets that change as text.
6. The proof is the proof of Phase 5 with this family.

**Files:**
- `scripts/production/family_move.py` — the row for the efficiency lines
- `scripts/production/efficiency_move.py` — new: read, compare, join and save of one line
- `scripts/nightly_review/candidates.py` — the writers of the nightly review
- `scripts/review_links/efficiency_reviews.py` — the review records
- `scripts/review_links/decision_items.py` — the writers of the List part
- `scripts/review_links/decision_store.py` — the store of an answer
- `scripts/review_links/review_page.py` — the two readers of a linked card that expect a ledger position
- `scripts/production/family_move_proof.py` — the connection to the proof of the family
- `scripts/production/efficiency_move_proof.py` — new: the actions of this family on a sealed copy
- `scripts/production/test_efficiency_move.py` — new: tests, one for each writer with the route at "moved"
- `commands/showrunner/nightly.md` — the changed commands
- `docs/as-built/the-list.md` — the move of the efficiency lines

**Workers:** 1 writer + 1 tester — as in Phase 5.
- `impl` — the tool files and the documents
- `test` — `test_efficiency_move.py` and the changed expectations of the present nightly review tests

**State:** on the real List nothing before the live stop. Proofs use a sealed copy.

**Constraints from prior phases:** Phase 5 sets the form of a family row and of its proof.

**Acceptance gate:** the tests pass, the type check is clean, the affected gate passes, and the proof passes on a sealed copy. An independent review compares the contract with the code. The commit goes to simone before Dec 24, 11:00 +07. The live stop is planned for Dec 24, 19:00 +07.

### Phase 7 — The operations of the new model (step 30a, second part)  · status: todo

**Depends on:** Phase 3. Outside this plan: steps 21B, 22B, 23B, 25 and 26B.

#### Work Order

**Goal:** the fixed list has no `not built` row and no `not built` part.

**Spec:**
1. The copy of a validation run has the model switch on (`list_settings`). The switch is a setting of the copy only.
2. Add one operation for each row of: the step events (late, repeated, equal time, old count), the readiness table, the result table of the work read, the take and the design take with two takers at once, the "not before" wake, the 11 cases of rule 12, each row of the approval buttons table with both buttons, the counted state table, and the counted states of decision 5.
3. The operations of Phase 3 run again with the switch on. Part 3 of each result comes from the work read of sneezy.
4. A repeating role, a restart and a failed send use the tools that `inside.py` has. A failed send restarts the page server, because the server sends a pending message again only at its start.
5. Connect the count of the Sequence heading ("14 of 31 closed") to the closed count that the unit happy makes. This is one line in `sequence_view.py`, with one test.

**Files:**
- `scripts/list_copy/validation_list.py` — the operations
- `scripts/list_copy/validation.py` — the switch, the work read
- `scripts/list_copy/test_validation.py` — the coverage
- `scripts/review_links/sequence_view.py`, `scripts/review_links/test_sequence_view.py` — the closed count

**Workers:** 1 writer + 1 tester — the operations are one table.
- `impl` — `validation_list.py`, `validation.py`, `sequence_view.py`
- `test` — `test_validation.py`, `test_sequence_view.py`

**State:** only files in the sealed copy and the report folder

**Constraints from prior phases:** Phase 3 names each missing row and its step.

**Acceptance gate:** `list_copy/test_validation.py` passes, the type check is clean and the affected gate passes. The report has no `not built` entry. Two runs give equal results.

### Phase 8 — The report for nate (step 30, parts b to e)  · status: todo

**Depends on:** Phase 7. Outside this plan: steps 17, 27B, 28B and 29, and the result of step 29a.

#### Work Order

**Goal:** one command runs step 30 on a fresh copy of the main of that day and makes the report that nate checks.

**Spec:**
1. The run has the five parts of step 30: (a) the fixed list; (b) the List stop and the cutover tool on the whole copy, with the checks of cutover steps 5 and 6; (c) the owner move of item 1103 and one owner; (d) the scripted role takes one item from start to Delivered; (e) one run of the daily follow-up.
2. The script calls the tools of steps 27, 28 and 29. It does not repeat their code.
3. The report has the revision, the results of (a), the time of each part of the stop, pictures, one recording from the box browser and the outbox. `ffmpeg` makes the recording from browser pictures; the box has no screen.
4. The report page is dark, for a desktop, and in the words of nate. It shows failures first. Send its path to workqueue.
5. The report states the two numbers for the Go request: the sum of the stop limits and the restore time.

**Files:**
- `scripts/list_copy/validation.py` — parts (b) to (e)
- `scripts/list_copy/validation_report.py` — new: the report page and the recording
- `scripts/list_copy/list_copy.py` — the full run
- `scripts/list_copy/test_validation.py` — tests
- `docs/as-built/list-copy.md` — the full run

**Workers:** 2 writers — the report page is separate from the run.
- `impl` — `validation.py`, `list_copy.py`, `test_validation.py`, `docs/as-built/list-copy.md`
- `test` — opens as impl: `validation_report.py`

**State:** only files in the sealed copy and the report folder

**Constraints from prior phases:** Phase 2 makes `compare`; the cutover compares its own run with the report folder of this phase.

**Acceptance gate:** `list_copy/test_validation.py` passes, the type check is clean and the affected gate passes. One full run on the main of that day gives the report with no failure. simone and then nate check the report.

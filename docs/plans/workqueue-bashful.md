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
- **Fresh facts:** Phases 4 to 6 use code that other units have not merged. Before the dispatch of each one, merge main and run `/plan:to_phased_plan` on this file.

## Phases

### Phase 1 — The workflow page (step 24)  · status: done

**Depends on:** none

#### Work Order

**Goal:** `/console/workflow.html` shows the five workflows as in the approved picture `7f568467980f`, with each word of the model from `config/workflow.conf`.

**Spec:**
1. The source of the picture is `/home/natepiano/rust/hanadocs/morty/mockups/work-queue/workflow-2d.html`. Move its layout, style, animation, controls and scenario text into the new page. Do not make a new design.
2. The page is 2D HTML, CSS and SVG. The mockup loads no library, so the page loads no library. three.js belongs to the older mockup `workflow-flow.html`; do not use that one.
3. `workflow_page.py` has its own reader of the definition. It does not change `scripts/production/workflow.py`. Use `workflow.read()` for the words of states, marks and types. Read the other keys with `conf.read("workflow")`, inside `conf.one_read_per_file()`. A missing or blank key uses the repository value, as `workflow.read()` does.
4. These parts come from the definition: the workflow tabs and their order in the file, the item types of each workflow (without the entries with `old=yes`), the steps of each workflow, the state, mark, step, type and button words, and the mark icons.
5. The scenario text is data in the module. In it, write each word of the model as a placeholder with its fixed name, such as `{buttons.add_to_queue}` or `{states.queued}`. The page fills the placeholders. A sentence that uses a common word, such as "the work continues", has no placeholder.
6. Each event of a scenario names its actor (`you`, `agent` or `list`), its place, its mark, and where needed the count, the sequence and the stopped lines. The mockup guesses the actor with a regular expression (`who`). Do not keep that guess. Store the actor that the pictures show.
7. Keep these parts of the mockup: the tabs, the Show row, the moving dashed lines, the white card with the mark above it, the flow chart with one row for each actor that the scenario uses, "moves to", "stays in" and "mark gone", the count of a Plan, the sequence rows of a Plan, the Back, Play and Next buttons, the arrow keys, and the address part `#<workflow>/<scenario>/<step>`.
8. The page has the fixed dark colors of the picture in each console theme. Below its width of 1400 pixels, the page scrolls sideways. A long word stays inside its flow chart box. With `prefers-reduced-motion`, the lines do not move.
9. Escape each word of the file for HTML. In the script data, also escape `<`.
10. The route is one branch in `do_GET` of `serve.py`, for `workflow_page.PAGE_PATH`. It has the same access check and Content-Security-Policy as the Settings route. Each request reads the file again. On a read error, the page answers 503 with one sentence, as the Settings route does.
11. The console menu has the entry "Workflows" after "Studio", as in the approved picture `49a6df679bb4` (nate, Dec 22): http://100.103.14.30:8765/images/49a6df679bb4/image.png. The page has the shared heading of each console page: the owner name and the New item button.
12. Add one operation to `Operations.pages` in `proof.py`: "browser: a renamed word shows on the workflow page". It stops the page server, copies the config folder to a writable folder of the box, starts the server with `CONF_DIR` on that folder, opens the page, renames `states.queued.shown`, opens the page again and reads the new word in the box, in the flow chart and in "moves to". Then it starts the server with the first config again. It saves one picture before and one after the rename.

**Files:**
- `scripts/review_links/workflow_page.py` — new: the reader, the scenarios, the page
- `scripts/review_links/test_workflow_page.py` — new: tests
- `scripts/review_links/serve.py` — one route, with the shared owner control
- `scripts/review_links/page_frame.py` — the page in `OWNER_PAGES`
- `config/console.conf`, `scripts/review_links/console.py`, `scripts/review_links/lucide/workflow.svg` — the menu entry
- `scripts/review_links/test_console.py`, `scripts/review_links/test_serve_new_items.py` — one more console page
- `scripts/list_copy/proof.py` — one operation
- `scripts/list_copy/inside.py`, `config/list_copy.conf` — the reason of a failed tool; the documents of the new productions
- `docs/as-built/review-links.md` — the page and its address

**Workers:** 1 writer + 1 tester — the page is one new module.
- `impl` — `scripts/review_links/workflow_page.py`, `scripts/review_links/serve.py`, `docs/as-built/review-links.md`
- `test` — `scripts/review_links/test_workflow_page.py`, `scripts/list_copy/proof.py`: each scenario of the mockup is on the page; a rename of one word of each kind (state, mark, step, type, button, workflow) shows and the old word is gone; a missing key; a word with `<`; the route, its access check and its 503 answer

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** `review_links/test_workflow_page.py` passes, the type check is clean and the affected gate passes. `list_copy.py prove` passes with the new operation. A browser opens the nine views of `7f568467980f` (`code/normal/3`, then the views named in `.review-link-image.json`) at 1500 pixels, and each one agrees with its picture. The page is on main before step 9A of grumpy, or this branch merges main again.

### Phase 2 — The validation run and its four-part record (step 30a, frame)  · status: todo

**Depends on:** none

#### Work Order

**Goal:** `list_copy.py validate --report <folder>` runs a fixed list of operations on a fresh sealed copy and writes the same four-part result on each run.

**Spec:**
1. An operation has a fixed name, the test items that it uses, and one action: a tool command of a scripted role, or a press in the box browser. The operations are data in one table, in their run order.
2. The script makes its own test roles (one producer, two units) and test items in the copy. Each has a name in the list. A result names a role or an item by that name, never by its number or staff ID. Only test items have a test role as owner.
3. For each operation, record:
   1. the changed records: each store file that changed, as the changed fields of the named record;
   2. the outbox lines that the operation added;
   3. the work read of each test role: for each item its row of the result table, its place and its reason;
   4. for each test item that the operation changed, the state, marks, step and buttons that its page shows, each by its fixed name in `config/workflow.conf`; for a page action also the kind of result at once and later: `waits`, `applied` or `error`.
4. The fixed clock is a stand-in file, `stand_ins/clock/usercustomize.py`. The box adds its folder to `PYTHONPATH` for a validation run only. It moves `time.time` and `datetime.now` of each Python process by one offset, which it reads from a file in `/sealed/work`. The run starts at one fixed time. The script changes the offset to move the clock. A trial on Dec 22 showed that `the_list.now()` follows this stand-in through `scripts/lib/py`. The monotonic clock stays real, so each time limit works. The browser of the box gets the same offset.
5. In a result, write a time that an operation made as the name of that operation. Write each planned time as its difference from the fixed start.
6. `list_copy.py compare <approved folder> <new folder>` prints each operation whose result is different, with its part, and ends with 1. The cutover uses it in its step 1.
7. A part that main cannot give yet has the value `not built`, with the step that brings it. The report counts these. This is a scope note of this plan; Phase 5 removes them.
8. The report names the revision, the number of operations, each failure and each `not built` part.
9. The first operations prove the frame: add an item for each type that main has, queue, move, start, deliver and close.

**Files:**
- `scripts/list_copy/validation.py` — new: the run in the box and the record
- `scripts/list_copy/validation_list.py` — new: the operations, the test roles and the test items
- `scripts/list_copy/validation_result.py` — new: the result form, its names and the comparison
- `scripts/list_copy/test_validation.py` — new: tests
- `scripts/list_copy/stand_ins/clock/usercustomize.py` — new: the clock
- `scripts/list_copy/box.py` — the clock option
- `scripts/list_copy/list_copy.py` — the commands `validate` and `compare`
- `docs/as-built/list-copy.md` — the commands and the clock

**Workers:** 2 writers — the result form is separate from the run.
- `impl` — `validation.py`, `validation_list.py`, `box.py`, the clock, `list_copy.py`, `docs/as-built/list-copy.md`; hub: `list_copy.py`
- `test` — opens as impl: `validation_result.py`, `test_validation.py`

**State:** only files in the sealed copy and the report folder

**Constraints from prior phases:** none. This phase can run beside Phase 1 on its own branch (workqueue, Dec 22). That branch does not change this plan document or `proof.py`. The validation uses `Page`, `ScriptedRole`, `PageServer` and `box_browser` as they are.

**Acceptance gate:** `list_copy/test_validation.py` passes, the type check is clean and the affected gate passes. Two runs on two fresh copies give equal results. A run with one changed operation makes `compare` name that operation. The real stores have no change, as part 4 of the proof of the seal shows.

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

### Phase 5 — The operations of the new model (step 30a, second part)  · status: todo

**Depends on:** Phase 3. Outside this plan: steps 21B, 22B, 23B, 25 and 26B.

#### Work Order

**Goal:** the fixed list has no `not built` row and no `not built` part.

**Spec:**
1. The copy of a validation run has the model switch on (`list_settings`). The switch is a setting of the copy only.
2. Add one operation for each row of: the step events (late, repeated, equal time, old count), the readiness table, the result table of the work read, the take and the design take with two takers at once, the "not before" wake, the 11 cases of rule 12, each row of the approval buttons table with both buttons, the counted state table, and the counted states of decision 5.
3. The operations of Phase 3 run again with the switch on. Part 3 of each result comes from the work read of sneezy.
4. A repeating role, a restart and a failed send use the tools that `inside.py` has.

**Files:**
- `scripts/list_copy/validation_list.py` — the operations
- `scripts/list_copy/validation.py` — the switch, the work read
- `scripts/list_copy/test_validation.py` — the coverage

**Workers:** 1 writer + 1 tester — the operations are one table.
- `impl` — `validation_list.py`, `validation.py`
- `test` — `test_validation.py`

**State:** only files in the sealed copy and the report folder

**Constraints from prior phases:** Phase 3 names each missing row and its step.

**Acceptance gate:** `list_copy/test_validation.py` passes, the type check is clean and the affected gate passes. The report has no `not built` entry. Two runs give equal results.

### Phase 6 — The report for nate (step 30, parts b to e)  · status: todo

**Depends on:** Phase 5. Outside this plan: steps 17, 27B, 28B and 29, and the result of step 29a.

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

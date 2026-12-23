# dopey: the daily scan and the last reports

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List 1103: steps 28A, 14F, 28B, 37, 36 and 38 of the work queue.
> **As-built disposition: amend** — `docs/as-built/the-list.md`

## Source

2026-12-22 21:04 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-dopey.md and do its steps in order.

## Delegation Context

- **Project:** the List in the Claude commands repository. This unit makes the daily scan of the List, the move of the old change records, and the last two reports.
- **Project started:** 2026-12-22T14:20:14.076+00:00
- **Stack:** Python 3.13, `unittest`, `basedpyright` with zero errors and zero warnings.
- **Layout:** `scripts/production/` (records, List operations, record families), `scripts/review_links/` (pages and saves), `scripts/list_copy/` (sealed copy), `scripts/list_stop/` (List stop), `config/`, `docs/as-built/`.
- **Key files:**
  - `config/workflow.conf` — the definition of states, marks, steps, types and workflows.
  - `scripts/production/workflow.py` — `read() -> Definition`. It reads only the shown words today.
  - `scripts/production/list_records.py` — `ListItem`, `ItemState`, `ItemMark`, `ItemType`, `WorkStep`, `item_type`, `shown_step`, `load`, `item_store`.
  - `scripts/production/step_events.py` — `first_step(kind) -> WorkStep | NoStep`.
  - `scripts/production/the_list.py` — `add(..., before_save=)`, `fire_scheduled`, `_fire_scheduled_item`, `_prepare_scheduled_runs`.
  - `scripts/production/list_settings.py` — `read_model(folder)`, `Model`, `Family`, `Route`, `read_routes`.
  - `scripts/production/family_move.py`, `family_move_proof.py` — the move tool of grumpy, on `origin/grumpy-p12`. The tool is final at `b478a2bc73`. Its general form (`FamilyMove`, `FAMILY_MOVES`) is the same as at `d2a3f86c15`. Not on main yet. This unit makes the changes of `serve.py` and `review_actions.py` on `dopey-p3`, after the join of the next tip of grumpy (workqueue, Dec 22 22:14 +07).
  - `scripts/production/change_review.py`, `old_changes.py`, `obsolete_records.py` — the change tables, their old rows and the old key map.
  - `scripts/review_links/change_page.py`, `change_browser.py` — the page and the saves of a change.
- **Test lanes:** none. Each Python test is beside its source, as `test_<module>.py`.
- **Build:** none. Python has no build step.
- **Test:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite>/<file>.py`. Run one test at a time, through the build queue.
- **Lint:** `basedpyright <changed Python files>`. The footer reads `0 errors, 0 warnings, 0 notes`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`. Commit the candidate and merge main first.
- **Invariants:**
  - Start no gate and no focused test before the word of workqueue. Source: workqueue, Dec 22 21:07 +07.
  - The model switch stays off on the real List until step 31. With `Model.OLD`, no phase changes a record, a page or a send. Source: plan version 7, section 5, Stage 4.
  - A proof writes only to a fresh sealed copy (`docs/as-built/list-copy.md`). Use no `--parent` option until the change of bashful in `list_copy.py` is on main. That change makes the folder on `/build`. Source: `unit-rules.md`; workqueue, Dec 22 21:20 +07.
  - Add no check, guard or refusal without the yes of nate. The scan refuses no write. Source: `unit-rules.md` and `brief-dopey.md`.
  - New code goes into a new module. A shared file gets only the connection. Source: `unit-rules.md`.
  - A new record field needs a format release. Report it to workqueue. Do not add it. Source: `split.md`, section 4.
  - A text that nate reads needs its words approved by simone first. A new view needs one dark desktop picture first. Source: `brief-dopey.md`, `unit-rules.md`.
  - A List stop starts only when nate is here and workqueue says so. Source: `unit-rules.md`.
  - A module that imports `staff` needs a row in `docs/as-built/staff-accessors.md`. Source: the plan of sneezy, Phase 1.
- **Source documents:** the brief, the rules, `split.md`, `new-record-form.md` and `question-move-contract-review.md` are in `/home/natepiano/rust/hanadocs/showrunners/workqueue/`. "Plan version 7" is `/home/natepiano/rust/hanadocs/morty/work-queue-complete-plan-v7.md`.
- **Fresh facts:** Phases 3 to 6 use code of other units that is not on main. Before the dispatch of each of these phases, merge main and run `/plan:to_phased_plan` on this file. That run corrects the file facts.
- **Parallel work:** Phases 1 and 2 share no file and run beside each other. Phase 5 can run beside Phases 3 and 4. A parallel branch does not change this plan.
- **Merges:** Phase 1 alone. Phase 7 alone, before the stop of the investigations (Dec 24 09:00 +07). Phases 3 and 4 together, after the release of the proposals and efficiency moves (step 14E). Phase 5 alone, after steps 23B and 25. Phase 6 alone.
- **Operations (no code, not phases):**
  1. The List stop of the changes, planned for Dec 25 09:00 +07.
  2. Step 37: at the cutover, start the scan. Record each daily result, each Bug and the end.
  3. Step 36: after step 35, make the cull report again on the real List. Close or change an item only on the word of workqueue.
  4. Step 38: after step 36, give nate one list of the New items.

## Phases

### Phase 1 — The scan and the rule of the clean days (step 28A)  · status: done

#### As-built

- `workflow.read_rules() -> Rules` reads the type to workflow map, the `start`, `steps` and `end` of each workflow, and the marks from `config/workflow.conf`. It reads fixed keys, so a change to a shown word changes no rule. The word `none` gives an empty set.
- `workflow_scan.findings(items, rules)` is pure. `workflow_scan.scan(keeper)` reads each record separately, takes no lock and writes nothing. Each returns `tuple[Finding, ...]`.
- `Finding` has `number`, `kind` and `cause`. `FindingKind` is `UNREADABLE`, `NO_TYPE`, `STATE`, `STEP`, `STEP_MISSING` or `MARK`. Equal faults have an equal cause, for example `step/study/writing`. A cause holds no title and no item number.
- A Closed record gives a finding only when it is unreadable. A Task can also have each step of the code workflow.
- `scan_days.with_result`, `clean_days` and `decide` are pure. `decide` gives `ScanEnd.REMOVE` at the limit of clean days, `ASK` one time after the question limit, and `CONTINUE` in each other case. `REMOVE` wins over `ASK`. A day with no scan does not count and does not start the count again.

**Files:**
- `scripts/production/workflow.py` — the reader of the rules
- `scripts/production/workflow_scan.py` — the findings
- `scripts/production/scan_days.py` — the clean days and the end
- `config/the_list.conf` — `workflow_scan.clean_days=14`, `workflow_scan.question_after_days=30`

**Binds later work:** the daily job uses `workflow_scan.scan`, `scan_days.decide` and the two config limits.

**Gotchas:** `list_records.load` wraps a missing file in `ListError`; `scan` skips such a record. `workflow.plan.end` is empty in the file.

**Ruled out:** a rule that reads the title or other text of an item (nate, Dec 5).

### Phase 2 — The move contract of the changes (step 14F, contract)  · status: todo

**Depends on:** none

#### Work Order

**Goal:** simone can check one document that says how each old change moves to its item. It is with workqueue before Dec 25 03:00 +07.

**Spec:**

1. Write the contract in the form of `/home/natepiano/rust/hanadocs/showrunners/sdlc-question-move-contract.md`: Source, Destination, Fields, History, Old link, Writers, Release, Way back.
2. Take all counts from read-only reads of the live stores. Give each count its time and zone. The stop makes them again.
3. **Source:** the rows of each `change-review - <showrunner>.md` in `/home/natepiano/rust/hanadocs/change-review`, without the `.backup-*` files, and each other store that a change writer uses. The move does not change a source. The checksum is for one row, because many changes are in one file.
4. **Destination:** the key form is `<owner>/C<number>`. Use the map of `obsolete_records.py`. A withdrawn change opens the item in its Item column. C4136 has an empty column, and its commit `ab8b2583a7` names L5698. A withdrawn change with an empty column and no other destination shows the stored change, read only. C4129 to C4136 open L5685, L5698, L643, L5799, L3153, L643, L5821 and L5698.
5. **Fields:** use the row "Changes" of `new-record-form.md`. The key of a new change is `change/<owner>/L<n>/<merge hash, 8 characters>`. A moved change keeps its old key. A second change on one item adds one entry to `later_reports` and one to `record_details`. Name the item field and the later writer of the merge, the check steps, the picture, the verdict, the questions, the feedback and the review log.
6. **Writers:** list each function in `change_review.py`, `change_page.py`, `change_browser.py`, `old_changes.py`, `serve.py` and `review_actions.py` that writes a change. Give each one its result after the move.
7. Answer findings 1 to 8, 10 and 11 of `question-move-contract-review.md`, one row for each finding.
8. **Release and way back:** use the commands `map`, `move`, `check` and `release` of `family_move.py`. Say if the backup of the List stop holds each store that the move writes. Say what happens to a change that merges in the stop.
9. Put each open question for simone in one list at the end.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/change-move-contract.md` — new

**Workers:** 2 writers — the document is one file, so one worker writes it and one worker supplies facts.
- `impl` — the document
- `test` — opens as impl: the counts and the list of writers, as notes for `impl`

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** each part of the contract form has text. Each count has its command. Each writer has a file and line. Each named finding of the review has an answer. A reviewer checks each fact in the code before the document goes to workqueue.

### Phase 3 — The move tool has the changes (step 14F, move)  · status: todo

**Depends on:** the approved text of Phase 2. Outside this plan: the general form of the move tool on `grumpy-p12`.
The work is on branch `dopey-p3` in `/home/natepiano/worktrees/claude/dopey/p3` (workqueue, Dec 22 22:14 +07). It holds step 16 of sleepy at `0bc778df8c` and the questions tip of grumpy at `8fb2f022a9`. Join each later commit of the two units.

#### Work Order

**Goal:** `family_move.py` can plan, move, check and release the change records on a sealed copy.

**Spec:**

1. Follow the approved contract of Phase 2. Where it and this text differ, the contract is correct.
2. Add the row `Family.CHANGES` to `FAMILY_MOVES`, with its own source identity, row checksum, history type, comparison and save. Do not add a second move path. Put the family code into the new module `change_move.py`.
3. Keep the proof, the pictures, the check steps, the questions, the verdict and the feedback of each change, each with its time and author. When more than one change opens the same item, keep one history for each change.
4. A reply or a verdict that only the item has stays. A conflict of two texts stops the move before the first write.
5. The move changes no type, owner, queue place, mark or updated time of an item. It sends no message. It changes no state, with one exception of the contract (section 3): a Task in New with a change that has no verdict goes to Delivered (simone, Dec 22).
6. Extend `family_move_proof.py` to this family: an interrupted move, the recovery, the full move, the release and each FAIL case of the check.
7. `sweep_change_images` in `serve.py` keeps each picture that a List item names. If it cannot read a List item, it removes nothing. This merges before the move or with it (workqueue, Dec 22 22:14 +07).
8. Do the work in two parts. Part A is the new module, its test and the map of the withdrawn changes. Part B is the row in the move tool, the proof, the old links and the picture sweep. Phase 4 has the rest of section 7 of the contract: `save_receipts.py`, `review_actions.py` and the pending and Undo rules in `serve.py`.

**Files:**
- `scripts/production/change_move.py`, `scripts/production/test_change_move.py` — new: the family
- `scripts/production/family_move.py`, `scripts/production/family_move_proof.py`, `scripts/production/test_family_move.py` — the row and the proof
- `scripts/production/obsolete_records.py`, `scripts/production/test_obsolete_records.py` — the withdrawn changes
- `scripts/production/new_records.py` — the details of a moved change
- `scripts/production/the_list.py` — one save function for a moved item
- `scripts/review_links/serve.py`, `scripts/review_links/test_list_page.py` — the picture sweep (part B)
- `scripts/review_links/family_routes.py`, `scripts/review_links/moved_saves.py`, `scripts/review_links/test_moved_saves.py` — the old links (part B)
- `docs/as-built/review-links.md` — the sweep and the old links
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the behavior and the accessor row

**Workers:** 2 writers — split by file group.
- `impl` — part A: `change_move.py`, `obsolete_records.py`, `new_records.py`, `the_list.py` and the documents. Part B: `family_move.py` and `family_move_proof.py`
- `test` — opens as impl. Part A: `test_change_move.py` and `test_obsolete_records.py`. Part B: `serve.py`, its test and `test_family_move.py`

**State:** `family-moves/changes.json`, the item history, `.routes.json`

**Constraints from prior phases:** the contract gives the counts, the fields and the destination of each group. This unit makes the changes in the files of grumpy, after the join of the next tip of grumpy. grumpy does not make them (workqueue, Dec 22 22:14 +07).

**Acceptance gate:** the proof exits 0 on a fresh sealed copy, with an interrupted move and a restore. C4129 to C4136 open the items of the contract. The changed test files pass.

### Phase 4 — Each change writer follows the route (step 14F, writers)  · status: todo

**Depends on:** Phase 3. Outside this plan: the commit of sleepy that makes a new change as a List item (step 16).

#### Work Order

**Goal:** with the route at `moved`, each action on a change writes to its item, and Studio does each action. With the route at `source`, nothing changes.

**Spec:**

1. Follow the list of writers in the contract. Test each writer with the route at `moved`: it writes to the item, or it finds no open change. No old row changes.
2. Take the commit of sleepy into this branch. Do not write a second creation of a change.
3. Studio does each action of function 12 of the List 2287 table (`/home/natepiano/.local/share/review-links/89b17b/plan.md`).
4. An old form of a moved change keeps the words of nate through `moved_saves.py`. Do not add a second save.
5. The request IDs, submission names, attempts, delivery keys and results stay the same. The receipts read the moved item.
6. Make the changes of `serve.py` and `review_actions.py` on this branch, after the join of the next tip of grumpy (workqueue, Dec 22 22:14 +07).
7. `feedback_ids` in the details of a change names each feedback entry (Phase 3 writes the 31 old ones). The code that shows or counts a question of a moved change reads it, and a new feedback entry adds its ID. No reader looks in the log for the kind (workqueue, Dec 22 23:03 +07).

**Files:**
- `scripts/production/change_review.py`, `scripts/production/item_changes.py`, `scripts/production/test_change_review.py`, `scripts/production/test_item_changes.py` — the one item route of the row writers
- `scripts/production/the_list.py`, `scripts/production/list_records.py`, `scripts/review_links/answer_sources.py`, `scripts/production/test_the_list_change_links.py` — the readers of a Change report
- `scripts/review_links/change_page.py`, `scripts/review_links/change_browser.py`, `scripts/review_links/test_change_page.py` — the saves of the page
- `scripts/review_links/item_links.py`, `scripts/review_links/list_page.py`, `scripts/review_links/review_items.py`, `scripts/review_links/review_page.py`, `scripts/review_links/test_list_page_changes.py` — the actions in Studio
- `scripts/review_links/save_receipts.py`, `scripts/review_links/test_save_receipts.py` — the receipts
- `docs/as-built/review-links.md`, `docs/as-built/the-list.md` — the behavior

**Workers:** 3 writers — split by the writers, the report readers and the pages. `serve.py`, `review_actions.py` and the proof come in a second part, after the join of the next tip of grumpy.
- `impl` — `change_review.py`, `item_changes.py`, their tests and `docs/as-built/`; hub: `item_changes.py`
- `impl4` — opens as impl: `the_list.py`, `list_records.py`, `answer_sources.py` and their tests
- `impl3` — opens as impl: the other `review_links` files and their tests

**State:** the item history

**Constraints from prior phases:** `FAMILY_MOVES` has the changes. The item fields of a change are those of the contract. Merge main before the gate, because other units change `list_page.py`.

**Acceptance gate:** the proof of Phase 3 passes with these writers. A new change, a verdict, a question and a picture save on the sealed copy after the move. A completed request keeps its result across the move and the restore. A partial request sends only its missing message. The full test passes.

### Phase 5 — The scan as a daily Scheduled item, off (step 28B)  · status: done

**Depends on:** Phase 1. Outside this plan: steps 23B and 25 on main, for the merge only.

#### Work Order

**Goal:** the scheduled job can run the scan each day, make one Bug for each cause and end the scan. It is off.

**Spec:**

1. Put the code into the new module `workflow_scan_job.py`. `the_list.py` gets one call, at the run of a due Scheduled item.
2. A state file in the List folder, `.workflow-scan.json`, names the Scheduled item, the first day, the day results, the item of each cause and the end. With no file or with `Model.OLD`, the job does nothing.
3. `workflow_scan_job.py start` makes one Scheduled item with a daily repeat and writes the file. Only the cutover (step 31) runs it on the real List. A second start makes no second item.
4. When the run of that item is due, the job scans, saves the day result and settles the run. It sends no start message to an owner.
5. Each new cause gives one Bug that names the cause and its records. A cause with an open Bug gives no second Bug; the job adds the new records to the log of that Bug. When a cause comes back after its Bug closed, the job reopens that same Bug with the present reopen operation and adds the new records (workqueue, Dec 22). Two causes never share a Bug.
6. Write the reserved item number of a Bug, the Task and the question into the state file through `before_save` of `the_list.add`. After a stop between two writes, the next turn finds the item and makes no second one.
7. On `REMOVE`, the job makes one Task that removes only the scan and reports to nate. It ends the Scheduled item. The Task names the files of Phases 1 and 5, and it does not name old code.
8. On `ASK`, nate gets one question, through the present question path of an agent.
9. simone approves the words of the Bug, the Task, the report and the question before the checkpoint. The owner of the Bugs and of the Task is the config value `workflow_scan.owner`, with the value simone (approved by simone, Dec 22). After step 37 the owner changes on the word of morty.
10. The scan runs outside the List write lock and obeys `operation_deadline`. A scan that does not end in its time saves no day result, and the next turn runs it again.

**Files:**
- `scripts/production/workflow_scan_job.py`, `scripts/production/test_workflow_scan_job.py` — new: the job
- `scripts/production/the_list.py` — the one call
- `config/the_list.conf` — the owner key
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the behavior and the accessor row

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `workflow_scan_job.py`, `the_list.py`, the config file and the documents; hub: `the_list.py`
- `test` — opens as impl: `test_workflow_scan_job.py`

**State:** `.workflow-scan.json`, one Scheduled item, Bugs, one Task, one question

**Constraints from prior phases:** `workflow_scan.scan` gives the findings with their cause. `scan_days.decide` gives the end. The two limits are in `config/the_list.conf`.

**Acceptance gate:** on a fresh sealed copy with a given clock: a clean day, a day with a finding, the same cause on two days with one Bug, a cause that comes back after its Bug closed and reopens it, the end after 14 clean days, the question at 30 days, and a stop between two writes. With no state file, `fire_scheduled` gives the same records and sends as before. The affected gate passes.

### Phase 6 — The cull report and the New list (steps 36 and 38, tools)  · status: todo

**Depends on:** none

#### Work Order

**Goal:** one read-only tool gives the cull report and the list of the New items. It writes nothing to the List.

**Spec:**

1. `cull_report.py cull --out FILE` counts the old process items again: the open Proposal items, the open items with the tag `efficiency`, and the open "-next" lines. On Dec 5 they were 216, 165 and 108. Print each count beside its old count.
2. A Proposal that nate asked for (`RequestedBy.NATE`) is not in the cull. The report gives only its count.
3. Each other row has its number or file and line, its title, its owner, its age, and one answer: "keep as a Proposal" or "close", with a reason. The tool gives the facts and leaves the answer empty. A reader fills it from the item text. A row with no answer or no reason fails `cull_report.py check FILE`.
4. `cull_report.py new --out FILE` gives each New item for nate: number, title, type, owner and age, in groups by owner. A Question is not in it. The counts of the groups add up to the count of the List.
5. Use the present List readers. Show each time in the zone of nate.

**Files:**
- `scripts/production/cull_report.py`, `scripts/production/test_cull_report.py` — new: the two reports
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the commands and the accessor row

**Workers:** 1 writer + 1 tester — split by file.
- `impl` — `cull_report.py` and the documents
- `test` — opens as impl: `test_cull_report.py`

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** the test file passes. On a fresh sealed copy both reports agree with a direct count of the records, and no List file changes. The affected gate passes.

### Phase 7 — The pages show the backup during a List stop  · status: done

**Depends on:** none. It is its own commit on main, before the code of Phase 3 (workqueue, Dec 22 22:51 +07). The work is on branch `dopey-stop-view` in `/home/natepiano/worktrees/claude/dopey/stop-view`.

#### Work Order

**Goal:** from the first item write of a List stop to the release, each page shows the complete List from before the stop.

**Spec:**

1. In the states changing, checking, switched and restoring, the page server reads the List items, the routes and the model mark from the `list` store of the backup. In each other state it reads the live files. A stop whose tool died keeps its state, thus the pages keep the backup.
2. This is one read folder for all families. `NumberedRecords.folder()` of the collection `list` gives it. No family has its own rule. Only the page server installs the rule; the change, its check and each command read and write the live files.
3. No write uses the backup. The locks, the counter and the projection files of a List folder always have their live path. A page read in the view writes no handoff index and no projection.
4. A page or a cache that came from the backup does not show after the release or the recovery.
5. A held action applies one time after the release, also when its form came from a page of the view.
6. Change no file of `scripts/list_stop/`. bashful owns them.
7. The files that a move names in its stop (the plan, the inventory and the report of `family_move.py`) need no rule. A page reads the plan only when the route is moved, and the backup holds the route from before the stop.

**Files:**
- `scripts/review_links/stop_view.py`, `scripts/review_links/test_stop_view.py` — new: the state of the view and its tests
- `scripts/production/record_store.py` — the one read folder
- `scripts/production/the_list.py` — the projection folder and the handoff index in the view
- `scripts/review_links/serve.py`, `scripts/review_links/studio_cache.py`, `scripts/review_links/review_page.py` — install the rule and end the caches of the view
- `docs/as-built/list-stop.md` — the behavior

**Workers:** 1 writer — the change is small and its files depend on each other.
- `impl` — all files; hub: `record_store.py`

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** one test for each case: a page read in changing, in switched, after the release, after a restore, and after a stopped tool. One test sends a held action from a page of the view and finds it applied one time after the release. The affected gate passes.

### Phase 8 — The pages read the queue and the new records from the backup  · status: todo

**Depends on:** Phase 7 on main. Outside this plan: the rows of happy, sleepy, grumpy and sneezy with new page reads on main. It is one commit, before the cutover (workqueue, Dec 22 23:50 +07).

#### Work Order

**Goal:** during a List stop, no page read of a List store uses the live folder.

**Spec:**

1. The page read of `queue.json` (`queue_order.read`) uses the backup in the view of Phase 7. Each write of the queue, its lock and its check stay on the live file.
2. Search the page reads that the four units added after `96caa100c1`. Correct each one that uses `state_root()` directly for a List store, with `list_root()` or `view_store_path()`. In the report, give one line for each read: the file, the line and the result.
3. One test shows a moved question on the page during a stop. One test shows the queue order of the backup during a stop, and the live order after the release.
4. Change no write and no file of `scripts/list_stop/`.

**Files:**
- `scripts/production/queue_order.py` — the page read of the queue
- `scripts/production/record_store.py` — only if `view_store_path` needs the queue file
- `scripts/review_links/test_stop_view.py` — the two tests
- `docs/as-built/list-stop.md` — the behavior

**Workers:** 1 writer — the change is small.
- `impl` — all files, and each page module that point 2 finds

**State:** none

**Constraints from prior phases:** `record_store.ListView` and `stop_view.current` select the read folder. Only the page server installs the view.

**Acceptance gate:** the two tests pass. The affected gate passes.

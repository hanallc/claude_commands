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
  - `scripts/production/family_move.py`, `family_move_proof.py` — the move tool of the record families, with its general form (`FamilyMove`, `FAMILY_MOVES`).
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
- **Fresh facts:** Phase 8 uses code of other units that is not on main. Before its dispatch, merge main and check its file facts.
- **Merges:** Phases 1 to 7 are on main. Phase 8 goes alone, before the cutover.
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

### Phase 2 — The move contract of the changes (step 14F, contract)  · status: done

#### As-built

- `change-move-contract.md` says how each old change moves to its item: source, destination, fields, history, old link, writers, release and way back. simone approved the text and the move code.
- A moved change keeps its key `<owner>/C<number>`. A new change has the key `change/<owner>/<item>/<merge hash, 8 characters>`.
- The move writes nothing to a change table. The tables stay as they are and are read only after the move.
- A Task in New with an unchecked change goes to Delivered. This is the one state change (simone, Dec 22).

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/change-move-contract.md` — the contract

**Binds later work:** the section "Times of the stop on 2026-12-25" gives the steps and times of the List stop. The proof programs are only on the local branch `dopey-proof-branch`.

**Gotchas:** main moves before the stop. The map and the full proof run again on the main of the stop.

### Phase 3 — The move tool has the changes (step 14F, move)  · status: done

#### As-built

- `FAMILY_MOVES[Family.CHANGES]` in `family_move.py` plans, moves, checks and releases the changes with the same commands as each other family. `change_move.py` holds the family code.
- `change_move.read(key, path, item, members) -> ChangeHistory` reads one row with its proof, picture, check steps, questions, verdict and feedback, each with its time and author. `apply(item, history, moment) -> ListItem` adds it. Two changes on one item keep one history each.
- `missing(item, history)` gives only the part that the item does not hold, so a second run after an interruption adds nothing twice.
- A conflict of two texts stops the move before the first write. The move sends no message.
- `verify` compares each moved change with its source. `verify_released` also permits later work, such as a new reply, a verdict or a transfer.
- `obsolete_records.py` gives the item of each withdrawn change.
- The picture sweep keeps each picture that a List item names. It removes nothing when it cannot read a List item.

**Files:**
- `scripts/production/change_move.py` — the family
- `scripts/production/family_move.py`, `family_move_proof.py` — the row and the proof
- `scripts/production/obsolete_records.py`, `new_records.py` — the withdrawn changes and the details of a moved change
- `scripts/review_links/family_routes.py`, `moved_saves.py`, `serve.py` — the old links and the picture sweep

**Binds later work:** the List stop of the changes uses `map`, `move`, `check` and `release`. The route of the changes stays at `source` until then.

**Ruled out:** a second move path for this family.

### Phase 4 — Each change writer follows the route (step 14F, writers)  · status: done

#### As-built

- With the changes route at `moved`, each writer of a change writes to its item through `item_changes.py`, and no old row changes. With the route at `source`, each writer works as before.
- `item_changes.moved() -> bool` reads the route. `edit_change(path, row, edit)` changes one item under the List lock. `cells(item, key)` gives the row of a change from its item. `transfer(path, row, destination)` moves the report, details, link, events and exchanges together.
- `item_changes.session` and `press` give one read of the List for one page build and for one press.
- An old form keeps the words of nate through `moved_saves.py`. A press that cannot apply gives status 409 with a reason, keeps the words and sends one notice.
- A press applies when the only difference of its form is an empty Review log column that another save added (List 6200).
- `feedback_ids` in the details names each feedback entry. No reader takes the kind of an entry from the log.

**Files:**
- `scripts/production/item_changes.py`, `change_review.py` — the item route of the writers
- `scripts/production/the_list.py`, `list_records.py`, `scripts/review_links/answer_sources.py` — the readers of a Change report
- `scripts/review_links/change_page.py`, `change_browser.py`, `review_page.py`, `review_items.py`, `list_page.py`, `item_links.py` — the pages and Studio
- `scripts/review_links/save_receipts.py`, `moved_saves.py` — the receipts and the old forms

**Binds later work:** a page or a command reads a change through `item_changes` or the review browser, never directly from a table.

**Gotchas:** the Changes page replies before it sends its message. A test that counts messages must wait for the end of the post.

### Phase 5 — The scan as a daily Scheduled item, off (step 28B)  · status: done

#### As-built

- `_fire_scheduled_item` in `the_list.py` calls `workflow_scan_job.run_due(keeper, identity, moment) -> bool` before it takes the List write lock. `False` means that the item is not the scan, or that no scan exists, and the scheduler handles it as before.
- `workflow_scan_job.py start` makes one daily Scheduled item and `.workflow-scan.json` in the List folder. A second start returns the same item. Under `Model.OLD` or with no state file, the job does nothing.
- `ScanState` holds the item, the first day, the day results, the Bug of each cause, the Task, the question, the end and the groups that still wait for a Bug write. Each reserved item number goes into the file before the item write, so a stop makes no second item.
- One cause has one Bug. New item numbers go to its log, and a closed Bug opens again. `REMOVE` makes one Task and closes the Scheduled item. `ASK` files one question for nate.
- The job has its own lock, `.workflow-scan.lock`. The time limit covers the whole turn. It can interrupt the scan, but a write ends first. A turn with no result stays due.

**Files:**
- `scripts/production/workflow_scan_job.py` — the job, its words and its state file
- `scripts/production/the_list.py` — the one call
- `config/the_list.conf` — `workflow_scan.owner` (a staff ID), `workflow_scan.limit_seconds=15`

**Binds later work:** only the cutover (step 31) runs `start` on the real List. After step 37 the owner changes on the word of morty.

**Gotchas:** a question that is missing gets a new number, because its old exchange key exists. A missed day settles its due date and does not count as clean.

### Phase 6 — The cull report and the New list (steps 36 and 38, tools)  · status: done

#### As-built

- `cull_report.py cull --next DIR --out FILE` counts the open Proposals, the open items with the tag `efficiency` and the open `-next` lines. It prints each count beside its count of Dec 5. `--next` repeats, one for each folder.
- Each row has an empty Answer cell and an empty Reason cell. A reader fills them. `cull_report.py check FILE` fails on a row with no answer or no reason.
- A Proposal of `RequestedBy.NATE` is counted and gets no row. The sources `moved from Review` and `efficiency ledger` do not prove who asked, so these Proposals get a row with `requester not known`.
- `--asked FILE` and `--words FILE` give one item number and nate's words on each line (`read_quotes(path) -> dict[str, str]`). An item in `--asked` gets no row. An item in `--words` keeps its row, and the Requester cell shows the words.
- `cull_report.py new --out FILE` lists the New items for nate in groups by owner, without the Questions.
- The tool only reads the List.

**Files:**
- `scripts/production/cull_report.py` — the two reports and the check
- `scripts/production/test_cull_report.py` — their tests
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the commands and the accessor row

**Binds later work:** the count check on a fresh sealed copy is still open. Steps 36 and 38 use these reports. No item closes without the answer in its row.

### Phase 7 — The pages show the backup during a List stop  · status: done

#### As-built

- `stop_view.current() -> record_store.ListView` gives the backup in the states changing, checking, switched and restoring, and the live List in each other state. A stopped change tool or a new page server keeps this result.
- Only the page server installs it, with `record_store.show_lists_from`. `NumberedRecords.folder()`, `list_root()` and `view_store_path(path)` select the read folder for all families. Commands and the change tool read the live files.
- `live_list_folder(folder)` keeps locks, counters, projections and item writes on the live List. A page read in the view writes no index and no projection.
- `stable_list_read(read)` reads again when the view changed during the read, so no page mixes two Lists. The caches of the view end at the release and at the recovery.
- A held action applies one time after the release.

**Files:**
- `scripts/review_links/stop_view.py` — the state of the view
- `scripts/production/record_store.py` — the read folder and the stable read
- `scripts/production/the_list.py` — the projections and the handoff index in the view
- `scripts/review_links/serve.py`, `studio_cache.py`, `review_page.py` — the installation and the end of the caches

**Binds later work:** a page read of a List store uses `list_root()` or `view_store_path()`, never `state_root()` directly.

**Gotchas:** a scan keeps one view from its start to its end; a read of the state for each row made the Studio slower. A server that starts during a stop leaves the reply proofs for its next start.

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

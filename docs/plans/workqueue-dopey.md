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
  - `scripts/production/family_move.py`, `family_move_proof.py` — the move tool of grumpy, on `origin/grumpy-p12`. The general form is final at `d2a3f86c15` (`FamilyMove`, `FAMILY_MOVES`); a later commit adds the proof file. Not on main yet. grumpy owns `serve.py` and `review_actions.py`: send it each change of these two files as text (grumpy, Dec 22 21:19 +07).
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
- **Merges:** Phase 1 alone. Phases 3 and 4 together, after the release of the proposals and efficiency moves (step 14E). Phase 5 alone, after steps 23B and 25. Phase 6 alone.
- **Operations (no code, not phases):**
  1. The List stop of the changes, planned for Dec 25 09:00 +07.
  2. Step 37: at the cutover, start the scan. Record each daily result, each Bug and the end.
  3. Step 36: after step 35, make the cull report again on the real List. Close or change an item only on the word of workqueue.
  4. Step 38: after step 36, give nate one list of the New items.

## Phases

### Phase 1 — The scan and the rule of the clean days (step 28A)  · status: done

**Depends on:** none

#### Work Order

**Goal:** one function gives each open record that `config/workflow.conf` does not permit, and one calculation gives the end of the scan. No command and no page uses them.

**Spec:**

1. Add a reader to `workflow.py`. It gives the type to workflow map, and for each workflow its `start`, `steps` and `end`. Read `types.*.workflow`, `workflow.*.start`, `workflow.*.steps` and `workflow.*.end` with the same config read, fallback and cancellation as `read()`. The word `none` gives an empty set. `read()` and its callers do not change.
2. Make `workflow_scan.py`:

```python
class FindingKind(StrEnum):
    UNREADABLE, NO_TYPE, STATE, STEP, STEP_MISSING, MARK

@dataclass(frozen=True)
class Finding:
    number: int
    kind: FindingKind
    cause: str      # equal for each record with the same fault

def findings(items: Iterable[ListItem], rules: Rules) -> tuple[Finding, ...]
def scan(keeper: staff.StaffId) -> tuple[Finding, ...]
```

   | Kind | Rule |
   | --- | --- |
   | UNREADABLE | `list_records.load` refuses the record: an unknown state, mark, type or step, or damaged data. |
   | NO_TYPE | `recorded_item_type` gives `NoItemType`. It reads no title, and `item_type` does. |
   | STATE | The state is New or Scheduled, and `start` of the workflow does not name it. Each other state in the file is permitted. |
   | STEP | `shown_step` gives a step that the workflow does not name. A Task can also have each step of the code workflow (plan version 7, section 2). |
   | STEP_MISSING | A Working item has no shown step, and its workflow has steps. |
   | MARK | A mark is not in the file. |

   - A value with `old=yes` in the file (Answered, Feature) is permitted, because a saved item can still have it.
   - `findings` skips a Closed item. `scan` reports a Closed record only when it is UNREADABLE.
   - `cause` is the kind, the workflow and the wrong value, for example `step/study/writing`. It holds no title and no item number. An UNREADABLE cause uses the error class.
   - One damaged record does not stop the scan. The scan reads no title and no other text as a rule (nate, Dec 5: no word test).
   - `findings` reads no file and no clock. `scan` takes no lock and writes nothing.
3. Make `scan_days.py`. It is pure. Its caller gives the clock and the config values.

```python
@dataclass(frozen=True)
class DayResult:
    day: date       # the day in the zone of nate
    findings: int

class ScanEnd(Enum):
    CONTINUE, REMOVE, ASK

def with_result(days: tuple[DayResult, ...], result: DayResult) -> tuple[DayResult, ...]
def clean_days(days: tuple[DayResult, ...]) -> int
def decide(days: tuple[DayResult, ...], *, started: date, today: date,
           clean_limit: int, ask_after: int, asked: bool) -> ScanEnd
```

   - Two results on one day give one day. The day is clean only when each result has no finding.
   - `clean_days` counts the clean days after the last day with a finding.
   - A day with no scan does not count, and it does not start the count again.
   - `REMOVE` comes at `clean_limit` clean days. It wins over `ASK`.
   - `ASK` comes when `ask_after` days passed since `started` and `asked` is false. After it, the scan continues, and `REMOVE` can still come.
4. **First result, before the tests and the documents:** run `scan` on a fresh sealed copy and send workqueue the count of findings for each cause, by Dec 22 23:30 +07. sneezy needs it for step 29.
5. Add two keys with their limits to `config/the_list.conf`: `workflow_scan.clean_days=14` and `workflow_scan.question_after_days=30`.

**Files:**
- `scripts/production/workflow.py`, `scripts/production/test_workflow.py` — the reader of the rules
- `scripts/production/workflow_scan.py`, `scripts/production/test_workflow_scan.py` — new: the findings
- `scripts/production/scan_days.py`, `scripts/production/test_scan_days.py` — new: the clean days and the end
- `config/the_list.conf` — the two keys
- `docs/as-built/the-list.md`, `docs/as-built/staff-accessors.md` — the behavior and the accessor row

**Workers:** 2 writers — split by module.
- `impl` — `workflow.py`, `workflow_scan.py`, their tests and `docs/as-built/`
- `test` — opens as impl: `scan_days.py`, its test and `config/the_list.conf`

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** the three test files pass, and the affected gate passes. The tests cover each finding kind, each type, an Answered item, a Feature, a Task with a code step, and a rename of a shown word that changes no finding. With a given clock they cover a clean day, a day with a finding, the end after 14 clean days, the question at 30 days, a missed day and two results on one day. On a fresh sealed copy, `scan` changes no file. The checkpoint notice gives the count of findings for each cause, because the cutover does not change most old records.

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

**Depends on:** Phase 2. Outside this plan: the general form of the move tool on `grumpy-p12`.

#### Work Order

**Goal:** `family_move.py` can plan, move, check and release the change records on a sealed copy.

**Spec:**

1. Follow the approved contract of Phase 2. Where it and this text differ, the contract is correct.
2. Add the row `Family.CHANGES` to `FAMILY_MOVES`, with its own source identity, row checksum, history type, comparison and save. Do not add a second move path. Put the family code into the new module `change_move.py`.
3. Keep the proof, the pictures, the check steps, the questions, the verdict and the feedback of each change, each with its time and author. When more than one change opens the same item, keep one history for each change.
4. A reply or a verdict that only the item has stays. A conflict of two texts stops the move before the first write.
5. The move changes no state, type, owner, queue place, mark or updated time of an item. It sends no message.
6. Extend `family_move_proof.py` to this family: an interrupted move, the recovery, the full move, the release and each FAIL case of the check.

**Files:**
- `scripts/production/change_move.py`, `scripts/production/test_change_move.py` — new: the family
- `scripts/production/family_move.py`, `scripts/production/family_move_proof.py`, `scripts/production/test_family_move.py` — the row and the proof
- `scripts/production/old_changes.py`, `scripts/production/obsolete_records.py`, `scripts/production/test_obsolete_records.py` — the row checksum and the withdrawn changes

**Workers:** 2 writers — split by file group.
- `impl` — `change_move.py`, its test, `old_changes.py`, `obsolete_records.py` and `test_obsolete_records.py`
- `test` — opens as impl: `family_move.py`, `family_move_proof.py` and `test_family_move.py`

**State:** `family-moves/changes.json`, the item history, `.routes.json`

**Constraints from prior phases:** the contract gives the counts, the fields and the destination of each group. grumpy owns `family_move.py`; tell grumpy before a change of its general part.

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
6. Send grumpy each change that `serve.py` and `review_actions.py` need. grumpy makes it.

**Files:**
- `scripts/production/change_review.py`, `scripts/production/test_change_review.py` — the writers of the tables
- `scripts/review_links/change_page.py`, `scripts/review_links/change_browser.py`, `scripts/review_links/test_change_page.py` — the saves of the page
- `scripts/review_links/item_links.py`, `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page_changes.py` — the actions in Studio
- `scripts/review_links/save_receipts.py`, `scripts/review_links/test_save_receipts.py` — the receipts
- `docs/as-built/review-links.md`, `docs/as-built/the-list.md` — the behavior

**Workers:** 2 writers — split by folder.
- `impl` — `change_review.py`, its test and `docs/as-built/`
- `test` — opens as impl: the `review_links` files

**State:** the item history

**Constraints from prior phases:** `FAMILY_MOVES` has the changes. The item fields of a change are those of the contract. Merge main before the gate, because other units change `list_page.py`.

**Acceptance gate:** the proof of Phase 3 passes with these writers. A new change, a verdict, a question and a picture save on the sealed copy after the move. A completed request keeps its result across the move and the restore. A partial request sends only its missing message. The full test passes.

### Phase 5 — The scan as a daily Scheduled item, off (step 28B)  · status: todo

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

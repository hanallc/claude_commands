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
  - A change gets two full proofs on a sealed copy at most: one when its code is complete, and one last before the live stop. Make another proof only if a proof fails, or if a program that the proof loads changed. For a changed item text, a test line or a join with no change in those programs, compare the maps or the trees. Source: workqueue, 2026-12-24.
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

### Phase 5 — A role takes its work from the List (step 26B)  · status: done

#### As-built

An owner with a queue map reads its work from the List at each start, resume and compaction. An owner with no map sees no change.

- `scripts/production/session_work.py` gives the session text of a moved owner: one line for each row of `owner_work.read`, with its state, place, step, action and reasons. `session-start-pane-record.py` prints it. The text tells the role to read the List again after a message that an item can start or belongs to it.
- `stop-direct-continue.py` and `unit_phases.py` use `owner_work.read` and `owner_work.read_many`. The stop hook skips rows in Merging or Proving.
- `scripts/direct/item_steps.py` records each step on the Working item of the phase with `the_list.record_step`. A pass gives Writing or Reviewing, a test gate gives Testing, a checkpoint gives Merging, and a live change gives Proving. A repeat uses the same event ID and start time. No agent types a step.
- An event gives no step when two open phases of one run name the same item, when no single open phase matches the gate, or when the item is not Working. The old model writes nothing.
- A failed step write does not stop the tool. Only the change review scan tries it again.
- A sequenced plan starts an item with `start-phase --phase-id <number> --item L<number>` and no `--plan-doc`. Its checkpoint writes no `status: done`, and its shrink waits until the List shows the item as Delivered or Closed.

**Files:**
- `scripts/production/session_work.py`, `scripts/production/owner_work.py` — the session text and the words of a row
- `scripts/direct/item_steps.py` — the step events
- `scripts/direct/pass_record.py`, `scripts/direct/progress_history.py`, `scripts/agents/detached_runs.py`, `scripts/production/change_review.py` — the programs that start a step
- `scripts/hooks/session-start-pane-record.py`, `scripts/hooks/stop-direct-continue.py`, `scripts/production/unit_phases.py` — the readers of the work
- `commands/unit/direct.md`, `commands/unit/checkpoint.md`, `docs/direct/launch_implementation.md`, `docs/direct/no_worker_mode.md`, `docs/direct/phase_end.md`, `docs/direct/run_phase_review.md` — the take, the start, the checkpoint and the shrink of an item
- `docs/as-built/showrunner-automation.md` — the source of the work

**Binds later work:** the map file is the only sign that an owner moved: `unit_queue_map.moved(owner)`. `item_steps.py` and `session_work.py` contain a rule for the old model or the old queue.

**Gotchas:** `item_steps.py` and `pass_record.py` load at run time, inside functions. An import at the top of the file makes a run start slow and can start the traced recorder again without end.

### Phase 6 — Found work is a question (step 26B)  · status: done

#### As-built

While the plan is written, a moved owner asks nate about found work with `the_list.py found-work`. After development starts, it files a New item and asks no question: a Proposal for work that is not minor, an Enhancement for an improvement of a thing that exists, or a Bug for a broken thing. An owner that did not move keeps its "-next" file and its add-on list.

- The section "Found work" of `docs/direct_plan_format.md` has the full rule: the question, the four answers, the removal question and the late showrunner answer. Each other document names the condition and points to it. `plan_tool.py format` gives the condition: `sequenced` means that the owner moved, also when its plan has phases.
- While the plan is written, the director continues after the question. It makes no item and adds no result before the answer. The same `--request` gives the same question.
- Only the owner or the producer can ask on an item. For another item, the director asks on its own item and names the target.
- A late showrunner answer goes into the mapping file, and into the log of the item when the director owns it and it is open. It makes no item and starts no work.
- `the_list.wait_for_words` holds the rule "words for work with no item go into the next step and set the Blocked mark". `wait_after` and `ListQueue._make_item` call it.
- An add to a unit queue always gives a Queued item at the end of the queue (`add(…, from_unit_queue=True)`). The owner takes a Task in queue order. A Task with an open After link starts at once when its item is done. A Task made outside a unit queue keeps its three starts.
- `ListQueue.after_work` leaves out Delivered and Closed items. If all the items are done, the entry gets no link, no mark and no words.
- A queue entry with a Proposal title gets the type Proposal. The unit is the requester.

**Files:**
- `docs/direct_plan_format.md` — the section "Found work"
- `docs/direct/compose_work_order.md`, `docs/direct/run_phase_review.md`, `docs/direct/authorization.md`, `docs/production_format.md` — the condition
- `commands/unit/add_ons.md`, `commands/unit/direct.md`, `commands/plan/phase_review.md` — the condition
- `scripts/production/the_list.py`, `scripts/production/unit_queue_list.py` — the wait and the queue entry
- `scripts/production/test_the_list.py`, `scripts/production/test_unit_queue_list.py`, `scripts/production/test_list_workflows.py` — their tests
- `docs/as-built/the-list.md` — the queue entry and the Task

**Binds later work:** Phase 13 removes the "before the move" text from the eight documents. The answer of nate to picture 58b70436ccc2 changes only `wait_for_words`.

**Gotchas:** A satisfied After link on a queued Task starts the Task at the next write of the done item. The end of a linked item clears a Blocked mark that words set. A repeat of the same words does not set the mark again.

### Phase 7 — The showrunner follows the queue order (step 26B)  · status: done

#### As-built

A showrunner gives a moved owner no other new work. The owner takes its top ready item: the first row with `take` in `the_list.py queue --owner <staff id>`.

- Items of different owners run at the same time. A second ready item of one owner starts beside the first when the two are independent.
- The showrunner does not settle an add-on of a moved owner. The owner follows “Found work” in `docs/direct_plan_format.md`. A late answer to an old add-on goes to the director.
- An owner that did not move keeps the rule "new work goes to whichever unit can start it soonest".

**Files:**
- `commands/showrunner/produce.md` — the order of the work and the add-on rule
- `docs/as-built/showrunner-automation.md` — the same rule

**Binds later work:** the rule for an owner that did not move is in `produce.md` until the old work sources stop.

### Phase 8 — The style item and its count (step 26B)  · status: done

#### As-built

A style team that moved has one Working Task, `Style tickets`, that shows the count of its tickets. A ticket has no List item.

- `style_plan.next_phase` makes the item at the start of a team. The tag `style team` marks it. A second run finds the item.
- `TicketCounts` in `scripts/style/style_item.py` writes `<n> open, <n> merged, <n> dropped` as the latest status, after the ledger transaction of an assignment, a merge or a drop ends.
- A failed count write prints one line and does not undo the ledger change. The next change writes the full count. A stopped List does not stop ticket work.
- `style_item_numbers(items) -> dict[ItemOwner, frozenset[int]]` gives the style items of all owners. `owner_work` gives them to the work read, which then answers `take-style-tickets`.
- `publish_in_stop(owner: StaffId, database: Path | None) -> ListItem` makes the style item inside a List stop. The owner move calls it.
- A team that did not move sees no change.

**Files:**
- `scripts/style/style_item.py`, `scripts/style/test_style_item.py` — the item, its count and their tests
- `scripts/style/style_ledger.py`, `scripts/style/style_plan.py` — the calls
- `docs/direct/style_unit.md` — the style item

**Binds later work:** `style_item.py` and `style_plan.py` ask `unit_queue_map.moved`. The tag `style team` finds the item.

**Gotchas:** `next_phase` opens the style ledger during a repair phase only for a moved team.

### Phase 9 — The mapping of an owner move (step 27A)  · status: done

#### As-built

`scripts/production/owner_mapping.py` shows each old entry of one owner with its review and its result. It changes no old source and no List record.

- `read <owner>` reads the unit queue, the plans with a phase that is not done, their "-next" files, the add-on list of the open run, and the open items whose Unit names this owner while another role owns them. `--plan` and `--add-ons` add a source. A missing file is "not found".
- `mark <owner> <key>... keep|drop` saves the review. A drop needs `--reason`. A keep can give the facts that the words do not hold. `show <owner>` prints the counts and each entry.
- `classify(reviewed, facts) -> dict[str, Result]` is pure. It applies the tables of step 4 of plan version 7.
- An entry with no mark is `NOT_REVIEWED`. A change of the words or of the After words gives a new key, so the old review does not apply.
- A kept "-next" line becomes a Proposal, New. If several phases name one item, each phase gets a new item, unless `--item` names one.
- The mapping is `~/.local/state/owner-move/<staff ID>.json`. `OWNER_MOVE_STATE_DIR` names another folder. A List restore keeps it.

**Files:**
- `scripts/production/owner_mapping.py`, `scripts/production/test_owner_mapping.py` — the command and its tests
- `scripts/production/unit_queue_list.py` — three public rules that find the item of an entry
- `docs/as-built/the-list.md` — the mapping

**Binds later work:** the owner move uses `classify` and calculates no result of its own.

**Gotchas:** `owner_move.py` is an older tool with a different job.

### Phase 10 — The owner move and its recovery (step 27B)  · status: done

#### As-built

`scripts/production/owner_transfer.py` moves the reviewed work of one owner to the List in one List stop.

- `run <owner>` locks the unit queue, stops the List and reads the sources again. If an entry needs review, it releases the stop and writes nothing. Otherwise it saves a backup, then makes the items, the Plans, their documents, the questions and the queue order. The queue map is its last write.
- Each Plan gets a new document `<plan stem>-list.md` beside the old plan. The old plan does not change. A file that exists is a name conflict for review.
- The report is `<staff ID>-report.md` in the mapping folder. The List stays stopped until `release <owner>` or `restore <owner>`.
- A restore gives back the old records. It removes only the plan documents and the map that its own run made.
- `answer <owner> <entry> --text "<answer>"` saves a late answer, then writes one line in the log of the item that holds the work. It starts no work, and nate decides an open question.
- The owner is the requester of each Plan that the move makes. A queue entry with a question title becomes an Enhancement, so the work read shows it. A plan line with a Proposal title also becomes an Enhancement, because its work is approved or started.

**Files:**
- `scripts/production/owner_transfer.py`, `scripts/production/test_owner_transfer.py` — the command and its tests
- `docs/as-built/the-list.md` — the move and its recovery

**Binds later work:** a second `run` reports the stop, or gives the report path after a release. After a tool that died, `list_stop.py recover` gives back the old data.

**Gotchas:** `release` and `restore` do not take the queue lock, because a queue command can hold it while it waits for the List. A Working Task cannot wait for an open item, so its wait is words and the Blocked mark. The move does not see a write to an old plan after the backup.

### Phase 11 — The first two teams move their work to the List  · status: todo

**Depends on:** Phase 5, Phase 6, Phase 7, Phase 8, Phase 10. Outside this plan: step 31, and the check of the owner mapping by nate.

#### Work Order

This phase is step 32 of the work queue design.

**Goal:** item 1103 and one representative owner work from the List.

**Spec:**
1. Use `owner_mapping.py` and `owner_transfer.py` of Phases 9 and 10. Do each row of the table "The owner move" of plan version 7. Where the table names morty, read simone.
2. Each owner first reads its queue entries and add-on entries, and marks each one "keep" or "drop" with a reason.
3. nate checks one or two plans in the mapping before the write.
4. A List stop starts only on the word of workqueue. simone asks nate with the cutover approval if nate must be here for each stop. Until the answer, plan neither with it nor without it.
5. Item 1103 becomes the Plan item of this project. After the yes of nate in his check, mark each of the two plan entries again with `--approved "<exact words>" --approved-at <ISO time with zone>`. Give the other options of the entry again too. Without his words, omit both options. The move writes his words into the log of item 1103 as his answer to the check. It records no press of a button.
6. Move the work folder rule and the ended work cleanup together, if a folder changes.
7. The two owners are sleepy (item 1103) and hana/cables. cables has each kind of old entry: queue, plan, phase, "-next" and add-on. hana agreed on 2026-12-24, with one condition: Phase 17 of cables is on main before its move. If it is not on main on 2026-12-26 at 14:00 +07, sleepy moves first and cables follows. No other owner moves before one owner did one full item from the List, start to Delivered. Source: simone, 2026-12-24.
8. Set the After link of item 3012 to line 3 ("A cable never shows a sharp or pinched corner"), immediately after the release of cables. The move does not make this link, because item 3012 is not in the old work of cables. If line 3 is on main before the move, make no link. Source: workqueue, 2026-12-25.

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

### Phase 12 — The other teams move their work to the List  · status: todo

**Depends on:** Phase 11

#### Work Order

This phase is step 33 of the work queue design.

**Goal:** each other owner works from the List.

**Spec:**
1. Move one owner at a time, with the procedure of Phase 11. This means one List stop at a time. The next owner moves while the owners before it work on their full items.
2. A style team gets its one style item. Its tickets stay in its style list.
3. Keep one list of the owners: moved, next, and not moved.
4. A fault in the work of a moved owner stops further moves until the cause is known.
5. Each moved owner tells workqueue when its first full item is Delivered or has a fault.
6. Owners with no old work can go in any order. An owner with no map file stays on the old source, thus each one moves.
7. The six owners with the most entries go last of the owners with old work: builds/queue, builds/verify, devtools, hana/assembly, sdlc/phases and admin-console. They have 508 of the 842 entries (count of 2026-12-24).
8. The keep or drop marks of these owners start after the cutover report of 2026-12-26 09:00 +07.
9. The rule for nate and the stops is the same as in Phase 11.
10. Source of points 1 and 4 to 9: simone, 2026-12-24. They need no new code.
11. grumpy, happy, bashful, sneezy and dopey mark their plan entry with `--item 1103`. Their lines go into the document of item 1103, `docs/plans/workqueue-sleepy-list.md` in the worktree of sleepy. sleepy commits that document after each of these moves.
12. All moved plans have one form (simone, 2026-12-24). The approval stays empty, and the move saves the document revision that it wrote. The page shows no buttons for that revision. A later change of the document brings the buttons back. If such a change waits for a press when the next unit moves, the buttons stay.

**Files:**
- `docs/as-built/showrunner-automation.md` — the owners that work from the List

**Workers:** 1 writer — the moves are operations; the director runs them.
- `impl` — the document, and each repair that a move needs

**State:** as in Phase 11, for each owner.

**Constraints from prior phases:** Phase 11 proves the procedure on one owner.

**Acceptance gate:** each owner that is not a style team completes one full item after its move. The item of a style team stays Working until the team is retired. Each style team selects and merges one ticket, its count follows, and no item exists for the ticket.

### Phase 13 — The old work lists stop  · status: todo

**Depends on:** Phase 12

#### Work Order

This phase is step 34A of the work queue design.

**Goal:** no tool writes or reads a unit queue file, a "-next" file, an add-on list or a phased plan.

**Spec:**
1. Remove `/unit:queue`, `/unit:add_ons`, the "-next" files, `next_items_pending.md` and the phased plan format.
2. An add-on list goes only when each of its entries has a recorded result in a move report.
3. Keep the style list and each part of the phase tools and the style tools that a ticket uses.
4. Keep each path where an agent files a Proposal. An agent can request a Proposal.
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
- `scripts/style/style_plan.py`, `scripts/style/test_style_plan.py` — the restart of a ticket, and no question about the map file
- `scripts/production/session_work.py`, `scripts/style/style_item.py` — no question about the map file, because each owner has moved
- `commands/showrunner/produce.md`, `docs/direct/style_unit.md`, `docs/as-built/showrunner-automation.md`, `docs/as-built/the-list.md` — no rule for an owner that did not move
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

### Phase 14 — The old List rules stop  · status: todo

**Depends on:** Phase 13

#### Work Order

This phase is step 34B of the work queue design.

**Goal:** the List has one model, with no switch, no work source setting and no Unit field.

**Spec:**
1. Search for `list_settings` again: a merge can add a reader to the list below. First show the four facts: each owner has moved; no supported writer of a retired source is left; no recovery needs the old code; and the handover facts for the release.
2. Remove the old model behavior, the model switch, the source settings, the Unit field of the record, and the compatibility for old sources.
3. The end of the daily scan of step 37 is not one of the facts.
4. The `only.list` row of `config/list_stop.conf` selects `.model.json` and `.sources` for the backup. Remove both with the settings, and correct the test that requires them.

**Files:**
- `scripts/production/list_settings.py`, `scripts/production/list_records.py`, `scripts/production/the_list.py` — the old model and the Unit field
- `scripts/review_links/list_page.py` — the old model on the page
- `scripts/direct/item_steps.py` — no test of the model before a step
- `scripts/production/cutover.py`, `scripts/production/cutover_proof.py`, `scripts/production/family_move.py`, `scripts/production/family_move_proof.py`, `scripts/production/list_design.py`, `scripts/production/list_workflows.py`, `scripts/production/plan_approval.py`, `scripts/production/update_registration.py` — no read of the model
- `scripts/review_links/change_page.py`, `scripts/review_links/console.py`, `scripts/review_links/family_routes.py`, `scripts/review_links/new_item.py`, `scripts/review_links/old_addresses.py`, `scripts/review_links/org_chart.py`, `scripts/review_links/prove_list_conversation.py`, `scripts/review_links/review_submissions.py` — no read of the model
- `scripts/production/test_the_list.py`, `scripts/production/test_list_format.py`, `scripts/review_links/test_list_page.py` — their tests
- `docs/as-built/the-list.md` — one model
- `config/list_stop.conf`, `scripts/list_stop/test_list_stop.py` — no model setting and no source setting in the backup

**Workers:** 1 writer + 1 tester — the record and its readers change together.
- `impl` — the programs, the config and the document
- `test` — the four test files

**State:** List records: the Unit field goes.

**Constraints from prior phases:** Phase 13 leaves no writer of an old source.

**Acceptance gate:** the changed test modules pass, and the affected gate of the Delegation Context passes. On a sealed copy, a style team selects a ticket, restarts it after a stop of the session and merges it; the count follows; its ended folder is removed by its `end` time; and no List item exists for the ticket.

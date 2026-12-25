# Unit folders without a run level

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** Each piece of work gets one folder directly in its unit folder, and ended work goes after a set number of days.

List 5699. nate approved the shape on 2026-12-20. Each phase merges alone.

## Delegation Context

- **Project:** `~/.claude` unit tools: the recorder, the phase reservation, the run lookup and the sweeps.
- **Stack:** Python 3.12 through `scripts/lib/py`, bash, unittest, basedpyright.
- **Layout:**
  - `scripts/direct/`: recorder, reservation, launchers
  - `scripts/lib/`: run lookup, session folders, removal proof
  - `scripts/lint/`: sweeps
  - `scripts/production/`: units board, List, merges
  - `scripts/style/`: ticket ledger
- **Key files:**
  - `scripts/direct/phase_paths.py` — the one definition of a work folder path
  - `scripts/direct/recorder_state.py` — `run_id` and `run_events_path`, the one definition of a history file path
  - `scripts/direct/progress_history.py` — `_start_run`, `_start_phase`, `_finish_phase`, `_finish_run`
  - `scripts/lib/unit_runs.py` — finds run folders
  - `scripts/lint/tmp_sweep.py`, `scripts/lint/sweep.py`, `scripts/lib/removal_approval.py` — list, proof and approval of a removal
- **Test lanes:** `none` as a `tests/` folder. Tests are `scripts/<package>/test_*.py`.
- **Build:** none
- **Test:** one named test: `./scripts/lib/py -m unittest <dotted name>`. More tests run through the queue: `scripts/copies/copies.py run … -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Lint:** basedpyright with no errors and no warnings on changed lines.
- **Invariants:**
  - The unit folder has one folder for each piece of work, and one folder `unit/` for the files of the whole unit (nate, 2026-12-20).
  - Work with a List number uses the number as its folder name, for example `L5692`. Work with no number uses its kind and its own name: `rich-text-phase-8`, `style-2066`, `merge-415`, `task-consolecheck`. A part of an item is a folder inside the item folder.
  - A folder keeps its name when a plan becomes items.
  - The cleanup never reads the folder name and never decides by kind. It reads `work.json` and the List (approved design, section 6).
  - Closed ends work that has an item. Delivered does not.
  - The cleanup never removes phased plan documents, "-next" files, `~/.local/state/unit-queue/`, `next_items_pending.md` or the folder of open work before the unit has moved to the List (morty, 2026-12-20).
  - The model works with plan phases, items with no plan and work with no List number, all at the same time (morty, 2026-12-20).
  - Removal of a new kind starts only after nate's yes to its first list and three clean trial lists (nate's removal rule).
  - The history in `~/.local/state/plan-delegate` stays, and its readers still read it.
  - A start keeps its own history file. The recorder state names the file, so no reader uses a folder name. One file never holds two starts, so a reader of the first start line stays correct.
  - A style ticket stays in the style list and gets no List item (nate, List 5720, 2026-12-20). Its folder is `style-<n>`, with kind `style` and its end time in `work.json`.
  - The cleanup follows later folder changes of the work queue plan (List 5722). Folder names can change.
  - Removal of the old run folders is List 5700 (builds), not this plan.

## Phases

### Phase 1 — One definition for the work folder and its history file  · status: built

#### Work Order

**Goal:** Code asks one function for the run of a work folder and one function for a run's history file. Nothing changes for the user.

**Spec:**
- Add `run_directory(work: Path) -> Path` to `scripts/direct/phase_paths.py`. For `<run>/phases/<name>` it returns `<run>`. It is the inverse of `phase_directory`.
- Replace each `directory.parent.parent` that means "the run of this phase" with `run_directory`: about 26 lines in `scripts/direct/phase_reservation.py`, and 2 lines in `scripts/style/style_ledger.py` (`_drop` code near 5966 and 5998). Lines 937 and 939 of `style_ledger.py` are Rust module paths. Do not change them.
- Replace each hand-made `"phases"` path in `scripts/lint/tmp_sweep.py` with `PHASES_DIR`. The launchers already use `phase_directory`.
- Add `run_id(run)` to `scripts/direct/recorder_state.py`: `run_id` from the run's `progress_history_state.json`, else the folder name. An unreadable state raises; it does not fall back.
- `run_events_path(run)` moves there and uses `run_id`. `plan_history` still exports it.
- Replace each history path or comparison that uses a folder name with these two functions: `findings.py` (467, 543), `progress_history.py` (520, 8476), `phase_table.py` (955), `unit_lookup.py` (343), `unit_phases.py` (734, 1678).
- All 50 states under `/session/*/run/` on 2026-12-20 have the folder name as `run_id` and as the history file name. So old runs give the same answer.

**Files:**
- `scripts/direct/phase_paths.py` — `run_directory`
- `scripts/direct/recorder_state.py` — `run_events_path`, `run_id`
- `scripts/direct/plan_history.py` — export `run_events_path`
- `scripts/direct/phase_reservation.py` — use `run_directory`
- `scripts/direct/progress_history.py` — use `run_id`
- `scripts/direct/findings.py` — use `run_events_path`
- `scripts/direct/phase_table.py` — compare with `run_id`
- `scripts/production/unit_lookup.py` — use `run_events_path`
- `scripts/production/unit_phases.py` — use both functions
- `scripts/style/style_ledger.py` — use `run_directory`
- `scripts/lint/tmp_sweep.py` — `PHASES_DIR`
- `scripts/direct/test_phase_paths.py` — new tests
- `scripts/direct/test_phase_table.py` — a run whose folder name is not its run id

**Workers:** 1 writer: the two functions and their callers are one change, so nothing splits
- `impl` — every file

**State:** none

**Constraints from prior phases:** none

**Acceptance gate:** A new test starts a run, renames its folder and gives the same history, phase table and repair round. The affected gate passes.

### Phase 2 — Readers accept the new tree  · status: built

**Depends on:** Phase 1

#### Work Order

**Goal:** Each reader works with a unit in the old tree and a unit in the new tree. No tool writes the new tree yet.

**Spec:**
- In the new tree the run folder is `/session/<unit>/unit`. The staff row's run field points to it. Its state file, board, heartbeat, logs and `tmp/` keep their names inside it.
- `session_folder.UNIT` is the name, and `session_folder.is_unit_folder(run)` tells the two trees apart.
- The recorder state has `work_names`: the folder name of each phase, for example `{"48": "L2899", "49": "L2899/reviewer"}`. `recorder_state.work_names(run)` reads it. Phase 5 writes it.
- `phase_paths.py` is the one place that knows both trees:
  - `phase_directory(run, phase)` gives `<session folder>/<work name>`, else the phase name. A phase with no usable name is refused, so it never gives the session folder.
  - `run_directory(work)` gives `<session folder>/unit` for a work folder or its part.
  - `phase_name(work)` gives the phase of a folder. No code reads the phase from the folder name.
  - `work_directories(run)` and `phase_files(run, pattern)` read only the folders that the state names, never another folder of the session.
  - `phase_paths.py <run> <phase>` prints the folder for the shell scripts.
- `unit_runs.unit_folders()` finds `/session/*/unit`. `run_folders`, `live_run_folders` and `is_unit_run` include them. `named_runs(run_id)` finds a run from its saved id.
- Code that shows or uses a run id reads `recorder_state.run_id(run)`, not `run.name`.
- `proposals_table.py` also reads `/session/<unit>/unit/next_items_pending.md`.
- A scratch folder never takes the name `unit`.

**Files:**
- `scripts/direct/phase_paths.py` — both shapes
- `scripts/direct/recorder_state.py` — `work_names`
- `scripts/direct/phase_reservation.py` — phase names and folder lists
- `scripts/direct/worker_state.py` — status files
- `scripts/agents/shutdown.py`, `scripts/herdr/turn_end.py` — the run id in a message
- `scripts/hooks/direct_run.py` — an unreadable state
- `scripts/lib/scratch.py` — free names
- `scripts/message/unit_labels.py` — heartbeats
- `scripts/style/style_ledger.py` — the phase of a saved folder
- `scripts/lib/session_folder.py` — `UNIT`
- `scripts/lib/unit_runs.py` — find both shapes
- `scripts/direct/progress_history.py` — run lookups
- `scripts/herdr/worker_panes.py` — run lookups
- `scripts/message/roster.py` — run lookups
- `scripts/production/checkpoint_store.py` — run lookups
- `scripts/production/proposals_table.py` — pending add-ons
- `scripts/production/staff_sources.py` — run lookups
- `scripts/production/unit_move.py` — run lookups
- `scripts/usage/agents_log.py` — run lookups
- `scripts/direct/assign_claude.py` — name from the run id
- `scripts/direct/remove_run_scratch.py` — name from the run id
- `scripts/direct/clear_phase_review.sh` — both shapes
- `scripts/direct/review.sh` — both shapes

**Workers:** 1 writer: each reader needs the two path functions, so nothing splits
- `impl` — every file

**State:** none

**Constraints from prior phases:** Phase 1 gives `run_directory`, `run_events_path` and `run_id`. No other code joins a run and a phase.

**Acceptance gate:** Each reader has a test with one unit in each tree, and both give the same result. The affected gate passes.

### Phase 3 — A record in each work folder  · status: built

**Depends on:** Phase 1

#### Work Order

**Goal:** Each new piece of work has a `work.json` that says what it is and when it ended. It works in today's folders.

**Spec:**
- The record is `{"kind": "phase", "id": "rich-text 48", "item": "L2899", "start": "<ISO time>", "end": ""}`.- One module, `scripts/direct/work_record.py`, has a frozen dataclass, `read`, `write` (atomic) and `write_end`. An unreadable record is its own type, not an empty record.
- `_start_phase` writes the record. `start-phase --kind` gives the kind. `start-phase --item L<n>` gives the item. With no option, a phase id `l<n>` gives the item, then a "List <n>" line in the phase's Work Order. Else `item` is empty.
- `_finish_phase` with status `completed` writes `end`. This one function serves the checkpoint, the ticket close and the merge end. `drop-phase` also writes `end`. A stopped phase keeps `end` empty. A phase that starts again clears `end`.
- `_finish_run` writes `end` only for the phases that it completes.

**Files:**
- `scripts/direct/work_record.py` — new
- `scripts/direct/test_work_record.py` — new
- `scripts/direct/progress_history.py` — write the record
- `scripts/direct/test_progress_history.py` — start, finish, start again, interrupted
- `docs/direct/compose_work_order.md` — `--item`

**Workers:** 1 writer: one module and its one caller, so nothing splits
- `impl` — every file

**State:** `work.json` in the work folder. A rerun of start or finish gives the same record.

**Constraints from prior phases:** Phase 1 gives `phase_directory` as the one work folder path.

**Acceptance gate:** Tests cover a List item, a plan phase with and without a number, a style ticket, a merge group and other work. The affected gate passes.

### Phase 4 — The cleanup lists ended work  · status: built

**Depends on:** Phase 3

#### Work Order

**Goal:** The sweep lists each work folder that ended more than the set number of days ago, with its size and reason. It removes nothing until nate approves the kind.

**Spec:**
- Add `config/work_folder.conf` with `keep_days=7`. Code reads it as `work_folder.keep_days`. This is a working name; bob brings the name to nate.
- Before this phase starts, send morty the fields of `work.json` for List 5722.
- The rule reads only `work.json` and the List, never the folder name.
- The rule for one folder, in one function that the timed sweep and the command by hand both call:
  1. The work ended. With an item: the item is Closed, and the time is its close time. With no item: `end` has a time.
  2. `keep_days` passed after that time.
  3. No open phase, process, worker, running command or file claim uses the folder. An open phase keeps its folder also when its item is Closed.
  4. The folder has no `KEEP` file and no `bulk/KEEP` file.
  5. Git work in the folder is saved (the check that the sweep has today).
- A folder with an unreadable record or an item that the List cannot find stays, and the sweep reports it. A folder with no `work.json` is outside this kind.
- Add one `RemovalKind`, `ended-work-folder`, with its proof rule. It replaces `ended-phase-data`. `first-run`, `prove` and `approve` then work for it. It covers all kinds of work.
- The sweep finds each work folder in both trees by its `work.json`. The bulk rule of `tmp_sweep.py` uses `unit_runs` and `phase_paths` for both trees. `session_sweep.py` needs no change: it judges only session folders.
- A run with a worker that has no recorded end keeps all its work folders.
- A retired run stays one row, so its work folders get no row of their own.
- By hand: `tmp_sweep.py --work L5692` names the work. The command finds it from the `item` or `id` field and removes nothing. The exact list and the log stay as today.
- Send the first list to bob for nate. Run `prove` only after nate's yes and three clean trial lists.

**Files:**
- `config/work_folder.conf` — new
- `config/README.md` — the new key
- `scripts/lint/ended_work.py` — new; the end of the work from the record and the List
- `scripts/lint/tmp_sweep.py` — the list, the uses that keep a folder and the command by hand
- `scripts/direct/phase_reservation.py` — `holds_claim`
- `scripts/lint/sweep.py` — the kind
- `scripts/lib/removal_approval.py` — the kind
- `scripts/lint/test_tmp_sweep.py` — each keep reason
- `docs/as-built/build-folders.md` — the rule

**Workers:** 1 writer: the rule and its registration are one change, so nothing splits
- `impl` — every file

**State:** The sweep's list. After approval, it removes whole work folders.

**Constraints from prior phases:** Phase 3 gives `work_record.read`.

**Acceptance gate:** Tests cover each step of the rule, Delivered, an unknown item and an unreadable record. A test renames a folder, and the result is the same. One trial list on natedev removes nothing. The affected gate passes.

### Phase 5 — New starts use the new tree  · status: built

**Depends on:** Phases 2, 3

#### Work Order

**Goal:** A unit that starts with no open run gets `/session/<unit>/unit/` and one folder for each piece of work. No run folder is made.

**Spec:**
- `prepare_session.sh` gives `/session/<unit>/unit` and no random folder name. With an open run it gives that run, so a second start continues it.
- `prepare_run.py` finds the folder for `prepare_session.sh`.
- `_start_run` makes a new `run_id` and a new history file when the state in `unit/` has ended. It moves the ended state to `unit/ended_runs/<run id>.json` in one rename, so a stop between the steps leaves a readable state. All other files of `unit/` stay, also the pending add-ons.
- The naming rule gives the folder name: `L2899`, `rich-text-phase-8`, `style-2066`, `merge-415`, `task-x`. A second open piece of work with the same item is a part, for example `L3061/reviewer`.
- `progress_history.py work-folder` writes the name in `work_names` of the recorder state, makes the folder and prints it. The director runs it after `start-run` and before the first file of the phase.
- A new start in `unit/` keeps all names, because the pending release of a completed phase still reads its folder. A plan phase or a style ticket that uses the number of other work gets a new name.
- The state backup of `state_backup_peer.py` checks that each saved path is inside the run folder. Change these checks to accept the work folders of the unit.
- A `unit/` folder that another staff member's open run uses is refused with the name of that member.
- `end_session.sh` ends the run and keeps `unit/`.
- The file claim of an edit with no phase (today's `adhoc-edit-*` folders) goes into `unit/edits/<name>/`. It makes no folder at the top of the unit folder, and each checkout keeps its own lock.
- A unit with an open run in the old tree stays there until phase 7.
- Update each command and doc that names `run/<id>` or `phases/`.

**Files:**
- `scripts/direct/prepare_run.py` — new; the open run or the unit folder
- `scripts/direct/prepare_session.sh` — the new folder
- `scripts/direct/work_names.py` — new; the naming rule
- `scripts/direct/phase_paths.py` — names of new phases, `unit/edits`
- `scripts/direct/progress_history.py` — a new start in a used folder
- `scripts/direct/phase_reservation.py` — claims of an edit with no phase
- `scripts/direct/recorder_state.py` — `work_names`
- `scripts/backup/state_backup_peer.py` — run and work folder paths
- `scripts/lib/unit_runs.py` — `work_root`, the folder that holds a run and its work folders
- `scripts/production/worker.py` — worker replies in a work folder
- `scripts/production/add_unit.py` — the worker reply of a test unit
- `scripts/herdr/worker_panes.py` — review files in a work folder
- `scripts/style/style_plan.py` — the folder of a ticket
- `commands/unit/direct.md` — `SESSION_DIR`, `PHASE_DIR`, `bulk/`
- `commands/unit/merge.md` — the folder of a merge
- `docs/direct/compose_work_order.md` — paths
- `docs/direct/launch_implementation.md` — paths
- `docs/direct/style_unit.md` — paths

**Workers:** 1 writer: the start, the end and the state change together, so nothing splits
- `impl` — every file

**State:** The staff run field, the recorder state and the history file of a new start.

**Constraints from prior phases:** Phase 2 readers accept both trees and read `work_names`. Phase 3 writes `work.json`.

**Acceptance gate:** A test starts, ends and starts a unit again, and each start has its own history file. One real unit start on natedev shows the new tree. The affected gate passes.

### Phase 6 — Temporary files in the unit folder  · status: built

**Depends on:** Phase 5

#### Work Order

**Goal:** The temporary files of a session do not mix with its work folders.

**Spec:**
- TMPDIR, and the temporary files of Claude and Chrome, are in `/session/<name>/unit/tmp/`.
- Each session folder launcher and each sweep rule that names these folders uses the new path.
- A live session keeps its temporary folder until its next start.
- A `unit` folder that holds only `tmp` is no unit run, because each session has one.
- The sweep keeps a scratch task or a clone in `unit/tmp` until its task ends.

**Files:**
- `scripts/lib/session_folder.py` — the temporary folder
- `scripts/lib/unit_runs.py` — `unit_folders`
- `scripts/lint/tmp_sweep.py` — the temporary folders
- `scripts/copies/copies.py` — the clones of an owner
- `scripts/direct/claude_worker.py` — the folder of a new worker
- `scripts/worktree/worktree_links.py` — the scratch trees that a unit rename moves

**Workers:** 1 writer: one path with its readers, so nothing splits
- `impl` — every file

**State:** none

**Constraints from prior phases:** Phase 5 makes `unit/`.

**Acceptance gate:** A new session on natedev has only work folders and `unit/` in its folder. The affected gate passes.

### Phase 7 — Move open runs  · status: built

**Depends on:** Phase 5

#### Work Order

**Goal:** Each unit with an open run uses the new tree. Its finished work stays in the old run folder.

**Spec:**
- `move_to_unit_folder.py <staff id or unit name>` moves one unit. It refuses when the unit has an open pass, a running worker or a running command, and it names each open pass.
- It refuses while a style ticket waits for a step that uses a saved folder of the run. So the style ledger does not change. No ticket waits now.
- It refuses when a repository outside a moved folder uses the Git objects of that folder, and it names the repository. The check is `scratch.borrower_reason`.
- A file claim does not stop the move. The claim record holds no path, and it moves with its work folder.
- It moves the open work folders to their work names and the unit files to `unit/` in the owner's session folder. It changes the recorder state, the links of the workers' pass states and the staff run field. The history file keeps its path.
- It writes `work.json` in each moved folder that has none.
- The journal is the first write. A rerun after a stop completes the move.
- `--dry-run` prints each move and changes nothing.
- The old run folder goes on List 5700's removal list. Three ended runs have pending add-ons with text; save that text before their folders go.
- Each showrunner runs the command for its own units, at a time when the unit has no work in progress.

**Files:**
- `scripts/direct/move_to_unit_folder.py` — new
- `scripts/direct/test_move_to_unit_folder.py` — new
- `scripts/direct/progress_history.py` — hold an idle run, name old work, move the worker links
- `scripts/style/style_ledger.py` — list the tickets that name a run

**Workers:** 1 writer: one command, so nothing splits
- `impl` — every file

**State:** Moves folders and changes the saved paths, with a journal.

**Constraints from prior phases:** Phase 5 gives the new tree. Phase 2 readers accept both trees during the move.

**Acceptance gate:** Tests stop the move after each step, then run it again. A copy of one real unit moves and gives the same board. The affected gate passes.

### Phase 8 — End old phases that nobody ended  · status: built, the daily call waits for the first list

**Depends on:** Phase 4

#### Work Order

**Goal:** Each open phase is live work, or it has an end. So each work folder comes to its removal time.

On 2026-12-20, 44 units had about 2,600 open phases. About 2,060 of them had no event in 7 days, and most of those have no item and no commit.

**Spec:**
- One function decides for one open phase. The command `end_old_phases.py <unit> [--dry-run]` calls it for one unit, and `--all` calls it for each unit.
- After sdlc accepts the first list, a small second change lets the daily sweep call it, before the sweep lists the ended work.
- The function looks only at an old phase: it had no event in the last `work_folder.keep_days` days, it is not the newest open phase of its unit, and no pass, wait or file claim uses it. Each other phase stays open.
- A running command does not keep a phase open. The folder removal checks the processes itself.
- The first answer that fits an old phase counts:
  1. Its item is open or Delivered, or the List cannot find it: it stays open. The item ends it later.
  2. Its last commit is not on the main branch, or git cannot tell: it stays open, and the list shows it to the showrunner. The showrunner merges the work or drops it.
  3. Its item is Closed, or its last commit is on the main branch: it ends as completed.
  4. It is the phase of a style ticket: it ends as completed when the ticket is merged, and as dropped when the ticket is dropped. Otherwise it stays open.
  5. It has no item, no commit and no style ticket: it ends as dropped, with the reason "no work in 7 days".
- The end time is the time of this step. So its folder stays for `keep_days` more days.
- `worker.py restore` and `worker.py list` print the present path of a reply from before a unit move.
- The step removes no file. A phase that starts again clears its end.
- The time of the last event, not the end time, goes into the phase times, so the reports of phase length do not change.
- The first list shows each phase, its unit and its answer. The step ends nothing before sdlc accepts this list.
- The units that still use the old tree move after this step. Then they make no folder for old work.

**Files:**
- `scripts/direct/end_old_phases.py` — new; the answer and the command
- `scripts/direct/test_end_old_phases.py` — new
- `scripts/direct/progress_history.py` — end a phase with the time of its last event
- `scripts/direct/phase_paths.py`, `scripts/production/worker.py` — the present path of a saved reply
- `scripts/lint/tmp_sweep.py` — the second change: call the step and show its list
- `docs/as-built/build-folders.md` — the rule

**Workers:** 1 writer: one rule and its two callers, so nothing splits
- `impl` — every file

**State:** The recorder state, the history file and `work.json`. A rerun changes nothing more.

**Constraints from prior phases:** Phase 3 writes the end. Phase 4 lists ended work and keeps the folder of an open phase.

**Acceptance gate:** Tests cover each answer and each use that keeps a phase open. The first list of all units ends no phase. The affected gate passes.

### Phase 9 — Remove the run level code  · status: todo

**Depends on:** Phases 7, 8

#### Work Order

**Goal:** The code knows one tree.

**Spec:**
- Start only when no staff row has an open run in the old tree and List 5700 has removed the old run folders.
- Remove `RUN`, `run_roots`, `session_run_roots`, `new_run_root`, `RUN_ROOT`, `FORMER_RUN_ROOT`, `PHASES_DIR`, the old branch of the two path functions and the move command.
- Keep the readers of the old history files.

**Files:**
- `scripts/direct/phase_paths.py` — one shape
- `scripts/lib/unit_runs.py` — one shape
- `scripts/lib/session_folder.py` — no `RUN`
- `scripts/lint/tmp_sweep.py` — no run roots
- `scripts/direct/move_to_unit_folder.py` — removed
- `scripts/direct/test_move_to_unit_folder.py` — removed

**Workers:** 1 writer: removal of one concept, so nothing splits
- `impl` — every file

**State:** none

**Constraints from prior phases:** Phase 7 moved each open run.

**Acceptance gate:** A search finds no code for the run level. The affected gate passes.

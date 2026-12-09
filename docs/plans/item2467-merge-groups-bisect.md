# Automatic merge groups with bisect (List 2467)

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** The merge line takes all approved waiting changes as one group, bisects a red group, merges every green part, and returns only the failing changes.

> **As-built disposition: amend** — docs/as-built/merge-gate-and-test-speed.md (Queued checkpoint batches), docs/as-built/showrunner-automation.md (single merge and promotion), docs/as-built/review-links.md (List publication), docs/as-built/build-memory-admission.md (Builds rows).

Source: /home/natepiano/rust/hanadocs/dwight/review-ready/merge-batch-bisect-proposal.md, requirements 1 to 12 of nate (Dec 9). Each phase names the requirements it carries as R1 to R12. R1 (each change updates its own List item before main moves) is List 2607 work of devtools; Phase 4 uses its `add_change` and adds no second writer. The first astra review (/tmp/claude/astra/20261209T113428Z-3219998/review.md) points 1 to 8 are answered in Phases 1 to 7.

## Delegation Context

- **Project:** claude_commands (the `~/.claude` repository) — the production merge tool, its land line, and the Builds page.
- **Stack:** Python 3 (dataclasses, enums, basedpyright strict), Git worktrees and numbered copies, Bash launchers, HTML with JavaScript for the Builds page (Node and Chrome browser proof).
- **Layout:**
  - `scripts/production/` — merge tool, land line, land results, delivery records, List and Change Review publication.
  - `scripts/build_queue/` — build admission data feed and the Builds page.
  - `scripts/review_links/` — the standard List item overlay and item links.
  - `docs/as-built/` — the as-built docs listed above.
- **Key files:**
  - `scripts/production/merge_checkpoint.py` — batch flow: `main` → `batch_requests` (:4271, :4293), `run_batch` (:3801), `resume_merged_items` (:3350), `run_pending_batch` → `run_batch_attempt` (:3913, :3206), `run_batch_tests` (:3012), `BatchRed` (:2944), `run_batch_probes` (:3070), `probe_batch_rows` (:3112), `finish_batch_stop` (:3160), `drop_batch_row` (:3836), `rebuild_batch_survivors` (:3870), `publish_checkpoint` (:1729), `finish_checkpoint` (:2461), delivery record write in `merge()` (:1376, :2754), publisher failure log (:70).
  - `scripts/production/checkpoint_gate.py` — gate steps, `batch_module_command` (:376), red steps, placement stops (:495).
  - `scripts/production/land_queue.py` — the land line: `LineItem` (:33), `add` (:231), `move` (:251), `take_next` (:262), `land_view` (:177).
  - `scripts/production/land_runs.py` — `record_result` and `land_results.jsonl` (:23, :54, :126, :143).
  - `scripts/production/merge_records.py` — delivery evidence for each List item (:153).
  - `scripts/production/delivery_store.py` — delivery store (:91).
  - `scripts/production/change_review.py` — review publication and List links (:1802, :1961); the visible-row fallback (:5654).
  - `scripts/production/the_list.py` — List item status (:8257) and `add` for new items.
  - `scripts/lib/main_push_lock.py` — `merge_lock` (:127).
  - `scripts/build_queue/memory_feed.py` — `RunRow` and `WaitRow` data (:346, :1644, :1892, :5547).
  - `scripts/build_queue/memory_live.html` — `renderWalk`, `stepTooltip`, dialogs (:2316, :2879, :4570, :4635).
  - `scripts/review_links/item_links.py` — `ItemLinkTarget.review_dialog` (:111).
  - `scripts/review_links/page_frame.py` — `LIST_ITEM_DIALOG`, Escape and focus return (:1026, :1033).
  - `commands/unit/merge.md` (:64, :77), `commands/showrunner/produce.md` (:615, :627, :655, :720), `commands/showrunner/bump.md` (:27) — the operator rules for the line, bump and go.
- **Test lanes:** none as `tests/` folders; tests sit next to modules as `test_*.py`. Lanes: batch and recovery (`scripts/production/test_merge_checkpoint_batch.py`, `test_merge_checkpoint_base_red.py`, `test_merge_checkpoint_bump.py`, `test_merge_checkpoint_rerun.py`, fixture `merge_checkpoint_test_support.py` :353, :397); line and results (`test_land_queue.py`, `test_land_runs.py`); List links (`test_merge_records.py`, `test_change_review.py`); Builds (`scripts/build_queue/test_memory_feed.py` :9448, `test_memory_hover.py`, `scripts/review_links/test_item_links.py`, `test_review_page.py`).
- **Build:** none (Python). Check types with `basedpyright <changed Python files>`; it must report 0 errors, 0 warnings, 0 notes.
- **Test:** one test: `scripts/lib/py -m unittest <module>.<Class>.<test>` (120-second direct limit). Modules: `scripts/lib/py scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <dir>/<file>.py` (repeat `--module`). Long runs start through `detached_runs.py start --kind python-tests -- …`. The Builds JS proof runs inside `test_memory_feed.py` (`node memory_page_proof.mjs --gate <fixture-dir>`).
- **Lint:** basedpyright as above; the gate's lint step.
- **Invariants:**
  - Only rows with a stored producer go, bound to the row's exact commit, enter a group. A `--bump` row runs alone and is never in a group.
  - Publish only an exact tip that passed the full merge gate, under the main push lock (`tested_main_push`). A probe result never authorizes a merge.
  - Each change gets its own List item entry through `change_review.add_change` (List 2607) before main moves. A failed add stops the merge. A sent-back change gets its own sent-back entry. There is never one entry for the whole group.
  - Each group has one durable group record. It is written before each action. A resume never repeats a done action, never duplicates an entry, and never loses a pending row.
  - Tests never write live state: each test uses private state folders and the private Git seed.
  - A load red never blames a change. Each load red files a blocking List item at once with the test, the log, and an owner unit. A test is never skipped or quarantined (R5, R12).
  - The tool never runs a red group again whole to continue (R12).
  - Setup failures, unavailable runners and missing verdicts are held work. They never identify a bad change.
  - All prose (notices, docs, commit messages) is in Simplified Technical English.

## Delivery sequence

1. Phases 1, 2 and 3 start at once. They add new modules and change no publication code.
2. Phase 4 waits for List 2607 (devtools: `change_review.add_change`) on main. The unit joins main before any edit to the batch code of `merge_checkpoint.py`.
3. Phases 5 and 6 follow Phase 4.
4. Phase 7 follows Phase 2 and Phase 6.
5. Phase 8 is the Builds page UI of List 2626 (owner: builds, unless sdlc gives it to code-off). It is blocked on nate's approval of the three mockups.

Cost of a red group of n changes with k bad changes: about `2 k log2 n` red-module probes (minutes each) and at most `k log2 n + 1` full merge gates (about 17 minutes each). Each green part gets its own full gate before it merges (review point 2).

## Phases

### Phase 1 — Bisect planner  · status: todo
**Depends on:** none

#### Work Order

**Goal:** a pure, typed planner decides the next probe of a red group and the final outcome of each change, with no Git or test work of its own (R2, R3, R4).

**Spec:**
- New module `scripts/production/merge_bisect.py`. No I/O. The caller supplies the verdict of each probe.
- Units: the planner works on units, not rows. A unit is a row plus every other group row that the row's commit contains (Git ancestry; the caller gives the ancestry as `contains: dict[str, frozenset[str]]`). A split never separates a row from a row it contains. The order of units is the queue order of their last row.
- Types (frozen dataclasses and enums):
  - `Verdict` enum: `GREEN` (the full merge gate passed on the exact tip), `RED` (a real failure, proved by Phase 3), `MAIN_RED` (main fails in the same probe round), `HELD` (setup failure, unavailable runner, missing verdict).
  - `Probe`: `base: tuple[str, ...]` (row keys that merged, in order), `rows: tuple[str, ...]` (row keys under test, in order), `modules: frozenset[str]` (the red modules to probe).
  - `Outcome` enum: `MERGED`, `SENT_BACK`, `PENDING`.
  - `RowResult`: `row: str`, `outcome: Outcome`, `modules: frozenset[str]`, `with_rows: tuple[str, ...]` (for a sent-back row: the merged rows it fails on top of; empty when it fails alone on main).
  - `Plan`: an immutable state. `next_probe(plan) -> Probe | None`, `apply(plan, probe, verdict, new_modules) -> Plan`, `results(plan) -> tuple[RowResult, ...]`.
- Algorithm. nate's words: "if we split it into two and one half goes green then that half finishes - and then we keep bisecting the other half - we always keep for merge what passes and send back what doesn't".
  1. The first state holds the whole group as one red set with the red modules of the group gate.
  2. Split a red set of two or more units in queue order into a first half (the larger half when odd) and a second half. Probe the first half on the current base.
  3. GREEN: the half merges at once (the caller publishes it); the base grows by it. Probe the second half on the new base.
  4. RED on one unit: the unit is `SENT_BACK` with the modules. `with_rows` names the merged rows of the base when the unit passed on main alone earlier in the run; else it is empty.
  5. RED on two or more units: split again (step 2).
  6. A GREEN probe of red modules that then fails the full gate on other modules comes back as RED with `new_modules`. The planner continues with the new modules for that set.
  7. Interactions: when both halves of a red set are GREEN alone, the second half was already tested on top of the first half (step 3), so the planner never needs a separate case. A unit that fails only on top of merged rows is sent back with `with_rows`.
  8. `MAIN_RED` or `HELD`: stop. Every unit not yet decided is `PENDING`. Merged units stay merged. No unit is blamed.
- The planner never probes the whole group again: the group gate is the first red result.
- Probe count: at most `2 * k * ceil(log2 n)` probes for `k` bad units in `n`. A test checks the bound for n = 1 … 32, k = 1 … 3.

**Files:**
- `scripts/production/merge_bisect.py` — the planner.
- `scripts/production/test_merge_bisect.py` — one bad row in 2, 7 and 32; two and three independent bad rows; all bad; a pair that fails only together (later row sent back with `with_rows`); a dependent row and its ancestor stay in one unit; a GREEN probe that fails the full gate on new modules; `MAIN_RED` and `HELD` in the middle leave the rest `PENDING`; the probe bound; queue order kept in the merged rows.

**Workers:** 1 writer + 1 tester; the module and its test are separate files.
- `impl` — `scripts/production/merge_bisect.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_bisect.py` from this Spec with a fake verdict table.

**State:** none.

**Constraints from prior phases:** none.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_bisect` passes; `basedpyright` reports 0/0/0 on both files.

### Phase 2 — Durable group record  · status: todo
**Depends on:** none

#### Work Order

**Goal:** one durable record per group holds its members, the planner state, each tested and published tip, each List entry, and the step in progress, so a crash at any boundary resumes with no lost or repeated work (review point 4).

**Spec:**
- New module `scripts/production/merge_group_record.py`. One JSON file per group under `<GATE_STATE_DIR>/groups/<group id>.json`, written with `write_text_atomic` under a per-group `file_lock`.
- `group_id`: `g-<UTC yyyymmddTHHMMSS>-<first 8 hex of the first row commit>`. It is stable for the life of the group and is the id that Builds rows show (Phase 7).
- Typed content (dataclasses, enums; no `Any`):
  - `Member`: `row` (unit, phase, commit), `item` (List item, `L2467` form, from the row's `--list-item` argument; empty when the row names none), `title` (List short title), `approved_by`, `outcome` (`PENDING`, `MERGED`, `SENT_BACK`, `HELD`), `published_tip`, `modules`, `log`, `entry` (`NONE`, `ADDED`, `SENT_BACK_ADDED`).
  - `Step` enum, written before the action it names: `PROBING(probe)`, `GATING(tip)`, `GATE_GREEN(tip)`, `ADDING_ENTRIES(tip)`, `PUSHING(tip)`, `PUSHED(tip)`, `RECORDING_RESULTS(tip)`, `IDLE`.
  - The planner state of Phase 1 as plain data (`Plan` to and from JSON).
  - `original_count`, `active_count` (units in the current red set), `round`.
- Functions: `create(members) -> GroupRecord`, `load(group_id)`, `begin(step)`, `finish(step)`, `set_outcome(row, …)`, `close()`. `close` moves the file to `groups/done/` and keeps the newest 300 done files.
- Resume rules (used by Phase 4): `PUSHED` or later → the push is done; finish entries and results. `ADDING_ENTRIES` → call `add_change` again (List 2607 makes it idempotent by item and merge hash). `PUSHING` → read `origin/<merge branch>`: if it holds the tip, go to `PUSHED`; else rebuild and gate again. `GATING` → gate again. `PROBING` → probe again.

**Files:**
- `scripts/production/merge_group_record.py` — the record.
- `scripts/production/test_merge_group_record.py` — create, each step, round trip of the plan state, a crash (killed writer) leaves the old or the new file, never a part; resume rules for each `Step`; done-file trim.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_group_record.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_group_record.py`.

**State:** group record files under `<GATE_STATE_DIR>/groups/`.

**Constraints from prior phases:** none (Phase 1 runs at the same time; the record stores its `Plan` through a `to_json`/`from_json` pair that Phase 1 provides; if Phase 1 is not done, define the pair here and Phase 1 uses it).

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_group_record` passes; `basedpyright` reports 0/0/0.

### Phase 3 — Probe runner with comparable conditions  · status: todo
**Depends on:** none

#### Work Order

**Goal:** each bisect probe gives one honest verdict: main runs in the same round, a red reruns once, an unsupported runner uses its full command, and setup failures hold (review points 1 and 7; R5, R12).

**Spec:**
- New function `probe_round(red: BatchRed, tip: str, modules: frozenset[str]) -> ProbeResult` in `scripts/production/merge_checkpoint.py`, built on `run_batch_probes` (:3070). Keep the existing main probe before a drop (:3151) as the model.
- One round runs two probes at one time on the same placement: main alone (`""`) and the probe tip. Comparable conditions: same pinned main commit, same modules, same targets.
- Verdict rules:
  1. Tip green → `GREEN_MODULES` (the caller then runs the full gate; see Phase 4).
  2. Main red in the round → `MAIN_RED`.
  3. Tip red, main green → run the tip once more, with main again in the same round.
  4. Red again, main green → `RED`.
  5. Red, then green → `LOAD_RED`: the change passes on its rerun, so it is not blamed and it can merge; the caller files a blocking bug for each module that went red (Phase 5).
  6. Any placement, copy or setup stop, an unavailable runner, or no result line → `HELD`.
- Runner support: `checkpoint_gate.batch_module_command` (:386) selects red modules only for `gate.py` forms. For any other merge command (Rust `verify.sh`, `cargo-berth`, a custom command), the probe runs the full configured merge command for the destination. The verdict rules stay the same.
- Each probe writes its command, tip, main commit and exit to the group log, as today.

**Files:**
- `scripts/production/merge_checkpoint.py` — `probe_round` and `ProbeResult` only; no change to the red path yet.
- `scripts/production/checkpoint_gate.py` — the full-command fallback for an unsupported runner.
- `scripts/production/test_merge_checkpoint_probe.py` — new: each verdict rule; the rerun runs main again; a Rust-form command uses the full command; a placement stop is `HELD`.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_checkpoint.py`, `scripts/production/checkpoint_gate.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_checkpoint_probe.py` with the private fixture of `merge_checkpoint_test_support.py`.

**State:** probe logs only.

**Constraints from prior phases:** none.

**Acceptance gate:** `test_merge_checkpoint_probe.py` and `test_merge_checkpoint_base_red.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 4 — A red group bisects and merges each green part  · status: todo
**Depends on:** Phase 1, Phase 2, Phase 3; List 2607 (devtools: `change_review.add_change`) merged to main. Join main before any edit to the batch code.

#### Work Order

**Goal:** a red group bisects; each green part passes the full merge gate on its exact tip and merges at once with one List entry per change; each failing change goes back with its own sent-back entry and red tests (R1 to R5).

**Spec:**
- Replace the one-drop rule (`drop_batch_row` :3836, `probe_batch_rows` :3112, `rebuild_batch_survivors` :3870, `BatchResumeRecord.dropped_commit` :2868) with the planner, the group record and `probe_round`. Remove the code that only served the single drop.
- Flow on a fresh red group gate:
  1. Create the group record. Feed the group gate's red modules to the planner.
  2. For each `next_probe`: build the probe tip in the private gate checkout (merge the base rows, then the probe rows, in queue order, onto the current merge branch tip with the `run_batch_attempt` merge commands). Record `PROBING`. Run `probe_round`.
  3. `GREEN_MODULES` or `LOAD_RED`: record `GATING(tip)`; run the full merge gate (`run_batch_tests` :3012) on that exact tip. Green → `GREEN` to the planner and publish (step 4). Red → `RED` with the new modules.
  4. Publish one green part: record `ADDING_ENTRIES`; `tested_main_push` (List 2607) calls `add_change` for each record in `origin/main..tip`, so each change gets its own entry before main moves; a failed add stops the group and holds every undecided row. Record `PUSHING`, push, record `PUSHED`, then land results and `finish_checkpoint` for each merged row. The existing main-advance retest rule applies to each part.
  5. `RED` from `probe_round`: give it to the planner.
  6. A unit that the planner sends back: add its sent-back entry on its own List item with the red modules, the log path and, if any, the rows it fails on top of. Use the List 2607 entry store (ask devtools through sdlc for the sent-back entry kind; do not write a second store). Send `send <unit>:` with the same facts. Land result `state` `returned`.
  7. `MAIN_RED` or `HELD`: stop. Each undecided row gets `send <unit>:` "held, not blamed" and stays in the line. Land result `state` `held`.
- Resume: a resend of the same group (or the line's own retry) loads the group record and follows the Phase 2 resume rules. It never probes or gates a done step again and never adds an entry twice.
- A `--bump` row is never in a group (batches refuse `--bump` at :4280; keep that).

**Files:**
- `scripts/production/merge_checkpoint.py` — the red path, probe tip build, publication of each part, sent-back entries, resume.
- `scripts/production/test_merge_checkpoint_batch.py` — linus's proof: a group of 3 with one red change gives 2 merged entries, 1 sent-back entry, and a failed entry add blocks the line; one bad row in 4; two bad rows; a pair that fails only together; a dependent row stays with its ancestor; a green part that fails the full gate on another module continues the bisect; distinct items, two changes on one item.
- `scripts/production/test_merge_checkpoint_rerun.py` — recovery at each boundary: after a probe, after `GATE_GREEN`, during `ADDING_ENTRIES`, after `PUSHED` before results, between two parts. Each resume adds no duplicate entry and loses no row.
- `scripts/production/test_merge_checkpoint_base_red.py` — main red before and during the bisect holds every undecided row.
- `docs/as-built/merge-gate-and-test-speed.md` — Queued checkpoint batches: the bisect text replaces the drop text.

**Workers:** 1 writer + 1 tester; `merge_checkpoint.py` is one file.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** group record steps, List entries through `add_change`, land results, Git refs of the private gate checkout, origin pushes.

**Constraints from prior phases:** List 2607: `change_review.add_change(record)` writes one text entry per item, keyed by item and merge hash; `tested_main_push` calls it for every record in `origin/main..tip`, then pushes; a failed add stops the merge; resume calls it again; `undo_unpushed_merge` removes the entries it added. Phase 1: `merge_bisect` with units, `Verdict`, `next_probe`, `apply`, `results`. Phase 2: `merge_group_record` with `Step` and the resume rules. Phase 3: `probe_round` gives `GREEN_MODULES`, `RED`, `LOAD_RED`, `MAIN_RED`, `HELD`.

**Acceptance gate:** `test_merge_checkpoint_batch.py`, `test_merge_checkpoint_rerun.py`, `test_merge_checkpoint_base_red.py`, `test_merge_bisect.py` and `test_merge_group_record.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 5 — A load red files a blocking bug  · status: todo
**Depends on:** Phase 4

#### Work Order

**Goal:** each load red files a blocking List item at once, the fix of that item goes to the front of the line, and no change is blamed (R5, R12, linus's line rule).

**Spec:**
- nate's words: "we should treat every test that fails under load as a blocking bug - it has to be fixed, no exceptions".
- linus's rule: a load red never blames a change; a change that passes on its rerun or alone still merges. Each load red files a blocking bug at once: a List item, the failing test, the run log, and an owner unit. It is never only retried and forgotten. The test is never skipped or quarantined. The fix tip of that bug goes to the front of the line, with the main-red fixes. If the same test is red on its rerun too, the group does not merge until the test is fixed or the bad change is found. A load red alone blocks no other merge.
- Triggers: `probe_round` `LOAD_RED`; `MAIN_RED`; a full gate red on a part whose red-module probe passed twice.
- Filing: for each red module, one List item through `the_list.py add` with the title "Test <module> fails under load" (or "Main fails <module>" for `MAIN_RED`), the log path, the group id, and the owner unit from the module's owner record (the production that owns the file; the merge showrunner when none). Reuse an open item for the same module: add the new log to it.
- Front of the line: `land_queue.add` puts a row whose `--list-item` is an open load-red or main-red item at the front, behind other such rows, ahead of all other rows.
- The group record and the `send` lines name the item.

**Files:**
- `scripts/production/merge_checkpoint.py` — the triggers and the filing.
- `scripts/production/land_queue.py` — front placement for a fix row.
- `scripts/production/test_merge_checkpoint_base_red.py` — `MAIN_RED` files one item and blames no row; a second red on the same module reuses the item.
- `scripts/production/test_merge_checkpoint_batch.py` — `LOAD_RED` files an item and the change still merges.
- `scripts/production/test_land_queue.py` — a fix row goes to the front.
- `docs/as-built/merge-gate-and-test-speed.md` — the load-red rule.

**Workers:** 2 writers + 1 tester; the line and the merge tool are separate files.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `impl2` — `scripts/production/land_queue.py`.
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** new List items, land line order, group record.

**Constraints from prior phases:** Phase 4: the red path uses `probe_round` verdicts and the group record; held rows stay in the line.

**Acceptance gate:** the three named test modules pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 6 — Admission: approved rows join a group by an atomic claim  · status: todo
**Depends on:** Phase 4

#### Work Order

**Goal:** when the line is free, the tool claims all approved waiting rows with the same destination and merge policy as one group, in a stable order; a `--bump` row runs alone (proposal point 1; review point 6).

**Spec:**
- Stored approval: `LineItem` (`land_queue.py:33`) gains `approved_by: str` (the producer that said `reviewed, go`), `approved_commit: str` (the exact commit approved), `destination: str`, `policy: str` (the merge gate policy name), `item: str`, `claimed_by: str` (a group id, empty when free). `add` takes `--approved-by` and `--approved-commit`; it refuses a row whose commit differs from `approved_commit`.
- `claim_group() -> Claim | None`, under the queue lock, in one write:
  1. A first row added with `--bump` is claimed alone.
  2. Else claim the first free row and every later free row with the same `destination` and `policy`, in line order, with approval that matches its commit. Skip rows with `claimed_by` set and rows held by Phase 5.
  3. Set `claimed_by` on each claimed row and write the batch file. Return the group id, the batch path and the rows.
- Withdraw: a free row can be withdrawn at once. A claimed row is withdrawn when the group decides it (merged or sent back) or ends; until then the withdraw is refused with the group id.
- Replace (`--replace`): a free row is replaced in place and keeps its place. A claimed row's replace waits: the new commit is stored as the next commit and becomes the row's commit when the group ends; it never changes a running group.
- Priority: `move --first` changes the order only. `--bump` makes a row run alone. The two stay distinct.
- Release: the group end clears `claimed_by` on rows that stay (held) and removes merged and sent-back rows.
- `commands/unit/merge.md` (:64, :77) and `commands/showrunner/produce.md` (:615 to :632): the producer go is stored with `--approved-by`/`--approved-commit`; the merge unit calls `claim_group`. A row without approval fields (an old line file) is claimed alone.

**Files:**
- `scripts/production/land_queue.py` — fields, `claim_group`, withdraw, replace, release.
- `scripts/production/test_land_queue.py` — bump alone; group of five; a different policy stays; a row with a changed commit is refused; withdraw and replace of free and claimed rows; release; two claims at one time never share a row.
- `commands/unit/merge.md`, `commands/showrunner/produce.md` — the operator steps.
- `docs/as-built/merge-gate-and-test-speed.md` — the land line text.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/land_queue.py`, `commands/unit/merge.md`, `commands/showrunner/produce.md`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in `test_land_queue.py`.

**State:** the land line file, group batch files.

**Constraints from prior phases:** Phase 4: a batch file of any size bisects on red and resumes from its group record. Phase 5: load-red fix rows go to the front; held rows stay.

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_batch.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 7 — Builds data contract  · status: todo
**Depends on:** Phase 2, Phase 6

#### Work Order

**Goal:** the Builds feed gives each merge row its group and bisect state, and each build and test row its item number (R6, R9; review point 8).

**Spec:**
- Data contract (read only from the group record and the land line):
  - `GroupView`: `group_id`, `original_count`, `active_count` (changes under bisect now), `merged`, `sent_back`, `held`, `members: tuple[MemberView, ...]`.
  - `MemberView`: `item`, `title`, `commit`, `outcome`.
- `memory_feed.py` `RunRow` (:346) and `WaitRow` (:1644) gain `item: str` and `group: GroupView | None`. A child build or test row that a group starts carries the group id and the item of the change it tests. An ordinary build or test row carries the item from its queued label or its `--list-item` argument; empty when unknown.
- `land_runs.LandRecord` (:28) gains `group_id` so a running land row links to its group.
- The text tooltip (`stepTooltip`, `memory_live.html:2879`) says "Merge group of N changes" and, during a bisect, "Bisecting N changes: M merged, R sent back" (R6, the minimum). Each build and test row shows its item number in its text when known (R9).

**Files:**
- `scripts/production/land_runs.py` — `group_id`.
- `scripts/build_queue/memory_feed.py` — the views and fields.
- `scripts/build_queue/memory_live.html` — row item number and tooltip text only.
- `scripts/build_queue/test_memory_feed.py` — the fields for a single row, a group, a bisect, a child test row; the browser proof shows the item number and the tooltip text.
- `scripts/build_queue/test_memory_hover.py` — tooltip text.

**Workers:** 2 writers + 1 tester; the land record and the feed are separate files.
- `impl` — `scripts/build_queue/memory_feed.py`, `scripts/build_queue/memory_live.html`.
- `impl2` — `scripts/production/land_runs.py`.
- `test` — opens as `test`; writes the cases in the two test modules.

**State:** `land_results.jsonl` rows gain `group_id`.

**Constraints from prior phases:** Phase 2: group record fields and `group_id`. Phase 6: claimed rows carry `claimed_by` and `item`.

**Acceptance gate:** `test_memory_feed.py`, `test_memory_hover.py` and `test_land_runs.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 8 — Builds page group icon, group table and item overlay  · status: todo
**Depends on:** Phase 7; nate's approval of the three List 2626 mockups. Owner: builds under List 2626, unless sdlc gives it to code-off.

#### Work Order

**Goal:** a merge row shows a group icon when waiting and when running; the icon opens a short table of its items; a table row opens the standard item overlay; Escape returns to the table and then to the queue (R6, R7, R8, R10).

**Spec:**
- Build exactly the approved mockups of List 2626: the icon (waiting and running), the table, and the item overlay from the table. Copy their sizes, colors and text into this Spec when nate approves them. Do not dispatch before that.
- The table: one row per `MemberView`: item number, short title and outcome. During a bisect, the table header says "Bisecting N changes".
- A table row is an item link with `ItemLinkTarget.review_dialog` (`item_links.py:111`) and opens `LIST_ITEM_DIALOG` (`page_frame.py:1026`).
- Escape in the item overlay returns focus to its table row (`page_frame.py:1033`). Escape in the table returns focus to the icon. A feed refresh keeps the open table, the open overlay and the focus.

**Files:**
- `scripts/build_queue/memory_live.html` — icon, table dialog, item link wiring.
- `scripts/build_queue/test_memory_feed.py` — browser proof: open the icon, open a table row, Escape twice, refresh with the table open.

**Workers:** 1 writer + 1 tester; one page file.
- `impl` — `scripts/build_queue/memory_live.html`.
- `test` — opens as `test`; writes the browser proof cases.

**State:** none.

**Constraints from prior phases:** Phase 7: rows carry `item` and `group` (`GroupView`); the tooltip text exists.

**Acceptance gate:** `test_memory_feed.py` passes through the queued test command; a dark desktop proof picture matches the approved mockups.

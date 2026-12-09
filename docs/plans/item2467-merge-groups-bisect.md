# Automatic merge groups with bisect (List 2467)

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** The merge line takes all approved waiting changes as one group, bisects a red group, merges every green part, and returns only the failing changes.

> **As-built disposition: amend** — docs/as-built/merge-gate-and-test-speed.md (Queued checkpoint batches), docs/as-built/showrunner-automation.md (single merge and promotion), docs/as-built/review-links.md (List publication), docs/as-built/build-memory-admission.md (Builds rows).

Source: /home/natepiano/rust/hanadocs/dwight/review-ready/merge-batch-bisect-proposal.md, requirements 1 to 12 of nate (Dec 9). Each phase names the requirements it carries as R1 to R12.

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
  - Only rows with the producer's "reviewed, go" enter the line. A bump goes first and runs alone.
  - Publish only a clean, tested tip under the main push lock (`tested_main_push`).
  - Each checkpoint has one durable land result and one List link. A resume never duplicates a record and never loses a pending row.
  - Tests never write live state: each test uses private state folders and the private Git seed.
  - A group never blames a change for a red that main alone shows, or for a red that does not reproduce (R5, R12).
  - The tool never runs a red group again whole to continue (R12).
  - All prose (notices, docs, commit messages) is in Simplified Technical English.

## Phases

### Phase 1 — Each merged change updates its own List item  · status: todo
**Depends on:** none

#### Work Order

**Goal:** every checkpoint that merges to main, alone or in a batch, writes its merge to its own List item, and a test proves it (R1).

**Spec:**
- Today `merge()` writes a delivery record per resolved item before the push (`merge_checkpoint.py:1376`, `:2754`; `merge_records.py:153`). After promotion, the publisher writes the Review row's `Merged` cell and links the review key to the List item (`change_review.py:1802`, `:1961`). `finish_checkpoint` (`merge_checkpoint.py:2461`) writes the land result and the production log only.
- Fix gap 1 at its cause in `change_review.py:5654`: a visible row turns off the delivery-record fallback for the whole merge. Decide the fallback for each List item, so an item with no visible row still gets its link from its delivery record.
- Fix gap 2 at its cause in `merge_checkpoint.py:70`: a publisher write failure is logged and the call returns normally. Make the failure a typed result. `finish_checkpoint` reports it in the row's `send <unit>:` line and in its land result `detail`, so the operator sees an item that did not get its link.
- Do not change the item's workflow status. The link and the `Merged` cell are the update; the List's own rules keep the status (`the_list.py:8257`).
- Each row of a batch keeps its own delivery record, `Merged` cell and link. A batch with a dropped row links only the rows that merged.

**Files:**
- `scripts/production/change_review.py` — per-item delivery fallback.
- `scripts/production/merge_checkpoint.py` — typed publisher result; report in `finish_checkpoint`.
- `scripts/production/test_change_review.py` — fallback per item: one merge with a visible row for item A and none for item B links both.
- `scripts/production/test_merge_checkpoint_batch.py` — a green batch of three rows links each of the three List items; a batch with one dropped row links only the two merged rows.
- `scripts/production/test_merge_records.py` — a single merge links its item.

**Workers:** 1 writer + 1 tester; the code sits in two files that one writer holds because the result type crosses them.
- `impl` — `scripts/production/change_review.py`, `scripts/production/merge_checkpoint.py`.
- `test` — opens as `test`; writes the three test files' cases from this Spec.

**State:** List links, Review `Merged` cells, delivery records, land results (all through the existing writers).

**Constraints from prior phases:** none.

**Acceptance gate:** the three named test modules pass through the queued test command; `basedpyright` reports 0/0/0 on the changed files.

### Phase 2 — Bisect planner  · status: todo
**Depends on:** none

#### Work Order

**Goal:** a pure, typed planner decides which rows of a red group merge and which rows go back, with no Git or test work of its own (R2, R3, R4).

**Spec:**
- New module `scripts/production/merge_bisect.py`. No I/O. The caller supplies a probe function.
- Types (frozen dataclasses and enums):
  - `ProbeVerdict` enum: `GREEN`, `RED`, `HELD` (placement or infrastructure stop; no blame).
  - `Probe` dataclass: `base: tuple[str, ...]` (row keys that merged before, in order), `rows: tuple[str, ...]` (row keys under test, in order).
  - `BisectStep` dataclass: `probe: Probe`, `verdict: ProbeVerdict`.
  - `BisectResult` dataclass: `merged: tuple[str, ...]` (in queue order), `returned: tuple[str, ...]`, `held: tuple[str, ...]`, `steps: tuple[BisectStep, ...]`.
- Algorithm (nate's words: "if we split it into two and one half goes green then that half finishes - and then we keep bisecting the other half"):
  1. `bisect(rows, base)`: probe `base + rows`.
  2. GREEN: the rows merge; `base` grows by `rows`.
  3. RED with one row: that row goes back.
  4. RED with two or more rows: split in queue order into a first half (the larger half when odd) and a second half. Call `bisect(first, base)`. Then call `bisect(second, base + rows that merged from first)`.
  5. HELD: stop; every row not yet decided is `held`. Merged rows stay merged.
- The growing base makes the result exact for an interaction: when two rows fail only together, the later row in queue order goes back and the earlier row merges.
- The planner never probes the whole group again: the caller already has that red result and passes it in as the first step.
- `plan(rows, probe: Callable[[Probe], ProbeVerdict]) -> BisectResult` runs the algorithm. `probes_needed(n)` is not needed; do not add it.
- Probe count: at most `2 * k * ceil(log2 n)` probes for `k` bad rows in `n`; a test checks this bound for n = 1 … 32, k = 1 … 3.

**Files:**
- `scripts/production/merge_bisect.py` — the planner.
- `scripts/production/test_merge_bisect.py` — cases: one bad row in 2, 7 and 32; two bad rows; all bad; a pair that fails only together (later row goes back); HELD in the middle; the probe bound; queue order kept in `merged`.

**Workers:** 1 writer + 1 tester; the module and its test are separate files.
- `impl` — `scripts/production/merge_bisect.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_bisect.py` from this Spec with a fake probe function.

**State:** none.

**Constraints from prior phases:** none.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_bisect` passes; `basedpyright` reports 0/0/0 on both files.

### Phase 3 — A red batch bisects and merges every green part  · status: todo
**Depends on:** Phase 1, Phase 2

#### Work Order

**Goal:** a fresh red batch first checks main alone, then bisects with the Phase 2 planner, merges every green part in the same run after one full test, and returns only the failing rows with their red tests (R2, R3, R4, R5).

**Spec:**
- Replace the one-drop rule (`drop_batch_row` :3836, `probe_batch_rows` :3112, the single row probes) with the planner. Keep `run_batch_probes` (:3070) as the probe runner.
- Order on a fresh red batch (`BatchRed` :2944 gives `modules`, `main_tip`, `log`):
  1. Probe main alone with the red modules (`run_batch_probes(red, ("",))`). Red on main: stop with the existing main-red notice (`MainRed`); blame no row. Phase 4 adds the blocking bug.
  2. Build each probe tip in the private gate checkout: merge the probe's `base` rows and then its `rows`, in queue order, onto `red.main_tip`, with the same merge commands as `run_batch_attempt`. Do not publish a probe tip. Pass the tip hash to `run_batch_probes` as the merge revision.
  3. Run `merge_bisect.plan` with a probe function that maps exit 0 to GREEN, an ordinary test failure to RED, and a placement or copy stop (`checkpoint_gate.Stop` with state `blocked` or `held`) to HELD.
  4. Before the first row goes back, probe main alone again; red on main stops as in step 1.
  5. Rebuild the merged rows on the merge branch tip (reuse `rebuild_batch_survivors` :3870) and run the full batch test once (`run_batch_tests` :3012). Green: publish through the existing `tested_main_push` path; each row gets its Phase 1 List update.
  6. Full test red on the merged rows with modules outside the first red set: bisect the merged rows again with the new modules. Each new round must return at least one row; a round that returns none stops with the Phase 4 path. At most three rounds; then stop and hold every row not yet published.
- Returned rows: each `send <unit>:` line names the row, the red modules, the probe that proved it, and the log path. Each returned row gets a land result with `state` `returned`.
- Held rows: each gets `send <unit>:` "held, not blamed" and stays for a resend.
- Batch record (the resume record in Git's internal directory): save each planner step and its verdict before it acts on it. A matching resend after SIGTERM or a crash replays the saved steps and runs only the missing probes. A saved returned row stays out of the resend. This replaces the saved single drop; keep the restore of a missing land result.
- Remove the rule "a retained green batch or a batch with a recorded drop cannot drop another row".
- A bump row is never in a batch, so it is never bisected.

**Files:**
- `scripts/production/merge_checkpoint.py` — the red path, probe tip build, record steps, rounds.
- `scripts/production/checkpoint_gate.py` — only if the probe needs a merge revision that is a probe tip; keep `batch_module_command` as is.
- `scripts/production/test_merge_checkpoint_batch.py` — red batch of 4 with one bad row: 3 merge, 1 goes back, each of the 3 List items is linked; two bad rows; a pair that fails only together; main red stops with no blame; a HELD probe holds the rest; resume after a stop in the middle of the bisect runs no saved probe again.
- `scripts/production/test_merge_checkpoint_base_red.py` — main red before and during the bisect.
- `docs/as-built/merge-gate-and-test-speed.md` — Queued checkpoint batches: replace the drop text with the bisect.

**Workers:** 1 writer + 1 tester; `merge_checkpoint.py` is one file and cannot split.
- `impl` — `scripts/production/merge_checkpoint.py`, `scripts/production/checkpoint_gate.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in the two test modules from this Spec.

**State:** the batch resume record (planner steps), land results, delivery records, List links, Git refs of the private gate checkout.

**Constraints from prior phases:** Phase 1: each merged row's List link and `Merged` cell come from the existing publisher; a publisher failure is a typed result shown in the row's `send` line. Phase 2: `merge_bisect.plan(rows, probe)` returns `BisectResult(merged, returned, held, steps)`; the first half is the larger half; the base grows with merged rows.

**Acceptance gate:** `test_merge_checkpoint_batch.py`, `test_merge_checkpoint_base_red.py`, `test_merge_checkpoint_rerun.py` and `test_merge_bisect.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 4 — A load red is a blocking bug  · status: todo
**Depends on:** Phase 3

#### Work Order

**Goal:** a red that main alone shows, or a red that does not reproduce in the bisect, files a blocking List item for the test and holds the group; no row is blamed and the group is not run again to continue (R5, R12).

**Spec:**
- nate's words: "we should treat every test that fails under load as a blocking bug - it has to be fixed, no exceptions".
- Cases:
  1. Main alone is red on a red module (Phase 3 steps 1 and 4).
  2. The whole group was red, but every planner probe is GREEN and the full test of all rows is red again or green: the red did not reproduce.
  3. A Phase 3 round returns no row.
- In each case: for each red module, file one List item through `the_list.py add` with the title "Test <module> fails under load", the red log path, the batch rows, and the owner from the module's owner record (the production that owns the file; the merge showrunner when none). Reuse an open item for the same module: add the new log to it; never file a second one.
- Hold the group: every pending row stays in the line with a hold on the item; it is not returned to its sender. Each `send <unit>:` line says "held on List <N>: <module> fails under load; your change is not blamed".
- The land result `state` is `held` with the item number in `detail`.
- When the item closes, the next free line takes the held rows again (Phase 5 collects them). Until Phase 5 lands, the operator resends the batch.
- Remove the case-2 "run again whole" behavior if any path still does it.

**Files:**
- `scripts/production/merge_checkpoint.py` — the three cases, the item filing, the hold.
- `scripts/production/land_queue.py` — a held row: `LineItem` gains `held_on: str` (empty when not held); `take_next` skips a held row while its item is open.
- `scripts/production/test_merge_checkpoint_base_red.py` — case 1 files one item and blames no row; a second red on the same module reuses the item.
- `scripts/production/test_merge_checkpoint_batch.py` — cases 2 and 3.
- `scripts/production/test_land_queue.py` — a held row stays and is skipped.
- `docs/as-built/merge-gate-and-test-speed.md` — the load-red rule.

**Workers:** 2 writers + 1 tester; the line and the merge tool are separate files.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `impl2` — `scripts/production/land_queue.py`; hub: `LineItem` (the merge tool reads `held_on`).
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** new List items, land line rows (`held_on`), land results.

**Constraints from prior phases:** Phase 3: the red path calls main alone first and again before the first return; planner HELD and RED map from probe results; rounds stop after three; returned rows get land result `returned`.

**Acceptance gate:** the three named test modules pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 5 — The free line takes all approved waiting changes as one group  · status: todo
**Depends on:** Phase 3, Phase 4

#### Work Order

**Goal:** when the merge line is free, the tool takes all waiting approved rows of one repository and one merge policy as one group; a bump still goes first and alone (proposal point 1).

**Spec:**
- `land_queue.take_next` (:262) today pops one entry. Add `take_group() -> Group | None`:
  1. A bumped first row (added with `--first` by a bump) is taken alone, as today.
  2. Otherwise take the first row and every later row with the same destination repository and the same gate policy, in line order. Skip held rows (Phase 4).
  3. Write the group as one batch file (the existing `--batch` format, one row per line) under the land state folder, and return its path and its labels.
- Each `LineItem` gains `repository: str` and `policy: str`, written by `add`. A row without them (old line file) is taken alone.
- The "reviewed, go" rule stays at entry: only an approved row is added to the line (`commands/showrunner/produce.md:615`, `:627`). `take_group` adds no approval check of its own.
- `commands/unit/merge.md` (:64, :77): the merge unit calls `take_group` in place of `take_next` and runs the returned batch file. Update the text.
- Keep `take_next` for a caller that needs one row; remove it if no caller remains.

**Files:**
- `scripts/production/land_queue.py` — `take_group`, the new fields, the batch file write.
- `scripts/production/test_land_queue.py` — bump alone; group of five same-policy rows; a different-policy row stays; a held row stays; an old row is taken alone.
- `commands/unit/merge.md` — the operator step.
- `docs/as-built/merge-gate-and-test-speed.md` — the land line text.

**Workers:** 1 writer + 1 tester; one module.
- `impl` — `scripts/production/land_queue.py`, `commands/unit/merge.md`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in `test_land_queue.py`.

**State:** the land line file, group batch files.

**Constraints from prior phases:** Phase 4: `LineItem.held_on` marks a held row; a held row is skipped while its item is open. Phase 3: a batch file of any size bisects on red.

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_batch.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 6 — Each build and test row carries its item number and group data  · status: todo
**Depends on:** Phase 3, Phase 5

#### Work Order

**Goal:** the Builds feed gives each build and test row its List item number, and each merge row its group members and bisect state (R9, and the data for R6 to R8).

**Spec:**
- `memory_feed.py` `RunRow` (:346) and `WaitRow` (:1644) gain:
  - `item: str` — the List item number of the work (`L2467` form), empty when unknown.
  - `group: tuple[GroupMember, ...]` — empty unless the row is a merge group; `GroupMember` is a frozen dataclass with `item: str` and `title: str` (the List short title).
  - `bisect: BisectState | None` — `BisectState` has `rows: int` (rows under bisect now) and `merged: int`, `returned: int`.
- Sources: the item number comes from the queued command's label or the checkpoint's `--list-item` argument where it exists; the group comes from the Phase 5 batch file; the bisect state comes from the Phase 3 batch record (read only).
- The text tooltip (`stepTooltip`, `memory_live.html:2879`) says "Merge group of N changes" and, during a bisect, "Bisecting N changes: M merged, R returned" (R6, the minimum).
- Each build row and test row shows its item number in its row text when known (R9).

**Files:**
- `scripts/build_queue/memory_feed.py` — the fields and their sources.
- `scripts/build_queue/memory_live.html` — row item number and the tooltip text only.
- `scripts/build_queue/test_memory_feed.py` — feed fields for a single row, a group and a bisect; the browser proof shows the item number and tooltip text.
- `scripts/build_queue/test_memory_hover.py` — tooltip text.

**Workers:** 1 writer + 1 tester; the feed and the page share the row shape.
- `impl` — `scripts/build_queue/memory_feed.py`, `scripts/build_queue/memory_live.html`.
- `test` — opens as `test`; writes the cases in the two test modules.

**State:** none (read only).

**Constraints from prior phases:** Phase 3: the batch record holds the planner steps; Phase 5: a group batch file lists its rows and labels.

**Acceptance gate:** `test_memory_feed.py` and `test_memory_hover.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 7 — Builds page group icon, group table and item overlay  · status: todo
**Depends on:** Phase 6; nate's approval of the three mockups (List 2626)

#### Work Order

**Goal:** a merge row shows a group icon when waiting and when running; the icon opens a short table of its items; a table row opens the standard item overlay; Escape returns to the table and then to the queue (R6, R7, R8, R10).

**Spec:**
- Build exactly the approved mockups of List 2626: the icon (waiting and running), the table, and the item overlay from the table. Copy their sizes, colors and text into this Spec when nate approves them; do not dispatch before that.
- The table: one row per `GroupMember`: item number and short title. During a bisect, the table header says "Bisecting N changes".
- A table row is an item link with `ItemLinkTarget.review_dialog` (`item_links.py:111`) and opens `LIST_ITEM_DIALOG` (`page_frame.py:1026`).
- Escape in the item overlay returns focus to its table row (`page_frame.py:1033`). Escape in the table returns focus to the icon. A feed refresh keeps the open table, the open overlay and the focus.

**Files:**
- `scripts/build_queue/memory_live.html` — icon, table dialog, item link wiring.
- `scripts/build_queue/test_memory_feed.py` — browser proof: open icon, open table row, Escape twice, refresh with the table open.

**Workers:** 1 writer + 1 tester; one page file.
- `impl` — `scripts/build_queue/memory_live.html`.
- `test` — opens as `test`; writes the browser proof cases.

**State:** none.

**Constraints from prior phases:** Phase 6: rows carry `item`, `group` and `bisect`; the tooltip text exists.

**Acceptance gate:** `test_memory_feed.py` passes through the queued test command; a dark desktop proof picture matches the approved mockups.

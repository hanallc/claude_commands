# Automatic merge groups with bisect (List 2467)

> **Status: all nine phases on main (2193d3b65a, Dec 10). As-built waits for two open points: nate's go on the four config keys (item.standing.nightly, item.standing.main_repair, item.standing.maintenance, merge_groups.subset_run_limit), and mockup 081be955b046 (item number on live rows), not approved.** The merge line takes all approved waiting changes as one group, bisects a red group, merges every green part, and returns only the failing changes.

> **As-built disposition: amend** — docs/as-built/merge-gate-and-test-speed.md (Queued checkpoint batches), docs/as-built/showrunner-automation.md (single merge and promotion), docs/as-built/review-links.md (List publication), docs/as-built/build-memory-admission.md (Builds rows).

Source: /home/natepiano/rust/hanadocs/dwight/review-ready/merge-batch-bisect-proposal.md, requirements 1 to 12 of nate (Dec 9). Each phase names the requirements it carries as R1 to R12. R1 (each change updates its own List item before main moves) is List 2607 work of devtools; Phase 5 uses its `add_change` and adds no second writer. The first astra review (/tmp/claude/astra/20261209T113428Z-3219998/review.md) points 1 to 8 and the second astra review (/tmp/claude/astra/20261209T115626Z-3913937/review.md) points 1 to 10, and the third astra review (/tmp/claude/astra/20261209T120421Z-4187100/review.md) points 1 to 11, the fourth astra review (/tmp/claude/astra/20261209T121729Z-536728/review.md) points 1 to 9, the fifth astra review (/tmp/claude/astra/20261209T122942Z-996444/review.md) points 1 to 7, the sixth astra review (/tmp/claude/astra/20261209T124008Z-1459822/review.md) points 1 to 3, the seventh astra review (/tmp/claude/astra/20261209T124931Z-1768264/review.md) points 1 to 3, the eighth astra review (/tmp/claude/astra/20261209T130301Z-2328483/review.md) points 1 to 4, the ninth astra review (/tmp/claude/astra/20261209T131206Z-2667596/review.md) points 1 and 2, the tenth astra review (/tmp/claude/astra/20261209T131752Z-2935501/review.md) points 1 to 3, the eleventh astra review (/tmp/claude/astra/20261209T132454Z-3245786/review.md) points 1 to 3, the twelfth astra review (/tmp/claude/astra/20261209T133622Z-3600051/review.md) points 1 to 3, the thirteenth astra review (/tmp/claude/astra/20261209T134429Z-3804161/review.md) points 1 to 3, the fourteenth astra review (/tmp/claude/astra/20261209T135248Z-4078051/review.md) points 1 and 2, the fifteenth astra review (/tmp/claude/astra/20261209T140015Z-162957/review.md) points 1 and 2, the sixteenth astra review (/tmp/claude/astra/20261209T140817Z-411405/review.md) points 1 and 2, the seventeenth astra review (/tmp/claude/astra/20261209T141354Z-580038/review.md) points 1 to 3, the eighteenth astra review (/tmp/claude/astra/20261209T142118Z-786528/review.md) points 1 and 2, and the nineteenth astra review (/tmp/claude/astra/20261209T142731Z-945783/review.md) points 1 to 3, with dwight's decision of Dec 9 (one kind of test run: the normal full gate on the exact tree), the twentieth astra review (/tmp/claude/astra/20261209T143724Z-1264339/review.md) points 1 to 3, the twenty-first astra review (/tmp/claude/astra/20261209T144445Z-1493980/review.md) points 1 and 2, the twenty-second astra review (/tmp/claude/astra/20261209T145106Z-1683299/review.md) points 1 and 2, the twenty-third astra review (/tmp/claude/astra/20261209T145702Z-1889873/review.md) points 1 and 2, the twenty-fourth astra review (/tmp/claude/astra/20261209T150411Z-2116841/review.md) points 1 and 2, the twenty-fifth astra review (/tmp/claude/astra/20261209T151159Z-2518416/review.md) point 1, the twenty-sixth astra review (/tmp/claude/astra/20261209T151802Z-2680958/review.md) points 1 and 2, the twenty-seventh astra review (/tmp/claude/astra/20261209T152418Z-2822711/review.md) point 1, the twenty-eighth astra review (/tmp/claude/astra/20261209T153038Z-2972939/review.md) point 1, the twenty-ninth astra review (/tmp/claude/astra/20261209T153715Z-3124247/review.md) point 1, the thirtieth astra review (/tmp/claude/astra/20261209T154356Z-3292968/review.md) point 1, the thirty-first astra review (/tmp/claude/astra/20261209T155151Z-3502637/review.md) point 1, and the thirty-second astra review (/tmp/claude/astra/20261209T160016Z-3665081/review.md) point 1, are answered in Phases 1 to 9.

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
- **Test lanes:** none as `tests/` folders; tests sit next to modules as `test_*.py`. Lanes: batch and recovery (`scripts/production/test_merge_checkpoint_batch.py`, `test_merge_checkpoint_base_red.py`, `test_merge_checkpoint_bump.py`, `test_merge_checkpoint_rerun.py`, fixture `merge_checkpoint_test_support.py` :353, :397); line and results (`test_land_queue.py`, `test_land_runs.py`); List links (`test_merge_records.py`, `test_change_review.py`); Builds (`scripts/build_queue/test_memory_feed.py` :9448, `test_memory_hover.py`, `scripts/review_links/test_item_links.py`, `test_review_page*.py`).
- **Build:** none (Python). Check types with `basedpyright <changed Python files>`; it must report 0 errors, 0 warnings, 0 notes.
- **Test:** one test: `scripts/lib/py -m unittest <module>.<Class>.<test>` (120-second direct limit). Modules: `scripts/lib/py scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <dir>/<file>.py` (repeat `--module`). Long runs start through `detached_runs.py start --kind python-tests -- …`. The Builds JS proof runs inside `test_memory_feed.py` (`node memory_page_proof.mjs --gate <fixture-dir>`).
- **Lint:** basedpyright as above; the gate's lint step.
- **Invariants:**
  - Only rows with a stored producer go, bound to the row's exact commit, enter a group. A `--bump` row runs alone and is never in a group.
  - Publish only an exact tip that passed the full merge gate, under the main push lock (`tested_main_push`). The green test run of a part is the full merge gate of its exact tree, so it is the publication gate of that part.
  - Each change gets its own List item entry through `change_review.add_change` (List 2607) before main moves. A failed add stops the merge. A sent-back change gets its own sent-back entry in the group record, not in the delivery store. There is never one entry for the whole group.
  - Each group has one durable group record. It is written before each action. A resume never repeats a done action, never duplicates an entry, and never loses a pending row.
  - Tests never write live state: each test uses private state folders and the private Git seed.
  - A load red never blames a change. Each load red files a blocking List item at once with the test, the log, and an owner unit. A test is never skipped or quarantined (R5, R12).
  - The tool never runs a red group again whole to continue (R12).
  - Setup failures, unavailable runners and missing verdicts are held work. They never identify a bad change.
  - All prose (notices, docs, commit messages) is in Simplified Technical English.

## Delivery sequence

1. Phases 1, 2 and 3 start at once. They add new modules and new functions and change no publication path.
2. Phase 4 (blocking items and holds) follows Phase 3.
3. Phase 5 (the red path) waits for Phases 1 to 4 and for List 2607 (devtools: `change_review.add_change`) on main. The unit joins main before any edit to the batch code of `merge_checkpoint.py`. The new red path goes live only in Phase 5, with the filing of Phase 4 already in place.
4. Phase 6 (admission) follows Phase 5.
5. Phase 7 (item references) can start after Phase 2. Phase 8 (merge group view) follows Phase 6 and Phase 7.
6. Phase 9 is the Builds page UI of List 2626 (owner: builds, unless sdlc gives it to code-off). It is blocked on nate's approval of the three mockups.

Simple first: this plan adds no feature that nate's requirements do not name. Rows are never combined into units, a replacement is a new row with a new approval, and a change that fails only together with merged changes goes back with that fact and without blame.

Cost of a red group of n changes (n ≥ 2) with k bad changes, assuming each bad change fails alone and no run stops with no verdict: each run is one full gate, selected for its exact tree with the group scope, about 20 minutes in the tools repository. One `MAIN` run on pinned main comes first, before the bisect. At most `2 k ceil(log2 n)` bisect runs; a failed run that a decision needs runs once more on the same tree; for independent changes, at most two `CONFIRM_TIP` and two `CONFIRM_MAIN` runs for each red candidate and one `MAIN` run for the group (dependency cases: Phase 1). A green run is the publication gate of its part, so no separate part gate runs. A group of one change needs no bisect: its red gate goes to confirmation at once. Narrow probes, which would cut this cost, are a later speed phase with their own review.

## Phases

### Phase 1 — Bisect planner  · status: done
**Depends on:** none

#### Work Order

**Goal:** a pure, typed planner decides the next test run of a red group and the final outcome of each change, with no Git or test work of its own (R2, R3, R4).

**Spec:**
- New module `scripts/production/merge_bisect.py`. No I/O. The caller runs each test run and gives back its result.
- One kind of test run: the normal full gate, with the commands that the normal selector selects for the exact tree (`checkpoint_gate.py:138` and `:163`: package and example tests from changed paths and the manifests of that tree, and the configured merge commands).
- One selection scope for the whole group: `scope: frozenset[str]`, the union of the changed paths of all group rows against the pinned main commit. The group record stores it. Each run of the group, the `MAIN` run included, gives the selector this scope with the manifests of its own checkout. A package that is absent in a tree gives no command there; a package outside the scope is selected in no run. So a base and a part always answer the same question, and the run of a part is at least as strict as its normal gate. The `MAIN` run with the scope finds a package that is already red on main (as `base_red_check` keeps the triggering paths, `merge_checkpoint.py:1486`). There is no narrow probe, no requested name set and no check mode. A green run of a part is its publication gate, so a green part publishes at once, as nate described. Narrow probes can come back later as a speed phase with their own review.
- Rows: each group row is one change. Rows are never combined. Input: the rows in queue order and `contains: dict[str, frozenset[str]]` (for each row, the other group rows its commit contains; the caller reads Git ancestry). The planner sorts the rows stably so each ancestor comes before its descendants. A run of a row brings its ancestors with it. The group record stores `contains`.
- Types (frozen dataclasses and enums):
  - `Purpose` enum: `BISECT` (a part of a red set on the newest published tip), `MAIN` (the pinned main commit alone), `CONFIRM_MAIN` (one candidate alone on the pinned main commit), `CONFIRM_TIP` (one candidate on the newest published tip), `SUBSET` (two or more open candidates on the newest published tip), `RECHECK` (the same rows on the same base as an earlier failure, at the group end).
  - `Run`: `purpose`, `base_commit` (the exact commit the run is built on), `rows: tuple[str, ...]` (row keys, in order). The planner never names a command.
  - `CommandId` (frozen dataclass): `cwd: str` (the working directory relative to the repository root) and `args: tuple[str, ...]`. Two workspaces that both select `verify.sh test foo` are two commands.
  - `GateResult`: `commit` (the hash of the built commit that the run tested), `tree` (its Git tree hash, `git rev-parse <commit>^{tree}`); two commits can have one tree, so both are kept, `selected: tuple[CommandId, ...]`, and for each selected command one state: `PASSED`, `FAILED(names)` or `NO_VERDICT(reason)` (only for a command that could not execute: an unavailable runner, a placement stop, a copy or setup fault, or no result line); `retried: frozenset[tuple[CommandId, str]]` (names that passed only after an internal retry, kept for every command that ran, also when a later command has no verdict). One principle decides between a red result and `NO_VERDICT` (Phase 3 applies it to each stage): a fault that the content of the tree causes, in any stage, is a red result for that exact tree with a stable identity, and it goes through the normal rules; `NO_VERDICT` is only a fault of the machine or of the tools outside the tree; where the runner cannot tell the two apart, the result is `NO_VERDICT`. A selection fault is `FAILED` on the command `CommandId(".", ("select",))` with the name `select:<manifest or file>`. A compilation failure is `FAILED` for its command with the name `build:<command>`. A whole-run machine stop before any command gives `NO_VERDICT` for each selected command, or for the run when no selection exists.
  - `MergeConflict`: a merge preparation failure, its own result kind apart from a completed gate result. It has no built commit and no tree. Fields: `base_commit`, `row_commits: tuple[str, ...]` (the row commits in merge order; this pair is its key) and `row` (the row whose merge stopped). A conflict is deterministic for its key: one observation is enough, it uses no attempt limit, and it files no item. `observe(plan, run, result: GateResult | MergeConflict)`. The plan stores conflicts in `conflicts: tuple[MergeConflict, ...]`, apart from the ledger, and never asks for a run with a stored conflict key again.
  - Ledger: `ledger: tuple[LedgerEntry, ...]`. `LedgerEntry`: `run_id` (the unique `subset_id`), `purpose`, `rows`, `base`, `main` (the pinned main commit that the tree was built on), `commit`, `tree`, `command`, `attempt`, and `result` (`PASSED` or `FAILED(names)`). `observe(plan, run, result) -> Plan` adds one entry for each selected command with `PASSED` or `FAILED` first; a `NO_VERDICT` command adds no entry. A failure event is one failure name of one entry: a command that fails X and Y makes two events. New failure names are normal results. A command that the selector does not select for a tree does not exist for that tree.
- Rules, one principle: the thing tested is the tree with its command.
  1. Intermittent: one tree and command with both a pass and a failure of that name, or a name in `retried`. It is no evidence against any row. Its blocking item is filed at once (`Plan.file_now` lists it; the caller files it before the next action).
  2. Stable: a tree, command and name that failed two times and never passed. A failed run that a decision needs is run once more on the same tree (attempt 2); a third run of one tree never happens. A tree and command with two attempts is at its limit.
  3. Return: a row is returned only on a stable tree of that row, while its base tree passed the same command or the command does not exist on the base tree. The returned row carries the names of that stable evidence.
  4. Explained: a failure event whose tree never passed for its command and name, and contains a returned row (also through `contains`) whose stable evidence has the same command and name; or whose tree is stable and whose rows all ended `MERGED` (the tree lacked a row that the merged tree has). No item.
  5. At the group end, each failure event that is not intermittent, stable or explained gets one `RECHECK` run (the same rows on the same base; the caller checks the tree hash), unless that tree and command is at its limit (rule 2): a `RECHECK` never runs on a tree at its limit, and such an event stays unexplained (rule 6). Its entries go to the ledger, and rules 1 to 4 decide again. A `RECHECK` with `NO_VERDICT`, or a different tree hash, leaves the event unexplained.
  6. Every other failure event is unexplained and needs a blocking-item receipt before `DONE`.
  7. Main: the `MAIN` run is the first action after a red group gate, before any `BISECT` run (R5). Comparison base: the base of each decision is the main that its tree was built on (`LedgerEntry.main`, the pinned main commit when the run was built). A decision never uses a result of an older main as its base. When main moves (`main_moved(plan, main_commit, scope) -> Plan`), the plan keeps the ledger, sets the new pinned main and scope, and asks for the `MAIN` run on the new main before any further decision on the remaining rows; trees built on the old main are not needed again. A failure of the `MAIN` run is a test verdict on main (`MAIN_RED`): each name gets its item at once, and the group holds before any part is tested. A failed `MAIN` command is run once more (rule 2); a pass on the second run makes it intermittent (rule 1), with no hold.
  2a. Reuse: same rows on the same base give the same tree. When a run would test a tree that the ledger already has (from an earlier run of those rows on that base), the planner reuses its entries and asks only for the runs that rule 2 still needs. A third run of one tree never happens.
  8. `NO_VERDICT`: a run with one or more `NO_VERDICT` commands keeps the results of its other commands in the ledger and its `retried` names in `Plan.file_now` (rule 1), so each known intermittent failure is filed before the hold. Then the group holds with no blame (`HELD`). Its completed commands count as evidence when the group resumes on the same tree.
  9. Default (the last rule; it makes the outcome total): a row publishes only with a complete green gate on its exact tree built on the newest published tip (a green run on an older base is comparison evidence only), and returns only with the complete return evidence of step 6.4. Each other state of a row whose needed trees are at their limit, or whose needed evidence cannot exist, is the default: the row stays `PENDING`, the group holds as `UNSETTLED` with the facts it has (failures and conflicts), each failure with a test verdict is filed (rule 6), no row is blamed, and no further run happens. Examples: one tree whose attempts fail X then Y; attempts that fail X with Y passed, then pass X with Y failed; a `MergeConflict` on pinned main while the row fails two times on the newest published tip. The two-attempt limit stays.
- `Outcome` enum: `MERGED`, `SENT_BACK`, `NEEDS_REBASE`, `HELD_WITH_ANCESTOR`, `PENDING`.
- `RowResult`: `row`, `outcome`, `failures`, `with_rows: tuple[str, ...]` (for `NEEDS_REBASE`: the merged rows it fails with; for `HELD_WITH_ANCESTOR`: the sent-back ancestor).
- `EventResult`: `entry: LedgerEntry`, `name`, `state` (`INTERMITTENT`, `EXPLAINED`, `UNEXPLAINED`). Receipt key: `run_id`, `tree`, `command`, `name`.
- `GroupResult`: `rows: tuple[RowResult, ...]`, `events: tuple[EventResult, ...]`, `unresolved: tuple[str, ...]` (rows left `PENDING` by the search limit, with the fact "interaction not resolved inside the run limit").
- `Plan`: an immutable state. `next_action(plan) -> Run | Publish | None`, `observe(plan, run, result) -> Plan`, `published(plan, publish, tip) -> Plan`, `results(plan) -> GroupResult`. `Publish` needs a complete green gate on a tree built on the newest published tip. A green result on an older base (for example, `CONFIRM_MAIN` on pinned main after a part published) is comparison evidence only and never a publication. `Publish` names the rows of such a green run and its exact tip: the `commit` of its `GateResult`, which the plan keeps with the run. The publication checks use this commit (`merge_checkpoint.py:1654`), not the tree. Its rows always include every open row that its rows contain (`contains`): a carried ancestor is published and completed with the part, with its own List add and receipt, is `MERGED`, and leaves every pending run.
- Input `subset_run_limit: int`, from the new config key `merge_groups.subset_run_limit` (working name; listed in the tip for nate's go; default 30).
- Algorithm. nate's words: "if we split it into two and one half goes green then that half finishes - and then we keep bisecting the other half - we always keep for merge what passes and send back what doesn't".
  1. The first state holds the whole group as one red set with the result of the group gate. The first action is the `MAIN` run on the pinned main commit (rule 7). Only when main passes, or its failures are intermittent, does the bisect start.
  2. A red set of two or more rows splits in order into a first half (the larger half when odd) and a second half. Run the first half (`BISECT`) on the newest published tip.
  3. A green run: the next action is `Publish` for that run's rows and tip, with no further gate. `published` makes the rows `MERGED` and moves the base to the new tip. Only then run the second half on the new base.
  4. A red run on two or more rows: split again (step 2). A `MergeConflict` on a run is red for the split.
  5. A red run on one row: the row is a red candidate. It is not decided yet. A row with a `MergeConflict` stays a candidate for the dependency search (steps 6.1 to 6.3).
  6. Confirmation, when no red set remains, runs to a fixpoint:
     1. Run each open candidate with `CONFIRM_TIP` on the newest published tip. A green run publishes at once. After each publication, go back to step 1 for the candidates still open (A needs B, B needs C: C, then B, then A can merge).
     2. When a full round publishes nothing and two or more candidates are open, search subsets with `SUBSET` runs: the complete set of open candidates (size m) first, then all subsets of size m−1, m−2, down to 2, each size in queue order. The first green subset publishes at once, and the loop goes back to step 1. No candidate returns because of failures of proper subsets alone. Example: order A, D, B, E; A and B pass only together; D and E are bad; A+B is green and publishes; D and E stay.
     3. The search limit counts `SUBSET` runs for the whole group. When it reaches `subset_run_limit` before the search ends, the planner stops with `SEARCH_LIMIT`: every open candidate is `PENDING` in `unresolved`, with the fact and no blame, and `Plan.search` stores the search position (the open candidates, the subset size, the next subset index and the runs used). `resume_search(plan, base_commit, main_commit) -> Plan` gives a new limit: with the same base and main it continues at the stored position; with a new base or main it starts step 6.1 again for the same candidates. It never runs the whole group gate again.
     4. When the search ends with no green subset, each open candidate is decided alone. Run `CONFIRM_MAIN` for each candidate, each failed run twice (rule 2), with reuse (rule 2a): when the newest published tip is the pinned main commit, `CONFIRM_MAIN` and `CONFIRM_TIP` test one tree, and the planner reuses its entries.
        - Its tree on pinned main is stable and the `MAIN` run of that same main passed the command (or that main does not have it): `SENT_BACK`. Its own failure decides it; queue order never does.
        - Its tree on pinned main passed, and its tree on the newest published tip, built on that same main, is stable: `NEEDS_REBASE` with `with_rows`. It is not blamed.
        - It conflicts alone on the newest published tip (a stored `MergeConflict` of its `CONFIRM_TIP` run): `NEEDS_REBASE` with the conflict as the fact ("conflicts with <rows> now on main; rebase on main and send again"). It is not blamed.
        - A green run on the newest published tip publishes (step 3). A green `CONFIRM_MAIN` run on an older base publishes nothing.
        - Every other state: the default (rule 9). The intermittent failures get items (rule 1).
     5. No candidate is decided before step 6.4.
  7. A row whose commit contains a `SENT_BACK` row is `HELD_WITH_ANCESTOR` and is never run again in this group.
  8. `MAIN_RED`, `HELD`, `UNSETTLED` or `SEARCH_LIMIT`: stop. Every row not yet decided is `PENDING`; held is open work, not a verdict. `MERGED` rows stay merged. No row is blamed. Events of `PENDING` rows wait for the group to resume.
  9. Failures: the caller files a blocking item for each `INTERMITTENT` or `UNEXPLAINED` event of `GroupResult.events` (Phase 5).
- The planner never runs the whole group again: the group gate is the first red result.
- Cost: each run is one full gate, about 20 minutes in the tools repository. With n changes and k bad changes that each fail alone: at most `2 k ceil(log2 n)` `BISECT` runs; for each candidate at most two `CONFIRM_TIP` and two `CONFIRM_MAIN` runs (one tree, so two runs in all, when the tip is pinned main); and one `MAIN` run (two when it fails) for the group, before the bisect. Dependency cases: at most c(c+1)/2 `CONFIRM_TIP` runs for c candidates and `subset_run_limit` `SUBSET` runs. The group end adds one `RECHECK` for each failure event that rules 1 to 4 do not decide.

**Files:**
- `scripts/production/merge_bisect.py` — the planner.
- `scripts/production/test_merge_bisect.py` — with a fake result table: A changes package p and B adds package q with a failing test (the selection of A's tree has no q command; A merges; B is decided); A, D, B where A needs B for Y and D causes X, and A alone fails only Y (a new name is a normal result; A+B merges through `SUBSET`); a group gate that fails X and Y where only X is stable against returned A (Y gets its `RECHECK` or its receipt); a singleton A on pinned main whose group gate and one rerun fail X while main passes (rule 2a: `CONFIRM_TIP` and `CONFIRM_MAIN` reuse the one tree; A is `SENT_BACK`; no third run); a singleton on a published tip that is stable there and intermittent on pinned main (default rule 9 with an item); a singleton whose first run fails X and second run passes (X is filed at once; the part publishes; no loop); a name in `retried` is intermittent; order C, A, D, B where A needs B for Y (A+B merges); a singleton A on pinned main fails then passes the same tree (intermittent, item, A publishes); `RECHECK(A+B)` fails but the part run passed on the same tree (intermittent); A stable and returned, B contains A and is held (the B event is explained, no item); A, D, B where A and B pass only together and D is bad; A, D, B, E where A and B pass only together and D and E are bad; two candidates that pass only together (the complete-set `SUBSET` run merges both); the search limit reached, then `resume_search` with no lost row and no group gate; rows D, A, B, C where D fails X and the B+C run fails X once (the B+C event is `INTERMITTENT` when its `RECHECK` passes); A needs B, the A+B gate fails X once, A alone fails X twice, then A and B merge (A's events are explained by rule 4); B merges first, then A alone fails X on the new base, and A later merges; order A, D, B where B contains A and fixes it (the part of B carries A); two runs of the same rows on different bases give two entries; the same arguments in two workspaces are two commands; a singleton A that conflicts alone, while the `SUBSET` A+B with its dependency B merges cleanly and passes: both rows merge; two separate conflicts (different keys) each take one observation and do not use the limit or the attempts of each other; a row that conflicts alone on the final tip is `NEEDS_REBASE` with the conflict fact; rows A and B where B adds invalid TOML to a manifest: the group run fails `select:<path>`, A passes and merges, and only B returns after confirmation; order A, D, B where A needs a function that B adds and D has a failing test: the A+D run fails `build:<command>` (not `NO_VERDICT`), B passes and merges, A then passes and merges, and only D returns; a singleton A on pinned main with main green whose two attempts fail X and then Y on one tree and command (default rule 9: `UNSETTLED`, A `PENDING`, X and Y filed, no `RECHECK`, no third run); a table test that goes through each combination of results (`PASSED`, `FAILED`, `NO_VERDICT`, `MergeConflict`) for two attempts and two commands on the `CONFIRM_MAIN` and `CONFIRM_TIP` trees, and checks that each one ends in a publication, a return or the default; a `MergeConflict` on pinned main while the row fails two times on the newest published tip ends in the default; pinned main M, B merged, the tree M+B+A fails X and then passes X and fails Y, and `CONFIRM_MAIN(A)` passes on M+A: B stays merged, A stays `PENDING` (default), no publication of M+A and no third gate; a JSON round trip of the ledger and of the plan keeps `commit` and `tree` apart, and two commits with one tree stay two entries; `Publish` names the commit of its green run; `MAIN_RED` and `NO_VERDICT` leave the rest `PENDING`; part A is green on pinned main M, main moves to N before publication, N fails X: `main_moved` asks for `MAIN` on N first, it fails X two times, `MAIN_RED`, A stays `PENDING` and is not `NEEDS_REBASE`; a decision never compares with the `MAIN` result of an older main; a run whose first command passes X after a retry and whose second command has `NO_VERDICT`: X is in `file_now` before the hold, and the first command's entry is in the ledger; a singleton group; A needs B and B needs C across parts; `published` moves the base; the `MAIN` run is the first action and comes before any `BISECT` run, also when every part goes green and when the search limit holds; a `MAIN` failure holds the group before any part is tested; a package red on main is selected in the `MAIN` run through the group scope; a package absent in a tree gives no command there; one bad row in 2, 7 and 32; two and three independent bad rows; all bad; a pair that fails only together (`NEEDS_REBASE`); ancestor A passes and descendant B fails (only B `SENT_BACK`); a descendant of a sent-back row is `HELD_WITH_ANCESTOR`; the first half publishes before the second half stops on `HELD`; each run's `base_commit` and `purpose`; the cost bound.

**Workers:** 1 writer + 1 tester; the module and its test are separate files.
- `impl` — `scripts/production/merge_bisect.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_bisect.py` from this Spec with a fake result table.

**State:** none.

**Constraints from prior phases:** none.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_bisect` passes; `basedpyright` reports 0/0/0 on both files.

### Phase 2 — Durable group record  · status: done
**Depends on:** none

#### Work Order

**Goal:** one durable record per group, created when the group is claimed, holds its members, the planner state, each tested and published tip, each List entry, and the step in progress, so a crash at any boundary resumes with no lost or repeated work.

**Spec:**
- New module `scripts/production/merge_group_record.py`. One JSON file per group under `<GATE_STATE_DIR>/groups/<group id>.json`, written with `write_text_atomic` under a per-group `file_lock`.
- `group_id`: `g-<UTC yyyymmddTHHMMSS>-<first 8 hex of the first row commit>`. It is stable for the life of the group. `subset_id`: `<group id>/s<n>`, one for each test run.
- Typed content (dataclasses, enums; no `Any`):
  - `Member`: `row` (unit, phase, commit), the complete batch invocation line, `item` (List item, `L2467` form), `title` (List short title), `approved_by`, `approved_commit`, `outcome` (the Phase 1 `Outcome`), `published_tip`, `failures`, `log`, and each List entry receipt.
  - Pinned inputs: the merge branch, the destination production, the gate policy, the pinned main commit, the start tip.
  - `Evidence`: each test run result with its `subset_id`, exact tip (the built `commit`), `tree`, `base_commit` and purpose. Each result is a fact about its tree and command; a hold, a resume or a new base never makes it invalid (the one resume rule below).
  - The planner state of Phase 1 as plain data (`Plan` to and from JSON).
  - `Step` enum, written before the action it names: `CLAIMED`, `GATING(subset)`, `ADDING_ENTRIES(tip)`, `PUSHING(tip)`, `PUSHED(tip)`, `PROMOTING(tip)`, `PROMOTED(tip)`, `COMPLETING(tip)`, `RETURNING(row)`, `DONE`.
  - `Hold`: `reason` (`MAIN_RED`, `UNSETTLED`, `NO_VERDICT`, `ENTRY_FAILED`, `FILING_FAILED`, `FOREIGN_MOVE`, `SEARCH_LIMIT`), the blocking items, and the release condition (all items closed, or the operator resend; for `SEARCH_LIMIT`: the operator command `land_queue.py resume-group <id>`). A `SEARCH_LIMIT` hold also stores `Plan.search`. Its resume calls `resume_search`, not the full resume rule below, when main and the base are unchanged. Main transition (after a hold, and when `tested_main_push` finds that main moved): fetch `origin/main`, integrate it into the merge branch through `merge_main` (`merge_checkpoint.py:1530`), replace the pinned main commit with the fetched main, compute the scope again, set the base to the new merge branch tip, and call `main_moved`; the `MAIN` run on the new main comes before any comparison of the remaining rows. `MERGED` rows stay merged; the planner starts again from the undecided rows.
  - The one resume rule, from the ledger: the ledger is keyed by tree and command, so each entry is a fact about that tree. A hold, a resume or a new base never makes an entry invalid: it keeps its verdicts, its attempt counts and its receipts. A resume changes only which trees are needed: a new base gives new trees with no entries yet, and a tree that the ledger already has reuses its entries (Phase 1 rule 2a). Publication eligibility is a separate question about the current tip: a part publishes only from a complete green gate on a tree built on the current merge branch tip (Phase 1 `Publish`).
  - `ledger` (Phase 1) and `failure_items`: for each intermittent or unexplained event and each filed retry record, the receipt of its blocking item, keyed by `run_id`, `tree`, `command` and `name`. The record cannot reach `DONE` while one is missing.
  - `contains`: the ancestry input of Phase 1.
  - `conflicts`: the `MergeConflict` results of Phase 1, keyed by base commit and ordered row commits.
  - `scope`: the group selection scope of Phase 1 (the union of the changed paths of all rows against the pinned main commit). A resume with a new pinned main computes it again.
  - `returns`: the sent-back entries of Phase 5.
  - Counts: `changes` (all rows), `active` (rows in the current red set), `merged`, `sent_back`, `pending`. Rows are changes; there are no other units.
- Functions: `create(members, pinned) -> GroupRecord` (step `CLAIMED`), `load(group_id)`, `begin(step)`, `set_outcome(row, …)`, `close()`. `close` moves the file to `groups/done/` and keeps the newest 300 done files.
- Resume rules (used by Phase 5):
  - `CLAIMED` → start the group gate.
  - `GATING` → run it again if the ledger has no complete result for its tree.
  - `ADDING_ENTRIES` → call `add_change` again (List 2607 keys entries by item and merge hash).
  - `PUSHING` → read `origin/<merge branch>`: if it holds the tip, go to `PUSHED`; else call `change_review.remove_changes(merge, production)` (List 2607) for the entries of that tip, then run the part again.
  - `PUSHED` or `PROMOTING` → run the promotion again (existing promotion marker rule).
  - `PROMOTED` or `COMPLETING` → finish the completion of each row that has no completion record.
  - `RETURNING` → send the return notice and entry of each row that has no receipt.

**Files:**
- `scripts/production/merge_group_record.py` — the record.
- `scripts/production/test_merge_group_record.py` — create, each step, round trip of the plan state, a killed writer leaves the old or the new file, never a part; the resume rule of each `Step`; a foreign branch move keeps every ledger entry and makes the part run on the new tip; X fails and Y has `NO_VERDICT`, the group holds and resumes on the same tree, and both pass: X is intermittent, and its receipt exists before the part publishes; done-file trim; a group gate that fails X and Y where X is explained: after a JSON round trip the results name X and Y apart, and only Y needs a receipt.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_group_record.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_group_record.py`.

**State:** group record files under `<GATE_STATE_DIR>/groups/`.

**Constraints from prior phases:** none. Phase 1 runs at the same time; Phase 1 provides `Plan` `to_json` and `from_json`. If Phase 1 is not done, define the pair here and Phase 1 uses it.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_group_record` passes; `basedpyright` reports 0/0/0.

### Phase 3 — Test run on an exact tree  · status: done
**Depends on:** none

#### Work Order

**Goal:** each test run builds the exact tree, selects its commands with the normal selector, runs the full gate to its end with its retry evidence kept, and returns one `GateResult` for every merge command form (gate.py, Rust and custom) (R5, R12).

**Spec:**
- New function `run_tree(run: merge_bisect.Run, scope: frozenset[str], checkout: Path) -> merge_bisect.GateResult | merge_bisect.MergeConflict` in `scripts/production/merge_checkpoint.py`:
- Stages and the content principle. A run of a tree has four stages: prepare (merge), select, build, test. A fault that the content of the tree causes, in any stage, is a red result for that exact tree with a stable identity. `NO_VERDICT` is only a fault of the machine or of the tools outside the tree: no runner, a placement stop, network, disk, or a crash of the tool itself. Where the runner cannot tell the two apart, the result is `NO_VERDICT`. Each stage:
  1. Prepare: a merge conflict is `MergeConflict` (as defined in Phase 1). Any other Git failure is `NO_VERDICT`.
  2. Select: a manifest or file of the tree that the selector cannot read or parse (invalid TOML in `read_cargo_package`, `checkpoint_gate.py:131`; a `cargo metadata` error that names a manifest of the tree) is `FAILED` on `CommandId(".", ("select",))` with the name `select:<path>`, with the built commit and tree; no test runs. `run_tree` calls the selector inside its own result handler, so the fault never reaches the batch's outer handler (`merge_checkpoint.py:3016`, :3304). A selector fault that names no file of the tree is `NO_VERDICT`.
  3. Build: a diagnosed compilation failure (compiler diagnostics, told apart from memory failures as `test_verify_memory_kill.py:251` shows; a `gate.py` import or byte-compile failure) is `FAILED` with `build:<command>`. A memory kill on both tries is `NO_VERDICT`; its first kill is in `retried` and is filed (R12).
  4. Test: failed test names and red modules are `FAILED` with those names. A runner crash with no result line is `NO_VERDICT`.
  1. Build the run's tip in the private gate checkout: the rows in order on `base_commit`, with the `run_batch_attempt` merge commands. A conflict (the conflict check stops before the merge commit, `merge_checkpoint.py:1264`, called at :2433) returns `MergeConflict(base_commit, row_commits, row)` at once; no gate runs.
  2. Read the tree hash (`git rev-parse <tip>^{tree}`).
  3. Select the commands with the normal gate selector (`checkpoint_gate.py:138`, `:163`), given the group `scope` as the changed paths and the manifests of this checkout. The `MAIN` run uses the same scope. Each one is a `CommandId` with its working directory relative to the repository root (as `checkpoint_gate.py:99` and `merge_checkpoint.py:3008` keep it), resolved inside the checkout.
  4. Run the full gate with the run-to-end option below. Report the built `commit`, its `tree`, `PASSED`, `FAILED(names)` or `NO_VERDICT(reason)` for each command, and `retried` for every command that ran.
- Run-to-end option on the checkpoint gate runner (`checkpoint_gate.py:596`–`601`), for group runs only: run every selected command to its end, keep the retry evidence of each step, and report each command. `run_batch_tests` (:3012, retries off at :3031) passes it.
- Retry evidence, read on every output whatever its exit:
  - `gate.py` commands: `checkpoint_gate.gate_rerun_red` (used at :3132) and `GATE_GREEN_ALONE`, before `checkpoint_gate.red_names` (:353), which drops a module that passed on its retry. Each such module goes to `retried`.
  - Rust and Verify commands: `gate_rerun_red` returns an empty set for them (:376). New `checkpoint_gate.verify_retry_names(output) -> frozenset[str]` reads the retry evidence of `verify.sh`: each test that nextest reports as passed only on a later try (its flaky result line) gives its test name; each memory-kill retry (`killed for memory: <command>; retrying once`, `verify.sh:1857`) gives the command identity, as no test name exists. Each one goes to `retried`, so a run that `verify.sh` retries to success is `PASSED` with a nonempty `retried` and its item is filed (R12).
- Failure names: the red modules of a `gate.py` command; the failed nextest tests (`checkpoint_gate.failed_tests`, :337) for a Rust command; `build:<command>` for a diagnosed compilation failure (verify output tells compiler diagnostics from memory failures, as `test_verify_memory_kill.py:251` shows; a `gate.py` import or byte-compile failure is the same); else the command itself. A compilation failure is never `NO_VERDICT`.
- Non-gate commands (Rust `verify.sh`, `cargo-berth`, a custom command) run through `checkpoint_gate.run_test_command` (:309), the route the merge gate uses for them today (not `copies.py gate-step`, which refuses non-gate commands at `copies.py:4467`).
- A placement, copy or setup stop (`checkpoint_gate.py:527`), an unavailable runner, or no result line → `NO_VERDICT(reason)` for that command. The results and the retry evidence of the commands that ran before it stay in the `GateResult`.
- Selector fix (`checkpoint_gate.test_steps`, :154): today an example step is selected when its package manifest exists, without a check of the example itself; `verify_metadata.example_features` then exits 2 for an absent example (`verify_metadata.py:44`). The selector keeps an example step only when Cargo lists that example target for the package in the exact tree: a target with that name and kind `example`, the same source that `verify_metadata.example_features` reads. File names are not proof (a manifest with `autoexamples = false` does not discover an undeclared `examples/<name>.rs`). The selector reads `cargo metadata --no-deps` one time for each owning workspace or standalone package of the selected packages (a package excluded from the root workspace, as `test_checkpoint_gate.py:465` and :536, is read from its own folder). It identifies the package by its manifest path, and runs its example command from that folder. The package tests stay. This fix also serves the normal merge gate.
- A singleton group and a direct `--batch` submission use the same route.
- Each run writes its commands, tip, base, tree and exits to the group log, as today.

**Files:**
- `scripts/production/merge_checkpoint.py` — `run_tree`; no change to the live red path yet.
- `scripts/production/checkpoint_gate.py` — the run-to-end option with retry evidence; `verify_retry_names`; per-command `NO_VERDICT`; the example check in `test_steps`.
- `scripts/production/test_checkpoint_gate.py` — `test_steps` leaves out an example that is absent in the tree and keeps its package test; it leaves out an undeclared `examples/<name>.rs` in a package with `autoexamples = false` and keeps the package test; it keeps an explicitly declared `[[example]]` target; it keeps an auto-discovered example; a package excluded from the root workspace (as `crates/solo`, `test_checkpoint_gate.py:465`) whose package tests pass and whose example fails: the selector keeps the example, runs it from the package folder, and the gate fails.
- `scripts/production/test_merge_checkpoint_tree_run.py` — new: the selection follows the scope and the tree (a package that exists only in B gives no command for A's tree; a package in the scope that is red on main is selected in the `MAIN` run; a package outside the scope is not selected); the same arguments in two workspaces (as `test_checkpoint_gate.py:518`) pass in one and fail in the other, as two `CommandId` entries; a retried module in the middle runs the later commands and is in `retried`; a failing command with a retried module reports both; two commands with different failures report both; a Rust `verify.sh` command and a custom command run through the real launcher in a fixture repo, a singleton batch included; a placement stop is `NO_VERDICT`; a row that adds invalid TOML gives `FAILED` with `select:<path>` and the built commit, and the batch's outer handler is never reached; a conflicting row returns `MergeConflict` with its base and ordered row commits and runs no gate; a Rust command whose tip does not compile is `FAILED` with `build:<command>`, not `NO_VERDICT`; a Rust `verify.sh` command whose first nextest attempt is killed for memory and whose retry passes (as `test_verify_memory_kill.py:277`) is `PASSED` with the command identity in `retried`; a nextest test that passes only on its second try is `PASSED` with its name in `retried`; `GateResult.commit` is the built tip and `tree` its tree; a first command that passes X after an internal retry and a second command with a placement stop (`checkpoint_gate.py:527`) keep the first command's `PASSED` and X in `retried`, and the second is `NO_VERDICT`; a group scope with a new example in B: the `MAIN` run and A's run select no step for that example, A is green and merges; the tree hash equals the built tip's tree.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_checkpoint.py`, `scripts/production/checkpoint_gate.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_checkpoint_tree_run.py` with the private fixture of `merge_checkpoint_test_support.py`, and the `test_steps` cases in `scripts/production/test_checkpoint_gate.py`.

**State:** gate logs only.

**Constraints from prior phases:** none (Phase 1 types: use `merge_bisect.Run`, `GateResult` and `CommandId`; if Phase 1 is not done, import them when it lands).

**Acceptance gate:** `test_merge_checkpoint_tree_run.py`, `test_checkpoint_gate.py` and `test_merge_checkpoint_base_red.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 4 — Blocking items and holds  · status: done
**Depends on:** Phase 3

#### Work Order

**Goal:** each intermittent failure and each main red files a blocking List item at once, a row can be held on several items, and the fix of such an item goes to the front of the line (R5, R12, linus's line rule).

**Spec:**
- nate's words: "we should treat every test that fails under load as a blocking bug - it has to be fixed, no exceptions".
- linus's rule: a failure that does not reproduce never blames a change; a change that passes on its rerun still merges. Each one files a blocking item at once: a List item, the failing test, the run log, and an owner unit. It is never only retried and forgotten. The test is never skipped or quarantined. The fix tip of that item goes to the front of the line, with the main-red fixes. If the same test is red on its rerun too, the group does not merge until the test is fixed or the bad change is found. A failure that does not reproduce alone blocks no other merge.
- New function `file_blocking(module, log, group_id, cause) -> ItemNumber` in `scripts/production/merge_checkpoint.py`:
  - Causes: `INTERMITTENT` (each name in a `GateResult.retried`, each intermittent event of Phase 1 rule 1, and each unexplained event of rule 6) and `MAIN_RED`, filed at once.
  - Title: "Test <module> fails intermittently"; "under load" only when the only failure was an internal retry in a run that the gate log shows under load; "Main fails <module>" for `MAIN_RED`.
  - Owner unit: the production that owns the module file; the merge showrunner when none.
  - Reuse an open item for the same module and cause: add the new log to it.
- Holds: `LineItem` (`land_queue.py:33`) gains `held_on: list[str]`. A row is released only when every item in the list is closed. A `MAIN_RED` hold adds the main-red item to every pending row of the group.
- Filing failure: if `the_list.py add` fails, the row gets `held_on` entry `filing-failed:<module>` and the merge unit gets a `send` line; the next claim files again before it can release the row. A failed hold write stops the group with every row pending.
- Front of the line: `land_queue.add` puts a row whose item is an open blocking item at the front, behind other such rows, ahead of all other rows.
- Nothing calls these functions yet except their tests; Phase 5 calls them.

**Files:**
- `scripts/production/merge_checkpoint.py` — `file_blocking`.
- `scripts/production/land_queue.py` — `held_on`, release rule, front placement.
- `scripts/production/test_merge_checkpoint_base_red.py` — `MAIN_RED` files one item; a second red on the same module reuses it; an unexplained event files an `INTERMITTENT` item.
- `scripts/production/test_land_queue.py` — a fix row goes to the front; a row held on two items stays held when one closes and is released when both close; a filing failure holds the row and the next claim files again.
- `docs/as-built/merge-gate-and-test-speed.md` — the blocking-item rule.

**Workers:** 2 writers + 1 tester; the line and the merge tool are separate files.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `impl2` — `scripts/production/land_queue.py`.
- `test` — opens as `test`; writes the cases in the two test modules.

**State:** new List items, land line holds and order.

**Constraints from prior phases:** Phase 3: `run_tree` gives a `GateResult` with `PASSED` or `FAILED(names)` or `NO_VERDICT(reason)` for each selected command, and its `retried` set.

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_base_red.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 5 — A red group bisects and publishes each green part  · status: done
**Depends on:** Phase 1, Phase 2, Phase 3, Phase 4; List 2607 (devtools: `change_review.add_change`) merged to main. Pin its merge commit here when it merges. Join main before any edit to the batch code.

#### Work Order

**Goal:** a red group bisects; each green part passes its full gate on its exact tip and completes the existing publication sequence, with one List entry per change, before the bisect continues; each failing change goes back with its own entry and red tests (R1 to R5).

**Spec:**
- Replace the one-drop rule (`drop_batch_row` :3836, `probe_batch_rows` :3112, `rebuild_batch_survivors` :3870, `BatchResumeRecord.dropped_commit` :2868) with the planner, the group record and `run_tree`. Remove the code that only served the single drop.
- Every batch run creates its group record at its start (step `CLAIMED`) when none exists. Phase 6 moves the creation into the claim.
- One rule for each gate result, green or red, in each path (the green batch path at `merge_checkpoint.py:3259` and :3265 included): file each name in `retried` through `file_blocking` and store each receipt in `failure_items` before the next action. A filing failure stops the group before any publication (hold `FILING_FAILED`, Phase 4 `filing-failed:` entry); every undecided row stays `PENDING`.
- Flow after a red group gate:
  1. Store the group `scope` in the group record. Read the retry evidence of the group gate (the run-to-end option of Phase 3). File each name in `retried` through `file_blocking` before the split. Give the group gate's `GateResult` to the planner; its entries go to the ledger.
  - Before each next action: file each entry of `Plan.file_now` (Phase 1 rule 1).
  - At the group end: run the `RECHECK` runs of Phase 1 rule 5, then file each `INTERMITTENT` or `UNEXPLAINED` event of `GroupResult.events`, store every receipt in `failure_items`, and only then write `DONE`.
  - A direct `--batch` submission runs the same red path.
  2. For each `Run` (the `MAIN` run first, before any part): record `GATING(subset)`. Call `run_tree` (Phase 3) on the run's `base_commit` with the group `scope`. File each name in `retried` first. A `MAIN` failure files each name as `MAIN_RED`. An `UNSETTLED` stop files each failure with a test verdict. Give the `GateResult`, or the `MergeConflict`, to the planner; a conflict files nothing.
  3. For each `Publish`: its tip is `Publish.commit`, the exact commit of the green run, built on the newest published tip. That run is its publication gate; no other gate runs. Keep every main-change check of `tested_main_push`: when main moved since the run, the part does not publish; the group takes the Phase 2 main transition (`main_moved`) before any further planner decision, and the `MAIN` run on the new main comes first. Publish:
     1. `ADDING_ENTRIES(tip)`: `tested_main_push` (List 2607) calls `add_change` for each record in `origin/main..tip`, so each change gets its own entry before main moves. A failed add stops the group; every undecided row stays pending.
     2. `PUSHING(tip)`, the existing `publish_checkpoint` route (:1729, with its push validation), `PUSHED(tip)`. Validation can make and import another commit (`validate_checkpoint_copy`, `merge_checkpoint.py:1812`; `push_validate` publishes it, :1928). If that commit has a different tree, the push stops before it reaches origin, and the part runs the full gate on that commit (a new `Run` of the same rows, whose `GateResult.commit` is the validated commit) before publication. If only the commit differs and the tree is equal, the gate result stays valid. The record keeps the commit that was in fact published as `published_tip`, and the planner gets that commit in `published`.
     3. `PROMOTING(tip)`, the existing promotion of `run_batch_attempt` (:3277–:3296), `PROMOTED(tip)`.
     4. `COMPLETING(tip)`, `finish_checkpoint` and the land result for each row of the part, carried ancestors included (each with its own List add of step 1 and its own receipt).
     5. Then `published(plan, publish, tip)` with the real published commit.
  4. Exclusion: before a row is `SENT_BACK` or `NEEDS_REBASE`, check that no published tip contains its commit (`batch_ancestor`, as `require_drop_absent` :3063 does). If one does, stop the group with that fact.
  5. `SENT_BACK`: record `RETURNING(row)`; store the sent-back entry (row, item, failures, log path, time) in the group record's `returns` list (devtools, List 2607: a sent-back change gets no delivery record and no new `DeliveryKind`); send `send <unit>:` with the same facts, and the unit writes its List status; land result `state` `returned`; remove the row from the line.
  6. `NEEDS_REBASE`: the same as `SENT_BACK`, with an entry text that states only its evidence: "passes on main; fails with <rows> now on main; rebase on main and send again" when its pinned-main tree passed, or "conflicts with <rows> now on main; rebase on main and send again" for a conflict. The row is not blamed.
  7. `HELD_WITH_ANCESTOR`: `send <unit>:` names the sent-back ancestor; the row stays in the line with `held_on` entry `ancestor:<commit>`, released when the row's commit changes.
  8. `MAIN_RED`, `HELD`, `UNSETTLED` or `SEARCH_LIMIT`: store the `Hold` (reason, items, release condition, and the search position for `SEARCH_LIMIT`) in the group record. Each undecided row gets `send <unit>:` "held, not blamed: <reason>" and stays in the line, claimed by the group. Land result `state` `held`. When the release condition holds, the merge unit resumes the group with the Phase 2 resume rule (fetch main, integrate it, new pinned main; the ledger keeps every entry).
- Resume: a resend of the same group, or the line's own retry, loads the group record and follows the Phase 2 resume rules. A `SEARCH_LIMIT` hold with unchanged main and base resumes through `resume_search` at its stored position (Phase 2), not the full resume rule.
- A `--bump` row is never in a group (batches refuse `--bump` at :4280; keep that).

**Files:**
- `scripts/production/merge_checkpoint.py` — the red path, publication of each part, returns, resume.
- `scripts/production/test_merge_checkpoint_batch.py` — a green run publishes at once with no second gate; B adds package q with a failing test and A changes package p (A's run does not select q; A merges); linus's proof: order A, D, B where B contains A, with separate List items: the part of B carries A, and A and B each get their own entry and receipt; a run that fails Y once and then passes on the same tree files an item for Y at once; main becomes red between the green gate of a part and its publication: the part does not publish, the `MAIN` run on the new main fails, the hold is `MAIN_RED` with its blocking-item receipt, and A stays `PENDING`; a part whose validation makes a formatting commit runs the full gate on that commit before publication, and the record keeps the published commit; a group that is green at its first gate with a memory-kill retry files the item before publication, and a filing failure there stops the publication with no push; a group of 3 with one red change gives 2 merged entries, 1 sent-back entry, and a failed entry add blocks the line; the first part is promoted to main before the second part starts; one bad row in 4; A fails X and B fails Y; a pair that fails only together (`NEEDS_REBASE`); A needs B across halves; ancestor A merges and descendant B returns; read the actual item entries for distinct items, two changes on one item, and a repeated completion.
- `scripts/production/test_merge_checkpoint_rerun.py` — interruption before and after the List adds, the push, the promotion, the completion records and the return notices, and between two parts; a push that succeeds with a failed promotion resumes to completion. Each resume keeps every published part, adds no duplicate entry, and loses no row. A foreign move of the merge branch makes the part run again.
- `scripts/production/test_merge_checkpoint_base_red.py` — the `MAIN` run comes before the first part; a red main holds every row and files the item before any part runs; a package already red on main is seen through the group scope and no change in it returns.
- `docs/as-built/merge-gate-and-test-speed.md` — Queued checkpoint batches: the bisect text replaces the drop text.

**Workers:** 1 writer + 1 tester; `merge_checkpoint.py` is one file.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** group record steps, List entries through `add_change`, land results, land line holds, Git refs of the private gate checkout, origin pushes, main promotion.

**Constraints from prior phases:** List 2607: `change_review.add_change(record)` writes one text entry per item, keyed by item and merge hash; `tested_main_push` calls it for every record in `origin/main..tip`, then pushes; a failed add stops the merge; resume calls it again; `undo_unpushed_merge` removes the entries it added. Phase 1: `merge_bisect` with `Run(purpose, base_commit, rows)`, `GateResult`, `Publish`, `next_action`, `observe`, `published`, `results`. Phase 2: `merge_group_record` with `Step`, `Evidence` and the resume rules. Phase 3: `run_tree` and the run-to-end option. Phase 4: `file_blocking`, `held_on`.

**Known limits (dwight, Dec 10):**
- The group holds the main push lock through promotion and the review updates. A slow Mac pull can delay other main pushes.
- A line row that cleanup leaves with only a branch revision shows "no commit" and is not in the position lookup.

**Acceptance gate:** `test_merge_checkpoint_batch.py`, `test_merge_checkpoint_rerun.py`, `test_merge_checkpoint_base_red.py`, `test_merge_bisect.py` and `test_merge_group_record.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 6 — Admission: approved rows join a group by an atomic claim  · status: done
**Depends on:** Phase 2, Phase 4, Phase 5

#### Work Order

**Goal:** when the line is free, the tool claims all approved waiting rows with the same destination, branch and policy as one group, in a stable order, and creates the group record in the same step; a bumped row never enters a group (proposal point 1).

**Spec:**
- Queue membership does not prove approval: `<ProducerCodeReview/>` (`commands/showrunner/produce.md:716`) lets review run while a row waits.
- `LineItem` (`land_queue.py:33`) gains `invocation: str` (the complete merge argument line), `destination: str` (production), `branch: str`, `policy: str` (the publication and gate policy name), `item: str`, `bump: bool`, `approval: Approval | None` (`by`, `commit`, `time`), `claimed_by: str` (a group id, empty when free).
- New command `land_queue.py approve --label <label> --commit <hash> --by <producer>`: stores the producer's `reviewed, go` on the row. It refuses a commit that differs from the row's commit.
- No row without a stored approval for its exact commit is ever claimed, old rows included. An old row without approval waits for `approve`.
- Replacement: a free row's `--replace` replaces the whole request (invocation, commit, item) and clears its approval. A claimed row's replace is refused with the group id; the sender adds a new row with a new approval after the group ends. There is no deferred replacement.
- Bump: a `bump` row is never claimed into a group. `take_bump()` gives the first approved bump row to the existing single-command route (`merge_checkpoint.py` without `--batch`). The merge unit calls `take_bump` before `claim_group`.
- Reconcile first: every queue operation (`approve`, replace, withdraw, `take_bump`, `claim_group`) first reads the group records under the queue lock. A record that is not `DONE` and lists a row without `claimed_by` sets `claimed_by` on that row again. A row is free only when no live group record lists it.
- `claim_group() -> Claim | None`, under the queue lock.
  1. Select the first free, approved, not held, not bump row, and every later row with the same `destination`, `branch` and `policy` that is free, approved for its commit, not held and not bump, in line order.
  2. Write the batch file, then create the group record (`merge_group_record.create`, step `CLAIMED`), then set `claimed_by` on each row, in that order.
  3. Recovery, under the same queue lock: a claimed row whose group record does not exist, or whose record is `DONE`, is released at the next claim. A record at `CLAIMED` with no running batch is run by the merge unit before a new claim.
- Withdraw: a free row is withdrawn at once. A claimed row's withdraw is refused with the group id.
- Release: the group end removes merged and returned rows and clears `claimed_by` on rows that stay held on items. Rows of a `SEARCH_LIMIT` hold keep `claimed_by`: no new group claims them. `land_queue.py resume-group <id>` (new command) asks the merge unit to resume that group before its next claim.
- `commands/unit/merge.md` (:64, :77) and `commands/showrunner/produce.md` (:615–:632): the producer stores the go with `approve`; the merge unit calls `take_bump`, then `claim_group`.

**Files:**
- `scripts/production/land_queue.py` — fields, `approve`, `take_bump`, `claim_group`, withdraw, replace, release, recovery, `resume-group`.
- `scripts/production/test_land_queue.py` — a bump row behind a compatible row is never in the group; bump through the single route; group of five; a different destination, branch or policy stays; an old row without approval stays; an approval for another commit is refused; replace clears the approval; a claimed row's replace and withdraw are refused; release; a crash after the batch file and before the record; a crash after the record and before `claimed_by`, then a replace or withdraw of that row is refused; a `SEARCH_LIMIT` row is never in a new group, and `resume-group` resumes its group; two claims at one time never share a row.
- `commands/unit/merge.md`, `commands/showrunner/produce.md` — the operator steps.
- `docs/as-built/merge-gate-and-test-speed.md` — the land line text.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/land_queue.py`, `commands/unit/merge.md`, `commands/showrunner/produce.md`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in `test_land_queue.py`.

**State:** the land line file, group batch files, group records.

**Constraints from prior phases:** Phase 2: `merge_group_record.create` and the `CLAIMED` step. Phase 4: `held_on` and the release rule. Phase 5: a batch file of any size bisects on red and resumes from its group record.

**Known limits (dwight, Dec 10):**
- The claim repeats the staff and git reads for each row under the queue lock.
- A Phase 5 row with no destination stays in the line after its group merges.
- An Escape before the feed reports a finished group leaves the final change list closed (Phase 9).
- `add --started ''` is accepted by the queue and refused by the runner before the bump claim opens. take-bump then repeats the refused command.

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_batch.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 7 — Every build and test job carries its List item  · status: done
**Depends on:** Phase 2

#### Work Order

**Goal:** each build and test job gets a List item at submission, before admission, and keeps it through storage, remote transfer and the Builds feed (R9).

**Spec:**
- `ItemRef` (frozen dataclass): `item: str` (`L2467` form) and `source` enum (`SUBMITTED`, `DELIVERY_RECORD`, `PHASE`, `STANDING`, `MISSING`).
- Submission: every build queue submit path takes `--item <LNNNN>`. Before admission, a submit with no `--item` resolves one in this order: the commit's delivery record (`merge_records.py:153`) for a merge job; the submitting unit's open phase item from its run record (`progress_history`); the standing item of the job kind (nightly, main repair, maintenance) from new config keys `item.standing.<kind>` in the build queue config. A submit that still has no item is refused with a message that names `--item`.
- New config keys (working names; listed in the tip for nate's go): `item.standing.nightly`, `item.standing.main_repair`, `item.standing.maintenance`.
- Callers that pass `--item`: `copies.py run`, `detached_runs.py start`, `verify.sh`, the gate and checkpoint gate steps, and the merge tool's test runs and gates (from the group member). The checkpoint parser gains `--list-item <LNNNN>` on each batch line and single command.
- Admission, storage and transfer: the admission request carries `item` (`admission_wire.py:191`); the admission record stores it (`admission_records.py:1495`, `:1651`); the client sends it (`admission_client.py:2238`); the remote transfer payload carries it; the feed reads it.
- `MISSING` is only for job records written before this phase and for read failures. The feed shows "no item" for them.
- Feed: `RunRow` (`memory_feed.py:346`) and `WaitRow` (:1644) gain `item: ItemRef` for local, remote, waiting and running jobs. Each build and test row shows its item number in its row text.

**Files:**
- `scripts/build_queue/memory_feed.py` — `ItemRef`, the row field.
- `scripts/build_queue/memory_live.html` — the item number in each row.
- `scripts/production/merge_checkpoint.py` — `--list-item` in the parser and in test run submissions.
- `scripts/copies/copies.py`, `scripts/agents/detached_runs.py` — `--item`, resolution, refusal.
- `scripts/build_queue/test_memory_feed.py` — the feed for each source and for an old record.
- `scripts/copies/test_copies.py` — a submit with `--item`, each resolution step, the refusal, storage, and the remote transfer.
- `scripts/build_queue/admission_wire.py`, `scripts/build_queue/admission_records.py`, `scripts/build_queue/admission_client.py` — `item` in the request, the record and the client.
- `scripts/direct/verify.sh` — passes `--item`.
- `scripts/build_queue/test_admission_records.py` — a submission through `admission_client` that does not pass through `copies.py` stores its item and the feed shows it.

**Workers:** 3 writers + 1 tester; the feed, the submit paths and the admission files are separate files.
- `impl` — `scripts/build_queue/memory_feed.py`, `scripts/build_queue/memory_live.html`.
- `impl2` — `scripts/production/merge_checkpoint.py`, `scripts/copies/copies.py`, `scripts/agents/detached_runs.py`, `scripts/direct/verify.sh`.
- `impl3` — `scripts/build_queue/admission_wire.py`, `scripts/build_queue/admission_records.py`, `scripts/build_queue/admission_client.py`.
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** job records gain `item`.

**Constraints from prior phases:** Phase 2: each member has an `item`; `subset_id` names each test run.

**Acceptance gate:** `test_memory_feed.py`, `test_copies.py` and `test_admission_records.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 8 — Merge group view on the Builds feed  · status: done
**Depends on:** Phase 6, Phase 7

#### Work Order

**Goal:** the Builds feed gives each merge row its group, its current subset and the outcome of each change, and the tooltip says that a bisect runs and on how many changes (R6).

**Spec:**
- Use a new field `merge_group`. Do not change `RunRow.group` (`memory_feed.py:1672`), which the page uses for memory grouping (`memory_live.html:2352`); keep its tests.
- JSON of `merge_group` (key absent when the row is not a merge group; never an empty array):
  `{"id": "g-…", "subset": "g-…/s3", "changes": 7, "active": 4, "merged": 2, "sent_back": 1, "pending": 4, "members": [{"item": "L2467", "title": "…", "commit": "…", "outcome": "pending"}]}`.
- Source: the group record (read only) and `land_runs.LandRecord` (:28), which gains `group_id`. Child build and test rows of a test run carry `subset` and their member item (Phase 7).
- The feed gives the tooltip data. The tooltip text on the page moves to Phase 9, because the Builds page stays as it is until nate approves the List 2626 mockups (dwight, Dec 9).
- Close the Phase 7 open minor: when all three standing keys are set, the admission service refuses a direct build request without an item. A hand-made path still records `MISSING` while a key is unset. Add a test for each case.

**Files:**
- `scripts/production/land_runs.py` — `group_id`.
- `scripts/build_queue/memory_feed.py` — `merge_group`.
- `scripts/build_queue/admission_service.py` — the refusal of a direct request without an item.
- `scripts/build_queue/test_memory_feed.py` — `merge_group` JSON for a waiting group, a running bisect, a finished group; a row without a group has no key; memory grouping unchanged.
- `scripts/build_queue/test_admission_records.py` — the refusal with all three keys set, and `MISSING` with a key unset.

**Workers:** 2 writers + 1 tester.
- `impl` — `scripts/build_queue/memory_feed.py`.
- `impl2` — `scripts/production/land_runs.py`, `scripts/build_queue/admission_service.py`.
- `test` — opens as `test`; writes the cases in the two test modules.

**State:** `land_results.jsonl` rows gain `group_id`.

**Constraints from prior phases:** Phase 2: group record counts, `group_id`, `subset_id`. Phase 6: claimed rows carry `claimed_by`. Phase 7: rows carry `item: ItemRef`.

**Acceptance gate:** `test_memory_feed.py`, `test_admission_records.py` and `test_land_runs.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 9 — Builds page group icon, group table and item overlay  · status: done
**Depends on:** Phase 8; nate's approval of the three List 2626 mockups. Owner: builds under List 2626, unless sdlc gives it to code-off.

#### Work Order

**Goal:** a merge row shows a group icon when waiting and when running; the icon opens a short table of its items; a click on a table row opens the standard item overlay; one Escape returns to the queue (R6, R7, R8, R10).

**Spec:**
- nate's words: "click on one to get the standard overlay of hte item that we escape out of back tot he queue".
- nate approved two List 2626 mockups on Dec 10 at 07:51 and 07:52 HKT:
  - ef230be97ae9: the ringed merge icon on the merge row (merge glyph and change count, amber ring) opens a dialog. Title "Merge group: N changes". During a bisect, an amber line "Bisect round R: this test has A of N changes.", one context line, then a table: Item (link), Description (short title), State ("In this test" in amber, "Waits for the next round" muted, or the saved outcome). An Esc chip in the top right corner.
  - ce8cd726152e: a table row opens the Studio item overlay. nate's words: "as long as it's the same shared code so all formatting and such are the same, i'm good to go". Split (sdlc, Dec 10): queue (builds) builds the item popup as one small shared host in page_frame (the Studio item-only mode in a full-window frame). This phase builds the icon and the change list; a click opens the item through queue's host. This phase builds no overlay and has no copy of its markup or CSS.
- Still blocked on nate (081be955b046): the item number on each Builds row and the Item column. Do not show the item on live rows before his answer.
- The step tooltip says "Merge group of N changes"; during a bisect "Bisecting A of N changes: M merged, R sent back" (moved from Phase 8).
- The table: one row per `merge_group.members` entry: item number, short title and outcome. During a bisect, the table header says "Bisecting A of N changes".
- A table row is an item link with `ItemLinkTarget.review_dialog` (`item_links.py:111`) and opens `LIST_ITEM_DIALOG` (`page_frame.py:1026`). Opening it closes the table.
- One Escape in the item overlay closes it and returns focus to the merge row's icon in the queue. Escape in the table also returns to the icon. A feed refresh keeps the open table or overlay and the focus.

**Files:**
- `scripts/build_queue/memory_live.html` — row item text, step tooltip, icon, table dialog, item link wiring.
- `scripts/build_queue/test_memory_hover.py` — the row item text and the tooltip text.
- `scripts/build_queue/test_memory_feed.py` — browser proof: open the icon, click a table row, one Escape returns focus to the icon in the queue; refresh with the table open.

**Workers:** 1 writer + 1 tester; one page file.
- `impl` — `scripts/build_queue/memory_live.html`.
- `test` — opens as `test`; writes the browser proof cases.

**State:** none.

**Constraints from prior phases:** Phase 7: rows carry `item`. Phase 8: rows carry `merge_group`; the feed gives the tooltip data.

**Acceptance gate:** `test_memory_feed.py` passes through the queued test command; a dark desktop proof picture matches the approved mockups.

### Phase 10 — One source for row items, rerun of a load red, row refusal after the claim  · status: in progress

Order: dwight, Dec 11 10:42 HKT, after morty's answer with nate's List 2607 words (Dec 9): "we need to make sure it's impossible for a merge to finish without adding its items". This phase replaces the four P1 points of the astra review of c0a9597d89 (/tmp/claude/astra/20261211T023455Z-1606659/review.md). It builds on the List 2607 scan stop tip of devtools (on 2997b6c1d9).

#### Work Order

**Goal:** the items of a queue row have one source: the items saved on the row at add. Every commit on main that has no record gets its change from the merge run scan, in the same run.

**Spec:**
1. One source. `land_queue add` resolves the items of the row once: `--item`, the `--list-item` of the invocation, the phase item, the trailers and the subjects, with the existing conflict check (`names L9, but --list-item is L6`). The row saves the result as `items`. A row that names no item is refused at add.
2. The claim, the group record and the row publication read only the saved row items. They run no lookup in commit subjects or trailers. `Member.commit_items`, `queued_commit_items`, `published_items` and the claim item resolution in merge order go away.
3. The record of a row writes one delivery record and one entry for each saved row item.
4. morty's condition. The merge run scan (the List 2607 commit lookup, which stays) adds the change of each commit on main that has no record. This includes a commit of another item that came in through this row. It runs in the same run, with no person. The List 2607 alert counts a miss there.
5. Rule D. A started group takes no changed row input. The refusal text does not offer `merge_records.py record` for a merged row, because the scan covers its commits: "Group N has started. Its rows keep the items saved at add, so it takes no changed List item or merge message for <rows>. Send the change again after the row returns. If the row merges first, the merge run scan adds the change of each of its commits."
6. A legacy row with no saved items gets them at its next claim from the same add-time resolution. A row that fails it is refused alone; the other rows continue.
7. Rerun of a load red. A group gate whose only red modules passed alone merges whole. Each such module goes to `file_blocking` at once, with its log and its owner. A module that fails again alone starts the bisect.
8. Rule B. A refusal that names one row after the claim releases that row alone, with a durable reason. The claim checks the closing scope before admission.

**Tests (each fails first):**
- Two items, shared ancestor, one row: the row names L1 and contains a commit of L3 with its own Change-Review line. After the run, L1 and L3 both show their change.
- A row with conflicting `--item` and trailers is refused at add, not at the claim.
- Claim and publication read the saved items when a commit subject names another item.
- Rule D refusal text names the scan and not the hand command.
- A legacy row that cannot resolve items is refused alone; the other rows merge.
- Rerun: a group with one load red module that passes alone merges whole and files a blocking item; a module that fails alone starts the bisect.
- Rule B: a refusal after the claim releases the named row alone with its reason.

**Files:** `scripts/production/land_queue.py`, `merge_checkpoint.py`, `merge_group_record.py`, `merge_records.py`, `checkpoint_gate.py`, their test modules, `docs/as-built/merge-gate-and-test-speed.md`.

**Repair round 1** (dwight, Dec 11 12:09 HKT; astra review of 462191a3ee, /tmp/claude/astra/20261211T040241Z-649346/review.md). Each fix has a test that fails first.
- P1-1: a `checkpoint(...)` commit replaces only the review lines of ancestors on its own items. A carried line goes on its own item's entry.
- P1-2: the scan reads the merges of its own run first, and also after its time limit.
- P1-3: the queue `--item` takes part in the add-time resolution and its conflict check.
- P1-4: an item-named phase refuses a delivered commit whose own trailer names another item.
- P1-5: a row with no Change-Review line, or a closing row outside its scope, returns alone. The group continues.
- P2-6: a direct batch claims its clear requested rows when one requested row fails its own check.
- P2-7: the claim fetches the commits of ready rows, not only of approved rows.

**Repair round 2** (dwight, Dec 11 13:08 HKT; astra review of a0341a86bc, /tmp/claude/astra/20261211T050322Z-2495017/review.md). Each fix has a test that fails first.
- P1-1: a review list that was not written fails the publisher exit status, so the merge run cannot finish.
- P1-2: a carried item with only a `Change-Review: none` line gets a text entry.
- P1-3: an item cell names a carried item too. A checkpoint line with the same change title replaces the ancestor line.
- P1-4: the conflict check reads the message of a delivered merge commit from Git.
- P1-5: a row with review lines on a merge commit returns alone. The group continues.
- P2-6: the gate jobs use the saved queue item of the row.

**Repair round 3** (dwight, Dec 11 14:34 HKT; astra review of 2f148ab87d, /tmp/claude/astra/20261211T062744Z-625513/review.md). Two rules replace case repairs. Each case has a test that fails first.
- Rule 1, one completion check: each (commit, item) pair of a merge gets an entry in the same run. Trailers, item cells and saved row items name the items. A pair with no ready entry gets a text entry, whatever the subject, visibility or readiness of its line. A fetch, item link or write failure fails the publisher exit status. This closes P1-1 to P1-4.
- Rule 2, one refusal class: a held stop for one group row refuses that row. A failed stop, or a held stop of the merge checkout or record store, holds the group. The row handler covers `ancestry()`. This closes P1-5.

# Automatic merge groups with bisect (List 2467)

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** The merge line takes all approved waiting changes as one group, bisects a red group, merges every green part, and returns only the failing changes.

> **As-built disposition: amend** — docs/as-built/merge-gate-and-test-speed.md (Queued checkpoint batches), docs/as-built/showrunner-automation.md (single merge and promotion), docs/as-built/review-links.md (List publication), docs/as-built/build-memory-admission.md (Builds rows).

Source: /home/natepiano/rust/hanadocs/dwight/review-ready/merge-batch-bisect-proposal.md, requirements 1 to 12 of nate (Dec 9). Each phase names the requirements it carries as R1 to R12. R1 (each change updates its own List item before main moves) is List 2607 work of devtools; Phase 5 uses its `add_change` and adds no second writer. The first astra review (/tmp/claude/astra/20261209T113428Z-3219998/review.md) points 1 to 8 and the second astra review (/tmp/claude/astra/20261209T115626Z-3913937/review.md) points 1 to 10, and the third astra review (/tmp/claude/astra/20261209T120421Z-4187100/review.md) points 1 to 11, the fourth astra review (/tmp/claude/astra/20261209T121729Z-536728/review.md) points 1 to 9, the fifth astra review (/tmp/claude/astra/20261209T122942Z-996444/review.md) points 1 to 7, the sixth astra review (/tmp/claude/astra/20261209T124008Z-1459822/review.md) points 1 to 3, the seventh astra review (/tmp/claude/astra/20261209T124931Z-1768264/review.md) points 1 to 3, the eighth astra review (/tmp/claude/astra/20261209T130301Z-2328483/review.md) points 1 to 4, the ninth astra review (/tmp/claude/astra/20261209T131206Z-2667596/review.md) points 1 and 2, the tenth astra review (/tmp/claude/astra/20261209T131752Z-2935501/review.md) points 1 to 3, the eleventh astra review (/tmp/claude/astra/20261209T132454Z-3245786/review.md) points 1 to 3, the twelfth astra review (/tmp/claude/astra/20261209T133622Z-3600051/review.md) points 1 to 3, the thirteenth astra review (/tmp/claude/astra/20261209T134429Z-3804161/review.md) points 1 to 3, the fourteenth astra review (/tmp/claude/astra/20261209T135248Z-4078051/review.md) points 1 and 2, the fifteenth astra review (/tmp/claude/astra/20261209T140015Z-162957/review.md) points 1 and 2, the sixteenth astra review (/tmp/claude/astra/20261209T140817Z-411405/review.md) points 1 and 2, the seventeenth astra review (/tmp/claude/astra/20261209T141354Z-580038/review.md) points 1 to 3, and the eighteenth astra review (/tmp/claude/astra/20261209T142118Z-786528/review.md) points 1 and 2, are answered in Phases 1 to 9.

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
  - Publish only an exact tip that passed the full merge gate, under the main push lock (`tested_main_push`). Narrow probe evidence never authorizes a publication. Reused full-command evidence authorizes it only with a valid full pass of each required command on the exact publication tree.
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

Cost of a red group of n changes (n ≥ 2) with k bad changes, assuming each bad change fails alone and no probe is held: at most `2 k ceil(log2 n)` bisect probe rounds; one rerun for each red round; for independent changes, two confirmation probes for each red candidate (dependency cases: Phase 1 bound); at most `k ceil(log2 n) + 1` full merge gates (about 17 minutes each). A probe round runs the red modules or the failed command only (minutes). A group of one change needs no bisect: its red gate goes to confirmation at once.

## Phases

### Phase 1 — Bisect planner  · status: todo
**Depends on:** none

#### Work Order

**Goal:** a pure, typed planner decides the next probe of a red group and the final outcome of each change, with no Git or test work of its own (R2, R3, R4).

**Spec:**
- New module `scripts/production/merge_bisect.py`. No I/O. The caller runs each probe and gives back its observation.
- Rows: each group row is one change. Rows are never combined. Input: the rows in queue order and `contains: dict[str, frozenset[str]]` (for each row, the other group rows its commit contains; the caller reads Git ancestry). The planner sorts the rows stably so each ancestor comes before its descendants. A probe tip of a row brings its ancestors with it. The group record stores `contains`.
- Types (frozen dataclasses and enums):
  - `Purpose` enum: `BISECT` (a part of a red set on the current base), `CONFIRM_MAIN` (one candidate alone on the pinned main commit of the group), `CONFIRM_TIP` (one candidate on the newest published tip), `SUBSET` (a subset of two or more open candidates, on the newest published tip), `RECHECK` (the same rows on the same base as an earlier failure event, at the group end; it is one more observation of the same tree).
  - `Probe`: `purpose: Purpose`, `base_commit: str` (the exact commit the probe tip is built on: the pinned main commit for `CONFIRM_MAIN`, the newest published tip for `BISECT`, `CONFIRM_TIP` and `SUBSET`), `rows: tuple[str, ...]` (row keys, in order), `checks: tuple[Check, ...]`. `Check`: `command: CommandId` (the required command it comes from), `mode` (`NARROW`: only the red modules of a `gate.py` command; `FULL`: the full configured command, run to its end), and `names: frozenset[str]` (the failure names this check probes). Each failure name stays linked to the command that produced it. After rule 7, every probe of those names (`CONFIRM_TIP`, `CONFIRM_MAIN`, `SUBSET`) carries a `FULL` check; a `NARROW` check is never used for a name whose evidence came from the full gate.
  - `Observation` enum: `PASSED` (the probe passed; this is not a merge), `RED` (a stable nonempty subset of the check names failed in both tries; Phase 3), `MAIN_RED`, `BASE_RED` (the published tip alone failed), `HELD` (no test verdict).
  - `Publication`: `PUBLISHED(tip)` (full gate, List adds, publication, promotion and completion all done; `tip` is the real published commit, which becomes the base), or `GATE_RED(failures)`.
  - Evidence by tree: every observation carries `tree` (the Git tree hash of the built commit, `git rev-parse <commit>^{tree}`) and `command`. `TreeObservation`: `tree`, `command`, `gate_id` (the unique `subset_id`), `kind` (`GROUP_GATE`, `PART_GATE`, `PROBE`, `RECHECK`), `rows`, `base`, `attempt`, `mode` (`NARROW` or `FULL`), `names` (the names that the observation checked), and `result` (`PASSED`, or `FAILED(names)`). The planner keeps `ledger: tuple[TreeObservation, ...]` with every pass and every failed attempt of every gate and probe, whatever the observation. `observe` and `published` take the observations and add them to the ledger first. A failure event is one failure name of one `FAILED` entry: a try that fails X and Y makes two events. The full gate of a group or part is a command in the same ledger (`kind` `GROUP_GATE` or `PART_GATE`, `command` the full merge command).
  - Rules, one principle: the thing tested is the tree with its command.
    1. Intermittent: one tree and command with both a pass and a failure of that name. The failure is no evidence against any row. Its blocking item is filed at once, when the ledger first shows the pass and the failure on one tree, not at the group end (`Plan.file_now` lists it; the caller files it before the next action).
    1a. Green by full coverage: each publication tree has its own required commands. For each `PublishPart`, the caller selects them with the normal gate selector (`checkpoint_gate.py:138` and `:163`: package tests and example tests from the changed paths and manifests of that tree, and the configured merge commands) and gives them to the planner with `required(plan, part, commands) -> Plan`. The ledger stores the selection with the tree. A new base makes a new tree, so the selection is made again. A part publishes only when the ledger has a valid `FULL` pass of each command selected for the exact tree that the `PublishPart` builds (same rows, same base). Narrow probe evidence never counts. The part gate runs only the required commands that have no valid pass on that tree; when all have one, no further gate runs. Bound: per tree and command, at most two full failures and one full pass; with a pass of every command it publishes, and with two failures and no pass rule 7 applies. The singleton loop (group gate fails X, `FULL` confirmation passes, publication gate fails X, and again) cannot happen: the first full coverage of the publication tree publishes.
    2. Stable: a tree, command and name that failed at least two times and never passed.
    3. Return: a row is returned only on a stable tree of that row, while the tree of its base passed the same command. The returned row carries the names of that stable evidence.
    4. Explained: a failure event whose tree never passed for its command and name, and contains a returned row (also through `contains`) whose stable evidence has the same command and name; or whose tree is stable and whose rows all ended `MERGED` (the tree lacked a row that the merged tree has). No item.
    5. At the group end, each failure event (each name) that is not intermittent, stable or explained gets one `RECHECK` (same rows, same base, so the same tree; the caller checks the tree hash). The new observation goes to the ledger, and rules 1 to 4 decide again. A `RECHECK` that is `HELD`, or a tree hash that differs, leaves the event unexplained.
    6. Every other failure event is unexplained and needs a blocking-item receipt before `DONE`.
    7. Full gate stop: a `PART_GATE` tree that failed the full gate two times with the same names and never passed is stable for those names. The planner never gates that tree again; this stops only a further identical gate. The rows stay candidates. Confirmation and the subset search (step 6) treat them as each other candidate, with the full gate as the command for those names; a confirmation probe whose tree is that stable tree is not run again, and its stable result counts. A return comes only after that search (rule 3). When the search ends with no return and no merge, each name gets its receipt and the rows are `PENDING` with no blame (hold reason `GATE_STABLE`). Example: a singleton passes its narrow probe, fails its full gate on X, passes the probe again, and fails the full gate on X again: no third gate runs. Example: order C, A, D, B; A needs B for full gate name Y; A's full gate fails Y two times; the subset search gates A+B, which passes, and A merges.
    8. Base failure: a test failure of the base alone (pinned main or a published tip) is a test verdict. Each of its names needs a blocking-item receipt at once; the group then holds. `HELD` with no item is only for a run with no test verdict (Phase 3 rule 7). Events of rows that are still `PENDING` wait for the group to resume.
  - `Outcome` enum: `MERGED`, `SENT_BACK`, `NEEDS_REBASE`, `HELD_WITH_ANCESTOR`, `PENDING`.
  - `RowResult`: `row`, `outcome`, `failures`, `with_rows: tuple[str, ...]` (for `NEEDS_REBASE`: the merged rows it fails with; for `HELD_WITH_ANCESTOR`: the sent-back ancestor).
  - `EventResult`: `event: TreeObservation`, `name` (the one failure name of this event), `state` (`INTERMITTENT`, `EXPLAINED`, `UNEXPLAINED`). Receipt key: `gate_id`, `tree`, `command`, `name`.
  - `GroupResult`: `rows: tuple[RowResult, ...]`, `events: tuple[EventResult, ...]` (every recorded event), `unresolved: tuple[str, ...]` (rows left `PENDING` by the search limit, with the fact "interaction not resolved inside the probe limit").
  - `Plan`: an immutable state. `next_action(plan) -> Probe | PublishPart | None`, `observe(plan, probe, observation, failures) -> Plan`, `published(plan, part, publication, failures) -> Plan`, `results(plan) -> GroupResult`. `PublishPart` names the rows to gate and publish on the current base. Its rows always include every open row that its rows contain (`contains`): a carried ancestor is gated, published and completed with the part, with its own List add and receipt, is `MERGED`, and leaves every pending probe.
  - `CommandId` (frozen dataclass): `cwd: str` (the working directory relative to the repository root) and `args: tuple[str, ...]`. It is the one command identity in `required`, `Check.command`, the ledger, the probes and the stored state. The runner resolves `cwd` inside each probe checkout. Two workspaces that both select `verify.sh test foo` are two commands.
  - `required(plan, part, commands: tuple[CommandId, ...]) -> Plan` (rule 1a): the selection of one publication tree. The ledger stores it with the tree, and the group record stores the ledger.
  - Input `subset_probe_limit: int`, from the new config key `merge_groups.subset_probe_limit` (working name; listed in the tip for nate's go; default 30).
- Algorithm. nate's words: "if we split it into two and one half goes green then that half finishes - and then we keep bisecting the other half - we always keep for merge what passes and send back what doesn't".
  1. The first state holds the whole group as one red set with the failures of the group gate.
  2. A red set of two or more rows splits in order into a first half (the larger half when odd) and a second half. Probe the first half (`BISECT`) on the newest published tip.
  3. `PASSED`: the next action is `PublishPart` for that half. `PUBLISHED`: the rows are `MERGED` and the base moves to the new tip. Only then probe the second half on the new base. `GATE_RED`: the half becomes a red set with the new failures (step 2 again).
  4. `RED` on two or more rows: split again (step 2).
  5. `RED` on one row: the row is a red candidate. It is not decided yet.
  6. Confirmation, when no red set remains, runs to a fixpoint:
     1. Probe each open candidate with `CONFIRM_TIP` on the newest published tip.
     2. Publish each candidate that passes, one at a time, in order. After each publication, go back to step 1 for the candidates still open (A needs B, B needs C: C, then B, then A can merge).
     3. When a full round publishes nothing and two or more candidates are open, search subsets with `SUBSET` probes: the complete set of open candidates (size m) first, then all subsets of size m−1, m−2, down to 2, each size in queue order. No candidate returns because of failures of proper subsets alone; the complete set is always probed again first. Example: A and B pass only together; the `SUBSET` probe A+B passes and both merge. The first subset that passes publishes as one `PublishPart`, and the loop goes back to step 1. Example: order A, D, B, E; A and B pass only together; D and E are bad. All sets of size 3 fail, A+B of size 2 passes, A and B publish; D and E stay.
     4. The search limit counts `SUBSET` probes for the whole group. When the search reaches `subset_probe_limit` before it ends, the planner stops with `SEARCH_LIMIT`: every open candidate is `PENDING` in `unresolved`, with the fact and no blame, and `Plan.search` stores the search position (the open candidates, the subset size, the next subset index and the probes used). `resume_search(plan, base_commit, main_commit) -> Plan` gives a new limit: with the same base and main it continues at the stored position; with a new base or main it starts the confirmation of the same candidates again on the new base (step 6.1). It never runs the whole group gate again. Worst case without the limit: 2^m − m − 1 probes for one search; with the limit: at most `subset_probe_limit` for the group.
     5. When the search ends with no subset that passes, no two open candidates pass together, so each one is decided alone: probe each with `CONFIRM_MAIN`.
        - Its tree on pinned main is stable and pinned main passed the same command: `SENT_BACK`. Its own failure decides it; queue order never does.
        - Its tree on pinned main passed, and its tree on the newest published tip is stable while that tip passed: `NEEDS_REBASE` with `with_rows`. It is not blamed.
        - Any other evidence (an intermittent tree, or the same tree for both probes because the base is pinned main): no return. The intermittent failures get items (rule 1), and the row goes to its own `PublishPart` with its full gate.
     6. No candidate is decided before step 5.
  7. A row whose commit contains a `SENT_BACK` row is `HELD_WITH_ANCESTOR` and is never probed again in this group.
  8. `MAIN_RED`, `BASE_RED`, `HELD`, `GATE_STABLE` or `SEARCH_LIMIT`: stop. Every row not yet decided is `PENDING`; held is open work, not a verdict. `MERGED` rows stay merged. No row is blamed.
  9. Failures: the caller files a blocking item for each `INTERMITTENT` or `UNEXPLAINED` event of `GroupResult.events` (Phase 5). Retry evidence (`ProbeResult.intermittent`, part gate retries) is filed when it is seen and does not wait for the group end.
- The planner never probes the whole group again: the group gate is the first red result.
- Bound for dependency cases: with c candidates, confirmation needs at most c(c+1)/2 `CONFIRM_TIP` probes (each publication starts a new round), c `CONFIRM_MAIN` probes and `subset_probe_limit` `SUBSET` probes. The group end adds one `RECHECK` for each failure event whose member rows all ended `MERGED`.
- Bound: with the assumptions of the delivery sequence and independent changes, a test checks at most `2 k ceil(log2 n)` `BISECT` probes for n = 2 … 32, k = 1 … 3, and at most two confirmation probes for each candidate plus at most `subset_probe_limit` `SUBSET` probes for the group. Reruns are Phase 3's and are not counted here.

**Files:**
- `scripts/production/merge_bisect.py` — the planner.
- `scripts/production/test_merge_bisect.py` — a group gate that fails X and Y where only X is stable against returned A (Y is not explained by A; it gets its `RECHECK` or its receipt); A published, then the base A fails X (`BASE_RED`, an item at once); a singleton whose probe passes and whose full gate fails X two times (rule 7 stops it; no third gate); A changes package p and B adds package q and breaks a test in p (the selection for A's tree has no q tests; A merges; B is decided); after a publication moves the base, the selection is made again for the new tree; commands C1 and C2 with rows A and B, where C1 fails from B and C2 passes only with B (the `FULL` C1 probe of A passes; A does not publish until C2 also passes on A's publication tree; the part gate runs C2 only); a singleton with a custom command (always `FULL`) whose group gate fails X and whose `FULL` confirmation passes on the publication tree (X is filed at once; the part publishes on that pass with no further gate; no loop); order C, A, D, B where A needs B for full gate Y and A's full gate fails Y two times (A is not returned; A+B passes the subset search and both merge); a singleton A on a base equal to pinned main fails `CONFIRM_TIP` twice and passes `CONFIRM_MAIN` on the same tree (intermittent, item, A goes to its full gate, no return); `RECHECK(A+B)` fails twice but the part gate passed on the same tree (intermittent, item); A stable red and returned, B contains A and is held (the B event is explained by rule 4, no item); order A, D, B where A and B pass only together and D is bad (A and B `MERGED` through `SUBSET`, only D decided); order A, D, B, E where A and B pass only together and D and E are bad (A and B `MERGED`, D and E decided); the search limit reached leaves the open rows in `unresolved` with no blame, and `resume_search` continues at the stored position with no lost row and no group gate; rows D, A, B, C where D fails X and the B+C part gate fails X once (the B+C event is `INTERMITTENT` when its same-tree `RECHECK` passes); A needs B, the A+B gate fails X once, A alone fails X twice, then A and B merge (the A+B gate event is `INTERMITTENT` when its same-tree `RECHECK` passes; the `RECHECK` of A alone fails X again, so the A probe events are explained, and the failed attempts of that `RECHECK` enter the ledger; B merges first and then A alone fails X on the new base, A later merges (the `RECHECK` decides it); order A, D, B where B contains A and changes only documentation and A alone fails X twice (the tree of A is stable and A merges with B, so rule 4 explains the A events and no `RECHECK` runs; a load failure that repeats two times on one tree is treated as stable); two candidates A and B that pass only together (the complete-set `SUBSET` probe merges both; nothing returns); A fails only X, then only Y, with main passing (both attempt events are recorded, `HELD`, and X and Y are intermittent); two gates of the same rows on different bases give two events; order A, D, B where B contains A and fixes it and D is bad (the part of B carries A, both `MERGED`, A never probed again); a part gate `GATE_RED` failure whose rows all merge gets a `RECHECK` (a pass: `INTERMITTENT`; two failures with no pass: `EXPLAINED`); a group gate failure whose rows all merge gets the same `RECHECK` rule, also when a second failure is explained by a sent-back row; a JSON round trip of the ledger with a `NARROW` and a `FULL` pass on one tree keeps `mode` and `names`; a singleton group; A needs B and B needs C across parts (all three merge); `PUBLISHED(tip)` moves the base to that tip; one bad row in 2, 7 and 32; two and three independent bad rows that fail different modules; all bad; a pair that fails only together (`NEEDS_REBASE`, no `SENT_BACK`); A needs B across halves (A publishes after B); ancestor A passes and descendant B fails (A `MERGED`, only B `SENT_BACK`); a descendant of a sent-back row is `HELD_WITH_ANCESTOR`; a half that passes its probe and gets `GATE_RED`; the first half is `PUBLISHED` before the second half stops on `HELD`; `MAIN_RED` and `HELD` leave the rest `PENDING`; each probe's `base_commit` and `purpose`; the bound.

**Workers:** 1 writer + 1 tester; the module and its test are separate files.
- `impl` — `scripts/production/merge_bisect.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_bisect.py` from this Spec with a fake observation table.

**State:** none.

**Constraints from prior phases:** none.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_bisect` passes; `basedpyright` reports 0/0/0 on both files.

### Phase 2 — Durable group record  · status: todo
**Depends on:** none

#### Work Order

**Goal:** one durable record per group, created when the group is claimed, holds its members, the planner state, each tested and published tip, each List entry, and the step in progress, so a crash at any boundary resumes with no lost or repeated work.

**Spec:**
- New module `scripts/production/merge_group_record.py`. One JSON file per group under `<GATE_STATE_DIR>/groups/<group id>.json`, written with `write_text_atomic` under a per-group `file_lock`.
- `group_id`: `g-<UTC yyyymmddTHHMMSS>-<first 8 hex of the first row commit>`. It is stable for the life of the group. `subset_id`: `<group id>/s<n>`, one for each probe and gate.
- Typed content (dataclasses, enums; no `Any`):
  - `Member`: `row` (unit, phase, commit), the complete batch invocation line, `item` (List item, `L2467` form), `title` (List short title), `approved_by`, `approved_commit`, `outcome` (the Phase 1 `Outcome`), `published_tip`, `failures`, `log`, and each List entry receipt.
  - Pinned inputs: the merge branch, the destination production, the gate policy, the pinned main commit, the start tip.
  - `Evidence`: each probe and gate result with its `subset_id`, exact tip, `base_commit` and purpose. Evidence is valid only while the merge branch tip equals its base, or equals a tip that this group published on top of its base. Any other move of the branch invalidates it, and the part is probed or gated again.
  - The planner state of Phase 1 as plain data (`Plan` to and from JSON).
  - `Step` enum, written before the action it names: `CLAIMED`, `GATING(subset)`, `PROBING(subset)`, `ADDING_ENTRIES(tip)`, `PUSHING(tip)`, `PUSHED(tip)`, `PROMOTING(tip)`, `PROMOTED(tip)`, `COMPLETING(tip)`, `RETURNING(row)`, `DONE`.
  - `Hold`: `reason` (`MAIN_RED`, `BASE_RED`, `GATE_STABLE`, `HELD_PROBE`, `ENTRY_FAILED`, `FOREIGN_MOVE`, `SEARCH_LIMIT`), the blocking items, and the release condition (all items closed, or the operator resend; for `SEARCH_LIMIT`: the operator command `land_queue.py resume-group <id>`). A `SEARCH_LIMIT` hold also stores `Plan.search`. Its resume calls `resume_search`, not the full resume rule below, when main and the base are unchanged. Resume after a hold: fetch `origin/main`, integrate it into the merge branch through `merge_main` (`merge_checkpoint.py:1530`), replace the pinned main commit with the fetched main, and set the base to the new merge branch tip. All probe evidence is invalid. `MERGED` rows stay merged; the planner starts again from the undecided rows.
  - `ledger` (Phase 1) and `failure_items`: for each intermittent or unexplained event and each filed retry record, the receipt of its blocking item, keyed by `gate_id`, `tree`, `command` and `name`. The record cannot reach `DONE` while one is missing.
  - `contains`: the ancestry input of Phase 1.
  - `returns`: the sent-back entries of Phase 5.
  - Counts: `changes` (all rows), `active` (rows in the current red set), `merged`, `sent_back`, `pending`. Rows are changes; there are no other units.
- Functions: `create(members, pinned) -> GroupRecord` (step `CLAIMED`), `load(group_id)`, `begin(step)`, `set_outcome(row, …)`, `close()`. `close` moves the file to `groups/done/` and keeps the newest 300 done files.
- Resume rules (used by Phase 5):
  - `CLAIMED` → start the group gate.
  - `GATING` or `PROBING` → run it again if its evidence is missing or invalid.
  - `ADDING_ENTRIES` → call `add_change` again (List 2607 keys entries by item and merge hash).
  - `PUSHING` → read `origin/<merge branch>`: if it holds the tip, go to `PUSHED`; else call `change_review.remove_changes(merge, production)` (List 2607) for the entries of that tip, then gate again.
  - `PUSHED` or `PROMOTING` → run the promotion again (existing promotion marker rule).
  - `PROMOTED` or `COMPLETING` → finish the completion of each row that has no completion record.
  - `RETURNING` → send the return notice and entry of each row that has no receipt.

**Files:**
- `scripts/production/merge_group_record.py` — the record.
- `scripts/production/test_merge_group_record.py` — create, each step, round trip of the plan state, a killed writer leaves the old or the new file, never a part; the resume rule of each `Step`; evidence invalid after a foreign branch move; done-file trim; a group gate that fails X and Y where X is explained: after a JSON round trip the results name X and Y apart, and only Y needs a receipt.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_group_record.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_group_record.py`.

**State:** group record files under `<GATE_STATE_DIR>/groups/`.

**Constraints from prior phases:** none. Phase 1 runs at the same time; Phase 1 provides `Plan` `to_json` and `from_json`. If Phase 1 is not done, define the pair here and Phase 1 uses it.

**Acceptance gate:** `scripts/lib/py -m unittest scripts.production.test_merge_group_record` passes; `basedpyright` reports 0/0/0.

### Phase 3 — Probe and gate runner with comparable evidence  · status: todo
**Depends on:** none

#### Work Order

**Goal:** each probe and each part gate gives one honest observation: main runs in the same round, a red reruns once, every gate command runs to its end with its retry evidence kept, every merge command (gate.py, Rust and custom) can be probed, and setup failures hold (R5, R12).

**Spec:**
- New function `probe_round(red: BatchRed, probe: merge_bisect.Probe, tip: str) -> ProbeResult` in `scripts/production/merge_checkpoint.py`, built on `run_batch_probes` (:3070). Keep the existing main probe before a drop (:3151) as the model.
- One round runs two probes at one time on the same placement: the probe's base alone (at `base_commit`) and the probe tip. A red base on the pinned main commit is `MAIN_RED`; a red base on a published tip is `BASE_RED` with its failure names. Both file an item for each name at once (Phase 4).
- `ProbeResult.trees`: the Git tree hash and command of the base and of the tip for each try, with each pass and each failure, for the Phase 1 ledger.
- `ProbeResult`: `observation` (`PASSED`, `RED`, `MAIN_RED`, `BASE_RED`, `HELD`), `failures`, and `intermittent: frozenset[str]`, stored apart from the observation. Every observation can carry intermittent failures.
- Retry evidence: read `checkpoint_gate.gate_rerun_red` (used at :3132) and `GATE_GREEN_ALONE` on every output of every try, whatever its exit. `checkpoint_gate.red_names` (:353) drops a module that passed on its retry, so read the retry evidence before `red_names`. Each module that passed after a retry goes to `intermittent`. An exit 0 after an internal retry is never a plain pass.
- Execution: `probe_round` runs each `Check` of the probe: `NARROW` through the red-module selection, `FULL` through the full configured command (run to its end, as the part gate). It never changes the mode of a check.
- Failure match: `F` is the union of the `names` of the probe's checks; each name is matched only in the output of its own check. A try fails "on S" when S is the nonempty subset of F that failed (`checkpoint_gate.batch_probe_reproduced` reads each module or command).
- Observation rules:
  1. Tip passes with no retry, main passes → `PASSED`.
  2. The base alone red in the round (also after an internal retry): on the pinned main commit → `MAIN_RED`; on a published tip → `BASE_RED`. Both carry the failure names, and the caller files an item for each name at once.
  3. Tip fails on S, main passes → run the tip once more, with main again in the same round.
  4. Fails on S again (the same S), main passes both times → `RED` on S.
  5. Fails on a different nonempty set the second time, or exit 1 with no failure in F → `HELD` (evidence does not match; no blame). Each name in only one of the two sets goes to `intermittent`.
  - `ProbeResult.attempts`: the failures of each try, for every observation. The caller gives them to the planner with the observation.
  6. Fails, then passes → `PASSED`; the failed modules go to `intermittent`. The change is not blamed.
  - The caller files a blocking item (Phase 4) for each entry of `intermittent` before it gives the observation to the planner, for every observation.
  7. Any placement, copy or setup stop, an unavailable runner, or no result line → `HELD`.
- Runner support:
  - Red-module selection for the `gate.py` forms that `checkpoint_gate.batch_module_command` (:386) accepts.
  - Every other merge command (Rust `verify.sh`, `cargo-berth`, a custom command): a full-command probe. Build the probe tip in a probe checkout, then run the configured command there through `checkpoint_gate.run_test_command` (:309), the route the merge gate uses for that command today (not `copies.py gate-step`, which refuses non-gate commands at `copies.py:4467`). Failure names: the failed nextest tests (`checkpoint_gate.failed_tests`, :337) when the output has them, else the command itself. The same observation rules apply.
  - A singleton group and a direct `--batch` submission use the same probe route and rules.
  - Several failed `gate.py` steps: probe each one (all of `red.red`, not only `red.red[0]`).
- Part gate: new option on the checkpoint gate runner (`checkpoint_gate.py:596`–`601`) for group part gates only: run each given required command (all of them by default, or the subset that Phase 1 rule 1a names) to its end, report a pass or the failures of each command, keep the retry evidence of each step, and return all red steps and all retried steps. `run_batch_tests` (:3012, retries off at :3031) passes this option for a part gate. A part gate that fails on failures outside the part's probe set goes back to the planner as `GATE_RED` with those failures; the planner probes them with the same rules before any `RED`.
- Each probe and gate writes its command, tip, base and exit to the group log, as today.

**Files:**
- `scripts/production/merge_checkpoint.py` — `probe_round`, `ProbeResult`, the part gate call; no change to the live red path yet.
- `scripts/production/checkpoint_gate.py` — the full-command probe; the run-to-end option with retry evidence.
- `scripts/production/test_merge_checkpoint_probe.py` — new: each observation rule; the same arguments in two workspaces (as `test_checkpoint_gate.py:518`) pass in one and fail in the other, and give two `CommandId` entries; `cwd` resolves inside the probe checkout; with commands C1 and C2, a part gate after a `FULL` C1 pass runs C2 only, and a C2 failure is `GATE_RED`; a probe runs the command and mode of each `Check` (a `NARROW` confirmation passes and the `FULL` confirmation of the same row fails; the runner reports the `FULL` failure); the real command line of `CONFIRM_MAIN` and `SUBSET` probes with `FULL` and `NARROW` checks; the rerun runs main again; exit 0 with `gate_rerun_red` is `INTERMITTENT`; a different set in the second try is `HELD` with both attempts in `attempts` and the names of only one set in `intermittent`; a group where A fails command X and B fails command Y isolates both; a `RED` try that also has a module passed after retry reports both; `MAIN_RED` and `HELD` carry `intermittent`; a Rust `verify.sh` command and a custom command each probe through the real launcher in a fixture repo, a singleton batch included; a placement stop is `HELD`; a part gate with a retried step in the middle runs the later steps and reports both.

**Workers:** 1 writer + 1 tester.
- `impl` — `scripts/production/merge_checkpoint.py`, `scripts/production/checkpoint_gate.py`.
- `test` — opens as `test`; writes `scripts/production/test_merge_checkpoint_probe.py` with the private fixture of `merge_checkpoint_test_support.py`.

**State:** probe and gate logs only.

**Constraints from prior phases:** none (Phase 1 types: use `merge_bisect.Probe` and `Purpose`; if Phase 1 is not done, import them when it lands).

**Acceptance gate:** `test_merge_checkpoint_probe.py` and `test_merge_checkpoint_base_red.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 4 — Blocking items and holds  · status: todo
**Depends on:** Phase 3

#### Work Order

**Goal:** each intermittent failure and each main red files a blocking List item at once, a row can be held on several items, and the fix of such an item goes to the front of the line (R5, R12, linus's line rule).

**Spec:**
- nate's words: "we should treat every test that fails under load as a blocking bug - it has to be fixed, no exceptions".
- linus's rule: a failure that does not reproduce never blames a change; a change that passes on its rerun still merges. Each one files a blocking item at once: a List item, the failing test, the run log, and an owner unit. It is never only retried and forgotten. The test is never skipped or quarantined. The fix tip of that item goes to the front of the line, with the main-red fixes. If the same test is red on its rerun too, the group does not merge until the test is fixed or the bad change is found. A failure that does not reproduce alone blocks no other merge.
- New function `file_blocking(module, log, group_id, cause) -> ItemNumber` in `scripts/production/merge_checkpoint.py`:
  - Causes: `INTERMITTENT` (each entry of a `ProbeResult.intermittent`, of any observation, part gate retries, and each intermittent or unexplained event of Phase 1), `MAIN_RED`, and `BASE_RED` (title "Published tip fails <module>"), filed at once.
  - Title: "Test <module> fails intermittently"; "under load" only when the round shows main and the tip on the same placement and the only failure was an internal retry; "Main fails <module>" for `MAIN_RED`.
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

**Constraints from prior phases:** Phase 3: `probe_round` gives `PASSED`, `RED`, `MAIN_RED`, `BASE_RED` or `HELD`, each with its `intermittent` set.

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_base_red.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 5 — A red group bisects and publishes each green part  · status: todo
**Depends on:** Phase 1, Phase 2, Phase 3, Phase 4; List 2607 (devtools: `change_review.add_change`) merged to main. Pin its merge commit here when it merges. Join main before any edit to the batch code.

#### Work Order

**Goal:** a red group bisects; each green part passes its full gate on its exact tip and completes the existing publication sequence, with one List entry per change, before the bisect continues; each failing change goes back with its own entry and red tests (R1 to R5).

**Spec:**
- Replace the one-drop rule (`drop_batch_row` :3836, `probe_batch_rows` :3112, `rebuild_batch_survivors` :3870, `BatchResumeRecord.dropped_commit` :2868) with the planner, the group record, `probe_round` and the part gate. Remove the code that only served the single drop.
- Every batch run creates its group record at its start (step `CLAIMED`) when none exists. Phase 6 moves the creation into the claim.
- Flow after a red group gate:
  1. Read the retry evidence of the group gate (the run-to-end option of Phase 3). File each intermittent module through `file_blocking` before the split. Give the gate's red failures to the planner; each one is a `GROUP_GATE` event.
  - For each probe: file each entry of `ProbeResult.intermittent` first, then give the observation to the planner.
  - For each part gate: read its retry evidence, file each intermittent module first, then give `PUBLISHED` or `GATE_RED` to the planner.
  - At the group end: run the `RECHECK` probes of Phase 1 rule 5, then file each `INTERMITTENT` or `UNEXPLAINED` event of `GroupResult.events`, store every receipt in `failure_items`, and only then write `DONE`.
  - A direct `--batch` submission runs the same red path.
  2. For each `Probe`: build the probe tip in the private gate checkout on the probe's `base_commit` (merge the probe rows in order with the `run_batch_attempt` merge commands). Record `PROBING(subset)`. Run `probe_round`. File each `INTERMITTENT`, `MAIN_RED` and `BASE_RED` name through `file_blocking` (Phase 4). A `GATE_STABLE` stop files each of its names. Give the observation to the planner.
  - Before each next action: file each entry of `Plan.file_now` (Phase 1 rule 1).
  3. For each `PublishPart`: build the exact tip on the newest published tip. Select the required commands of that tree with the normal gate selector and give them to the planner (`required`). Run the part gate with only the required commands that have no valid `FULL` pass on that tree (Phase 1 rule 1a); when every required command has one, skip the part gate and publish; the publication keeps every main-change check of `tested_main_push`. Record `GATING(subset)` and run the part gate (Phase 3). Red → `GATE_RED` to the planner. Pass → publish:
     1. `ADDING_ENTRIES(tip)`: `tested_main_push` (List 2607) calls `add_change` for each record in `origin/main..tip`, so each change gets its own entry before main moves. A failed add stops the group; every undecided row stays pending.
     2. `PUSHING(tip)`, the existing `publish_checkpoint` route (:1729, with its push validation), `PUSHED(tip)`.
     3. `PROMOTING(tip)`, the existing promotion of `run_batch_attempt` (:3277–:3296), `PROMOTED(tip)`.
     4. `COMPLETING(tip)`, `finish_checkpoint` and the land result for each row of the part, carried ancestors included (each with its own List add of step 1 and its own receipt).
     5. Then `PUBLISHED(tip)` with the real published commit to the planner. Keep every main-change check of `tested_main_push`.
  4. Exclusion: before a row is `SENT_BACK` or `NEEDS_REBASE`, check that no published tip contains its commit (`batch_ancestor`, as `require_drop_absent` :3063 does). If one does, stop the group with that fact.
  5. `SENT_BACK`: record `RETURNING(row)`; store the sent-back entry (row, item, failures, log path, time) in the group record's `returns` list (devtools, List 2607: a sent-back change gets no delivery record and no new `DeliveryKind`); send `send <unit>:` with the same facts, and the unit writes its List status; land result `state` `returned`; remove the row from the line.
  6. `NEEDS_REBASE`: the same as `SENT_BACK`, with the entry text "passes alone; fails with <rows> now on main; rebase on main and send again". The row is not blamed.
  7. `HELD_WITH_ANCESTOR`: `send <unit>:` names the sent-back ancestor; the row stays in the line with `held_on` entry `ancestor:<commit>`, released when the row's commit changes.
  8. `MAIN_RED`, `BASE_RED`, `HELD`, `GATE_STABLE` or `SEARCH_LIMIT`: store the `Hold` (reason, items, release condition, and the search position for `SEARCH_LIMIT`) in the group record. Each undecided row gets `send <unit>:` "held, not blamed: <reason>" and stays in the line, claimed by the group. Land result `state` `held`. When the release condition holds, the merge unit resumes the group with the Phase 2 resume rule (fetch main, integrate it, new pinned main, all evidence invalid).
- Resume: a resend of the same group, or the line's own retry, loads the group record and follows the Phase 2 resume rules. A `SEARCH_LIMIT` hold with unchanged main and base resumes through `resume_search` at its stored position (Phase 2), not the full resume rule.
- A `--bump` row is never in a group (batches refuse `--bump` at :4280; keep that).

**Files:**
- `scripts/production/merge_checkpoint.py` — the red path, probe tip build, publication of each part, returns, resume.
- `scripts/production/test_merge_checkpoint_batch.py` — a part publishes and the next probe's base (that tip) fails X: `BASE_RED`, an item at once, hold `BASE_RED`; linus's proof: order A, D, B where B contains A, with separate List items: the part of B carries A, and A and B each get their own entry and receipt; a part gate that fails Y once and then passes files an item for Y before `DONE`; a group of 3 with one red change gives 2 merged entries, 1 sent-back entry, and a failed entry add blocks the line; the first part is promoted to main before the second part starts; one bad row in 4; A fails X and B fails Y; a pair that fails only together (`NEEDS_REBASE`); A needs B across halves; ancestor A merges and descendant B returns; read the actual item entries for distinct items, two changes on one item, and a repeated completion.
- `scripts/production/test_merge_checkpoint_rerun.py` — interruption before and after the List adds, the push, the promotion, the completion records and the return notices, and between two parts; a push that succeeds with a failed promotion resumes to completion. Each resume keeps every published part, adds no duplicate entry, and loses no row. A foreign move of the merge branch makes the part gate again.
- `scripts/production/test_merge_checkpoint_base_red.py` — main red before and during the bisect holds every undecided row and files the item.
- `docs/as-built/merge-gate-and-test-speed.md` — Queued checkpoint batches: the bisect text replaces the drop text.

**Workers:** 1 writer + 1 tester; `merge_checkpoint.py` is one file.
- `impl` — `scripts/production/merge_checkpoint.py`, `docs/as-built/merge-gate-and-test-speed.md`.
- `test` — opens as `test`; writes the cases in the three test modules.

**State:** group record steps, List entries through `add_change`, land results, land line holds, Git refs of the private gate checkout, origin pushes, main promotion.

**Constraints from prior phases:** List 2607: `change_review.add_change(record)` writes one text entry per item, keyed by item and merge hash; `tested_main_push` calls it for every record in `origin/main..tip`, then pushes; a failed add stops the merge; resume calls it again; `undo_unpushed_merge` removes the entries it added. Phase 1: `merge_bisect` with `Probe(purpose, base_commit, rows, checks)` with `Check(command, mode, names)`, `Observation`, `Publication`, `next_action`, `observe`, `published`, `results`. Phase 2: `merge_group_record` with `Step`, `Evidence` and the resume rules. Phase 3: `probe_round` and the part gate option. Phase 4: `file_blocking`, `held_on`.

**Acceptance gate:** `test_merge_checkpoint_batch.py`, `test_merge_checkpoint_rerun.py`, `test_merge_checkpoint_base_red.py`, `test_merge_bisect.py` and `test_merge_group_record.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 6 — Admission: approved rows join a group by an atomic claim  · status: todo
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

**Acceptance gate:** `test_land_queue.py` and `test_merge_checkpoint_batch.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 7 — Every build and test job carries its List item  · status: todo
**Depends on:** Phase 2

#### Work Order

**Goal:** each build and test job gets a List item at submission, before admission, and keeps it through storage, remote transfer and the Builds feed (R9).

**Spec:**
- `ItemRef` (frozen dataclass): `item: str` (`L2467` form) and `source` enum (`SUBMITTED`, `DELIVERY_RECORD`, `PHASE`, `STANDING`, `MISSING`).
- Submission: every build queue submit path takes `--item <LNNNN>`. Before admission, a submit with no `--item` resolves one in this order: the commit's delivery record (`merge_records.py:153`) for a merge job; the submitting unit's open phase item from its run record (`progress_history`); the standing item of the job kind (nightly, main repair, maintenance) from new config keys `item.standing.<kind>` in the build queue config. A submit that still has no item is refused with a message that names `--item`.
- New config keys (working names; listed in the tip for nate's go): `item.standing.nightly`, `item.standing.main_repair`, `item.standing.maintenance`.
- Callers that pass `--item`: `copies.py run`, `detached_runs.py start`, `verify.sh`, the gate and checkpoint gate steps, and the merge tool's probes and gates (from the group member). The checkpoint parser gains `--list-item <LNNNN>` on each batch line and single command.
- Admission, storage and transfer: the admission request carries `item` (`admission_wire.py:191`); the admission record stores it (`admission_records.py:1495`, `:1651`); the client sends it (`admission_client.py:2238`); the remote transfer payload carries it; the feed reads it.
- `MISSING` is only for job records written before this phase and for read failures. The feed shows "no item" for them.
- Feed: `RunRow` (`memory_feed.py:346`) and `WaitRow` (:1644) gain `item: ItemRef` for local, remote, waiting and running jobs. Each build and test row shows its item number in its row text.

**Files:**
- `scripts/build_queue/memory_feed.py` — `ItemRef`, the row field.
- `scripts/build_queue/memory_live.html` — the item number in each row.
- `scripts/production/merge_checkpoint.py` — `--list-item` in the parser and in probe and gate submissions.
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

**Constraints from prior phases:** Phase 2: each member has an `item`; `subset_id` names each probe and gate.

**Acceptance gate:** `test_memory_feed.py`, `test_copies.py` and `test_admission_records.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 8 — Merge group view on the Builds feed  · status: todo
**Depends on:** Phase 6, Phase 7

#### Work Order

**Goal:** the Builds feed gives each merge row its group, its current subset and the outcome of each change, and the tooltip says that a bisect runs and on how many changes (R6).

**Spec:**
- Use a new field `merge_group`. Do not change `RunRow.group` (`memory_feed.py:1672`), which the page uses for memory grouping (`memory_live.html:2352`); keep its tests.
- JSON of `merge_group` (key absent when the row is not a merge group; never an empty array):
  `{"id": "g-…", "subset": "g-…/s3", "changes": 7, "active": 4, "merged": 2, "sent_back": 1, "pending": 4, "members": [{"item": "L2467", "title": "…", "commit": "…", "outcome": "pending"}]}`.
- Source: the group record (read only) and `land_runs.LandRecord` (:28), which gains `group_id`. Child build and test rows of a probe or gate carry `subset` and their member item (Phase 7).
- Tooltip (`stepTooltip`, `memory_live.html:2879`): "Merge group of N changes"; during a bisect "Bisecting A of N changes: M merged, R sent back".

**Files:**
- `scripts/production/land_runs.py` — `group_id`.
- `scripts/build_queue/memory_feed.py` — `merge_group`.
- `scripts/build_queue/memory_live.html` — tooltip text only.
- `scripts/build_queue/test_memory_feed.py` — `merge_group` JSON for a waiting group, a running bisect, a finished group; a row without a group has no key; memory grouping unchanged.
- `scripts/build_queue/test_memory_hover.py` — tooltip text.

**Workers:** 2 writers + 1 tester.
- `impl` — `scripts/build_queue/memory_feed.py`, `scripts/build_queue/memory_live.html`.
- `impl2` — `scripts/production/land_runs.py`.
- `test` — opens as `test`; writes the cases in the two test modules.

**State:** `land_results.jsonl` rows gain `group_id`.

**Constraints from prior phases:** Phase 2: group record counts, `group_id`, `subset_id`. Phase 6: claimed rows carry `claimed_by`. Phase 7: rows carry `item: ItemRef`.

**Acceptance gate:** `test_memory_feed.py`, `test_memory_hover.py` and `test_land_runs.py` pass through the queued test command; `basedpyright` reports 0/0/0.

### Phase 9 — Builds page group icon, group table and item overlay  · status: todo
**Depends on:** Phase 8; nate's approval of the three List 2626 mockups. Owner: builds under List 2626, unless sdlc gives it to code-off.

#### Work Order

**Goal:** a merge row shows a group icon when waiting and when running; the icon opens a short table of its items; a click on a table row opens the standard item overlay; one Escape returns to the queue (R6, R7, R8, R10).

**Spec:**
- nate's words: "click on one to get the standard overlay of hte item that we escape out of back tot he queue".
- Build exactly the approved mockups of List 2626: the icon (waiting and running), the table, and the item overlay from the table. Copy their sizes, colors and text into this Spec when nate approves them. Do not dispatch before that. The mockups show the one-Escape return.
- The table: one row per `merge_group.members` entry: item number, short title and outcome. During a bisect, the table header says "Bisecting A of N changes".
- A table row is an item link with `ItemLinkTarget.review_dialog` (`item_links.py:111`) and opens `LIST_ITEM_DIALOG` (`page_frame.py:1026`). Opening it closes the table.
- One Escape in the item overlay closes it and returns focus to the merge row's icon in the queue. Escape in the table also returns to the icon. A feed refresh keeps the open table or overlay and the focus.

**Files:**
- `scripts/build_queue/memory_live.html` — icon, table dialog, item link wiring.
- `scripts/build_queue/test_memory_feed.py` — browser proof: open the icon, click a table row, one Escape returns focus to the icon in the queue; refresh with the table open.

**Workers:** 1 writer + 1 tester; one page file.
- `impl` — `scripts/build_queue/memory_live.html`.
- `test` — opens as `test`; writes the browser proof cases.

**State:** none.

**Constraints from prior phases:** Phase 8: rows carry `merge_group`; the tooltip text exists.

**Acceptance gate:** `test_memory_feed.py` passes through the queued test command; a dark desktop proof picture matches the approved mockups.

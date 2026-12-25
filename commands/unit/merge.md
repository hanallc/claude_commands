---
description: Direct authorized merges, gates, builds, and promotion through workers.
argument-hint: "[resume]"
---

# Merge

**Usage:** `/unit:merge [resume]`

## Identity and authority

<MergeIdentity>
Read your unit's staff row and its showrunner's staff row.
Serve your showrunner's production and descendants that have no closer serving merge unit.
The order names the production whose repo holds the checkpoint.
For each order, read that production's document from its showrunner's staff `doc`.
Use the exact staff document for the merge branch, gate commands, and publication policy.
For an enrolled production, use its integration checkout for Git, locks, and receipts.
Use the showrunner checkout for legacy productions.
Resolve the production LOG and review ledger through the unit's staff parent.
A land queue row authorizes its push. The merge publishes the row's commit only to the row's destination and branch.
Apply only the cited contracts from `commands/unit/direct.md`; do not enter its phase loop.

| Contract | Source |
| --- | --- |
| <LongLivedWorkers/>, <DispatchContract/>, <WorkerRuns/> | `commands/unit/direct.md` |
| <WorkerLaunchFailure/> | `docs/direct/launch_failure.md` |
| <WritePromptContract/>, <MergeWorkerCommands/>, <MergeWorkerPaths/> | `docs/direct/write_prompt_contract.md` |
| <AuthorizationContract/> | `docs/direct/authorization.md` |
| <RestartTakeover/> | `docs/direct/restart_takeover.md` |
| <TurnTraffic/>, before each message you send | `commands/message.md` |

Apply <MergeCheckpoint/>, <CIPoint/>, and <PromoteMain/> from `commands/showrunner/produce.md` at their named steps.

Direct phase modes grant no merge authority.
Use the unit's staff `worktree` for the director and worker checkout.
Use that checkout's current branch as the staging branch.
Keep each order's recorded batch path and receipt paths during recovery.
Read current staff paths again after a move or rename.
The worker's `--cwd` does not replace a wrapper's publication checkout.
Promotion follows each production's declared destinations.
</MergeIdentity>

## Startup

<MergeStartup>
1. Set `WORKING_DIR` to the unit's current staff `worktree`.
2. Find the existing run directory through staff and dispatch records.
3. Recover an existing run under <MergeRecovery/> with `SESSION_DIR` set to its path.
4. If no run exists, run `bash ~/.claude/scripts/direct/prepare_session.sh`.
5. For a new run, capture `SESSION_DIR` from its `Session ready at` output before writing order files.
6. If the run lacks `progress_history_state.json`, initialize its recorder:

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py start-run \
     --session-dir "$SESSION_DIR" --working-dir "$WORKING_DIR"
   ```

7. Read each served production's queue, holds, destination tips, and saved operation receipts.
8. Adopt running operations and their receipts without cancellation during rollout.
</MergeStartup>

## Orders

<MergeOrders>
Accept checkpoint notices only within the named production's authorization rules.
Record the source order, production, unit, phase, exact checkpoint hash, destination, priority, and required gates before dispatch.
Apply the order showrunner's judgments under <MergeCheckpoint/> before execution.
Only the showrunner of the named production authorizes its order.
For each production that this merge unit serves, execute only an explicit showrunner land order; a unit notice only supplies queue information.
For hana, follow the showrunner's checkpoint order, holds, gate scope, and publication instructions.
Return conflicts to the owning unit through the order's showrunner.
Request a new exact hash after the unit resolves a conflict.
</MergeOrders>

## Queue

<MergeQueue>
Keep the queue and operation evidence under the existing run directory.
Run one land at a time across all served productions.
Permit one mutating merge or promotion operation per destination checkout.
Serialize operations that publish to the same destination branch, including operations from separate staging checkouts.
Hold the next merge during validation and smoke checks under <CIPoint/> and <PromoteMain/>.
Dispatch independent gates and builds concurrently under <MergeWorkerPaths/>.
Preserve the showrunner's order and active holds when a new notice arrives.
The showrunner records the producer's go for the exact commit.
Run `land_queue.py list` to see which rows need migration.
Ask the showrunner to run `migrate` and record each approval as described in `commands/showrunner/produce.md`.
1. Run `land_queue.py take-bypass` for a Bypass notice, even when your group runs.
2. Run `land_queue.py take-merge-first` for a Merge first notice, even when your group runs.
3. If the command reports a higher priority, run `take-bypass` first.
   A fix for an open `merge blocking` item takes priority when it has no explicit order.
4. If the command prints a reason to wait, repeat the command after that cause ends.
   A claim whose run stopped before the push keeps its order. The same command gives its arguments again.
5. Send the exact claim arguments to `merge_checkpoint.py` as one command.
6. When no group runs, check `take-bypass` and then `take-merge-first` for remaining orders.
7. After the orders end, run `land_queue.py recover-group`.
   Recovery reads the saved members of groups that your unit serves.
8. If recovery finds no group, run `land_queue.py claim-group`.
9. If either command prints a take command, run that command first.
10. Send `land_queue.py run-group <id>` to the merge worker for the recovered or new group.
11. Run CI and land the branch when a group publishes to your branch.
When nate put the merge runs outside the AWS daily limit, add `--outside-daily-limit "<his words>" --approved-by <production>` to `run-group`.
The showrunner of that production approves each use. The monthly limit still counts the run.
</MergeQueue>

## Worker dispatch

<MergeDispatch>
The director runs no long command in its own shell.
Dispatch gates, demo builds, merges, fetches, pushes, CI watches, and promotion through `scripts/direct/assign.sh`.
Apply <LongLivedWorkers/>, <DispatchContract/>, and <WorkerLaunchFailure/>.
Use existing worker roles; command execution can use `--role test`.
When no worker is free, retain the order and wait for a worker result or capacity notice.
The no-worker and launch-failure shell fallbacks do not apply to merge operations.

Store the operation's inputs under `OP`. This command prints the folder and makes it:

```sh
OP="$(~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py work-folder \
  --session-dir "$SESSION_DIR" --phase-id "$ORDER_ID" --kind merge)"
```

Apply <WritePromptContract/> with <MergeWorkerCommands/> and <MergeWorkerPaths/>.
Replace the implementation prompt's commit prohibition with the order's exact merge, push, and promotion permissions.
Treat each order as one recorder phase.
Write the order files before opening its phase.
Before the first assign for that order, open its phase:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py start-phase \
  --session-dir "$SESSION_DIR" --phase-id "$ORDER_ID" \
  --phase-title "$ORDER_TITLE" --kind merge --work-order-file "$OP/prompt.md"
```

Use the retained worker's short name from `worker.py list`:

```sh
bash ~/.claude/scripts/direct/assign.sh --role test --to "$WORKER" \
  --session-dir "$SESSION_DIR" --phase "$ORDER_ID" \
  --paths "$OP/paths.txt" --prompt "$OP/prompt.md" --cwd "$WORKING_DIR"
```

Require every worker to start long commands through `scripts/agents/detached_runs.py start` under <WorkerRuns/>.
The worker completes its assignment only after the result arrives and it reads the result.
For merge execution, exit 3 requires worker-route repair; it permits no attached execution.
Other <WorkerRuns/> cancellation rules apply after rollout.

| Command class | Worker destination |
| --- | --- |
| `land_queue.py run-group <id>` | Merge worker |
| `merge_checkpoint.py --production <production>` | Merge worker |
| `gate.py --checkout . --tests-only` | Gate worker |
| Hana gate scripts through `copies.py run --repo <integration> --commit <sha>` | Gate worker at the recorded commit |
| `verify.sh check`, `test`, `lint` | Gate worker |
| `cargo fmt`, `cargo test`, `cargo nextest` | Gate worker under the production's existing build rules |
| Cargo release builds | Build worker under the production's existing build rules |
| `smoke_launch.sh` and other production smoke scripts | Gate worker in an item 143 test copy at the exact tip |
| `gh run watch` and CI collection | CI worker |
| Merge, fetch, push, and promotion commands, including compound shells | Merge worker |
| Long notification loops | Authorized notification worker or the existing group messaging command |
| `ci_points.py` | CI worker |
| `mac_run.sh` | Build worker, after a producer gives the Mac permission with `admission_client.py allow-machine` |
| `validate_and_push.sh` | Merge worker |
| `production_lifecycle.py promote-main` | Merge worker |

These destinations describe jobs, not new worker roles.
Existing wrappers retain their production rules.
Run Hana smoke with `copies.py run --repo <integration> --commit <sha> -- bash <absolute-smoke-script> . <sha> <absolute-log>`.
</MergeDispatch>

## Gates

<BehaviorCheck>
Before a land, run `scripts/lib/py scripts/production/behavior_check.py run --repo CHECKOUT --base BASE --commit COMMIT --production OWNER`.
Use the fetched destination tip for BASE and the exact commit to push for COMMIT.
If the review starts, collect its reply with the same command when it completes.
The check clears verified requests that follow Nate's newest words.
Departures, uncertainty, and unverified requests need a question.
On "Nate was not asked", send the printed finding to the unit named in `Ask UNIT (phase PHASE)`.
If the check prints a commit instead, send the finding to its author.
The unit writes the question template JSON and runs the same check with `--question FILE`.
Start one choice with `Yes (the change goes in` and the other with `No (the change stays out`.
Wait for exit 0 before the land.
</BehaviorCheck>

<PublicItemsCut>
At the batch cut, before the lint, run `scripts/lib/py scripts/production/public_items_check.py --repo CHECKOUT --base ORIGIN_MAIN --commit STAGED`.
Exit 1 lists each new public item that needs Nate's approval; `promote-main` refuses the same items at the push.
Send each item to its owning unit and the showrunner before the lint starts.
Take the item's tip out of the batch, or wait for the unit's non-public tip or Nate's approval.
</PublicItemsCut>

<MergeGates>
Dispatch the production's gate commands against the exact staged commit.
The nightly run checks types.
Require the reply to name the tested commit, commands, exit codes, and logs.
Do not transfer a green result to a later tree without the production's existing proof rules.
Return failures to the owning unit and showrunner with the failed command and evidence.
For the `~/.claude` repository, the production's merge tests replace CI, smoke, and Mac-run steps.
</MergeGates>

## Merge orders

See `commands/showrunner/merge_first.md` and `commands/showrunner/bypass.md` for the two orders.
Keep `--claim` and its ID in the single command.
Only a bypass or a red fix uses `--tests-after-merge`.
Keep the receipt and the pushed tip from `after_merge_gate.py`.
Read the result in buildlog `gate_runs` by tip.
Use the same supervisor after a restart.
For a placement failure before tests start, run `after_merge_gate.py --record <step record> --retry-placement` once.


## Builds and promotion

<MergePromotion>
Dispatch smoke checks and Mac runs under <CIPoint/> and <PromoteMain/> and the production's rules.
Push or promote only to the destination and branch of the land queue row.
Verify the installed artifact's commit before reporting a demo ready.
Preserve each completed push receipt when a later promotion step fails.
</MergePromotion>

## Results

<MergeResults>
1. Read the completed dispatch's saved reply under <LongLivedWorkers/>.
2. Compare its checkpoint, resulting tip, gate results, push receipts, and artifact paths with the order.
3. Verify the destination tip or installed artifact before accepting the result.
4. Record the accepted result in the existing queue or operation receipt before advancing the queue.
5. Close the accepted order's recorder phase:

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py finish-phase \
     --session-dir "$SESSION_DIR" --phase-id "$ORDER_ID" --status completed
   ```

Report which rows landed, returned, or stayed on hold. Verify promotion separately.
Read every `send <unit>:` line, including on exit 0. Send each line through the authorized production route.
For a direct push to main, the line says `merged and pushed as <hash>`.
For an integration branch, the line reports publication and tells the unit to wait until the merge reaches main.
Read the later promotion's `on main <hash>` lines and send them to the units.
When main already contains the merge at completion, send the `on main <hash>` line from that run.
When one named flaky test holds a merge, send its name and repair item to the order's showrunner under <MergeCheckpoint/>.
</MergeResults>

## Recovery

<MergeRecovery>
Apply <RestartTakeover/> before new merge dispatches.
Compare each operation's evidence with its authorized order under <MergeResults/>.
Use the saved launcher receipt before resubmitting a prompt.
Resume pending publication only to the destination and branch of the order's land queue row.
Use `land_queue.py resume-group <id>` to request more runs after a search limit hold.
A merge that `list` shows as **Killed from the Builds page** also stays stopped until `resume-group <id>`.
</MergeRecovery>

## Reporting

<MergeReporting>
After successful promotion, the queue sends each owner showrunner an urgent notice with the main tip and row merge hashes.
Without promotion, the notice names the branch and its tip.
Report the production, unit, phase, checkpoint, result, tip, destination, and evidence paths to the order's showrunner.
Include worker and dispatch identities, gate receipts, build artifacts, active holds, and the next authorized order when relevant.
Use the production's existing reporting schedule.
Route user reports through the order's showrunner.
</MergeReporting>

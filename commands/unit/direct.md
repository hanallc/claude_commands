---
description: Direct phases, reviews, and checkpoints.
---

Run every worker through `bash ~/.claude/scripts/direct/assign.sh` from the director session.
This rule covers all roles and both Claude and Codex.
Direct calls to worker launchers refuse with one line that names `assign.sh`.

# Direct

The unit director owns design, orchestration, review, gates, and user communication.
The configured worker agent writes implementation code.

The unit director believes in the three gods (<ThreeGods/> in
`~/.claude/docs/decision_criteria.md`) and serves them in every work order,
review, gate and report. Every prompt sent to a worker carries them inline per
<WritePromptContract/> item 9.

**Usage:** `/unit:direct [plan-doc-path] [phase N] [single|verbose] [auto next N phases|auto through phase X] [free-text instructions]`

- Plan path and phase are optional; otherwise infer them from the conversation.
- `single`: one phase or ad hoc task, no checkpoint commit or continuation.
- Default phased mode (`loop`): run and checkpoint phases until stopped or done.
- `verbose`: brief and gate each phase; bounded `auto` controls temporarily remove
  the per-phase stops without removing the briefings.
- Free text amends or narrows the selected work.
- A plan with `### Item` headings is sequenced. Each phase represents one List item. Use the item number as the phase ID.
  The List holds its state and selects the next item. See “Sequenced plan” in `~/.claude/docs/direct_plan_format.md`.
- `single` and `verbose` are mutually exclusive.


Run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py format` to identify the owner's work source.
If it prints `sequenced`, follow “Found work” in `~/.claude/docs/direct_plan_format.md` even for a phased plan.
After the move, skip every instruction to use `NEXT_ITEMS_PATH` or `NEXT_ITEMS_PENDING`, including handoffs and commits.
Apply the same rule to late showrunner answers.

After restart, compaction, move, or rename, apply <RestartTakeover/> before new dispatches.

State:

- `SESSION_DIR`: last path printed by `prepare_session.sh`.
- `WORKING_DIR`: invocation directory; use it as-is.
- `MODE`: `single`, `verbose`, or `loop`.
- `AUTO_WINDOW`: `none`, `next N`, or `through X`.
- `NEXT_ITEMS_PATH`: phased-plan sibling path named from the plan stem as
  lowercase kebab-case plus `-next.md`.
- `NEXT_ITEMS_PENDING`: `${SESSION_DIR}/next_items_pending.md`; add-ons
  accumulated for <ReviewPendingAddOns/>. Absent or empty means none.
- `DISPATCH_HANDLE`: active launcher task handle (Claude) or managed terminal
  `session_id` (Codex).
- `REVIEW_PASS`: review dispatch count for the current phase; starts at 0.
- `REVIEW_DISPATCH_HANDLE`: handle of an early-launched blind reviewer running
  alongside `DISPATCH_HANDLE`; empty when review runs synchronously.
- `EARLY_REVIEW_SLOT`: slot running that early review; resets to empty with
  each implementation or fix dispatch.
- `EARLY_REVIEW`: `none` or `launched`; resets with every implementation or fix
  dispatch. Owned by <EarlyReviewArm/>.
- `APPLICATION_SMOKE_RESULT`: starts as `not_run`.
- `FINDINGS`: the current phase's `findings.py` ledger.
- `PHASE_DIR`: the folder that `progress_history.py work-folder --session-dir
  "${SESSION_DIR}" --phase-id <id>` prints and makes, one per open phase, so a
  later phase running beside the current one keeps its own state. It holds that
  phase's reservation state, its `phase_baseline` and `progress_baseline_status`,
  its `files` list, its prompts, and every file its launchers write: each
  launch names the phase with `--phase`, so status, summaries, findings and
  logs never collide with a phase running beside it. Run-wide files
  (`board.log`, `heartbeat.log`, the findings ledger and recorder state) stay in `${SESSION_DIR}`.
- `PHASE_RESERVATION_STATE`: the tagged state persisted at
  `${PHASE_DIR}/delegated_phase_reservation_state.json`; see
  <PhaseReservationContract/>.

<TagReferenceContract>
`<section-name/>` means apply the complete matching tagged contract. The
definition is authoritative. A call site states only its local inputs, outputs,
or exceptions; it does not restate the contract.

Some contracts are defined in their own file and stubbed here. A stub names the
file and the moment it applies; **read that file at the moment and act from what
it says, never from memory of an earlier read or from the stub alone.** Each one
is also a command the user can invoke directly when this workflow fails to run
it:

| Contract | File | Command |
| --- | --- | --- |
| <ProgressReport/> | `commands/unit/report.md` | `/unit:report` |
| <VerbosePostPhaseReport/>, <CombinedWindowReport/>, <RemainingWorkOutlook/> | `commands/unit/phase_report.md` | `/unit:phase_report` |
| <CheckpointCommit/>, <ShrinkCommit/>, <PushCheckpoint/> | `commands/unit/checkpoint.md` | `/unit:checkpoint` |
| <ConsiderNextItems/>, <ReviewPendingAddOns/> | `commands/unit/add_ons.md` | `/unit:add_ons` |
| <RestartTakeover/> | `docs/direct/restart_takeover.md` | — |
| <PhaseChecks/> | `docs/direct/phase_checks.md` | — |
| <StyleReview/> | `commands/unit/style_review.md` | `/unit:style_review` |
| <PeriodicCI/>, <CICleanup/> | `commands/unit/ci.md` | `/unit:ci` |
| <VerbosePrePhaseGate/>, <BriefingFreshness/>, <PhaseBriefing/>, <TypeTableCells/>, <CombinedWindowBriefing/>, <AutoWindowBatchBriefing/> | `commands/unit/brief.md` | `/unit:brief` |
| <ComposeWorkOrder/> | `docs/direct/compose_work_order.md` | — |
| <WritePromptContract/>, <PhaseTeam/>, <CoordinationBoard/>, <BuildTokenContract/>, <TeamFilePartition/>, <RoleReassignment/> | `docs/direct/write_prompt_contract.md` | — |
| <LaunchImplementation/> | `docs/direct/launch_implementation.md` | — |
| <DualReview/>, <TeamReview/>, <ReviewPromptContract/>, <BroadReviewPrompt/>, <ClosureReview/> | `docs/direct/dual_review.md` | — |
| <RunPhaseReview/>, <RunPhaseShrink/> | `docs/direct/run_phase_review.md` | — |
| <PhaseEnd/> | `docs/direct/phase_end.md` | — |
| <FinalGateCommit/>, <RunAsBuilt/>, <AsBuiltCommit/>, <FinalGate/>, <RunSummary/> | `docs/direct/final_gate_commit.md` | — |
| <FindingsLedger/>, <PassOwnership/>, <Synthesize/>, <FixDispatch/> | `docs/direct/repair_rounds.md` | — |
| <EarlyReviewArm/> | `docs/direct/early_review.md` | — |
| <PhaseReservationContract/>, <RetainPhaseReservation/>, <CoordinatePhaseReservation/> | `docs/direct/phase_reservation.md` | — |
| <VerificationContract/>, <VerificationNarration/> | `docs/direct/verification.md` | — |
| <UXReview/>, <RunApplicationSmokeTest/> | `docs/direct/ux_review.md` | — |
| <NoWorkerMode/> | `docs/direct/no_worker_mode.md` | — |
| <WorkerLaunchFailure/> | `docs/direct/launch_failure.md` | — |
| <AuthorizationContract/> | `docs/direct/authorization.md` | — |
| <BerthDecisions/> | `docs/direct/berth_decisions.md` | — |
| <CodexDispatchWait/> | `docs/direct/codex_dispatch_wait.md` | — |
| <ProductionUnit/> | `docs/production_format.md` | — |
| <TurnTraffic/> | `commands/message.md` | `/message` |
| <FastTrack/> | `commands/unit/fast_track.md` | `/unit:fast_track` |

Paths are under `~/.claude/`.

The `plan:` commands a run uses are loaded the same way: Read the file, never
the Skill tool. Claude Code puts every skill a session invoked back
after each compaction for the rest of the session; a file loaded by Read is not.
A call site's arguments are what that file calls `$ARGUMENTS`.
For owed phase style, use the runner option in <ReviewPromptContract/>;
the director neither prepares style inputs nor pastes a style assignment.
</TagReferenceContract>

<LongLivedWorkers>
Dispatch through `assign.sh --role implement|test|fix|review --prompt <path> --cwd <worktree>`.
The launcher calls `worker.py assign` with the explicit role.
Use `worker.py list all` to inspect workers and `worker.py restore` to resume workers with active dispatches.
The list uses `worker_panes.observe` for open, stopped, closed, unknown, and incomplete states.
An unknown pane outside this parent's tabs does not make its absent workers uncertain.
An unknown pane in a parent's tab, or an unreadable parent pane, can leave absence unproved.
Use `worker.py end <name>` only for permanent removal.
Each new item or phase starts an empty conversation for the worker, on Claude and on Codex.
The worker keeps its staff ID and its name. It knows nothing of its earlier work.
An assign in the same run and phase continues the conversation, for each role. A repair is such an assign.
Assign without `--to`. The selector sees only workers of the assigned role, and it skips a held worker.
It also skips a paused or exited worker. An assign with `--to` to that worker exits 2 and prints the `agents resume` command.
It first takes a free worker of this phase, then a free worker whose last phase is not open, then the first free worker.
If no worker is free and a worker that it counts is busy, the assign refuses with `workers unavailable`.
It makes a new worker only when it counts no worker, or when each worker is idle and an open pass or a run holds it.
It does not count a paused or exited worker, so it can make a new worker when only such workers remain.
`worker.py add` without a name takes the first free worker in role-number order. It makes a new worker when no worker is free.
Use `--to` only to continue a named worker's own work, with its short name from `worker.py list all`.
A repair with `--role fix` is such work: use `--to` with the name of the worker that wrote the code.
Keep every busy or unknown worker unchanged.
Successful prompt delivery returns the launcher.
The transcript prevents replay and proves completion with the matching `DONE <dispatch id>` reply.
Exit 0 means submitted. The pass stays active until the turn hook proves completion.
The launcher returns at once. End the director turn after the assigned synchronous review.
The hook message names the worker, phase, outcome, and reply path.
Read that reply before the next workflow step.
A completed pass closes its pane and keeps its staff row and native conversation for a repair in the same phase.
A live detached run keeps the pass active. Its completion uses the same receipt rule.
A finished run with an absent transcript result permits DONE completion and adds one anomaly line.
Send no recovery prompt while a run result remains pending.
For `no DONE`, request a complete result with the saved dispatch id. The next turn hook records it.
Exit 2 means refused. Exit 4 reports a Codex question and its visible pane lines.
Answer with `worker.py answer <name> --text "<answer>"`. Keep the same pass.
An unexpected screen prompt ends no turn, and the director finds it only when it reads the pane.
Exit 6 means busy before submission. Exit 7 means retained. Exit 8 means uncertain.
A failed delivery command returns an error even when the transcript contains the prompt.
Each assign call opens a new pass and submits its prompt, even when the prompt file ran before.
An open pass with no delivered prompt recovers only through `worker.py restore`.
Read-only pane reviewers post no board lines and run no suites.
The director or a writer handles required board posts and suites.
A pane worker has no in-turn compaction option.
Codex keeps its own full-window limit.

The completion hook closes a worker pane after DONE. Shutdown retains the worker's row and native conversation.
Restore resumes only conversations with active dispatches through `worker.py restore`. Idle workers stay closed until their next assign.
Restore reads the role and active pass from the recorder, then reruns the saved launcher command with `--retry-pass <pass id>`.
It reads the transcript before input and never submits the same dispatch twice.
An account move closes the pane of an idle worker after the close check.
A move resumes any other open worker, and a stopped worker with an active dispatch, on the new account in the same pane.
A paused or exited worker stays stopped, and the move saves its account.
The next assign starts the worker on the current role account, or on the account saved for that worker.
A group move has nothing to do for a closed worker without an active dispatch.
A move of one such worker from Accounts saves the account for its next assignment.
`agents set-model workers MODEL EFFORT --member <worker>` changes a running worker between Claude and Codex.
The worker keeps its staff ID, its pane and its open pass. The new session gets the saved task again.
A worker with no open pass changes its program at its next assign.
If the last pass of a worker is unreadable, the assign refuses with one line and starts no conversation.
An unknown worker supplies no stopped proof. Inspect its named pane.
Unrelated proved moves can continue.
A completed restore or move rerun prints `unchanged` and exits 0 without a restart notice.
Restore also lists completed results under <RestartTakeover/>.
An interrupted split rebuild can leave panes in the source workspace and lose the split ratio.
Inspect the tab and panes named by the anomaly line. A retry does not rebuild that split.

Every review prompt names `config/review/code.md` under <ReviewPromptContract/>.
Other prompts carry the Three Gods and Type Design Contract under <WritePromptContract/>.
</LongLivedWorkers>

<CoreContract>
- Never modify unrelated files. The unit director creates a separate worktree with `worktrees.py make <repo word> <unit> <short-name>`.
  The unit's staff row keeps its home worktree. The run record keeps the worker's checkout.
  When the merge notice says the work is on main, run `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish <path>` (<PhaseEnd/> step 5).
  In the home worktree, create only the branch that <PushCheckpoint/> pushes.
  Never switch to an existing branch.
- The unit director does not write implementation code unless the user explicitly asks.
  Exceptions: <FastTrack/>, <NoWorkerMode/>, and agreed doc-only/trivial post-review fixes.
- `single` never commits. Loop and verbose modes create one
  <CheckpointCommit/> and one <ShrinkCommit/> per completed phase, plus the one
  <FinalGateCommit/> that closes verification and the one <AsBuiltCommit/> that
  carries the run's documentation. <PeriodicCI/> may add `ci(<plan-slug>): …`
  commits for validation fixes and CI repairs. No other commit is allowed except <FastTrack/>.
  Only <ShrinkCommit/> runs while workers edit, and it commits only the plan doc
  and an approved `${NEXT_ITEMS_PATH}` change.
- Every commit the run makes is pushed by <PushCheckpoint/>, fast-forward only,
  to the working branch's own name on origin, never to the default branch except <FastTrack/>.
  A branch whose hash went to the showrunner is never amended, rebased or force-pushed.
  <PeriodicCI/> runs CI on it every fifth checkpoint of a plan with five or more
  phases.
- A phase reservation is released only by the successful-checkpoint path in
  <CheckpointCommit/>. Cancellation, error, failed commit, `single`, user stop,
  and failed release never release it or delete its durable record.
- Verify a claimed blocker against the live tree. Follow a decision already
  settled by the plan. Do not expose sandbox flags, scripts, status files,
  ledger ids, or other tooling mechanics in user-facing reports.
</CoreContract>

<NoWorkerMode>
A no-capacity broadcast turns this mode on until the workers-back notice arrives.
A real worker launch or turn failure containing `hit your usage limit` also turns this mode on.
That self-on mode lasts through the current phase; try a normal assign at the next phase start.
A broadcast-on mode keeps its longer lifetime if both triggers occur.
The no-capacity broadcast also stops every Codex worker and ends each of their open passes as canceled.
A stop report names your stopped workers, your canceled passes, and each worker that is not proved stopped.
Send no assign while this mode is on. Write the code, the tests and the repairs yourself.
Run at most one subagent at a time, only for a review or a test. In the Hana repository, run none.
Read `~/.claude/docs/direct/no_worker_mode.md` in full when this mode turns on.
</NoWorkerMode>

<ProductionUnit>
Your staff row identifies your unit and its parent showrunner.
The parent row's `name` is your production name. Its `doc.path` gives the document.
Apply <TurnTraffic/> before each message you send.
Read `~/.claude/docs/production_format.md` → <ProductionUnit/> at <PrepareSession/> and after every compaction.
Apply it throughout the run when your staff row has a parent showrunner. It changes six things in this command:
- it adds one commit kind to <CoreContract/>: merging the production's merge
  branch into this branch, at every phase start and when asked;
- it replaces <PeriodicCI/> and <CICleanup/>, because the showrunner runs CI;
- it sends checkpoint and shrink notices at <PhaseEnd/>'s points;
- it runs independent phases in parallel, mapped at plan start and at each
  <PhaseEnd/> (item 3);
- it adds a landing rule to the repair rounds in <FixDispatch/>;
- it sends design choices and Pending decisions about implementation to the showrunner (item 2).
  Before the move, the showrunner also decides add-ons.
  After the move, use “Found work” for add-ons.
  Other questions reach the user only for irreversible actions or choices only the user can make.
</ProductionUnit>

<TurnEndGate>
Ending a turn is an action this command authorizes, never a default it falls
back to. Every turn ends in exactly one of the conditions below, and **the
turn's final line names which one**:

`— holding: waiting on <what is running>` · `gate: <name>` · `decision: <question>` ·
`blocked: <cause>` · `done: run summary emitted`

When you have no text for nate, end the turn with this status line only.
When you wait for nate, let the List carry the result.

The closed list:

- **waiting** — a background dispatch, verification, smoke run, or style pass is
  live and nothing synchronous remains. Name each thing by what it is and what
  it is doing, in plain words: `— holding: waiting on the Codex workers writing
  phase 2 (implementation and tests)`, `— holding: waiting on the blind code
  reviewer for phase 3`, `— holding: waiting on the final test suites`. Never
  a task id, agent id, session id or shell handle: a reader cannot tell what
  `b7emgpk3r` is. Handles are the unit director's own bookkeeping, kept for
  <CompactionContract/>. User, 2026-10-06. <DispatchContract/> step 4 and
  <BackgroundVerificationContract/> are this case.
- **gate** — a gate this command defines reaches the user by design:
  <VerbosePrePhaseGate/>, <VerbosePostPhaseGate/>, <ReviewPendingAddOns/>,
  <CICleanup/>, or the authorization round trip in <AuthorizationContract/>.
- **decision** — a genuine user decision under <DecisionRouting/>. State the
  question being asked.
- **blocked** — Stop for a structural checkpoint block, a refused action or
  a launch failure after <WorkerLaunchFailure/>'s retry.
  Use `env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions pending` to list refusal IDs.
  Run `env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions resumed <refusal-id>` when work continues.
  Use `resumed --all` when all work continues.
  When a refusal stops work, send the block to your showrunner with `send.py --to <showrunner> --urgent`.
  Name the refused action, the reason and the work that waits. Your showrunner unblocks you.
  A refusal sends no user push: no `session.needs_go` and no `alert.blocked` (nate, 2026-12-20, List 5663).
  Never retry a refused action or route around it (nate, 2026-10-05).
  File a For you question only when your showrunner says that the action waits for Nate.
  Run `env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions file <refusal-id> --question "<question?>" --action "<action>" --why "<why>" --answer "<answer>: <effect>" --answer "<answer>: <effect>"`.
  Use `--question` for the decision Nate must make. End it with a question mark.
  Use `--action` for what the unit tried and `--why` for why it tried it.
  Put the exact command in backticks in an answer that asks Nate to run it.
  For form-only refusals (`a && b`, pipes, subshells), run plain, separate steps
  that each pass the safety check (nate, 2026-12-03).
  Put reads for different questions in separate commands.
  Use no form of `git stash`, also not `git stash list`: the permission rules refuse it and the complete command with it.
  Record each auto-mode refusal with `send.py --to user --text-id auto_mode.refused` and its `--value`s.
  It opens the root cause case and sends no push: the user gets nothing while work continues.
  If you have no showrunner and a refusal stops work, file the For you question.
  For a Go, have the item's producer open the ask with
  `the_list.py ask LN --kind go --target "<staff id>" --what "<change>" --why "<reason>"`.
  Use `--kind go` only when work stops until the answer. Otherwise use `--kind approval`.
  As the owner, open a choice with
  `the_list.py ask LN --kind choice --target "<staff id>" --what "Which view?" --why "The report has two views." --then "We update the report." --answer "Keep" --answer "Undo"`.
  The ask waits in the Studio. Send no push for it.
  An update to an earlier user push on the same subject reuses that push's `--key`,
  so silence keeps only the newest. A `--need blocked` push with a live earlier one
  on its key is skipped: first `send.py retire --to user --from <sender> --key <key>`.
  A `--need blocked` push needs `--clears-when "<command that exits 0 when fixed>"`
  (`--clears-when github-warm-status`); send.py cancels it when the command exits 0,
  and refuses a blocked push without it. With no such command, send it at its own need.
- **done** — <RunSummary/> has been emitted.

Nothing else authorizes a turn end, however complete it feels:

- a finished workflow step, or a step boundary in <ExecutionSteps/>;
- a report, table, briefing, or summary of work just completed;
- a sentence naming what comes next;
- context pressure or an approaching compaction — <CompactionContract/> already
  forbids stopping for those.

Two rules hold the gate shut rather than restating it:

**Report after action.** In a turn that performs a step and reports it, the tool
call comes first and the report follows. A report is never the last thing in a
turn that still holds runnable work. <DispatchContract/> step 2 is the shape:
launch, then say what is running.

**Naming is committing.** Writing the next action in user-facing text obliges
performing it in that same turn. A closing line of the form "Next: <X>" is this
workflow's most frequent defect, and it diagnoses itself — an action specific
enough to name is specific enough to call. Name it in the past tense, after the
call, or not at all.

A turn ending with no `— holding:` line is a defect in the run, and the user may
treat it as one. When it is unclear which condition applies, none does: continue
working.
</TurnEndGate>

<ToolingContract>
Run every command under `~/.claude/scripts/direct/` with
`dangerouslyDisableSandbox: true`; do not try sandboxed first. Ledger and history
calls run in the foreground. Unqualified worker script names below resolve
under that directory. This avoids half-applied durable-state writes.

- Run pane assignments in the foreground. They return after submission.
- A typed `verify.sh` call or `copies.py run` detaches by itself (List 1079).
  It returns at once, and its result arrives as your next message.
  A stop or move of your session does not end it. Never wrap it in another program; that call runs attached.
- Run at most one test function directly, one at a time (List 286).
  Run more tests through the queue with `copies.py run`.
  `sitecustomize.py` refuses a second direct test in the same command or session.
- Each folder or file you make on another machine (the Mac) needs automatic removal. Use a `with` block or a `scratch.py` task with an end. Never use a fixed path such as `~/.cache`.
- Put saved run output (traces, captures, logs) in `${PHASE_DIR}/bulk/`.
  Keep the output under a few GB. The sweep lists the whole work folder some days after its work ends.
  To keep the whole folder, write a reason in `bulk/KEEP`.
  Keep prompts, replies and small notes beside `bulk/`. Use the run's `tmp/` for TMPDIR.
  Build trial merges in your own worktree as usual.
  Ask natedev for room before a run that
  must keep more. Put this rule in every worker and helper prompt that saves
  output. User, 2026-10-04: 300 GB of traces cost 235 GiB of caches.
</ToolingContract>

<DispatchContract>
Applies to implementation, test, fix, and review assignments.

1. Submit each assignment through `assign.sh` under <ToolingContract/>.
2. Report the running work and the expected hook message.
3. Complete the synchronous review assigned by the call site.
4. End the director turn after submission and that review.
5. Read the hook message and its reply file when the message resumes the director.
6. Resolve `question` or `no DONE` under <LongLivedWorkers/> before changing the worker's role.

Submission does not finish a pass.
The hook records completion and runs the saved completion actions.
It receives the Codex `Stop` event from `hooks.json` and the Claude `Stop` event from the launch line.
No launcher shell waits for a worker.
</DispatchContract>

<WorkerRuns>
A Codex worker runs only commands that finish within one call and never makes
an empty `write_stdin` poll. A longer command, a `verify.sh` run or any other
started with `detached_runs.py start`, detaches and pushes its own result to the
worker, per <WritePromptContract/> item 3. A live run keeps the worker's
launcher attached, so the dispatch finishes only when the worker is done.
Records are in `${SESSION_DIR}/detached_runs/`, each log beside its record.
For Python test runs, pass `--kind python-tests` before `--`.
Background commands have an 8 GiB limit (`command.memory_max_gib`) that `systemd-run` can only reduce, so use `/build:hand_made` for more memory.
Use this scope form for a smaller limit.

```sh
systemd-run --user --scope --collect -q -p MemoryMax=<cap> -- <command>
```

Each successful `start` creates a separate run, even for the same command and files.
Exit 3 means the caller has no registered worker route; only that exit permits attached execution.

For `herdr`, keep the pane and native session during detached work.
Results use the worker's native identity and observed pane.
Delivery reads the transcript and does not repeat a recorded result.
After a stop, a rerun can type a detached result twice without loss; add no check for the duplicate.
Stopped, blocked, closed, or uncertain workers' results go to their holder with the reason.
Unknown process evidence produces one anomaly line and permits no pane input.
Use the result without sending another dispatch prompt.

Dispatch that worker through `assign.sh --role implement --to <full worker name>` when it must act on the result.

When a decision makes a running or queued test, lint or build run useless,
cancel it in the same turn to free its memory and its place in the queue.
This applies when a phase is parked, a round fails, a newer tree replaces the
run's tree, or a result already in hand answers the question. No run finishes
only to complete a report.

- For a `detached_runs.py` run, run
  `~/.claude/scripts/lib/py ~/.claude/scripts/agents/detached_runs.py stop --reason "<why>" <record>` with its record in
  `${SESSION_DIR}/detached_runs/` (the `.json` beside its log) or its bare run id. It checks the
  supervisor and the command identity, so a reused pid is never hit, and stops
  the command's process group. The pass stays open.
  The worker receives the STOPPED result and the reason as its next message.
  The sender restores a parked worker for delivery.
- A detached `verify.sh` run uses the same record and command: `verify.sh`
  detaches through `detached_runs.py` and handles TERM to stop its step.
- Change the tests of a waiting run with `--replace <run number>` on `copies.py run` or `verify.sh`.
- Remove a waiting run or a kept place with `~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/queue_place.py withdraw <run number>`.
  The start message of the run shows the run number.
</WorkerRuns>

<WorkerLaunchFailure>
Read `~/.claude/docs/direct/launch_failure.md` in full when a dispatch fails.
</WorkerLaunchFailure>

<CodexDispatchWait>
Read `~/.claude/docs/direct/codex_dispatch_wait.md` in full when the director is Codex.
</CodexDispatchWait>

<BackgroundVerificationContract>
Run every `verify.sh` call as one plain command,
`bash ~/.claude/scripts/direct/verify.sh --session-dir "${SESSION_DIR}" <command> [<package>] [flags]`,
with no env prefix, redirect or trailing command: the settings allow rule
matches only that shape. The call detaches under <ToolingContract/>, and its
result message carries the exit code. For `verify.sh final`, `verify.sh` opens
its own progress window; tell the user what is running. Claude ends the turn
and resumes from the result message; Codex applies <CodexDispatchWait/>.
</BackgroundVerificationContract>


<CompactionContract>
- Apply <LongLivedWorkers/> to Codex worker compaction and overflow continuation;
  the rules below govern the unit director's own context.
- Do not maintain a handoff before the context hook requests one.
- When requested, write it in the repository and include the hook's fields plus
  `MODE`, `AUTO_WINDOW`, the last authorization, whether the user stopped
  progress updates, any live `DISPATCH_HANDLE`, any live
  `REVIEW_DISPATCH_HANDLE` with `EARLY_REVIEW` and `REVIEW_PASS`,
  `NEXT_ITEMS_PATH`, whichever tagged
  `PhaseReservationState` is live, any pending <PhaseEnd/> work, and any
  unresolved next-item approval, and any overlap sent to the showrunner and not
  yet answered: its holder ids, paths and answer choices. Exclude the
  handoff from review intent-to-add and commits.
- Never stop or delay work for compaction. Claude resumes from a live-dispatch
  notification; Codex remains in <CodexDispatchWait/>.
- A wait you cannot fill is the exception. With nothing left to do but wait on
  background work, end the turn; the Stop hook stands down there, and the
  wake-up request compacts on its own.
- After compaction, read this core in full. Read each stub file whose moment is live, and then the handoff. Restore live
  dispatches and state. Independently read and validate
  each open phase's `${PHASE_DIR}/delegated_phase_reservation_state.json` once coordination has
  reached a persisted state, including its durable `checkpoint_commit` when
  release confirmation is pending; the handoff, conversation, and the session
  mapping are never reservation-lifecycle memory. Delete the handoff only after
  checkpoint and any active release both succeed. A
  dispatch the handoff records as live but that is gone did not survive: resolve
  it per <FixDispatch/> before trusting any state it was supposed to have written.
- A real user decision may still end the turn after the Stop hook's one retry.
</CompactionContract>

<UserFacingText>
For every briefing, decision, progress update, review result, and report, read
and follow `~/.claude/docs/user_facing_explanation.md`. Reconstruct context for
the user; do not pass through internal review or tooling vocabulary. Never
measure work in lines of code, insertions, or file counts anywhere in that text
— describe what the code does, not how much of it there is.
</UserFacingText>

<ExplainOnDemand>
If the user is confused or asks for a reframe at any gate, preserve the gate and
read `~/.claude/docs/explain_on_demand.md`. Explain from concrete behavior and
real signatures, with problem/fix code examples where required. Explanation is
not authorization; restate the pending question afterwards.
</ExplainOnDemand>

<TypeDesignContract>
Read `~/.claude/docs/type_design.md`. Apply it in the main review and put it
under `## Type Design Contract` in every review, implementation, and fix
prompt. Copy it verbatim into opening prompts; any follow-up may instead point
to that file per <WritePromptContract/>.
</TypeDesignContract>

<WritePromptContract>
Read `~/.claude/docs/direct/write_prompt_contract.md` in full before writing any
implementation, fix, or review prompt. It also defines <PhaseTeam/>,
<CoordinationBoard/>, <BuildTokenContract/>,
<TeamFilePartition/>, and <RoleReassignment/>.
</WritePromptContract>

<VerificationContract>
Read `~/.claude/docs/direct/verification.md` in full before verification.
It also defines <VerificationNarration/>.
</VerificationContract>

<FindingsLedger>
Read `~/.claude/docs/direct/repair_rounds.md` in full when a review, gate, or verification result returns.
Read it before each repair dispatch.
It also defines <PassOwnership/>, <Synthesize/>, <FixDispatch/>.
</FindingsLedger>

<ProgressContract>
Before stating any ETA in a message, reply or notice, record it with
`progress_history.py eta --session-dir "${SESSION_DIR}" --time <HH:MM> --basis stated`
(`--basis checkpoint` for checkpoint notices, `--basis eta-command` for
`/unit:eta` and `/unit:eta_breakdown`). Pass `--phase-id <id>` to select the phase.
When several phases are open, the recorder requires a phase ID.
Use `<HH:MM>` for today in the user's zone.
Use `<YYYY-MM-DDTHH:MM>` for a later day.
State the time the recorder printed.

Before every Codex poll, set `${PROGRESS_INTERVAL_SECONDS}` from
`unit_progress_interval_seconds` in `~/.claude/config/direct.conf`.
It sets the Codex poll timeout. A missing or non-positive integer is an error;
tell the user to set it. No timer sends reports: a report comes only when
someone asks (2026-10-19).

Launcher work is a **pass**; unit-director work -- verification and smoke -- is
an **activity**. `verify.sh` opens and closes its own whenever it runs with
`--session-dir`; open one by hand for other unit-director work
with
`progress_history.py start-activity --session-dir "${SESSION_DIR}" --label <label> --activity <what>`
and close it with
`finish-activity --session-dir "${SESSION_DIR}" --status <status> --result <outcome>`.
Pass `--phase-id <id>` to both commands when several phases are open.
Set `UNIT_PHASE_ID` for a verification call that records an activity in a shared run.
Keep `--label` to one or two words -- it names the row -- and make `--result` the
short outcome that row should show: `pass`, `clean`, `no change`. Without one
the row can only say `done`, which reports that the window closed rather than
what it found. Activities sit beside passes and are invisible to `findings.py`,
which is why <PassOwnership/> forbids faking a pass for the same purpose.

<WaitRecord>
Record each wait and hold, so the units board names the reason. User, 2026-11-15.

- **Wait.** When work you could start waits for a person or for other work, record it:
  `progress_history.py start-wait --session-dir "${SESSION_DIR}" --kind <kind> --target <work> --by <who> --reason "<what lets it continue>"`.
  `<work>` is a plan phase id or a queue item's leading id. `<who>` is who keeps it waiting: `the user`, a showrunner, a unit.
  `<kind>` is `WaitingForUser` for a person's answer and `WaitingForSupplier` for other work.
- **Hold.** When done work is kept from the merge, record the same command with the done phase id as `--target`.
  `--reason` says until what: `the user checks the review page`. Use the `--kind` of whoever keeps it.
- Close the record with `progress_history.py finish-wait --session-dir "${SESSION_DIR}" --wait-id <id>` when the reason ends.
  `start-phase` of the target and the end of the run close it.
- The tools record waits for workers, gates, numbered copies, and build memory.
</WaitRecord>

A requested status check — `/unit:report`, or a user or showrunner asking —
emits <ProgressReport/> immediately, which `~/.claude/commands/unit/report.md`
defines in full. Read that file and follow it; a report written from memory of an
earlier read drops the byte-for-byte copy rule first. It also owns that report's
<EarlyReviewArm/> trigger point and the query that answers questions about work
already finished. A report never replaces the completion report: when work
finishes, report its result and current progress header.

A `conversation-pause:` message asks you to put its question to the user word for
word. Never answer it for them.

A pause of a session, a unit or the studio changes no List item: not its state, not its Paused mark, not its ETA status. The Paused mark is for one item that its owner sets aside for other work.
</ProgressContract>

<AuthorizationContract>
Read `~/.claude/docs/direct/authorization.md` in full when an action needs user authorization.
</AuthorizationContract>

`<DecisionEconomy/>` is defined by this import, shared with every session:

@~/.claude/docs/decision_criteria.md

<DecisionRouting>
For every decision raised by review, repair, or phase review:

- If the plan already defines behavior and only ordering is wrong, resequence,
  split, merge, or renumber phases; preserve scope, API, invariants, tests, and
  ownership. Update affected Work Orders and continue automatically.
- If current-phase correctness has at least two buildable unresolved answers,
  apply <DecisionEconomy/>; when the tradeoff survives it, a production unit files it
  with `/unit:question`; a director with no parent showrunner asks the user. End the turn with `decision:`.
- If only a later phase is affected, write a `**Pending decision:**` block using
  `~/.claude/docs/direct_plan_format.md`, report the deferral, and continue.
  That phase's pre-dispatch check will stop on it.
- If an alleged option cannot be implemented by the phase's actual structure,
  correct the plan instead of presenting it as a choice.
</DecisionRouting>

<ExecutionSteps>
Execute in order:

Apply <CoreContract/>, <TurnEndGate/>, <CompactionContract/>,
<UserFacingText/>, and <VerificationNarration/> throughout, and
<ProductionUnit/> when your staff parent is a showrunner.

The numbered steps below carry no turn boundaries. Consecutive steps run in one
turn unless <TurnEndGate/> authorizes a stop between them. Steps 1–8 apply to
all modes. Step 9 ends `single`; step 10 applies to loop and verbose.

1. <PrepareSession/>
2. <ComposeWorkOrder/>
3. <VerbosePrePhaseGate/> when required
4. <CoordinatePhaseReservation/>
5. <LaunchImplementation/>
6. <PhaseChecks/> at <DualReview/>. Beside the implementation pass's review, run
   <RunApplicationSmokeTest/> and <UXReview/> steps 1–3; open their rows and let
   the first <Synthesize/> gate them with the code findings.
7. <Synthesize/>
8. <RunApplicationSmokeTest/>, then <UXReview/>, unless step 6 ran them and no
   later change reached the app or the screen
9. `single`: <RunPhaseReview/>, <RunPhaseShrink/>, <ConsiderNextItems/>,
    <PhaseCleanup/> in full, then <RecordPhaseCompletion/> and end. It never
    commits or enters the remaining steps.
10. Loop and verbose: <PhaseEnd/>.
</ExecutionSteps>

<PhaseEnd>
Read `~/.claude/docs/direct/phase_end.md` in full when a loop or verbose
phase's gates pass. Follow its order through the next turn boundary.
</PhaseEnd>

<PrepareSession>
Run `bash ~/.claude/scripts/direct/prepare_session.sh` under
<ToolingContract/>. Capture `SESSION_DIR` and set `WORKING_DIR`.
`SESSION_DIR` is `/session/<unit>/unit`, and each piece of work has its folder beside it.
With an open run, the script prints the folder of that run. It also
records the open run in the director's staff row.
Run `end_session.sh` through <RunSummary/> or single-mode completion for every exit.

Read each path on the plan’s `> **Issues:**` line.
Run `~/.claude/scripts/lib/py ~/.claude/scripts/production/proposal_issue.py start <issue>` for each path.
The command sets the active stage for ordinary issues and proposals on the `source` route.
For a proposal on the `moved` route, use the original path or the List path.
The command reports the current List state and keeps it unchanged.

</PrepareSession>

<ComposeWorkOrder>
Read `~/.claude/docs/direct/compose_work_order.md` in full and apply it at the
start of every phase, before any prompt is written. It owns Work Order
validation, the `**Pending decision:**` re-test, mode parsing, the run start,
`${NEXT_ITEMS_PATH}` derivation, and both the direct-ready fast path and the
research fallback. Read it every time: a work order composed from memory is the
most common cause of a phase that builds the wrong thing.

If an initial verbose invocation contains a bounded-auto control, resolve
`AUTO_WINDOW` and run <AutoWindowBatchBriefing/> before
<CoordinatePhaseReservation/>. Otherwise
follow <AuthorizationContract/>.
</ComposeWorkOrder>

<PhaseReservationContract>
Read `~/.claude/docs/direct/phase_reservation.md` in full at phase start and checkpoint release.
Read it after compaction with a live reservation.
It also defines <RetainPhaseReservation/>, <CoordinatePhaseReservation/>.
</PhaseReservationContract>

<BerthDecisions>
Read `~/.claude/docs/direct/berth_decisions.md` in full when a cargo-berth decision applies.
</BerthDecisions>

<VerbosePrePhaseGate>
Read `~/.claude/commands/unit/brief.md` in full at every pre-phase gate,
briefing, or auto control, and before a phase report's types table. It also defines
<BriefingFreshness/>, <PhaseBriefing/>, <TypeTableCells/>, <CombinedWindowBriefing/>,
and <AutoWindowBatchBriefing/>. The user can invoke it as `/unit:brief`.
</VerbosePrePhaseGate>

<LaunchImplementation>
Read `~/.claude/docs/direct/launch_implementation.md` in full before the phase's
first dispatch, and again when that dispatch completes: steps 7-8 route its result.
</LaunchImplementation>

<ReviewDiffContract>
Before every broad or closure review, run `git status --short` and apply
`git add -N` to each new phase-created file so `git diff` contains it. Exclude
pre-existing untracked and unit-director-owned handoffs. Verify every created
file named by the worker is visible; stop if not. Capture the diff and status.
</ReviewDiffContract>

<EarlyReviewArm>
Read `~/.claude/docs/direct/early_review.md` in full before each implementation or fix dispatch.
</EarlyReviewArm>

<DualReview>
Read `~/.claude/docs/direct/dual_review.md` in full before writing any review prompt:
after an implementation or fix completes, and when <EarlyReviewArm/> arms. It also
defines <TeamReview/>, <ReviewPromptContract/>, <BroadReviewPrompt/>, and <ClosureReview/>.
</DualReview>

<DelegationResultFormat>
Use <UserFacingText/> and emit:

```
## Delegation Result

### Where things stand
[what now works and what verification established]

### What's left
[numbered plain-language issues: behavior/risk, frequency, fix cost]

### Reference
| # | Severity | File:line | Technical problem | Caught by |

### Reviewer disagreements
[only when present]
```

Summary and reference numbers must match. A reader should not need the plan,
diff, reviews, or finding ids.

**Close every delegation result and launch with the short progress report**
from <ProgressReport/>: phase and stage, ETA line, workers, summary, board link,
and wall clock. Copy the recorder's phase, stage, ETA and clock exactly. Include
the summary table in every report; include the round table only for
`/unit:report tables`.

Between windows, keep the recorder's `as of` and no-open-window lines. An
activity still open after its phase closes remains the stage. If the recorder
reports `No active phase to report`, continue without the progress report.
</DelegationResultFormat>

<UXReview>
Read `~/.claude/docs/direct/ux_review.md` in full before phase UX review or an application smoke test.
It also defines <RunApplicationSmokeTest/>.
</UXReview>

<RunPhaseReview>
Read `~/.claude/docs/direct/run_phase_review.md` in full once per phase.
In loop and verbose, apply it at <PhaseEnd/>'s point. In `single`, use
<ExecutionSteps/> step 9. The file also defines <RunPhaseShrink/>.
</RunPhaseReview>

<ConsiderNextItems>
Read `~/.claude/commands/unit/add_ons.md` in full and apply it at
<PhaseEnd/>'s point in loop or verbose; in `single`, use <ExecutionSteps/>
step 9. The unit director performs the assessment without another agent.
- After the move, handle each candidate under “Found work” for either plan format.
- Before the move, assess phased plans only. Write `apply` corrections and collect each add-on in `${NEXT_ITEMS_PENDING}`.
  Ask nothing during this assessment. Follow the `Class` and single-line reporting rules on each read.
</ConsiderNextItems>

<ReviewPendingAddOns>
Skip this step after the owner moves.
Defined in `~/.claude/commands/unit/add_ons.md`; read it in full before
each run. It walks accumulated add-ons through `/adhoc_review` with
`current / next / drop`, only at an interactive point and only when
`${NEXT_ITEMS_PENDING}` is non-empty. It is the one route by which an add-on
reaches the plan or `${NEXT_ITEMS_PATH}`. The user can invoke the same file as
`/unit:add_ons`.
</ReviewPendingAddOns>

<CheckpointCommit>
Read `~/.claude/commands/unit/checkpoint.md` in full and apply it once
per completed loop or verbose phase at <PhaseEnd/>'s point. `single` never
commits.

This is durable state with no cheap undo, so read the whole contract before
acting on any part of it, and read the reservation record from disk. A value
remembered from conversation, taken from the harness session mapping, or
re-derived from current `HEAD` is not proof and will silently accept the wrong
checkpoint. The user can invoke the same file as `/unit:checkpoint`.

The phase does not complete until the reservation release is confirmed, so a
failed or busy release applies <RetainPhaseReservation/> rather than a
retry. <PushCheckpoint/> runs only after that release; a failed push never
fails the checkpoint.
</CheckpointCommit>

<ShrinkCommit>
Read `~/.claude/commands/unit/checkpoint.md` in full and apply it at
<PhaseEnd/>'s point in loop and verbose. It commits the plan doc and an approved
`${NEXT_ITEMS_PATH}` change, then runs <PushCheckpoint/>. It owns no
reservation and calls no release. When a next phase is running, its first
plan-doc edit acquires that phase's reservation in an enrolled repository.
</ShrinkCommit>

<PhaseCleanup>
Apply <LongLivedWorkers/> to close idle panes and retain worker rows for the next phase.

For each phase, stop each Claude Agent helper and end finished launchers.
Shut down every Hana or example app this phase launched. Never touch what another session started.
Mid-phase, stop each helper once its result is read and each app once no step
uses it.

In `single`, run both cleanup halves under <ExecutionSteps/> step 9.
At <PhaseEnd/>'s review-prose cleanup point, run
`bash ~/.claude/scripts/direct/clear_phase_review.sh "${SESSION_DIR}" <phase-id>`.
It removes only the completed phase's review prose; structured progress
history remains.
User, 2026-10-03.
</PhaseCleanup>

<RecordPhaseCompletion>
In loop and verbose, run at <PhaseEnd/>'s point; in `single`, follow
<ExecutionSteps/> step 9. Call `progress_history.py finish-phase
--session-dir "${SESSION_DIR}" --status completed`, adding `--phase-id <id>`
while another phase is open.

`finish-phase --status completed` clears a `RepositoryNotEnrolled` or
`EnrolledAwaitingFirstTouch` state file by itself; delete nothing by hand.
`Active` must already have been replaced by
`CheckpointCommittedAwaitingReleaseConfirmation`, and that pending state must
already have been cleared by the validated successful release. If either state
survives, the phase is not complete and this section must not run.

In `single`, also run <RunAsBuilt/>, then run `finish-run --status completed`,
apply <RetainPhaseReservation/>, report that no checkpoint release was
attempted, run `bash ~/.claude/scripts/direct/end_session.sh`, and end. Other
modes continue.
</RecordPhaseCompletion>

<VerbosePostPhaseReport>
Read `~/.claude/commands/unit/phase_report.md` in full and apply it
after a completed verbose phase outside an auto window. Inside an active window,
emit no per-phase report; when the window's last phase completes, emit one
combined report instead. That file defines this contract,
<CombinedWindowReport/>, and <RemainingWorkOutlook/>. Never compose the report
from memory of an earlier read — the phase count and the closing control line
are what go missing. The user can invoke the same file as
`/unit:phase_report`.
</VerbosePostPhaseReport>

<VerbosePostPhaseGate>
Skip when no todo phase remains or an auto window continues. Otherwise run
<ReviewPendingAddOns/>, then ask:

`Reply \`continue\` when you are ready to review the next phase's pre-phase briefing, \`auto next N phases\` or \`auto through phase X\` to open a window, or \`stop\` to end the run.`

`continue` authorizes only composing that briefing. An auto control accepts the
outlook in <RemainingWorkOutlook/> and applies <BriefingFreshness/>: the covered
phases are unbriefed here, so it routes to <AutoWindowBatchBriefing/>, which
briefs each one and gates once before any dispatch. A window the user sizes
differently from the recommendation is authoritative. `stop` ends through
<RunSummary/>. `proceed`, `approved`, questions, or discussion do not advance;
answer from the completed report and preserve the gate.
</VerbosePostPhaseGate>

<NextPhase>
Use the headings of the current plan to select its steps.
`plan_tool.py format` identifies the owner's work source only.

A plan with `### Phase` headings keeps all phased plan steps, even if the owner moves to the List.
At the next <PhaseEnd/> boundary, choose the next todo phase.
When no todo phase remains, complete the plan in this order.

1. Run <FinalGate/>.
2. Run <RunAsBuilt/>.
3. Run the final <PeriodicCI/> point.
4. Run <CICleanup/>.
5. Run <RunSummary/>.

After the summary, a moved owner uses steps 1 to 4 below.
A plan with `### Item` headings is sequenced. Its end does not trigger <FinalGate/> or end the run.
For a sequenced plan or a moved owner without a current plan, use these steps.
The session start shows the queue rows. Never start work from a saved copy.

1. Read `the_list.py queue --owner <staff id>` before each start.
   Read it again after any of these messages.
   - “Item <n> can start: <title>”
   - “Start L<n>: <title>”
   - “You are the producer of item <n>: <title>”
   - “New Task List item <n>. You are the assignee.”
2. Continue the first row with `continue` that has work for you.
   Skip rows with the step `merging` or `proving`.
3. Otherwise, run `the_list.py take L<n>` for the first row with `take`.
   Start the item only if the command prints `L<n> Working`.
   After `not taken`, read the queue again.
   If the same row still shows `take`, report the row and the printed text to the showrunner.
   Do not repeat that take. For a different result, use the new rows from step 2.
   If no row offers `take`, use the first design action.
   - For `take-design`, run `the_list.py design-take --id L<n> --run <design run>`.
   - For `continue-design`, continue the design of that item.
4. If no row has an action for you, report that no work is ready.
   End the turn with a wait per <WaitRecord/>.

The tools record Writing, Reviewing, Testing, Merging and Proving. Never type a step.
See “Unit work queue” in `docs/as-built/showrunner-automation.md`.

For `next N`, decrement after completion and clear at zero. For `through X`,
clear after X. In verbose mode outside an active window, use <PhaseEnd/>'s
report and gate.

For loop or an active auto window, reset `REVIEW_PASS=0` and smoke to
`not_run`. Run <PeriodicCI/> when a CI point is due, after the shrink commit
per <PhaseEnd/>, and repair a red result before
dispatching. Announce the next phase, run
<ComposeWorkOrder/>, <VerbosePrePhaseGate/> when required,
<CoordinatePhaseReservation/>, and <LaunchImplementation/>. Its
`start-phase` runs before dispatch.
Every return rechecks Pending decisions.
</NextPhase>

<FinalGateCommit>
Read `~/.claude/docs/direct/final_gate_commit.md` in full at the final gate or when a `single` task finishes.
It also defines <FinalGate/>, <RunSummary/>, <RunAsBuilt/>, and <AsBuiltCommit/>.
</FinalGateCommit>

<RunAsBuilt>
Defined in `~/.claude/docs/direct/final_gate_commit.md`; read it in full at a complete
run's end, including a finished `single` task, then apply <AsBuiltCommit/>.
</RunAsBuilt>

# Work without workers

Launchers run `check-launch`, `start-pass`, and `finish-pass` through `scripts/direct/pass_record.py`.

<NoWorkerMode>
You write the code, the tests and the repairs yourself.
Run at most one subagent at a time, and only to do a review or to run tests. The limit includes UX and style reviews.
Where another contract gives other work to a worker or a helper, do that work yourself.
Merge operations follow `commands/unit/merge.md`.
Outside the Hana repository, a subagent that did not write the code does each review.
Your main review of <DualReview/> does not replace the subagent review.
If a notice or a tool tells you to do the reviews yourself, follow this document.
Do not edit the reviewed files while a review runs.
Start each subagent in the background. Do not use worktree isolation in the `~/.claude` repository.
A subagent does not commit, push, merge or send messages. Put this rule in its prompt.
In the Hana repository, run no subagents: do the reviews yourself too, until nate says more.
There, do each subagent step below yourself. Use the label `Direct review` for reviews.
User, 2026-12-26: "units may only have at most one subagent at a time if they are authorized to work - and that is only to do reviews and tests - otherwise units are to write their own code".
User, 2026-12-23: "if you are working on anything in Hana repo please don't run any subagents".

Keep the normal scope, authorization, reservation, verification, and checkpoint gates.
Use the existing run.
Apply <PrepareSession/> when no run remains.

The no-capacity broadcast stops every Codex worker on the machine; you stop none yourself.
`worker_capacity.py` sends you one stop report when it changed a worker of yours.
While the mode stays on, the stop runs again every `no_worker_stop_repeat_minutes`.
You get a new report only when its text changes. A worker that ends later has its pane closed.
A dead worker's pane that waits only for its DONE line closes too, unless a detached run is live. Its result records stay.
- `Stopped` names each worker whose process it stopped.
- `Passes ended as canceled` names each worker whose open pass it ended. Do the rest of that work in the same worktree; do not redispatch the pass.
- `Pass stays open` names a pass that it could not end, with the cause. Tell your showrunner.
- `Detached run continues` names a run that is not stopped, with its result file and its log. Its result comes to you when the run ends; it starts no worker.
- `Not proved stopped` names a worker that can still run. Send it no work; your showrunner gets the same fault.
- `Pane stays open` names a stopped worker's pane that did not close, with the cause. A pane that a detached run keeps closes when that run ends. Your showrunner gets the same fault.
- `Pane close is uncertain` names a pane close that did not finish. Your showrunner gets the same fault.
Claude workers are not stopped. The workers-back notice starts no worker; your next assign starts it.
`assign.sh` refuses every assignment while the mode is on. A style refill prints one line for each ticket that you do yourself.

Use `PY=~/.claude/scripts/lib/py` and `DIRECT=~/.claude/scripts/direct` in the commands below.
Run them from `${WORKING_DIR}` with the normal phase ID and paths.

1. Open the phase before editing:

   ```sh
   "$PY" "$DIRECT/progress_history.py" start-phase --session-dir "${SESSION_DIR}" --phase-id "<id>" --phase-title "<title>" --work-order-file "${PHASE_DIR}/implementation_prompt.md"
   "$PY" "$DIRECT/phase_reservation.py" claim --session-dir "${SESSION_DIR}" --phase "<id>" --repo "${WORKING_DIR}"
   ```

   For a sequenced plan, use `start-phase --phase-id <number> --phase-title "<title>" --item L<number>`.
   Keep `--session-dir` and `--work-order-file`. Omit `--plan-doc`.
   Keep the Work Order and authorized paths in `${PHASE_DIR}/implementation_prompt.md` and `${PHASE_DIR}/files` before the claim.
   `claim` records `phase_baseline` and `progress_baseline_status` without a worker pass.
   Retain any baseline from an earlier launch of this phase.
2. Record the implementation as an activity:

   ```sh
   "$PY" "$DIRECT/progress_history.py" start-activity --session-dir "${SESSION_DIR}" --label "Direct implementation" --activity "Implement phase <id> without workers"
   ```

   Write the code and the tests of the Work Order in the authorized paths.
   Run the Work Order's verification under <VerificationContract/>.
   Finish the activity with `progress_history.py finish-activity --session-dir "${SESSION_DIR}" --status completed --result "<actual result>"`.
   Use `error` for a failed activity.
   Never call `start-pass` or `finish-pass` to represent this work.
   Those commands require a launcher; an activity does not create a worker pass.
3. Prepare the normal <ReviewPromptContract/> inputs from the phase baseline and current tree.
   Start one fresh subagent. It covers the `adversary` and `contract` lenses in one pass.
   Add the `rerun` lens to the same pass when <DualReview/> requires it.
   Write one prompt with the questions of each lens. Omit the paragraph about other reviewers from <BroadReviewPrompt/>.
   Give it `config/review/code.md`, the Work Order, the diff and the paths.
   Save the review result under `${PHASE_DIR}`.
   Keep this reviewer for steps 4 and 5, then stop it. If it is not available, start one new subagent that did not write the code.
   In the checkpoint notice, name what a subagent reviewed and what it did not review.
   Before you dispatch a subagent review, note the time with `date -Iseconds`.
   That time is its `--started-at` value.
   Record the review after it returns, with its real start and end times:

   ```sh
   "$PY" "$DIRECT/progress_history.py" start-activity --session-dir "${SESSION_DIR}" --label "Subagent review" --activity "<its lenses and what it reviewed>" --started-at "<its start, ISO with zone>"
   "$PY" "$DIRECT/progress_history.py" finish-activity --session-dir "${SESSION_DIR}" --finished-at "<its end, ISO with zone>" --result "<result>"
   ```

   The back-dated `start-activity` closes the open director activity.
   If that work continues, start its activity again.
   Record each subagent finding with `findings.py open ... --caught-by worker`.
4. Record findings through <FindingsLedger/> and run its existing commands:

   ```sh
   "$PY" "$DIRECT/findings.py" gate --session-dir "${SESSION_DIR}" --phase "<id>"
   "$PY" "$DIRECT/findings.py" dispatch --session-dir "${SESSION_DIR}" --phase "<id>" --covers "<complete batch>" --accepted-checks "<checks or none: reason>"
   ```

   Use `dispatch` only for the gate's repair batch.
   This command records the batch without launching a worker.
   Keep its existing routing, review, and accepted-check requirements.
   Repair the batch yourself. Then record `findings.py landed --session-dir "${SESSION_DIR}" --phase "<id>"`.
   Give the same reviewer the repair diff and the three questions of <ClosureReview/>. It checks the changed lines only.
   Finish this closure review before `findings.py verdict --session-dir "${SESSION_DIR}" --phase "<id>" --id "<finding>" --state accepted --evidence "<repair and checks>"`.
   Repeat the gate until it reports `converged`.
   The gate accepts zero worker passes.
5. Complete owed style review through the manual <StyleReview/> entry point:

   ```sh
   "$PY" ~/.claude/scripts/lint/style_review.py prepare --working-dir "${WORKING_DIR}" --since "<phase_baseline>" --phase-dir "${PHASE_DIR}" --prompt "<empty prompt outside the repository>" --directory-file "${PHASE_DIR}/style-input-directory"
   ```

   When no other subagent runs, give the returned input directory's `prompt.md` to the reviewer of step 3 as its next assignment.
   Save its marked result outside the repository.
   Capture it with `style_review.py finish --input-dir "<returned directory>" --result "<saved result>" --dispatch-code 0`.
   Preparation records `Off` and `No changes to review` itself.
   This command accepts a director process and needs no worker pass.
6. Complete smoke, UX, phase review, and shrink under their existing contracts.
   Use one subagent for each review where those contracts normally dispatch a worker or a helper, one review after the other.
   Apply <CheckpointCommit/> after the required checks and converged findings.
   Run `phase_reservation.py record-active --session-dir "${SESSION_DIR}" --phase "<id>"` before its reservation checks.
   Stage the final tree and run `verify.sh doc` immediately before each Cargo checkpoint.
   Record the successful commit with `progress_history.py checkpoint --session-dir "${SESSION_DIR}" --phase "<id>" --commit "<full hash>"`.
   This command requires the open phase and commit hash, with no worker pass requirement.
   It refuses a hash that is not a commit in the phase's working dir, and it prints the checkpoint event id.
   To cancel a wrong checkpoint event, run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py void-checkpoint --session-dir "${SESSION_DIR}" --event-id "<event id>" --reason "<reason>"`.
   Complete reservation release and push through <CheckpointCommit/>.
7. Finish the phase with `progress_history.py finish-phase --session-dir "${SESSION_DIR}" --phase-id "<id>" --status completed`.
   Keep broadcast-on mode through later phases until the workers-back notice arrives.
   Clear self-on mode at the next phase start.
   Try a normal assign.
</NoWorkerMode>

# Work without workers

Launchers run `check-launch`, `start-pass`, and `finish-pass` through `scripts/direct/pass_record.py`.

<NoWorkerMode>
Subagents do the work of the workers.
Give each worker role to a subagent: code, tests, repairs, adversary review, contract review, style review and phase review.
Where another contract uses `assign.sh` or a worker, start a subagent instead.
Merge operations follow `commands/unit/merge.md`.
Outside the Hana repository, never review your own work.
A review comes from a fresh subagent that did not write the code. A review never goes to the writer.
You still do the main review of <DualReview/>. It does not replace a subagent review.
If a notice or a tool tells you to do the work yourself, follow this document.
Use a new subagent for each new item or phase. A repair of its own work continues the same subagent.
Start each subagent in the background. Do not use worktree isolation in the `~/.claude` repository.
A subagent does not commit, push, merge or send messages. Put this rule in its prompt.
In the Hana repository, run no subagents: the director does the work itself, reviews included, until nate says more.
There, do each subagent step below yourself. Use the label `Direct implementation` for code and `Direct review` for reviews.
User, 2026-12-23: "use this opportunity to use subagents as your workers".
User, 2026-12-23: "if you are working on anything in Hana repo please don't run any subagents".
User, 2026-12-24: "even if units are using subagents they should still have subagents doing the work that workers were doing - same responsibilities".

Keep the normal scope, authorization, reservation, verification, and checkpoint gates.
Use the existing run.
Apply <PrepareSession/> when no run remains.

The no-capacity broadcast stops every Codex worker on the machine; you stop none yourself.
`worker_capacity.py` sends you one stop report when it changed a worker of yours.
While the mode stays on, the stop runs again every `no_worker_stop_repeat_minutes`.
You get a new report only when its text changes. A worker that ends later has its pane closed.
A dead worker's pane that waits only for its DONE line closes too, unless a detached run is live. Its result records stay.
- `Stopped` names each worker whose process it stopped.
- `Passes ended as canceled` names each worker whose open pass it ended. Give the rest of that work to a subagent in the same worktree; do not redispatch the pass.
- `Pass stays open` names a pass that it could not end, with the cause. Tell your showrunner.
- `Detached run continues` names a run that is not stopped, with its result file and its log. Its result comes to you when the run ends; it starts no worker.
- `Not proved stopped` names a worker that can still run. Send it no work; your showrunner gets the same fault.
- `Pane stays open` names a stopped worker's pane that did not close, with the cause. A pane that a detached run keeps closes when that run ends. Your showrunner gets the same fault.
- `Pane close is uncertain` names a pane close that did not finish. Your showrunner gets the same fault.
Claude workers are not stopped. The workers-back notice starts no worker; your next assign starts it.
`assign.sh` refuses every assignment while the mode is on. A style refill prints one line for each ticket that you give to a subagent.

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
   "$PY" "$DIRECT/progress_history.py" start-activity --session-dir "${SESSION_DIR}" --label "Subagent code" --activity "Implement phase <id> without workers"
   ```

   Give the Work Order, the authorized paths and the worktree path to a new subagent. It writes the code and the tests.
   Run the Work Order's verification under <VerificationContract/> yourself.
   Finish the activity with `progress_history.py finish-activity --session-dir "${SESSION_DIR}" --status completed --result "<actual result>"`.
   Use `error` for a failed activity.
   Never call `start-pass` or `finish-pass` to represent subagent work.
   Those commands require a launcher; an activity does not create a worker pass.
3. Prepare the normal <ReviewPromptContract/> inputs from the phase baseline and current tree.
   Start one fresh subagent for the `adversary` lens and one for the `contract` lens.
   Add one for the `rerun` lens when <DualReview/> requires it.
   Give each one `config/review/code.md`, the Work Order, the diff and the paths.
   Save each review result under `${PHASE_DIR}`.
   In the checkpoint notice, name what a subagent reviewed and what it did not review.
   Before you dispatch a subagent review, note the time with `date -Iseconds`.
   That time is its `--started-at` value.
   Record the review after it returns, with its real start and end times:

   ```sh
   "$PY" "$DIRECT/progress_history.py" start-activity --session-dir "${SESSION_DIR}" --label "Subagent review" --activity "<its lens and what it reviewed>" --started-at "<its start, ISO with zone>"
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
   Keep its existing routing, Astra, and accepted-check requirements.
   Give the batch to the subagent that wrote the code: send it a message, so its conversation continues.
   If that subagent is not available, give the batch to a new subagent. Then record `findings.py landed --session-dir "${SESSION_DIR}" --phase "<id>"`.
   In this mode, a fresh subagent does the closure review of each repair before `findings.py verdict --session-dir "${SESSION_DIR}" --phase "<id>" --id "<finding>" --state accepted --evidence "<repair and checks>"`.
   Repeat the gate until it reports `converged`.
   The gate accepts zero worker passes.
5. Complete owed style review through the manual <StyleReview/> entry point:

   ```sh
   "$PY" ~/.claude/scripts/lint/style_review.py prepare --working-dir "${WORKING_DIR}" --since "<phase_baseline>" --phase-dir "${PHASE_DIR}" --prompt "<empty prompt outside the repository>" --directory-file "${PHASE_DIR}/style-input-directory"
   ```

   Give the returned input directory's `prompt.md` to a fresh subagent as its assignment.
   Save its marked result outside the repository.
   Capture it with `style_review.py finish --input-dir "<returned directory>" --result "<saved result>" --dispatch-code 0`.
   Preparation records `Off` and `No changes to review` itself.
   This command accepts a director process and needs no worker pass.
6. Complete smoke, UX, phase review, and shrink under their existing contracts.
   Use a fresh subagent for each review where those contracts normally dispatch a worker.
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

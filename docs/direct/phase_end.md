# Phase end

Read at the point of use from `/unit:direct`. Defines `<PhaseEnd/>` in full.

**Read when:** a loop or verbose phase's gates pass. `single` keeps its order in
`commands/unit/direct.md` and never commits.

Pointing files: `commands/unit/direct.md`, `commands/unit/checkpoint.md`,
`docs/direct/run_phase_review.md`, `docs/production_format.md`,
`commands/unit/add_ons.md`, `commands/plan/shrink.md`, and
`commands/plan/phase_review.md`.

<PhaseEnd>
If the plan is outside the repository, edit it in place.
Do not stage the outside plan or its `-next.md` file.
Skip the shrink commit for an outside plan.

Style ticket completion uses <StyleTicketEnd/> in `docs/direct/style_unit.md`.

Run these steps in order for each completed loop or verbose phase:

1. **Code commit.** Run <CheckpointCommit/> for the phase's code, tests, and
   plan doc. Keep the Work Order in place. The checkpoint releases the
   reservation, runs <PushCheckpoint/> and prints the `review-trial` line.
2. **Code ready notice.** Before sending <ProductionUnit/> item 3's checkpoint
   notice, run
   `~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py eta --session-dir <SESSION_DIR> --phase-id <next> --time <HH:MM> --basis checkpoint`.
   `<HH:MM>` means today in the user's zone; an ETA on a later day takes
   `<YYYY-MM-DDTHH:MM>`. State the time the recorder printed. Its hash is
   mergeable now;
   `Phase <next> ETA` counts from this commit.
   Outside a production, report
   `Checkpoint <short hash> — phase N: <title>.`.
3. **Plan review.** Run <RunPhaseReview/> before the next phase's Work Order is
   used. A defect found in the committed phase becomes a follow-up phase
   inserted next under `/plan:to_phased_plan` → <PhaseNumbering/> and runs next.
   A source-comment edit made by the review stays in the tree for the next
   phase's checkpoint commit; with no todo phase left, <FinalGateCommit/>
   carries it. The review launches with `--phase <id>`, which needs the phase
   open: its `finish-phase` in step 5 waits until this review has finished,
   also beside a running phase.
4. **Add-on check.** Run <ConsiderNextItems/>.
5. **Worker cleanup and completion.** Run the worker half of <PhaseCleanup/> before the next launch.
   Retain the staff rows of pane workers under <LongLivedWorkers/>. The next phase starts an empty conversation.
   Then run <RecordPhaseCompletion/>, including `finish-phase` and deletion of the
   inactive reservation state file before the next phase writes its own.
   Then run `~/.claude/scripts/lib/py ~/.claude/scripts/lib/pass_end.py --session-dir <SESSION_DIR>`.
   It lists the unit's idle numbered copies and finished run scratch for removal by hand, and removes nothing.
   Send a printed `removal list:` path to the showrunner.
   When the phase used its own model worktree and the merge notice says the phase is on main, run `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish <path>`.
   Exit 0 means the checkout, its build output and both branches are gone.
   Exit 3 means a pushed branch is not on main: send the printed line to the showrunner for the staff member that the line names.
   Exit 4 means uncommitted work: file the printed line as a question for nate.
   Exit 1 prints the reason the worktree stays.
   Use a distinct short name `p<phase id>` for each phase.
6. **Next launch.** In loop mode or an active auto window with a next phase,
   run <NextPhase/> through that phase's <LaunchImplementation/>. The review has
   settled its Work Order; the phase's workers do not edit the plan doc.
7. **Shrink beside the workers.** For a sequenced plan, check all pending items per <RunPhaseShrink/> in `docs/direct/run_phase_review.md`.
   Defer each shrink until the List shows Delivered or Closed for that item.
   Open a `progress_history.py` activity labelled `shrink`. In an enrolled repository, make the shrink's first plan-doc
   write with the Edit tool, so the edit hook claims the plan doc for the
   running phase's reservation; a write from a script is never claimed. Run
   <RunPhaseShrink/> on the completed phase, then <ShrinkCommit/>,
   then <ProductionUnit/> item 3's shrink notice when applicable. Run the
   review-prose half of <PhaseCleanup/> (`clear_phase_review.sh`), close the
   activity with `--status completed`, and, when workers are running, end the
   turn holding on them. <DispatchContract/> allows this synchronous work after
   launch besides the main review.

Use the headings of the current plan.
For `### Item` headings, use <NextPhase/> even at the end of the sequenced plan.
For `### Phase` headings, finish the phased plan even if the owner moves to the List.
When no todo phase remains, run step 7.
Then follow <NextPhase/> from <FinalGate/> in `docs/direct/final_gate_commit.md` through <RunSummary/>.
After the summary, a moved owner reads the List per steps 1 to 4 of <NextPhase/>.
When a <PeriodicCI/> point is due (outside a production), run step 7 before
step 6, so CI runs on a clean tree; then the CI point, then step 6.
When a todo phase remains but verbose mode is outside an auto window, run step
7 without a launch, then
<VerbosePostPhaseReport/> and <VerbosePostPhaseGate/>. Nothing starts before
`continue` or a new auto control.

A failed structural check in <RunPhaseShrink/> blocks only <ShrinkCommit/>.
Close the activity with `--status error`, keep the workers running and the review
prose intact, and repair the shrink before the next checkpoint. That checkpoint
refuses an earlier `done` phase with a Work Order. The shrink owns no
reservation and never releases the next phase's.

A compaction handoff written while the shrink, its commit, or its notice is
pending names the completed phase.
</PhaseEnd>

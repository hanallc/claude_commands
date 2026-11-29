# Phase process and document pipeline

This document maps the current process. It records its cost and its known problems.
It does not approve a change to that process.

Source plan: [sdlc-phases.md](sdlc-phases.md), Decisions and Phase 1.
Repair rounds, phase meaning in run records, and fix time per phase belong to
fix-rounds-unit. The baseline now reads its `scripts/history/rounds.py`.
Fix costs appear as worker time apart from phase wall-time shares.
This scope comes from the sdlc showrunner through the unit director, 2026-10-20.
Who designs and who reviews belongs to guilds-unit. Responsibilities and names
belong to roles-unit. A proposal that reaches those areas goes through the showrunner.
Every process change needs the user's approval before a live process file changes.

## Map

The phase table follows `commands/unit/direct.md`, `<ExecutionSteps/>`, and
`docs/delegate/phase_end.md`, `<PhaseEnd/>`. It describes loop and verbose mode.
Conditional steps say when they run. A tag in this table is a literal contract
name, not a new step or a proposed rule.

The map shows the current phase contract. The baseline uses the phase start and
finish events that exist in the run records. One run record can hold more than
one plan phase, so a recorded interval is not proof of one completed plan phase.
The measure uses phase meaning and fix costs from `scripts/history/rounds.py`.
It keeps no second store of those facts. It excludes mixed phases from per-phase
costs and reports open phases apart. In this window, mixed n=31 and open
unmixed n=81. Do not compare the changed counts with Phase 1 as a saving.
Source: Baseline, exclusion note; fix-rounds-unit via the sdlc showrunner, relayed
by the unit director, 2026-10-20.

The recorder opens a phase just before dispatch. Work Order compose and its gates
come before that boundary. For a later phase, their elapsed time can appear in
the gap from the prior `phase_finished` to the next `phase_started`. The first
phase has no prior phase gap. The doc pipeline records run start to first phase
start. The director-token table can allocate only turns that its source maps to
a phase. These boundaries prevent a separate claim about compose time when the
source has no such interval.

In the baseline column, `pass: implementation`, `pass: test`, and `pass: review`
mean rows mapped by `scripts/history/history.py`, `PASS_STAGE`. The fix row names
fix-rounds-unit's source and reports worker time apart. Activity names pass
through that file's `_clean_label`; aliases such as `fold` become `plan update`.
An activity exists only when it was recorded. `director time` is the time inside
the phase that no recorded pass or activity covers. It is not proof that the
director worked for the whole interval. When distinct labels overlap, the measure
shares their elapsed seconds equally. Parallel workers with the same label count
once. These are allocated wall-time costs; they are not each worker's full time.

| Step, in order | Defining file and tag | Runs it | Reads | Writes | Baseline row or boundary |
| --- | --- | --- | --- | --- | --- |
| 1. Compose the Work Order | `docs/delegate/compose_work_order.md`, `<ComposeWorkOrder/>`; `docs/delegate/write_prompt_contract.md`, `<WritePromptContract/>` | Director; Work Order validator and recorder | Target Work Order, Delegation Context, prior constraints, command amendments, Pending decisions; fallback reads enough code to fill a missing plan | Validated phase prompt, resolved decision edits, run record, next-items path | `Phase end through next Work Order → phase end to next phase start`; for the first phase, `Doc pipeline summary → run to first phase`. `Director tokens summary → before first pass share` is a proxy inside the phase; compose before start is not isolated |
| 2. Brief and obtain the required authority | `commands/unit/brief.md`, `<VerbosePrePhaseGate/>`, `<BriefingFreshness/>`, `<AutoWindowBatchBriefing/>`; `commands/unit/direct.md`, `<AuthorizationContract/>` | Director; user when a gate applies | Current Work Orders, allowed mode and auto window, pending add-ons | Briefing and accepted window; decisions in their Work Orders | `Phase end through next Work Order → phase end to next phase start`; first-phase case: `Doc pipeline summary → run to first phase`. Separate briefing cost: `not recorded`; source would be a briefing activity in `scripts/direct/progress_history.py` |
| 3. Check production gates and merge the merge branch | `docs/production_format.md`, `<ProductionUnit/>` items 5–6 | Director; git | Production doc, gate checkpoint ancestry, origin merge branch | Updated unit tree; conflict fixes and their verification when needed | `Phase end through next Work Order → phase end to next phase start`. Separate gate and merge cost: `not recorded`; source would be gate and merge activities in `scripts/direct/progress_history.py` |
| 4. Coordinate the phase reservation | `commands/unit/direct.md`, `<CoordinateDelegatedPhaseReservation/>`, `<DelegatedPhaseReservationContract/>` | Director; coordination scripts | Validated Work Order paths, repository enrollment, durable phase reservation state | Phase reservation state or a reported refusal; exact paths are claimed on first edit | `Phase end through next Work Order → phase end to next phase start`; first-phase case: `Doc pipeline summary → run to first phase`. Separate reservation cost: `not recorded`; source would be a reservation activity in `scripts/direct/progress_history.py` |
| 5. Save the baseline and open the phase | `docs/delegate/launch_implementation.md`, `<LaunchImplementation/>` steps 1–2; `commands/unit/direct.md`, `<PassOwnership/>` | Director; recorder | Git HEAD and status, original phase prompt, outgoing phase state | `phase_baseline`, `progress_baseline_status`, `phase_started` record | `Phase steps → phase wall` begins at `phase_started`; `Doc pipeline summary → run to first phase` ends there |
| 6. Assign and dispatch both slots | `docs/delegate/launch_implementation.md`, `<LaunchImplementation/>`; `docs/delegate/write_prompt_contract.md`, `<PhaseTeam/>`, `<TeamFilePartition/>`, `<RoleReassignment/>`, `<PhaseMesh/>`, `<CoordinationBoard/>` | Director; launchers | Workers field, disjoint file sets, open workers, agent config, complete prompts | Slot prompts, role posts, launcher-owned pass records | `Phase steps → pass: implementation` and `pass: test`, by assigned kind; a second writer records `pass: implementation` |
| 7. Write the change and its tests; run listed checks | `docs/delegate/write_prompt_contract.md`, `<WritePromptContract/>`; `commands/unit/direct.md`, `<VerificationContract/>`, `<WorkerRuns/>`; `docs/delegate/phase_checks.md`, `<PhaseChecks/>` | Workers; verification scripts | Specification, owned files, named code and exact verification lines | Code, tests, check results, slot summaries, terminal worker status | `Phase steps → pass: implementation`, `pass: test`, and `activity: Verification`; a recorded check can overlap its pass |
| 8. Arm an early reviewer when the trigger applies | `commands/unit/direct.md`, `<EarlyReviewArm/>`; `docs/delegate/dual_review.md`, `<BroadReviewPrompt/>` early form | Director; reviewer; launcher | Partial diff, specification, progress trigger; later final diff | Provisional read, then final review findings | `Phase steps → pass: review`; it can overlap `pass: implementation`. A separate early-review row is `not recorded`; source would be a labeled review interval in `scripts/direct/progress_history.py` |
| 9. Review the full change and style | `docs/delegate/dual_review.md`, `<DualReview/>`, `<TeamReview/>`, `<ReviewPromptContract/>`; `docs/delegate/phase_checks.md`, `<PhaseChecks/>`; `commands/unit/style_review.md`, `<StyleReview/>` | Two review lenses; director for main review and style | Complete diff from saved baseline, untracked files, specification, affected callers; director alone reads slot summaries | Lens findings, main findings, style report, ledger entries for style | `Phase steps → pass: review` and uncovered `director time`. Separate style cost: `not recorded` in this summary; source would be a style activity in `scripts/direct/progress_history.py` |
| 10. Run application smoke and collect design checks where applicable | `commands/unit/direct.md`, `<RunApplicationSmokeTest/>`, `<UXReview/>`, `<ExecutionSteps/>` step 6 | Director; app; design reviewer | Changed runtime paths, real product, UX guide, shots of every changed state | Action and result, screenshots, design verdict, defect findings or exact deferred action | `Phase steps → activity: smoke`, `activity: Mac smoke`, and `activity: UX review`; uncovered work falls in `director time` |
| 11. Combine findings and choose the ledger's next action | `commands/unit/direct.md`, `<Synthesize/>`, `<FindingsLedger/>`, `<DelegationResultFormat/>`, `<DecisionRouting/>` | Director; findings script | All landed reviews, smoke and design findings, existing finding ids, applicable decision rules | One deduplicated set, result report, ledger entries and gate verdict; direct trivial fixes with evidence | `Phase steps → director time` for uncovered work. Separate synthesis cost: `not recorded` in this summary; source would be a synthesis activity in `scripts/direct/progress_history.py` |
| 12. Repair and check closure when the ledger requires it | `commands/unit/direct.md`, `<FixDispatch/>`; `docs/delegate/dual_review.md`, `<ClosureReview/>`; `docs/production_format.md`, `<ProductionUnit/>` item 7 | Repair worker; closure reviewer; director; scripts | Complete batch of ids, affected paths and callers, repair diff, gate result | Repairs, required check results, closure verdicts, updated ledger | `Fix costs → fix worker time` and `repair rounds`, from `scripts/history/rounds.py`; closure pass: `Phase steps → pass: review`. Worker time can exceed wall time; merge-caused repairs stay under fix |
| 13. Confirm smoke and the design verdict after relevant repairs | `commands/unit/direct.md`, `<ExecutionSteps/>` step 8, `<RunApplicationSmokeTest/>`, `<UXReview/>` steps 5–6 | Director; design reviewer | Current product and current shots, prior findings; checkpoint notice needs a fresh full-set verdict | New smoke result and design verdict, or further findings | `Phase steps → activity: smoke` and `activity: UX review`; uncovered work falls in `director time` |
| 14. Commit the code and confirm reservation release | `docs/delegate/phase_end.md`, `<PhaseEnd/>` step 1; `commands/unit/checkpoint.md`, `<CheckpointCommit/>`, `<PushCheckpoint/>` | Director; validation, ledger, git and reservation scripts | Current checks, phase baseline, exact durable reservation record, finished Work Order, owned changed paths | Code checkpoint with phase `done` and Work Order intact, confirmed release, push result, review-trial and parallel lines | `Director tokens summary → after last pass share`; uncovered work: `Phase steps → director time`. Separate checkpoint cost: `not recorded`; source would be a checkpoint activity in `scripts/direct/progress_history.py` |
| 15. Send the checkpoint notice | `docs/delegate/phase_end.md`, `<PhaseEnd/>` step 2; `docs/production_format.md`, `<ProductionUnit/>` item 3 | Director; recorder | Mergeable hash, next phase and recorded ETA, review-trial and parallel output, fresh design result | Checkpoint notice, next-phase ETA record | `Phase steps → director time` for uncovered work. Separate notice cost: `not recorded`; source would be a notice activity in `scripts/direct/progress_history.py`. Notice time is not merge time |
| 16. Review what the shipped phase changes ahead | `docs/delegate/run_phase_review.md`, `<RunPhaseReview/>`; `commands/plan/phase_review.md`, steps 3–5 and `<StateAndConsequenceAudit/>`, `<MaintainWorkOrders/>` | Director; architect reviewer only on a listed trigger | Shipped phase, remaining Work Orders and next items, ledger advisory, temporary closeout facts | Temporary retrospective and review output; corrected `todo` Work Orders and Pending decisions; post-checkpoint defects get a follow-up phase | `Phase steps → pass: review` for an architect pass; uncovered work: `director time`. `Plan churn summary → Work Order edits`, `decisions opened`, and `decisions closed` record committed changes. Separate plan-review time: `not recorded` in this summary; source would be its activity in `scripts/direct/progress_history.py` |
| 17. Check add-ons | `commands/unit/add_ons.md`, `<ConsiderNextItems/>`, `<ReviewPendingAddOns/>`; `docs/delegate/phase_end.md`, step 4 | Director; showrunner in a production; user at an interactive point outside a production | Remaining plan, discovered work, next-items file, prior approved dispositions | In-scope corrections; temporary pending add-ons; approved `current` work or `next` items only | `Phase steps → director time` for uncovered work; `Plan churn summary → Work Order edits` for committed plan changes. Separate add-on cost: `not recorded`; source would be an add-on activity in `scripts/direct/progress_history.py`; later decisions can fall outside this phase |
| 18. Clean up completed work and close the phase | `commands/unit/direct.md`, `<PhaseCleanup/>`, `<RecordPhaseCompletion/>`; `docs/delegate/phase_end.md`, step 5 | Director; cleanup and recorder scripts | Finished helpers and apps, reservation disposition, phase state | Worker cleanup without ending Codex threads; `phase_finished`; inactive reservation-state removal | `Phase steps → phase wall` ends at `phase_finished`. Separate cleanup cost: `not recorded`; source would be a cleanup activity in `scripts/direct/progress_history.py` |
| 19. Choose the next phase; report and gate when required | `commands/unit/direct.md`, `<NextPhase/>`, `<VerbosePostPhaseGate/>`; `commands/unit/phase_report.md`, `<VerbosePostPhaseReport/>`, `<RemainingWorkOutlook/>`; `commands/unit/ci.md`, `<PeriodicCI/>` | Director; CI scripts outside a production; showrunner owns production CI | Dependencies, remaining Work Orders and decisions, mode, auto window, checkpoint count | Next selection; outside an auto window, shrink before report and gate; at a due CI point, shrink before CI | `Phase end through next Work Order → phase end to next phase start`. Separate selection, report, and CI costs: `not recorded`; source would be labeled activities in `scripts/direct/progress_history.py`; a user stop ends the chain |
| 20. Compose and start the next phase | `commands/unit/direct.md`, `<NextPhase/>`; `docs/delegate/compose_work_order.md`, `<ComposeWorkOrder/>`; `docs/delegate/launch_implementation.md`, step 2 | Director; validator and recorder | Reviewed next Work Order, its gates, next phase baseline; repeat steps 1–6 | Next prompt, next `phase_started`, slot dispatches | `Phase end through next Work Order → phase end to next phase start` ends at the next `phase_started`; `Phase steps → phase wall` starts there |
| 21. Shrink the completed phase, normally beside the next workers | `docs/delegate/phase_end.md`, step 7; `docs/delegate/run_phase_review.md`, `<RunPhaseShrink/>`; `commands/plan/shrink.md`, `<ArchiveOnly/>`, `<Verify/>`; `commands/unit/checkpoint.md`, `<ShrinkCommit/>` | Director; shrink helpers, validator and git | Completed Work Order, temporary closeout facts, remaining dependencies, approved next items | Completed phase's `As-built` block, structural result, shrink commit and notice, cleared review prose | `Phase steps → activity: shrink`; after the next start it can count against the next phase; outside a phase it is not phase wall time |
| 22. Close a completed run instead of starting another phase | `commands/unit/direct.md`, `<FinalGate/>`, `<RunSummary/>`; `docs/delegate/final_gate_commit.md`, `<FinalGateCommit/>`, `<RunAsBuilt/>`, `<AsBuiltCommit/>` | Director; verification scripts; doc helpers | Final tree, all completed phases, deferred smoke, issues and doc links | Final checks and repairs if needed, as-built docs and commit, issue closures, run summary and `run_finished` | `not recorded` as a separate run-closeout cost; source would be `run_finished` and labeled closeout activities in `scripts/direct/progress_history.py`. A recorded synthetic final phase can enter `Phase steps → phase wall` |

Steps 19–21 have a branch in their order. Loop mode launches the next workers
before shrink. A due CI point runs step 21 and CI before step 20.
Verbose mode outside an auto window runs shrink, report, and gate before the next
launch. The table shows both boundaries because shrink can cross the next start.
Review checks require a stable worktree; a shrink write must not run during a
code review that checks the same worktree.

`single` runs steps 1–13, then plan review, shrink, add-on check, both cleanup
halves, and phase completion. It makes no checkpoint. A complete `single` task
runs the as-built pass without a commit. A standing plan skips shrink and run
closeout; `<StandingPlanRefill/>` in `commands/unit/direct.md` supplies its next
ticket.

The document table is a map of possible inputs and outputs. It is not a rule to
make every kind for every change. As-built is the output after implementation;
an existing as-built can be an input before a later plan.

| Document kind | Defining file or tag | Command that writes it | Command that reads it | Reads and writes | Format file | Baseline link |
| --- | --- | --- | --- | --- | --- | --- |
| Proposal issue | `commands/showrunner/proposal.md`, File / Approve / Start and close | `/issue` files a finished proposal; `/showrunner:proposal` routes its approval and lifecycle through `proposal_issue.py` | `/showrunner:proposals`, `/next proposal`; `/unit:direct` reads linked issues and the approved plan | Finished proposal → issue with `proposal`, author and proposed ranking; approval → plan and unit link; complete run → closure with as-built | `~/rust/hanadocs/.claude/templates/issue.yaml`; proposal fields and exceptions in `commands/showrunner/proposal.md` | `Doc pipeline summary → first doc to first phase` can include a named source with a git commit. Separate issue creation and approval costs: `not recorded`; sources would be issue lifecycle records and source-repository git history |
| Review output | `commands/team_review.md`, `<EstablishWorkingDoc/>`; `commands/api_review.md`, `<WriteDoc/>`; `commands/module_review.md`, `<WritePlacementPlan/>`; `commands/adversarial.md`, Frame / Report; `commands/astra_review.md`, Steps; `commands/adhoc_review.md`, steps 2 and 4 | `/team_review` updates its working doc; `/api_review` and `/module_review` write review plans; `/adversarial` saves scratch evidence; `/astra_review` saves a review; `/adhoc_review` records decisions | `/plan:to_phased_plan` reads a resolved review plan; a calling design workflow folds in advice; `/adhoc_review` reads open choices | Scope, code or design and evidence → findings, recommendations, accepted decisions or review plan; scratch reviews need not become a plan | Each named command defines its own output; no shared review-doc format file | `Doc pipeline summary → first doc to first phase` can include a named review doc with a git commit. Separate review-command cost: `not recorded`; sources would be the retained review header and command records. Scratch steps without these remain unknown |
| Design doc | `commands/plan/to_phased_plan.md`, Purpose / `<Locate/>`; this source plan, Phase 1 | The task's author writes it; no common design-doc command is defined by these sources | Review commands; `/plan:to_phased_plan`; later `/plan:to_as_built` can read its disposition for diff mode | Goals, evidence and decisions → resolved design; compile normally rewrites it in place; `--out` keeps it | No shared design-doc format file in the named contracts; this doc follows `docs/plans/sdlc-phases.md`, Phase 1 | `Doc pipeline summary → first doc to first phase` can include a named design source with a git commit. Separate design-writing cost: `not recorded`; source would be design creation and completion records; git does not record uncommitted work |
| Phased plan | `commands/plan/to_phased_plan.md`, `<GatherContext/>`, `<Rewrite/>`, `<ValidateWorkOrders/>`, `<PhaseNumbering/>` | `/plan:to_phased_plan`; `/plan:phase_review` updates remaining Work Orders; `/plan:shrink` archives completed ones | `/unit:direct`, `/producer:greenlight`, `/producer:to_production`, `/plan:phase_review`, `/plan:shrink`, `/plan:to_as_built` | Resolved design or review plan plus researched code context → Delegation Context and validated Work Orders; shared validation reads Goal/Spec/Files | `docs/delegate_plan_format.md` | `Doc pipeline summary → first doc to run` and `run to first phase`; `Plan churn summary → Work Order edits`, `decisions opened`, `decisions closed`, `phases inserted`, and `named phase splits` |
| Production doc | `commands/producer/greenlight.md`, `<Report/>`; `commands/producer/to_production.md`, `<WriteProductionDoc/>` | `/producer:to_production`; greenlight first returns a read-only report | `/showrunner:produce`; `/unit:direct` through its plan's Production line | Delegate-ready plans and greenlight units, hubs, gates and capacity → production context, Units, Gates, rules and closeout | `docs/production_format.md` | `Doc pipeline summary → first doc to first phase` can include a named production source with a git commit. Separate greenlight and production-doc costs: `not recorded`; sources would be command records linked to the production doc |
| Unit plan | `commands/producer/to_production.md`, `<WriteUnitPlans/>`, `<Validate/>`; `docs/production_format.md`, `<ProductionUnit/>` | `/producer:to_production` keeps one source plan and writes others; `/plan:phase_review` and `/plan:shrink` maintain each run's plan | `/showrunner:produce`; `/unit:direct` and phase helpers | Source Work Orders → per-unit Work Orders, narrowed context, Production line, dependencies and gates; moved Spec stays verbatim | `docs/delegate_plan_format.md`; production header and rules in `docs/production_format.md` | `Doc pipeline summary → first doc to run` and `run to first phase`; `Plan churn summary → Work Order edits` and `phases inserted`, keyed to the unit plan path |
| As-built | `commands/plan/to_as_built.md`, `<Verify/>`, `<Distill/>`, `<Relocate/>`, `<ReconcileAsBuilt/>`; `docs/delegate/final_gate_commit.md`, `<RunAsBuilt/>` | `/plan:to_as_built` from a completed plan or `--from-diff`; director commits in loop/verbose | Later planning and review commands read current design and invariants; later as-built passes check peers for contradictions | Shipped code and plan facts → current feature overview or amendments to existing docs; deletes the replaced plan and fixes links; closes linked issues at run end | `commands/plan/to_as_built.md`, `<Distill/>`; no separate shared format file; per-phase `As-built` blocks use `docs/delegate_plan_format.md` | `not recorded` as a separate closeout cost in this baseline; sources would be the as-built commit in git and its activity records in `scripts/direct/progress_history.py`. Git can retain the old plan path |

Contract load is the static size of files named by full-file read calls in
`commands/unit/direct.md` and its contracts. The minimum per-phase set has
13 files, 4252 lines, and 239441 bytes. It counts each per-phase and dispatch
file once; more dispatches add reads. The full set has 16 files. Briefing and
report reads depend on the request or mode. `final_gate_commit.md` is a run-end
read; an ad hoc task skips plan review and shrink. These sizes describe required
reads. They do not prove which files a past director read or how many tokens
those reads used. Source: Baseline, `Contract full reads → sum per phase (minimum)`
and `Contract size summary → lines per file` / `bytes per file`.

## Baseline

The saved baseline uses the round definition of its measurement.
Current `scripts/history/rounds.py` supplies phase boundaries and fix worker time.
Open and mixed phases are counted apart.
A closure review remains in the review row.
A dispatch without an eligible fix pass adds no repair round.
Started passes with one ledger batch count once across relaunches.
Legacy passes without a ledger number group by overlap.
Repair coverage stays under fix, including a finish-only pass record.
Merge activity outside that interval remains merge coverage.
A late document has a separate detail state. A plan is `doc after dispatch`
only when all named first commits are recorded and the earliest is after
dispatch. Exclude that negative-lead plan from lead-time costs and rankings.
A late additional document does not exclude a valid earlier lead. A missing
named commit makes the lead `not recorded`.
These measurement changes replace Phase 1's counts; they are not process savings.

Command: `python3 scripts/direct/phase_process.py baseline`.
Window: `[2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)`.
The real-data run on 2026-10-20 at 18:34 AST finished with exit 0.
`--detail <table>` prints full rows; the saved default output below shows summaries
and top lists. The block contains the complete stdout from this run.
Source: `/tmp/claude/unit/4b421ed5-d048-4689-bd8d-adf04d343705/mesh_runs/20261020T183407-3260254-378b.log`.

```text
Phase process baseline — natedev only; no Mac records read. Use baseline --detail TABLE for full rows.
n counts phases, plans or files as labeled; p90 is nearest rank. Top lists show 10 plus summed other.
Distinct overlapping steps share wall time equally; parallel workers of one kind count once. Repair wall coverage is excluded from shares; fix costs are worker time, shown apart.
Director time includes uncovered waits; unmatched steps have unknown coverage. Activity tails below 0.1% are merged.
rounds.py owns phase boundaries; mixed phases are excluded. Plans are selected by run start, completed phases by finish.
Token input includes caches; pass records bound before/after shares of input + output. Shared sessions can overlap; compose before phase start is not isolated.

Phase steps — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
step                         n phases  median   p90      total     wall share
director time                1427      306.2s   1.21h    1203.13h  38.4%
pass: implementation         1343      438.3s   1.05h    716.53h   22.9%
pass: test                   490       403.3s   1.13h    215.89h   6.9%
activity: Verification       215       609.3s   1.60h    138.73h   4.4%
pass: review                 623       296.1s   1081.6s  79.86h    2.6%
activity: shrink             285       79.1s    226.9s   23.03h    0.7%
activity: UX review          95        360.4s   1588.5s  17.28h    0.6%
activity: Mac smoke          1         11.77h   11.77h   11.77h    0.4%
activity: other (38 labels)  59        186.6s   1601.9s  9.53h     0.3%
activity: smoke              26        53.4s    3361.3s  4.84h     0.2%
activity: live check         13        247.8s   3216.8s  3.25h     0.1%
phase wall                   1427      1353.5s  4.11h    3131.06h  100%

Fix costs — worker time, natedev only; source: history.py rounds | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
measure          n phases  median  p90    total    not recorded
fix worker time  1427      0.0s    1.11h  923.97h  0
repair rounds    1427      0       2      1,151    0
Excluded from per-phase costs: mixed n=31 (finished in window or open); open unmixed n=81 (started before window end).

Phase end through next Work Order — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
step                           n phases  median  p90      total
phase end to next phase start  1291      103.3s  2767.1s  1261.10h

Director tokens summary — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
measure                  n phases  median       p90         total           not recorded
input per phase          1424      5,904,804.5  39,850,800  25,408,071,192  3
output per phase         1424      14,457.5     149,936     85,329,253      3
before first pass share  1387      11.6%        44.0%       —               40
after last pass share    1387      40.5%        74.8%       —               40

Director tokens: top 10 phases by input — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
run/phase@start                       n phases  input           output      n turns
f0ad402c/17@2026-10-07 07:05:39 AST   1         350,978,965     1,354,683   1,728
f80f42eb/20@2026-10-06 17:46:48 AST   1         323,843,858     1,187,991   1,659
6df1f9fc/66@2026-10-07 05:01:19 AST   1         322,980,520     1,252,341   1,586
720c2a10/120@2026-10-15 10:44:59 AST  1         314,060,185     831,357     1,662
a702c130/15@2026-10-06 22:49:59 AST   1         311,014,536     995,869     1,606
24e20a41/17@2026-10-17 08:25:51 AST   1         299,101,922     1,226,040   2,247
9a76bbd6/52g@2026-10-14 16:33:37 AST  1         280,390,322     744,322     1,501
61cc30d4/63@2026-10-06 11:14:49 AST   1         264,160,282     858,619     1,347
1a1f39e6/6@2026-10-11 05:22:09 AST    1         252,648,768     938,994     1,403
f93f565a/31@2026-10-15 07:53:20 AST   1         244,122,257     645,047     1,287
other (n=1414)                        1414      22,444,769,577  75,293,990  121,025
not recorded (usage.db turns (collect.py): no mapped turns in phase); n phases=3

Contract size summary — static checkout | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
measure         n files  median   p90     total    not recorded
lines per file  16       134      540     4,675    0
bytes per file  16       6,103.5  33,476  258,411  0

Contract full reads — static checkout | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
file                                    n files  lines  bytes   cadence
commands/unit/direct.md                 1        1579   92400   per phase
commands/plan/phase_review.md           1        540    33476   per phase
commands/plan/shrink.md                 1        524    24125   per phase
docs/delegate/write_prompt_contract.md  1        384    23224   per dispatch
commands/unit/checkpoint.md             1        310    17964   per phase
docs/delegate/dual_review.md            1        318    16188   per dispatch
commands/unit/brief.md                  1        171    7992    on request
commands/unit/add_ons.md                1        126    6268    per phase
commands/unit/phase_report.md           1        142    5939    on request
docs/delegate/launch_implementation.md  1        92     5678    per phase
other (n=6)                             6        489    25157   final gate only: 1; per phase: 5
sum per phase (minimum)                 13       4252   239441  includes one read per dispatch file
Per-phase sum counts each per-phase/dispatch file once; repeated dispatches add reads. Brief/report reads are on request or mode-dependent.

Doc pipeline summary — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
measure                   n plans  median  p90     total     not recorded
first doc to run          33       594.5s  47.43h  1264.85h  54
run to first phase        87       84.3s   181.8s  2.79h     0
first doc to first phase  33       751.3s  47.45h  1265.95h  54
doc after dispatch: n plans=11; n documents=19; negative-lead plans excluded from all lead distributions, totals and ranking; see --detail doc-pipeline.

Doc pipeline: top 10 plans by lead time — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
plan                                      n plans  doc to phase  doc to run  run to phase
tool-based-ui-startup-polish.md           1        710.20h       710.20h     2.0s
tool-based-ui.md                          1        332.80h       332.78h     86.2s
info-panels-plan.md                       1        97.21h        97.21h      6.8s
tool-based-ui-inspectors.md               1        47.45h        47.43h      86.5s
rich-text-plan.md                         1        38.27h        38.10h      595.7s
hana-organon-design.md                    1        27.35h        27.28h      234.4s
build-followups-herdr-panes.md            1        4.06h         4.04h       77.3s
build-followups-efficiency.md             1        3.41h         3.39h       74.7s
build-followups-review-pool-followups.md  1        1.56h         1.55h       57.4s
remove-running-section-tile-fixes.md      1        1008.9s       930.5s      78.4s
other (n=77)                              77       3.36h         2.62h       2.43h
Earliest doc requires all named source commits. Document commits not recorded: n=55/119 documents; source: git log. Commands and exact milestones: --detail doc-pipeline.

Plan churn summary — natedev only; first run through window end | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
measure             n plans  median  p90  total  not recorded
Work Order edits    36       1       4    58     62
decisions opened    36       0       1    10     62
decisions closed    36       0       1    11     62
phases inserted     36       5       53   539    62
named phase splits  2        4.5     7    9      96

Plan churn: top 10 plans by total changes — natedev only | [2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)
plan                                  n plans  total  todo  opened  closed  inserted  splits
tool-based-ui.md                      1        91     1     3       2       85        not recorded
build-followups-two-accounts.md       1        85     17    0       0       68        not recorded
hana-organon-design.md                1        78     0     0       0       78        not recorded
widget-enhancements-plan.md           1        67     3     3       3       51        7
frame-time-plan.md                    1        63     8     1       1       53        not recorded
remove-running-section-tile-fixes.md  1        33     2     3       3       23        2
build-followups-style.md              1        26     4     0       0       22        not recorded
tool-based-ui-cables.md               1        25     2     0       0       23        not recorded
info-panels-plan.md                   1        20     2     0       0       18        not recorded
build-followups-unit-board.md         1        20     0     0       0       20        not recorded
other (n=26)                          26       119    19    0       2       98        not recorded
Split counts use named git messages; absence is not recorded. Other totals sum known values only; unknown counts are above.
Churn counts committed snapshots from first run, possibly before this window. Removed pending blocks count as closed.
Git times are commit times; command names are evidence, not proof of execution. Uncommitted churn is not recorded.
Source read problems: n=0; first 3: none
```

## Friction

`M/` below means `~/.claude/projects/-home-natepiano--claude/memory/`.
`reported` means a source states the problem; it is not a new measured cost.
A reported problem can already have a guard in the current contract.
`measured` uses the baseline window
`[2026-10-06 18:34:07 AST, 2026-10-20 18:34:07 AST)` and natedev records.
The time lines come first, from largest to smallest total. They use different
samples and can overlap; do not add their totals. Token, read-load, and churn
lines follow because their units differ. The current checkout supplies read
sizes. Doc lead time can start before the window; churn starts at the first run.

- **measured** — First doc to first phase totals 1265.95 h over 33 plans; median 751.3 s, p90 47.45 h. The largest listed plan takes 710.20 h (n=1). These spans include time before the window and can include idle time. Lead time is not recorded for 54 plans. First commits are not recorded for 55 of 119 documents. Negative earliest leads exclude 11 plans from lead-time distributions, totals and rankings. Separately, 19 documents have a first commit after dispatch; a later additional document does not exclude a valid earlier lead. Missing source commits make the lead not recorded. Sources: Baseline, `Doc pipeline summary → first doc to first phase`; `Doc pipeline: top 10 plans by lead time → tool-based-ui-startup-polish.md`; document-commit coverage and `doc after dispatch` notes.
- **measured** — Phase end to next phase start totals 1261.10 h over 1291 gaps; median 103.3 s, p90 2767.1 s. It can include next Work Order compose, gates, and waits; it is not all closeout work. Source: Baseline, `Phase end through next Work Order → phase end to next phase start`.
- **measured** — Uncovered director time takes 38.4% of phase wall time: 1203.13 h over 1427 completed non-mixed phases; median 306.2 s, p90 1.21 h. It includes waits. It is an upper bound on director work in these uncovered intervals, not a measure of active work across the whole phase. Source: Baseline, `Phase steps → director time`.
- **measured** — Implementation takes 22.9% of phase wall time: 716.53 h over 1343 completed non-mixed phases; median 438.3 s, p90 1.05 h. This is the largest measured worker step. Source: Baseline, `Phase steps → pass: implementation`.
- **measured** — Test passes take 6.9% of phase wall time: 215.89 h over 490 completed non-mixed phases; median 403.3 s, p90 1.13 h. Source: Baseline, `Phase steps → pass: test`.
- **measured** — Verification takes 4.4% of phase wall time: 138.73 h over 215 completed non-mixed phases; median 609.3 s, p90 1.60 h. The overlap rule shares elapsed time with a worker pass when both cover it. Source: Baseline, `Phase steps → activity: Verification`.
- **measured** — Review passes take 2.6% of phase wall time: 79.86 h over 623 completed non-mixed phases; median 296.1 s, p90 1081.6 s. Director review without a pass or activity record can fall in uncovered time. Source: Baseline, `Phase steps → pass: review`.
- **measured** — Shrink takes 23.03 h over 285 completed non-mixed phases; median 79.1 s, p90 226.9 s, 0.7% of phase wall time. Shrink outside a recorded phase is not in this row. Source: Baseline, `Phase steps → activity: shrink`.
- **measured** — UX review takes 17.28 h over 95 completed non-mixed phases; median 360.4 s, p90 1588.5 s, 0.6% of phase wall time. Source: Baseline, `Phase steps → activity: UX review`.
- **measured** — One Mac smoke activity takes 11.77 h (n=1; median and p90 11.77 h), 0.4% of phase wall time. It is in natedev's records; the script reads no Mac records. Source: Baseline, `Phase steps → activity: Mac smoke`.
- **measured** — The 38 small activity labels together take 9.53 h over 59 completed non-mixed phases; median 186.6 s, p90 1601.9 s, 0.3% of phase wall time. This summary cannot assign their cost to each named step. Source: Baseline, `Phase steps → activity: other (38 labels)`.
- **measured** — Smoke takes 4.84 h over 26 completed non-mixed phases; median 53.4 s, p90 3361.3 s, 0.2% of phase wall time. Source: Baseline, `Phase steps → activity: smoke`.
- **measured** — Live checks take 3.25 h over 13 completed non-mixed phases; median 247.8 s, p90 3216.8 s, 0.1% of phase wall time. Source: Baseline, `Phase steps → activity: live check`.
- **measured** — Director input totals 25,408,071,192 tokens over 1424 completed non-mixed phases; median 5,904,804.5 (about 5.9 M), p90 39,850,800 (about 39.9 M). Input includes caches, and shared sessions can overlap. Over 1387 phases with pass bounds, median input-plus-output share is 40.5% after the last pass and 11.6% before the first pass. These shares do not isolate compose before phase start. Sources: Baseline, `Director tokens summary → input per phase`, `after last pass share`, and `before first pass share`.
- **measured** — The contract requires at least 4252 lines, 239441 bytes (about 239 KB), across 13 files per phase, with one read of each dispatch file. `direct.md` alone has 1579 lines and 92400 bytes (n=1 file). More dispatches add reads. This is static required load, not proof of past reads. Sources: Baseline, `Contract full reads → sum per phase (minimum)` and `commands/unit/direct.md`.
- **measured** — Phases inserted after run start total 539 over 36 plans; median 5 per plan, p90 53. Churn follows each plan from its first run through the window end, so some edits can precede the window. Sources: Baseline, `Plan churn summary → phases inserted`; churn-window note.

- **reported** — One run record can hold more than one plan phase. fix-rounds-unit owns phase meaning and fix cost per plan phase in `scripts/history/rounds.py`; the refreshed Baseline now excludes mixed phases. Source: fix-rounds-unit via the sdlc showrunner, relayed by the unit director, 2026-10-20; Baseline, exclusion note.
- **reported** — A gate that checked only changed folders missed shared callers and tree-wide checks; later merge gates failed. The current root merge gate covers them. Source: `M/shared-module-full-gate.md`, `M/run-lib-suite-in-gates.md`.
- **reported** — Cleanup of old top-level review prompts also deleted a later phase's prompts. Phase-local prompts now avoid that collision; old top-level callers still need care. Source: `M/clear-phase-review-wipes-all-prompts.md`; `commands/unit/direct.md`, `PHASE_DIR` and `<PhaseCleanup/>`.
- **reported** — A handoff or shrink write during a review made that review fail even when its reviewed code stayed the same. The current shrink overlap still needs a stable interval before the next review. Source: `M/no-worktree-writes-during-review.md`; `docs/delegate/phase_end.md`, step 7; `docs/delegate/dual_review.md`, `<ReviewPromptContract/>`.
- **reported** — Direct one-edit fixes once bypassed the findings ledger, so review-trial totals missed real findings. Every confirmed finding must keep its id and closure evidence. Source: `M/record-direct-review-fixes.md`; `commands/unit/direct.md`, `<FindingsLedger/>`, `<Synthesize/>`.
- **reported** — A request to correct stale as-built text used a user turn for a correction the user already allowed. The current rule allows corrections across unit ownership; a process redesign still needs the separate approval in this plan. Source: `M/correct-stale-as-builts-freely.md`; `docs/production_format.md`, `<ProductionUnit/>` item 9; `docs/plans/sdlc-phases.md`, Decisions.
- **reported** — Scratch recorder checks failed when identity flags were missing or attached to the wrong subcommand. Only `start-run` takes those identity flags. Source: `M/attempts-recorder-live-check.md`.
- **reported** — A timed-out worker compaction left a live turn that refused follow-up work; a repeated launch did not clear it. The log records lost tester time, but it is not a cost measured by this baseline. Its old replacement advice must be checked against current worker-persistence rules before use. Source: `M/attempts-worker-follow-refused-after-compaction.md`; `M/workers-persist-across-phases.md`; `commands/unit/direct.md`, `<LongLivedWorkers/>`.
- **reported** — A background Claude helper started another background run and did not receive its result for hours. This report concerns nested Claude task delivery; Codex worker commands use their own result-delivery path. Source: `M/subagent-foreground-suites.md`; `commands/unit/direct.md`, `<WorkerRuns/>`.
- **reported** — Polls, sleeps and repeated status calls consumed worker context while no work advanced. The current prompt contract forbids those calls. Source: `M/model-study-guards-usage.md`; `docs/delegate/write_prompt_contract.md`, `<WritePromptContract/>` item 3.
- **reported** — A proposal to use a cheaper director model based on speed and token counts missed judgment quality. Process savings must keep the user's judgment requirement. Model assignments remain outside this unit's step changes. Source: `M/director-model-quality.md`; `docs/plans/sdlc-phases.md`, Decisions.
- **reported** — Automatic follow-on files once moved unfinished project work out of the plan. Current add-ons accumulate until a permitted decision routes them to current work, next work or drop. Source: `M/follow-on-work-needs-approval.md`; `commands/unit/add_ons.md`, `<ReviewPendingAddOns/>`.
- **reported** — Phone text, credits text, reminder text, permission text and applied-rename attempts logs record repeated repair or review rounds. These are fix-rounds-unit's evidence; this unit lists them without studying the rounds. Source: `M/MEMORY.md` entries for `attempts-phone-text-review.md`, `attempts-credits-alert-texts.md`, `attempts-codex-reminder-text.md`, `attempts-permission-prompt-alert-text.md`, `attempts-applied-rename-check.md`.
- **reported** — Daemon-family and lint-rewrite attempts logs also concern repair attempts. Their causes and round rules belong to fix-rounds-unit. Source: `M/MEMORY.md` entries for `attempts-daemon-family-escape.md`, `attempts-lint-rewrite-flags.md`.
- **reported** — A general per-turn usage metric is reported to take longer than its report limit, so it can block a useful overhead check. The usage-ledger owner must build that optimization. Source: `docs/plans/build-followups-usage-ledger-next.md`, custom metric item.
- **reported** — An orphan app-server can survive when its own watcher is missing. The saved add-on proposes a periodic sweep; it does not belong to this phase-map implementation. Source: `docs/plans/build-followups-usage-ledger-next.md`, periodic app-server sweep item.
- **reported** — Shared modules imported by two names require type-identity workarounds across consumers. Narrow phase checks can miss those consumers. Source: [account design](../as-built/accounts.md), shared whoami modules; `M/shared-module-full-gate.md`.
- **reported** — A rule scope or date-only edit makes old style results stale and causes another full check. Style owns the saved change; the process map must not count those repeated checks as new implementation. Source: `docs/plans/build-followups-style-next.md`, rule scope item.
- **reported** — A declined style decision needs a hand edit before it can receive a new answer. Style owns the command that the saved add-on requests. Source: `docs/plans/build-followups-style-next.md`, declined decision item.
- **retired 2026-11-11** — Dailies retirement removed the proposed expanded style summary.
  Source: `docs/plans/build-followups-style-next.md`.
- **reported** — Review commands use different output formats and storage lives. Some outputs remain in scratch space or a transient decision doc. A git-only pipeline measure cannot recover those steps unless the plan names retained evidence. Source: `commands/team_review.md`, `<EstablishWorkingDoc/>`; `commands/adversarial.md`, Frame / Report; `commands/astra_review.md`, Steps; `commands/adhoc_review.md`, steps 2 and 5; `commands/api_review.md`, `<WriteDoc/>`; `commands/module_review.md`, `<WritePlacementPlan/>`.
- **reported** — No common design-doc format or design-writing command appears in the mapped contracts. The plan compiler normally replaces its design input in place; keeping both needs `--out`. This can hide the boundary between design and compiled plan in git history. Source: `commands/plan/to_phased_plan.md`, Purpose / Usage / `<Locate/>` / `<Rewrite/>`; `docs/plans/sdlc-phases.md`, Phase 1.
- **reported** — As-built creation needs the entire plan complete and can delete or move the plan while it fixes peer docs and links. A pipeline reader must follow old plan paths and distinguish current docs from plans still in work. Source: `commands/plan/to_as_built.md`, `<Verify/>`, `<Relocate/>`, `<ReconcileAsBuilt/>`; `docs/delegate/final_gate_commit.md`, `<RunAsBuilt/>`.
- **reported** — Phase start occurs after prompt compose; phase finish occurs before shrink in normal loop mode. A measure from phase start to phase finish alone cannot show the full cost of one conceptual phase. Source: `docs/delegate/launch_implementation.md`, step 2; `docs/delegate/phase_end.md`, steps 5–7; `commands/unit/direct.md`, `<PassOwnership/>`.

## Questions for the user

Answered 2026-10-28 (sdlc-production.md, Review decisions PH2): director tokens
first, and Step 1 is cheap A. C is not built now. No question stays open.

## Candidates

These are proposals. None changes a live process rule. The five time targets
are document lead time, the gap to the next phase, uncovered director time,
implementation, and test. Rank these by total time in Friction, not by median.
For director tokens, use three targets: total input, the share after the last
pass, and the share before the first pass. Friction reports these in one line;
the Baseline gives them separate rows. Shares locate work; they are not token
totals and cannot be added to the input total. Fix worker time is outside this
candidate search.

| Target and Baseline row | Candidates that address it |
| --- | --- |
| Uncovered director time: `Phase steps → director time` | A, B, G, H, I, K |
| Gap: `Phase end through next Work Order → phase end to next phase start` | A, C, D, G, H, I |
| Documents: `Doc pipeline summary → first doc to first phase` | E, F |
| Implementation elapsed: friction source `Phase steps → pass: implementation`; acceptance uses unallocated passes | G, H |
| Test/check elapsed: friction source `Phase steps → pass: test`; acceptance uses unallocated pass/check spans | I, J |
| Total input: `Director tokens summary → input per phase` | A, B, E, F, G, H, I, J, K |
| After the last pass: `Director tokens summary → after last pass share` | A, B, K |
| Before the first pass: `Director tokens summary → before first pass share` | A, E, F, G, H |

The build costs below are author estimates, not measured results. They cover
base implementation and fixture checks, except full A and C, whose totals
include recording as Recommendation states. Steps adds recording and measurement
work to the other totals. Observation wait time is outside those costs. The estimates
assume one writer and one checker. No trial has run (n=0). Hours describe work,
not a promise about elapsed delivery time. A larger build cost does not excuse
a worse result under the three gods.

**Full A. Read each contract at its step.** Keep `commands/unit/direct.md` as a short
route through the phase. Move the full rules to one named file per step under
`docs/delegate/`. Remove repeated full reads of the same rules from
`commands/unit/checkpoint.md`, `commands/plan/phase_review.md`, and
`commands/plan/shrink.md`; each route still names every required rule. The
director reads the full step file before that step and reads it again when its
content changes. This affects director context, not decision authority. Total:
10–16 work hours with recording and merges. Target: director tokens 4–8% lower;
gap 0–3 s. Risk: a moved rule or link can be lost. A tag inventory must
prove that every old rule has exactly one authoritative home.

The proposed new files for A are `docs/delegate/run_contract.md` (core rules,
authority, turn end, reservations, progress, and compaction),
`docs/delegate/worker_runtime.md` (worker life, dispatch, waits, and failures),
`docs/delegate/verification_contract.md` (checks, smoke, and UX),
`docs/delegate/findings_contract.md` (ledger, synthesis, and repair routing),
`docs/delegate/phase_cleanup.md` (both cleanup halves and completion), and
`docs/delegate/next_phase.md` (next selection, mode gates, and standing refill).
Keep existing point-of-use step files. Move tag bodies intact; a repair-rule
body stays fix-rounds-unit's content. The route points to it without changing
its rule. A's Files includes these six files, the four existing command
files named in A, the two measure files, and these existing callers:
`docs/delegate/compose_work_order.md`, `docs/delegate/write_prompt_contract.md`,
`docs/delegate/launch_implementation.md`, `docs/delegate/dual_review.md`,
`docs/delegate/phase_checks.md`, `docs/delegate/run_phase_review.md`,
`docs/delegate/phase_end.md`, and `docs/delegate/final_gate_commit.md`.
The caller edits update routes and read cadence; they do not rewrite the rules.

**B. Use one closeout fact set.** In `docs/delegate/phase_end.md`,
`docs/delegate/run_phase_review.md`, `commands/unit/checkpoint.md`,
`commands/plan/phase_review.md`, and `commands/plan/shrink.md`, make checkpoint,
remaining-plan review, and shrink consume one temporary fact set. Gather it
once from the diff, ledger, and check results. Keep the code checkpoint and
notice before plan review, and keep the shrink commit separate. Recheck facts
when the reviewed content, ledger, or check evidence changes. A new commit
with the same content does not make the code evidence stale. This affects the director and doc checker.
Build: 20–28 work hours; risk: stale facts can hide a defect. Retain independent
review, ledger closure, and validation; reduce repeated collection and prose.

**C. Prepare the next Work Order during the review wait.** Change
`commands/unit/direct.md`, `docs/delegate/compose_work_order.md`, and
`docs/delegate/dual_review.md` to permit a read-only draft in phase scratch
space while reviewers run. After review and plan review finish, compare the
draft's inputs with the current Work Order, decisions, and tree. Rebuild on any
change. Dispatch still waits for all existing gates. This affects the director;
it does not move D10 in the roles Duty matrix. Build: 8–12 work hours; risk:
wasted drafts and distraction from the director's main review. No plan write
occurs during a review. The proposal needs guilds-unit's check for review focus.

**D. Assemble the prompt from validated fields.** Change
`docs/delegate/compose_work_order.md`, `docs/delegate/write_prompt_contract.md`,
and a new `scripts/direct/prompt_assembly.py` with fixture tests to assemble
the repeated prompt envelope from the validated Work Order and Delegation
Context. Reuse `scripts/berth/work_order.py` for the source validation.
The director still reads
the resulting prompt and resolves decisions. A changed input invalidates the
assembled result. This affects directors and workers. Build: 16–24 work hours;
risk: assembly can preserve an omission from the source. Existing Work Order
validation remains a gate; assembly does not infer missing scope.

**E. Give design docs one format and one writing command.** Add
`docs/design_format.md` and `commands/plan/design.md`. Update
`commands/plan/to_phased_plan.md` to accept a resolved design with goals,
evidence, decisions, affected states, interfaces, validation, and source links.
Retain the design through `--out` when compiling. Review commands keep their
own scratch outputs; the design records their disposition and retained source,
not a second copy of every review. This affects design authors and compilers.
Build: 16–24 work hours; risk: a form can add work to a small task. Sections can
state why they do not apply. Guilds-unit defines who writes and reviews it.

**F. Compile a small proposal issue directly.** Update
`commands/plan/to_phased_plan.md`, `commands/showrunner/proposal.md`, and
`docs/delegate_plan_format.md` to accept an approved issue as the source when
it already states behavior, files, decisions, and validation. The compiler
builds a full Work Order; missing design facts take the normal design path.
This removes a document transition, not review or user approval. It affects
the proposal author, compiler, and director. Build: 8–12 work hours; risk:
misclassifying work that needs design. Do not choose by file count alone.
Guilds-unit must confirm the review contract before this path goes live.

**G. Put verified code context in the Work Order once.** Tighten
`commands/plan/to_phased_plan.md`, `docs/delegate_plan_format.md`, and
`scripts/berth/work_order.py` and `scripts/berth/tests/test_work_order.py`:
name the relevant entry points, invariants,
callers, and exact checks with the source commit. Workers check whether those
facts still hold before changing code. This affects compilers and workers;
the director still accepts the Work Order. Build: 12–20 work hours; risk:
context decays after a merge. A mismatch requires a source read and correction,
not trust in a stale line number. This extends the compiler's existing
research-once rule; it does not create another design authority.

**H. State independent file partitions before dispatch.** Tighten
`docs/delegate_plan_format.md`, `docs/delegate/write_prompt_contract.md`, and
`scripts/berth/work_order.py` and `scripts/berth/tests/test_work_order.py`:
require actual owner paths, one owner for each
hub file, and a real checker lane. Use `2 writers` only when independent writes
exist. This affects director assignment and workers. Build: 8–16 work hours;
risk: a plan can force false parallel work. Keep `1 writer + 1 tester` when
that is the real partition. D11 and D12 keep their current owners; this changes
the input contract, not a responsibility or a name.

**I. Name exact checks when compiling the plan.** Update
`commands/plan/to_phased_plan.md`, `docs/delegate/phase_checks.md`, and
`docs/delegate_plan_format.md` so the Work Order names the required root gate
and the smallest useful early checks. Workers run the early checks once, then
the full required gate at its existing point. A changed tree invalidates a
prior result. This affects compilers, workers, and directors. Build: 8–12 work
hours; risk: a narrow early check can be mistaken for acceptance. The root gate
still covers shared callers. No test, lint, or closure requirement is removed.

**J. Run independent required checks together.** Update
`docs/delegate/phase_checks.md` and `docs/delegate/write_prompt_contract.md` to
declare which listed checks can overlap and which share mutable state. Start
only the independent ones together through the existing run service, read
every result, and keep the full gate. This affects workers and director
acceptance. Build: 12–20 work hours; risk: CPU or shared-state contention can
make tests slower. Keep ordered checks where the independence claim fails.
This changes scheduling, not test coverage or repair policy.

**K. Format closeout facts from existing records.** As an alternative to B,
add `scripts/direct/closeout_report.py` and fixture tests. Update
`commands/unit/checkpoint.md`, `commands/unit/phase_report.md`, and
`docs/delegate/run_phase_review.md` to use its read-only summary of hashes,
checks, ledger state, and recorded timings. It formats evidence; the director
still judges remaining Work Orders and writes as-built claims. Use named
states such as `ChecksNotRecorded` and `CheckpointVerified`; do not encode
missing evidence as `None`, zero, or a success. It affects the director and
doc checker. Build: 16–24 work hours; risk: another formatter becomes a second
source of truth. It must keep no store and must link every fact to its owner.

All duty checks refer to `docs/plans/sdlc-roles-design.md`,
Duty matrix D05, D10–D15, D17, and D27–D28. No candidate moves those duties.
Any later proposal to give compose, acceptance, design, review, or checkpoint
to another role belongs to roles-unit and goes through the showrunner.
The guilds requests below are pending contract changes, not authority to apply them.
No candidate changes repair rounds or fix-time accounting.

The guilds input is the sibling worktree
`/home/natepiano/worktrees/claude-build-followups-sdlc-guilds`, git HEAD
`bf2a60c430aa54f20217103a223b67e6d786364d`,
`docs/plans/sdlc-guilds-design.md`, Command changes, read for this repair.
The table records each request and its destination. Preserve the current rules
until the showrunner supplies the required decisions. A file move must carry
an approved edit with its tag; it must not settle the request by accident.

| Guilds request and defining tag | Affected candidates and destination | Disposition before deployment |
| --- | --- | --- |
| Authorship: direct.md introduction | A route header; E design command; F issue route | Pending guilds/roles decision through showrunner; authorship stays with its approved owner |
| Lasting pair: `<LongLivedWorkers/>` | A `worker_runtime.md`; H prompt partition | Pending guilds lifecycle implementation; retain same-thread rules and do not create a tester for a design workflow |
| Exact writing binding: `<CoordinateDelegatedPhaseReservation/>`, `<DelegatedPhaseReservationContract/>` | A `run_contract.md`; H validator and prompt | Pending guilds reservation bridge; preserve exact output paths and idle rebind requirement when approved |
| Baseline/pass and bound designer: `<PassOwnership/>`, `<LaunchImplementation/>` | A `worker_runtime.md` and launch caller; D envelope; G/H prompts | Pending guilds registry integration; normal implementation dispatch stays unchanged |
| Sole lasting design reviewer: `<EarlyReviewArm/>`, `<DualReview/>` | A worker/review route; C review wait; E/F review input | Pending guilds design route; retain implementation review lenses; C must keep designer review focus |
| Brief ruling and same designer: `<Synthesize/>`, `<FixDispatch/>` | A `findings_contract.md`; B/K fact summary; E/F disposition | Pending guilds design revision route and fix-rounds owner check; no authority or repair policy moves |
| Clear binding after release; retain pair: `<PhaseCleanup/>`, `<FinalGate/>`, `<RunSummary/>` | A cleanup/final routes; B/K closeout | Pending guilds lifecycle bridge; preserve checkpoint release order and durable pair ownership |
| Showrunner design authority: produce.md `<DesignAuthority/>`, `<DesignCheck/>`; production format Words / `<ProductionUnit/>` | E/F source/review contract; A authority links | Destination roles-unit through showrunner; this unit changes no role or name |
| Guild delivery: commands/message.md and codex/AGENTS-messaging.md | No candidate edits these files | Destination guilds-unit and the named hub owners; keep pending/refusal/receipt meanings unchanged |
| Held reviewer selection: commands/astra_review.md Usage / Steps | E/F retained review evidence; A review links | Destination guilds-unit and command owner; keep saved review and ruling links; no extra review thread |


## Comparison

All cuts and build hours below are planning estimates, n=0 trials, for future
before/after windows defined in Steps. They are not Baseline results. A zero
means no direct saving is proposed. It can still regress. Token targets apply
to median input and output separately unless the row names counted and weighted
tokens. Input includes caches; it is not a cash
estimate. Before/after share targets use percentage points (pp). A share cut
alone never passes a token test. Missing evidence is not zero saving.

W = complete phase elapsed time; D = allocated uncovered director time;
I/T/R = allocated implementation/test/review shares; activities are also
allocated. Every unchanged activity, including verification, smoke and UX,
has target 0. Fix worker time and repair counts have target 0 for all candidates.
G/H/I/J have no acceptance target on allocated shares. Their elapsed measures
below use complete, unallocated intervals; each also requires no regression in
phase elapsed time. Overlap can change shares without changing work duration.

U = user approval before live edits; S/F/B = Simple/Fast/Beautiful with
correctness first; E = decision economy; O = guilds/roles/fix ownership;
Q = judgment; M = read-only measure without another fact store;
T = semantic types, fixture tests and full gates; L = clear English/user-zone
times. K means kept. C means conditional on the stated check. A broken user
rule rejects the candidate. The guilds dispositions above apply to each row.
The proposed exposure recorder extends the existing event source; the measure
remains read-only. No model downgrade or responsibility change is proposed.

| Candidate and cause | Phase measures: expected median cut | Finish-to-start gap cut | Director input / output cut | Before / after share cut | Static full-read size; scheduled read load | Doc→run / run→phase / doc→phase cut | Churn: Work Order edits / opened / closed / inserted / splits | Quality check | Rules U; S/F/B; E; O; Q; M; T; L |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Full A: read unchanged rules once per route | W 3%, D 10%; I/T/R/activities/fix 0 | 0–3 s: fewer compose reads | 4–8% counted and weighted | 2 / 2 pp | No static line/byte cut; six extra files and bounded route text. Scheduled byte cut at least 19.8% on the route below; no line-cut target | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Every tag and every mode gate retained | K; C/K/K; K; C; K; K; K; K |
| B: reuse closeout facts | W 5%, D 15%; I/T/R/fix 0; shrink elapsed 20%, other activities 0 | 0 s: checkpoint/review precede finish; loop shrink follows next launch | 15% / 15% | 0 / 6 pp | No static line/byte or scheduled-read cut claimed | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Content/ledger/check invalidation; independent review and both commits retained | K; K/K/K; K; C; K; K; K; K |
| C: compose during review wait | W/D/I/T/R/activities/fix 0 | 15–50 s per eligible gap; 20–50% eligible | 0 to −2%; invalidated drafts can add tokens | 0 / 0 pp | No static line/byte or scheduled-read cut claimed; draft guard adds text | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Main review focus; no tree writes; stale draft rejected | K; C/K/K; K; C; C; K; K; K |
| D: assemble validated envelope | W/D/I/T/R/activities/fix 0 | 45 s: less compose writing | 0% / 0%; savings before phase start are not phase tokens | 0 / 0 pp | No static line/byte or scheduled-read cut claimed; adds script/schema | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Director reads output; missing fields block dispatch | K; K/K/K; K; C; K; K; K; K |
| E: resolved design format | W/D/I/T/R/activities/fix 0 | 0 s on later gaps | 4% / 4% on first phases only | 2 / 0 pp | No static line/byte or scheduled-read cut claimed; adds design format/command | 20% / 0 / 20% | 20% / 0 / 0 / 10% / 10% | Retain states, decisions, sources and required review | K; C/K/K; K; C; C; K; K; K |
| F: complete small issue compiles directly | W/D/I/T/R/activities/fix 0 | 0 s on later gaps | 2% / 2% on first phases only | 1 / 0 pp | No static line/byte or scheduled-read cut claimed; eligibility adds text | 30% / 0 / 30% | 0 / 0 / 0 / 0 / 0 | Incomplete source takes normal design path | K; C/K/K; K; C; C; K; K; K |
| G: verified context once | W 3%, D 3%; allocated I/T/R/activities/fix 0; unallocated implementation pass median 10% | 15 s: source context aids compose | 5% / 5% | 3 / 0 pp | No static line/byte or scheduled-read cut claimed; tighter compiler input | 0 / 0 / 0; compile cost can rise | 15% / 0 / 0 / 10% / 10% | Source mismatch requires fresh read; phase elapsed cannot regress | K; K/K/K; K; C; K; K; K; K |
| H: independent file owners | W 4%, D 2%; allocated I/T/R/activities/fix 0; unallocated implementation pass median 15% | 5 s: fewer assignment corrections | 3% / 3% | 1 / 0 pp | No static line/byte or scheduled-read cut claimed; clearer partition text | 0 / 0 / 0 | 10% / 0 / 0 / 0 / 0 | One hub owner, real lanes; phase elapsed cannot regress | K; K/K/K; K; C; K; K; K; K |
| I: exact early checks | W 1%, D 1%; allocated I/T/R/activities/fix 0; unallocated test pass and check-span medians 10% | 5 s: check list already known | 1% / 1% | 0 / 0 pp | No static line/byte or scheduled-read cut claimed; exact commands added | 0 / 0 / 0 | 5% / 0 / 0 / 0 / 0 | Same root gate; phase elapsed cannot regress | K; K/K/K; K; K; K; K; K; K |
| J: overlap independent checks | W 2%; D/allocated I/T/R/activities/fix 0; unallocated required-check span median 15%; per-check duration target 0 | 0 s: testing precedes closeout | 1% / 1% | 0 / 0 pp | No static line/byte or scheduled-read cut claimed; scheduling guard added | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Every check/result; no per-check or phase elapsed regression | K; C/C/K; K; K; K; K; K; K |
| K: read-only closeout formatter, alternative to B | W 2%, D 6%; I/T/R/activities/fix 0 | 0 s: no mechanism in measured gap | 6% / 6% | 0 / 3 pp | No static line/byte or scheduled-read cut claimed; adds formatter/schema | 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | Missing facts visible; director judges | K; C/K/K; K; C; K; K; K; K |

The I/T target rows in Candidates name the friction that G/H/I/J address.
Their Comparison score is positive on the new unallocated elapsed measure,
not on the old allocated share. Use shares as diagnostics only. R and each
activity remain scored even where acceptance moves to a different measure.
For B, link shrink to the completed phase and also report the phase whose
recorded interval contains it. Normal loop shrink occurs after the next launch.
Do not assign that saving to the completed phase's finish-to-start gap.
For E/F, the total doc-lead cut is a hypothesis, not the sum of component cuts.

A needs a read denominator before approval. The following schedule defines a
single ordinary loop route: one implementation prompt, two review prompts,
one code checkpoint, plan review, and shrink beside the next workers. No repair,
compaction, extra prompt, mode gate or final closeout occurs. The old column
counts required reads, not observed file opens. File sizes come from Baseline,
Contract full reads; the grouped bytes are arithmetic from its minimum sum.
The proposed column is a byte budget, n=0 built routes, not a measured revision.
The old file sizes use the printed Baseline window and its n=1 per named file;
the grouped row has n=5 files. Schedule totals have n=1 proposed route. Future
trials must print their actual before/after windows separately.

| Route step; files read | Old required schedule: bytes | Proposed A schedule: bytes |
| --- | --- | --- |
| Start: commands/unit/direct.md | Full file once: 92,400 | Router once: at most 4,096; original rule bodies move to the six files below |
| Core at start; runtime before dispatch; verification before checks; findings before synthesis; cleanup before completion; next-phase before selection | Bodies are within direct.md above | run_contract.md, worker_runtime.md, verification_contract.md, findings_contract.md, phase_cleanup.md, next_phase.md: aggregate at most 92,400; read each at its named step once |
| Prompt: docs/delegate/write_prompt_contract.md before implementation and each of two review prompts | Three reads at 23,224: 69,672 | One full read: 23,224; reuse only its recorded unchanged revision for the other prompts |
| Review: docs/delegate/dual_review.md | One read: 16,188 | One read: 16,188 |
| Code checkpoint and later shrink commit: commands/unit/checkpoint.md | Two reads at 17,964: 35,928 | One full read: 17,964; unchanged revision reused at shrink commit |
| Plan review: commands/plan/phase_review.md | One read: 33,476 | One read: 33,476 |
| Shrink: commands/plan/shrink.md | One read: 24,125 | One read: 24,125 |
| Dispatch: docs/delegate/launch_implementation.md | One read: 5,678 | One read: 5,678 |
| Add-on check: commands/unit/add_ons.md | One read: 6,268 | One read: 6,268 |
| Other required files at compose/checks/review/phase end: docs/delegate/compose_work_order.md, phase_checks.md, run_phase_review.md, phase_end.md; commands/unit/style_review.md | Each once: aggregate 20,118 | Each once: aggregate 20,118 |
| Full ordinary loop route, including shrink after next start | 303,853 | At most 243,537; at least 60,316 fewer bytes, or 19.8% |

The old minimum in Baseline is 239,441 bytes with each required file once.
This schedule adds two prompt reads and one checkpoint read. The proposed
schedule retains all unique rule bodies and adds the router budget. All new
headers and read guards must fit those budgets; deleting a rule to fit is forbidden.
Static unique bytes have that router-budget increase as a design cap;
static lines have no saving target. The exact new line and byte counts must
come from the built revision. The earlier 35% target is withdrawn.
Recording support can change the old-route file sizes. Recompute both columns
from the selected prospective old/new revisions before freezing the trial.
If complete rules cannot fit the caps, revise the budget and expected read cut
through the showrunner before deployment; do not treat these estimates as facts.
Extra prompts, changed content and compaction require new reads and separate
schedule rows. Never reuse a read across compaction or a changed revision.
Mode-specific routes add brief/report/CI/final and exception rules before they
qualify. Keep the old full-read cadence outside this specified loop route until
a separately approved schedule covers it. This example claims no other route saving.

Extend phase_process.py and its fixture tests to accept a selected contract
repository and revision independently of the measurement code revision.
Read blobs from that revision; reject an uncommitted or missing revision selector
rather than silently reading the measure's checkout. For each route, print
file paths, blob hashes, lines, bytes, cadence, total scheduled reads and the
static unique-size view. Dirty consumed inputs remain separate exposure
artifacts; they do not become a fake git revision. The proposed six-file
aggregate must expand into individual blob sizes when built. Fixture tests pin identical content in
different layouts, repeated reads, changed revisions and compaction rereads.

Rankings use future matched samples, n=0 trials today. Existing-phase rows and
new-plan rows have separate rankings; there is no common population weight
that would support a combined numerical order. Even within existing phases,
route eligibility differs. Read the orders as target priorities within each
eligible class, not measured portfolio benefit. Each entry shows token and
finish-to-start gap cuts. Ties favor lower total build cost.

| Existing-phase rank | Director tokens first: token cut; gap cut | Dispatch time first: token cut; gap cut |
| --- | --- | --- |
| 1 | B: 15%; 0 s | C: 0 to −2%; 15–50 s per eligible gap |
| 2 | Full A: 4–8%; 0–3 s | D: 0% inside phases; 45 s |
| 3 | K: 6%; 0 s; alternative to B | G: 5%; 15 s |
| 4 | G: 5%; 15 s | Full A: 4–8%; 0–3 s |
| 5 | H: 3%; 5 s | H: 3%; 5 s |
| 6 | I: 1%; 5 s | I: 1%; 5 s |
| 7 | J: 1%; 0 s; check span 15% | B: 15%; 0 s |
| 8 | D: 0% inside phases; 45 s | K: 6%; 0 s; alternative to B |
| 9 | C: 0 to −2%; 15–50 s per eligible gap | J: 1%; 0 s; check span 15% |

| New-plan rank | Director tokens first: first-phase token cut; first-doc-to-dispatch cut | Dispatch time first: first-phase token cut; first-doc-to-dispatch cut |
| --- | --- | --- |
| 1 | E: 4%; 20% | F: 2%; 30% |
| 2 | F: 2%; 30% | E: 4%; 20% |

These new-plan orders apply only where the same source meets both candidates'
content rules. Otherwise select by eligibility, not by this rank. Do not apply
the percentages to Baseline's multi-day tail. B and K are alternatives. All
other effects can overlap; there is no summed forecast for a candidate set.

Cheap A is Step 1, as the user chose. Its token target is 3–7% over 2–4 work
hours. B remains a later candidate at 15% over 28–40 h; full A's target is
4–8% over 10–16 h with merges, with a gap cut of 0–3 s. These are estimates,
n=0 trials, not a proved benefit ratio. B keeps the route layout and reduces
repeated closeout collection; full A adds revision-aware read accounting.
E/F remain separate because their first-phase population has no measured
weight against later phases. Collect the prospective old-route sample for
cheap A before changing its route.

## Recommendation

Director tokens first, with judgment quality held. The user chose this on
2026-10-28. Step 1 is cheap A: `commands/unit/direct.md` becomes a short route,
and each step reads only its own rule file. After a compaction the director
reads the always-read rules and the current step's file, found by tag name.

The adversarial review (for, against and a judge, all evidence scripts re-run)
sets the A and C numbers used in Comparison and Steps:

| Option | Director token cut | Gap cut | Work hours |
| --- | --- | --- | --- |
| Cheap A | 3–7% | 0–3 s | 2–4 |
| Full A | 4–8% (counted and weighted) | 0–3 s | 10–16 with merges |
| C | 0 to −2% | 15–50 s per eligible gap; 20–50% of gaps are eligible | 8–12 |

The 10% token and 10 s gap targets for A do not hold. Inserted phases start
about 2% of gaps (1.3–3.1%), not 28.2%: most letter ids are standing-plan
tickets. `direct.md` costs about 41k tokens as a Read (35k as raw text).
Cheap A's guards: it does not rely on the 20k restore after compaction, the
core rules are always read, each tag is found by its name, the tag inventory
stays complete, and no `/unit:delegate` alias copies the text.

The settling test is a 20-phase trial of cheap A. It measures context size
just after the reload, compactions per phase, and weighted tokens over each
phase plus its following gap. Phase 5 runs it. B, full A, G and I stay
candidates for later answers; C waits until dispatch time comes first.
Astra review `/tmp/claude/astra/20261020T222712Z-2504835/review.md` and the
adversarial verdict are folded into this document.

## Steps

Every step needs a separate user answer before live edits. Phase 3 copies the
approved files, target, recording work and undo into its Work Order. These
steps propose process and recorder changes; none is applied by this document.
The adversarial result is in Recommendation. Guilds destinations above stay
pending until the showrunner supplies their decisions.

Cheap A uses only its approved phase-boundary recording and three trial measures.
The common recording below applies to full A and the later candidates.
Common trial work is part of each total estimate below, not free filtering.
Add exposure evidence to scripts/direct/progress_history.py and fixture tests
in scripts/direct/test_progress_history.py. Wire the capture calls into
commands/unit/direct.md, docs/delegate/compose_work_order.md,
docs/delegate/write_prompt_contract.md and docs/delegate/phase_end.md.
Add a recorder read-contract operation that serves the exact selected bytes
and records their hash with the step. Test dirty content and changed revisions.
Call it at a full-read boundary; a manual statement that a file was read is not
revision evidence. At prompt/compile/check/closeout boundaries, record the resolved
contract root, immutable revision plus file blob hashes, route/mode, run and
phase instance, input prompt or plan hash, check-list hash and boundary time.
A hash of the implementation worktree does not identify ~/.claude's contracts.
If files are dirty, retain the exact consumed bytes in the existing phase
prompt artifact and record its content hash/path; a path without retained
bytes is not evidence. No extra measure database is created.

Expose those existing events to phase_process.py with fixture tests in
test_phase_process.py. Define TrialExposure as BeforeChange, AfterChange or
ExposureNotRecorded; retain the reason in the last state. No None, zero or
inferred deploy timestamp stands for missing exposure. Add exact unit, mode,
phase/plan class and exposure filters; read the selected contract revision
separately from the measurement version. Freeze that version for both samples.
For already cached text, retain the read event that served that exact revision;
compaction forces a new served read. This records delivered text, not proof
that a model understood it; required review and gates still check behavior.
Common work costs 8–12 estimated work hours per standalone candidate, n=0
trials; reuse it in later steps only after its evidence fits that step.
Full A and C use Recommendation's total estimates, which include recording.
Other totals below conservatively include common work each time. All totals
exclude observation wait time. Cheap A uses only its approved phase-boundary
recording and three trial measures, within its separate 2–4 hour estimate.

The current run_started event retains working_dir, worktree, branch, plan_doc
and main_agent. Phase and pass events retain ids and observed time bounds.
Usage.db retains mapped director turns. Git retains committed plan content and
first source commits. Existing phase prompts and check logs supply facts only
where their actual bytes remain. These sources can select unit, ids, recorded
pass times, model, file partition and named check commands. They do not record
the consumed contract revision, compiler route or checklist revision.
Do not reconstruct those missing facts from the implementation commit.

For every selected step, first deploy only its approved recording support with
the old process behavior. Then collect a prospective old-route sample, including
its actual ~/.claude inputs. Freeze that before window before deploying the
candidate behavior. After the showrunner names its deploy hash/time, collect
the matching after sample. A deploy time selects a possible window; consumed
revision evidence selects actual exposure. Keep other candidate exposure fixed.
No change caused by a moving Baseline window is a saving. If evidence is absent, report
ExposureNotRecorded and its n. Do not quietly substitute a different route.

All trial windows are [since, until) in the user zone (`scripts/lib/user_zone.py`). Phase trials need at
least 20 completed unmixed phases from at least two units present in both
windows. Show unit results separately; match mode, scope class, model and gates.
A new-plan trial needs at least 10 eligible plans per window, with matched
source content classes. These are collection thresholds, not statistical proof.
Print window, n, missing count, median, p90 and totals for each measure. Below
the threshold or with missing exposure, report not yet measurable and the next
collection condition. Do not call that outcome a failed saving.

The named median cut is the primary target. Less than half of that target
requires undo or a revised proposal through the showrunner. Every trial also
requires no regression in median or p90 phase elapsed time in either unit,
and no loss of judgment, main/independent review, ledger/closure, smoke or
required full checks. Changed workload or gates requires a matched sample or
an inconclusive result, never an apparent success. Unchanged finding counts
alone do not prove judgment. Keep all evidence when undoing a process change.

For G/H, acceptance uses each complete implementation pass's finish minus
start, without dividing by concurrent labels; report each lane class apart.
For I, require both the complete test-pass duration and required-check span
(first required check start to last required check finish) to improve by its
target. For J, accept only a shorter required-check span, retaining individual
check elapsed times and worker-time totals; no individual-check median/p90
may regress. Pass bounds exist in the recorder. Exact per-check times may
exist in mesh_runs logs; do not assume their presence. Add required check
identity, input tree hash, machine, start, finish and result references through
the existing recorder and docs/delegate/phase_checks.md before the prospective
old-route sample when absent. This elapsed-measure work costs a further
4–8 estimated hours for G/H/I/J and is in their totals. Fixture tests must
show that a fixed-duration pass overlapping another label does not get faster.
Allocated shares remain diagnostics with no acceptance threshold.

| Candidate | Evidence for its eligibility beyond common ids/mode/model | Required prospective record before old-route collection | Total estimated work hours, n=0 trials |
| --- | --- | --- | --- |
| B | Code/shrink commit hashes from git; closeout input hashes and route are absent | phase_end/checkpoint/run_phase_review/shrink calls record source phase, containing phase, route and evidence hash at each use; only then collect old closeout route | 28–40 |
| Full A | Prompt count from retained prompts/pass events; consumed read revisions are absent | Actual file read/step and revision events from direct and all A callers; expand both read schedules from selected revision, including exceptions | 10–16 with recording and merges |
| G | Work Order/source commit and file targets from retained prompt/git; compiler version is absent | to_phased_plan records source blobs, compiler/format revision and output hash in the plan header and existing run event; retain mismatch disposition | 24–40: base 12–20, common 8–12, elapsed 4–8 |
| I | Exact commands in prompt and finished logs where retained; checklist version and complete timings can be absent | Compiler and phase_checks record checklist hash, input tree and check boundaries; preserve gate identity | 20–32: base 8–12, common 8–12, elapsed 4–8 |
| C | Adjacent phase/review bounds exist; review opportunity, blocks and draft inputs are absent | dual_review/compose record next-order eligibility, user/dependency blocks and current source hash in both samples; after also record draft hash/invalidation and cost | 8–12 with recording |
| D | Validated Work Order artifact exists where retained; assembly version is absent | compose/write_prompt record manual old-envelope version and inputs, then assembly revision and same inputs after | 24–36 |
| E | Named git source commits and first phase bounds exist; format/review route version is absent | Existing compiler records old input/source/output hashes and review links; new design command also records its format after deployment; both retain source content class in plan headers/events | 24–36 |
| F | Issue content/approval links can be retained; issue eligibility and compile route are absent | proposal/compiler record complete-source eligibility verdict and review/approval evidence before old-route collection; same rule after | 16–24 |
| H | Prompt Workers/owned paths and hub list exist where retained; validator revision is absent | validator/write_prompt record partition class, hub count, validator and output hash before both samples | 20–36: base 8–16, common 8–12, elapsed 4–8 |
| J | Check set may exist in prompt/logs; independence and machine/timing evidence can be absent | phase_checks/write_prompt record check hashes, independence verdict, machine and every boundary/result before ordered old-route collection | 24–40: base 12–20, common 8–12, elapsed 4–8 |
| K | Same commit/check/ledger sources as B; formatter/closeout route is absent | checkpoint/phase_report/run_phase_review record manual route and source hashes before old-route collection; formatter revision after; no B exposure | 24–36 |

These records are changes to the existing event owner and its callers, not
filters that invent historical exposure. Steps below include all common files,
their row's capture callers and tests, the candidate files, and the selected
measure/filter files. A fresh session must include them in its owned Files.
Contract route decisions remain with the current owners.

1. **Cheap A — Route `direct.md`. Approved by the user (2026-10-28).**
   Make `commands/unit/direct.md` a short route: the always-read core rules,
   then one line per step naming its rule file. Move each rule body into its
   step file as it is; repair rules stay fix-rounds-unit's text and `<Guild>`
   text stays guild-process-unit's. After compaction the director reads the
   core rules and the current step's file by tag name. Keep the tag inventory
   complete; add no `/unit:delegate` copy. Start after fix-rounds-unit's
   `<FixDispatch/>` edits merge. Target: director tokens 3–7% lower per phase;
   gap 0–3 s. Phase 5 runs the 20-phase trial named in Recommendation.
   The before sample is prospective, from the deploy of Phase 3 recording
   with the old route. Phase 4 freezes that sample with `--exposure before
   --before-at <main HEAD at the freeze>` and then builds the route.
   The before anchor names the committed `direct.md` history; no route commit
   is needed to classify that sample.
   Total: 2–4 work hours plus the trial's recording. Undo: restore the single
   `direct.md` from git; retain the trial records.
   Phase 5 result (2026-11-15): inconclusive. The pooled median rose 3.06%
   (n=9 before, n=24 after), but every after row has no recorded worker model,
   and no-worker mode moved implementation into director tokens from
   2026-11-13. The context size after a recorded reload fell about 19% in
   cargo-liner-handler. A worker-mode re-measure, after the worker model is
   recorded, settles this step (Step log, After sample).
   Phase 30 result (2026-11-20): inconclusive. In worker mode, cargo-liner-handler
   fell 42.90% (n=2 before, n=6 after) and unit-board rose 16.10% (n=1, n=18).
   The worker model changed in cargo-liner-handler and is NotRecorded before in
   unit-board, so no row matches. The frozen before sample cannot match a later
   window; the next step goes to the showrunner (Step log, Worker-mode after sample).

2. **B — Reuse closeout facts. Needs the user.** Keep both commits, notice,
   plan review and completion in their current order. Add B's recording calls
   and collect the old-route sample before enabling reuse. Target median
   director input and output per recorded phase: 15% cut; after-pass share:
   6 pp cut; gap: 0 s. Secondary: D 15%, W 5%, shrink elapsed 20%.
   Select completed unmixed loop phases with code and shrink commits and a
   next phase, mapped director turns, closed pass bounds and confirmed B route.
   Include the same units and containing-phase exposure in both samples; link
   shrink to its source phase and do not move its elapsed time across recorded
   boundaries. Test stale content, ledger/check changes, interruption and
   shrink failure. Total: 28–40 work hours. Undo: restore separate collection
   and old route through an approved checkpoint; retain facts and links.
   Its expected gap benefit is zero.

3. **Full A — Route contract reads. Needs a separate answer after cheap A.** Keep
   cheap A exposure fixed and compare it with full A. Add selected-revision read
   accounting and capture the old schedule before moving text. Target median
   director input/output: 4–8%; gap: 0–3 s; D 10%, W 3%. Scheduled bytes target
   at least 19.8% lower only on the ordinary loop route specified above;
   static lines/bytes have no saving target. Select unmixed completed loop
   phases with exactly the named prompt/checkpoint route, unchanged gates and
   consumed read revisions. Extra dispatch/compaction/mode routes have separate
   samples and schedules. Test every tag, reachable gate, missing blob and
   reread rule. Total: 10–16 h with merges. Undo: restore old routing/read rules and callers;
   retain measurement support, selected revisions and both samples.

4. **G — Compile verified context. Needs a separate answer.** Change G's
   files and compiler recording calls, plus unallocated elapsed measurement.
   Collect old compiler-route evidence before changing requirements. Target
   complete implementation-pass median elapsed: 10% cut; phase elapsed cannot
   regress. Shares are diagnostics. Director input/output: 5%; gap: 15 s;
   W 3%, D 3%; Work Order edits 15%, inserted/split 10%.
   Select code phases with retained compiler/format/source/output hashes,
   comparable file targets and the same prior-step exposure. Exclude pure plan
   reconciliation and compare writer-lane classes apart. Report pass n and phase n separately. Test stale/missing
   source rejection and invariant pass duration under overlap. Total: 24–40 h.
   Undo: restore compiler requirements/validator; keep valid dispatched context
   and trial evidence.

5. **I — Compile exact checks. Needs a separate answer.** Change I's files,
   compiler/check recording calls and elapsed measures. Collect complete old
   ordered-check evidence first. Target test-pass and required-check-span
   medians: both 10% lower; phase elapsed cannot regress. Director input/output:
   1%; gap: 5 s; W 1%, D 1%, Work Order edits 5%. Select code phases with the
   same root gate, machine class, recorded complete test pass and check set,
   checklist/format/input hashes and unchanged prior exposure. Test root-gate
   retention, changed-tree invalidation and overlap-invariant duration.
   Total: 20–32 h. Undo: restore old checklist instructions; keep every gate,
   result and trial record.

6. **C then D — Dispatch-first alternative. Each needs its own answer.**
   C is not built now (user, 2026-10-28). C changes its three files and
   common/opportunity capture calls. Target gap median: 15–50 s lower on
   eligible gaps; director token target 0 to −2%, phase wall target 0. Select adjacent completed
   unmixed loop phases with a review-wait draft opportunity and no user or
   dependency block, established from recorded current inputs before either
   route runs. Include invalidated drafts, cost and changed orders; do not
   select only successful drafts. Minimum sample is the common phase threshold
   applied to eligible gaps. Pin no writes during review and stale rejection.
   Total C: 8–12 h with recording. Undo: stop drafts; compose after plan review.
   D then needs a separate C-only prospective before sample and envelope input
   capture, with the same adjacent-phase filter and confirmed assembly revision.
   Target gap: 45 s; phase tokens 0%. Pin missing/changed fields and director
   validation. Total D: 24–36 h. Undo: restore manual envelope assembly and
   remove unused assembler; retain Work Order validation. Never add C/D targets.

7. **E or F — New-plan trials. Each needs the user and guilds disposition.**
   Include candidate compiler/format/proposal capture files in addition to its
   base files. First instrument the old route and record prospective source
   eligibility. E targets first-doc-to-first-phase median 20% lower and
   first-phase input/output 4% lower; F targets 30% and 2%. Later gap targets
   are 0 s. Use the same content class before and after, required review,
   named source hashes, fully recorded commits, approval links and compile
   route. Missing commits give NotRecorded lead. Only an earliest named first
   commit after dispatch gives DocAfterDispatch; a later additional doc alone
   does not exclude a valid earlier lead. Report negative and missing leads
   apart. Require the common new-plan sample threshold. Pin missing facts,
   unresolved decisions, source links and required review. Totals E: 24–36 h;
   F: 16–24 h. Undo: restore old compile route; retain approved docs/issues/plans.

8. **H, J or K — Conditional alternatives. Each needs its own answer.**
   H adds partition/validator capture and unallocated pass measurement before
   the old route sample. Select matched code-phase writer/partition/hub-count
   classes, prior exposure and retained output hashes. Target implementation
   pass elapsed median 15%, tokens 3%, gap 5 s; phase elapsed cannot regress.
   Total H: 20–36 h. Pin hub collisions and overlap-invariant durations.
   Undo: restore prior partition validation; retain evidence and hub ownership.
   J adds check capture before the old ordered route sample. Select identical
   check/input/machine classes with recorded independence and results. Target
   unallocated required-check span median 15%, tokens 1%, gap 0 s; individual
   checks and phase median/p90 cannot regress. Report per-check and worker
   totals apart. Total J: 24–40 h. Pin shared-state refusal and the same-duration
   overlap fixture. Undo: restore ordered launches, retaining all checks.
   K uses B's population without B exposure; record old manual route and source
   hashes before adding its formatter. Target tokens 6%, after share 3 pp,
   gap 0 s; W 2%, D 6%. Total K: 24–36 h. Pin named missing-evidence states.
   Undo: restore manual formatting and remove unused formatter; retain sources.
   Each uses the common sample threshold, recording files and quality gates.

## Step log

### Frozen before sample

The measurement uses phase starts in `[2026-11-03T18:17:52Z, 2026-11-07T23:32:53Z)`.
The bounds are `[2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)`.
The start is the main deployment of the staff-lifecycle cut, `3fa44fde1`.
Postmaster's write-once reply records reached main before that cut.
Phases 17 and 20 supply no exposure target after the cut.
The route revision is `7733bee4cdb9d75cd9680482809eff05c1a788e3`.
It reached main at `2026-11-07T23:32:53Z`, or `2026-11-07 18:32:53 EST`.
The before anchor is its parent, `e1d8b73ed0274e8fee44952d1dd7500e1e2fdd30`.
The command uses `--route-revision`; it does not add `--before-at`.
The reader takes before hashes from that parent's `commands/unit/direct.md` history.
It selects `BeforeChange` only when the phase starts and finishes with the same recorded before hash.
A later phase must start with the same hash.
A phase-plus-gap interval must have one mapped director and no shared-director overlap.
The phase start selects the window; the gap can end after the upper bound.
These rules do not select on the token value or a successful process outcome.

The measured script is `/home/natepiano/worktrees/phases/scripts/direct/phase_process.py`.
Its last path commit is `3e2bf4c3418df4515eb60d53d651237a1a117faa`.
The file's Git blob is `98bef1370ee83586a43f1b0e12cd16b92b30876e`.
The measurement worktree HEAD is `96c882a1e44102e44e24fd1a9a13d41d3490fd91`.
All 18 invocations below exited 0 on 2026-11-08.
The summary runs reported zero source-record read problems.
Each summary agrees with its detail run on the trial measures.
The full output is `/tmp/claude/unit/29fc6964-2d74-4547-8edd-8764df425c44/mesh_runs/20261108T115459-1441441-690a.log`.
The board records each full invocation before it runs.
The source run records remain unchanged.
The two devtools selectors have unavailable compaction counts because their transcript has invalid JSON at line 13452.
The trial output below retains those missing states.

The nine selectors cover 31 distinct eligible phase instances in nine runs.
The original command outputs contain 34 detail rows because two selectors overlap.
The unit tables below contain each of the 31 eligible instances once.
`remove-running-section-handler` also selects `cargo-liner-handler` phases 66 and 63.
`sdlc-devtools` also selects `devtools` phase 7n.
The reader matches `--units` against run-start unit, worktree, branch, and working-directory name.
Seven selectors supply separate unit measures directly.
For the two overlapping selectors, the unit summaries below use only that unit's run rows.
The original commands remain the source for those rows.
Their selector-level exclusion counts remain separate from the unit measures.
No per-unit total includes another unit's phase.
The phase-time tables also contain only the named unit.

Per-unit measure counts:

| Unit | Eligible phase instances | Weighted tokens n | Raw input n | Raw output n | Compactions n | Reload request sizes n |
| --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 2 | 2 | 2 | 2 | 2 | 3 |
| claude-natedev-builds-natest | 1 | 1 | 1 | 1 | 1 | 3 |
| claude-natedev-builds-resources | 12 | 10 | 12 | 12 | 12 | 6 |
| claude-natedev-efficiency | 2 | 2 | 2 | 2 | 2 | 1 |
| claude-natedev-unit-board | 1 | 1 | 1 | 1 | 1 | 0 |
| devtools | 1 | 1 | 1 | 1 | 0 | 0 |
| hana_catalyst-build-speed-tests | 7 | 7 | 7 | 7 | 7 | 3 |
| remove-running-section-handler | 1 | 1 | 1 | 1 | 1 | 1 |
| sdlc-devtools | 4 | 3 | 4 | 4 | 0 | 0 |

The raw input, raw output, and compaction columns count phases with recorded values.
The last column counts requests with a recorded input size, not phases.
A zero measured count does not prove zero compactions or reloads.

### Matching fields and their sources

| Field | Source and rule |
| --- | --- |
| Run, display phase, instance, start | `/home/natepiano/.local/state/plan-delegate/runs/<run>.jsonl`, `phase_started` fields `run_id`, `phase_id`, `phase_instance_id`, and `timestamp`. |
| Mode | `NotRecorded` for every row. The selected run-start, phase-start, and pass-start events contain no phase mode. The retained phase prompts also supply no phase mode. No current state or branch name substitutes for it. |
| Scope class | Count distinct paths in the retained Work Order's `Files` list, including a named `Files:` boundary. A cited Git revision can retain that list. Small means 1–5 paths. Medium means 6–20 paths. Large means more than 20 paths. A prompt can name its list in a separate file. The row cites that file. Missing lists remain `NotRecorded`. |
| Worker model | The matching instance's `pass_started.called_agent` records supply family, model, effort, and pass kind. `unknown` models and absent worker passes become `NotRecorded`. Director models from `run_started.main_agent` do not substitute for worker models. |
| Gates | The cited Git Work Order, prompt's acceptance or verification section, or retained verification script supplies the required checks. These cells name requirements, not proof that each check passed. Missing gate sources remain `NotRecorded`. |
| Weighted tokens | Copy the complete `str(row.tokens.weighted)` value from each `--detail trial` row. Keep `Unweighted` states with their reason. Do not use the short summary cells as exact values. |

`work_order_file_targets` counts quoted path references across the prompt, not only its `Files` list.
It is not the scope count.
Git retains the resources Work Orders in `docs/plans/builds-resources.md` at their code checkpoints.
They supply scopes of 2, 1, 1, and 4 paths for phases 54, 73, 74, and 76.
Each matching row below cites the full checkpoint id and its acceptance requirements.
I also read each checkpoint's parent.
Those parent versions contain no reference to the corresponding phase.
The checkpoint Work Order is the retained source; it is not a separate snapshot from phase start.

The unit-board ad hoc prompt has no Work Order `Files` list.
Its checkpoint, `d021ff246d48fdc46c8ffed9c6e6afeed8e12853`, also retains no such list or its named plan.
Its scope therefore stays `NotRecorded`; the checkpoint's changed-file count is not a substitute.
That checkpoint names `test_progress_history.py`, `test_phase_reservation.py`, and basedpyright as its checks.
The row cites that commit message and the retained prompt.
The later `files` artifact alone does not establish a dispatched Work Order's list.

The source for Hana phase 23 is its retained baseline plan.
I read `dff432ff4905816a0f04ab687ddd16fa6311a37e:docs/hana/tool-based-ui-build-speed-tests.md` again.
Its Phase 23 Work Order lists only `.config/nextest.toml` and requires the command-palette suite and a Change-Review line.
That phase names no worker and has no worker pass.

The detail output omits the instance id.
A display id with several starts inside the window is therefore marked `Ambiguous`.
The candidate lists below record all its starts inside the window.
The row tables also retain the instances selected by the reader's start/finish pairing, in detail output order.
Those paired ids do not make the printed display label unique.
Phase 5 must retain this ambiguity when it matches samples.

The core keeps its additional tags.
This measurement moves or deletes no contract section.
A further cut of the core remains a candidate for the next phase.

### cargo-liner-handler

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units cargo-liner-handler --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units cargo-liner-handler --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=4; AfterChange n=0; ExposureNotRecorded n=8
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=8; NoFollowingPhase n=1; SharedDirector n=7

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median    p90  total
weighted tokens               2    4.8M   5.4M   9.5M
raw input with caches         2   30.4M  32.8M  60.9M
raw output                    2     87K    95K   174K
compactions                   2     1.5      2      3

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median   p90      total    not recorded
first request after contract Read result  3          126,885  144,679  392,696  0
Reload states: NoCompaction n=0 phases; NoReload n=0 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                 n phases  median     p90        total  not recorded
cargo-liner-handler  2         101.9 min  114.9 min  3.4 h  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/be6481c9-047e-4add-83c1-870d55a33343.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `be6481c9-047e-4add-83c1-870d55a33343/66` | `cdf264c2-600a-441d-98f2-90dfb1921426` | `2026-11-07T04:12:39.088+00:00` | `5387968.200000003` | 32783720 | 94848 | 2 | Unique |
| `be6481c9-047e-4add-83c1-870d55a33343/63` | `7d21bb7f-bd53-4090-a825-d3756ef5f772` | `2026-11-07T07:27:39.440+00:00` | `4148327.3000000007` | 28079781 | 79560 | 1 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 66 / `cdf264c2` | NotRecorded | small (5 paths) | `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/be6481c9-047e-4add-83c1-870d55a33343/phases/66/work_order.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler; live shots at 200×50 and 120×40; Change-Review |
| 63 / `7d21bb7f` | NotRecorded | medium (7 paths) | `codex / gpt-6.1-sol / high` (fix, impl, review) | `/tmp/claude/unit/be6481c9-047e-4add-83c1-870d55a33343/phases/63/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler; director live shots; Change-Review |

### claude-natedev-builds-natest

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-builds-natest --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-builds-natest --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=1.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=51; AfterChange n=0; ExposureNotRecorded n=30
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=30; NoFollowingPhase n=0; SharedDirector n=80

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median    p90  total
weighted tokens               1    7.2M   7.2M   7.2M
raw input with caches         1   50.2M  50.2M  50.2M
raw output                    1    164K   164K   164K
compactions                   1       3      3      3

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median   p90      total    not recorded
first request after contract Read result  3          116,514  116,855  349,008  0
Reload states: NoCompaction n=0 phases; NoReload n=0 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                          n phases  median    p90       total     not recorded
claude-natedev-builds-natest  1         91.2 min  91.2 min  91.2 min  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/2113de4f-9913-485a-9a51-61558bfd81db.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `2113de4f-9913-485a-9a51-61558bfd81db/4` | `c811de0c-5fd1-4cc5-ae39-cc709adeed48` | `2026-11-03T22:41:47.946+00:00` | `7205501.099999997` | 50152481 | 164100 | 3 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 4 / `c811de0c` | NotRecorded | medium (8 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/2113de4f-9913-485a-9a51-61558bfd81db/phases/4/work_order.md` | buildlog store/record tests; memory_admit and sweep tests; test_times tests; scripts/lib tests; basedpyright; warm query below 1 second; live build-log queries |

### claude-natedev-builds-resources

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-builds-resources --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-builds-resources --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=28; AfterChange n=0; ExposureNotRecorded n=7
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=7; ExposureNotRecorded: next phase starts with a different direct.md hash n=1; NoFollowingPhase n=1; SharedDirector n=17

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median    p90   total
weighted tokens              10    3.5M   6.4M   37.3M
raw input with caches        12   26.9M  43.5M  312.8M
raw output                   12     77K   154K    993K
compactions                  12       1      3      16
not recorded: weighted tokens n=2

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median   p90      total    not recorded
first request after contract Read result  6          105,457  114,388  626,763  10
Reload states: NoCompaction n=3 phases; NoReload n=10 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=2 phases; NotRecorded n=0 phases.
NoReload: no contract Read after compact_boundary; n=10
Unweighted: unweighted model '<synthetic>' at 2026-11-04T10:46:12.506000+00:00; n=1
Unweighted: unweighted model '<synthetic>' at 2026-11-05T12:59:31.655000+00:00; n=1
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                             n phases  median    p90        total   not recorded
claude-natedev-builds-resources  12        66.9 min  107.1 min  12.0 h  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/abea5ffb-4b99-499e-ae41-7ebb04630f9f.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/54` | `8f40a9b3-095c-4f39-9f9b-d76ba929e188` | `2026-11-04T00:23:23.197+00:00` | `1490333.0999999999` | 10601005 | 25752 | 0 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/39` | `ab1eaceb-27a5-48db-a6d7-a60cd02db6e1` | `2026-11-04T10:11:57.870+00:00` | `Unweighted(reasons=("unweighted model '<synthetic>' at 2026-11-04T10:46:12.506000+00:00",))` | 30994317 | 84670 | 2 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/56` | `8cb2a737-ecca-4ca0-9546-b73be76cb8ae` | `2026-11-04T13:33:37.312+00:00` | `3104643.8` | 24029824 | 49740 | 1 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/61` | `f9d8d345-fea6-49a3-8b68-f9ece2c5185c` | `2026-11-05T01:53:00.673+00:00` | `6395781.399999999` | 41587265 | 128191 | 3 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/63` | `afad3c7f-98bc-4542-bf4d-e26e9520977f` | `2026-11-05T03:21:36.283+00:00` | `6362407.5` | 43455879 | 137141 | 2 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/64` | `01bb236f-bb60-4bb1-a1c7-ec5505501553` | `2026-11-05T05:13:07.422+00:00` | `7427555.099999994` | 52589276 | 162444 | 3 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/69` | `1762ca33-e71b-4b99-82b9-355c6b750dbe` | `2026-11-05T11:33:44.810+00:00` | `Unweighted(reasons=("unweighted model '<synthetic>' at 2026-11-05T12:59:31.655000+00:00",))` | 29533353 | 82185 | 1 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/72` | `5d7d517a-aa5f-4c3d-8c3d-d42d5d0b5b19` | `2026-11-05T16:54:30.186+00:00` | `3856336.1000000006` | 29349795 | 72487 | 1 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/73` | `5bdfbe23-b06b-4e08-83cd-d09a66eb1259` | `2026-11-05T18:21:09.061+00:00` | `1494287.9000000001` | 10895974 | 29838 | 1 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/74` | `0d82e9a8-3357-4fa5-a308-17eeea921cb1` | `2026-11-05T18:44:16.879+00:00` | `730937.7000000003` | 5739953 | 16719 | 0 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/57` | `08c575e8-208b-4158-a4c9-fc1ab8f26f40` | `2026-11-05T21:32:07.995+00:00` | `4747762.5` | 24407919 | 154033 | 2 | Unique |
| `abea5ffb-4b99-499e-ae41-7ebb04630f9f/76` | `01ac0ecc-ba47-4341-9790-24e18ad212bf` | `2026-11-06T01:03:31.345+00:00` | `1643514.8` | 9575680 | 49619 | 0 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 54 / `8f40a9b3` | NotRecorded | small (2 paths) | `codex / gpt-6.1-sol / high` (review) | `git 1278447e8b6427c4d09491c7140d3cdeccaaa916:docs/plans/builds-resources.md`, Phase 54 | test_sweep.py; basedpyright on changed files |
| 39 / `ab1eaceb` | NotRecorded | small (5 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/39/implementation_prompt.md` | memory_admit and build-queue tests; basedpyright; replay report; one-day memory-kill follow-up |
| 56 / `8cb2a737` | NotRecorded | small (2 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/56/implementation_prompt.md` | build_hold tests; memory_admit tests; basedpyright on modules and callers |
| 61 / `f9d8d345` | NotRecorded | small (5 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/61/implementation_prompt.md` | sweep, tmp_sweep, push_texts tests; basedpyright; three warm floor dry runs below 30 seconds; retained target mapping |
| 63 / `afad3c7f` | NotRecorded | medium (6 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/63/work_order.md` | sweep, tmp_sweep, push_texts tests; basedpyright; Change-Review; delivery and restart cases |
| 64 / `01bb236f` | NotRecorded | medium (8 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/64/implementation_prompt.md` | build_shape, sweep, and memory tests; basedpyright; reader CPU comparison; floor dry run below 30 seconds |
| 69 / `1762ca33` | NotRecorded | small (4 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/69/implementation_prompt.md` | history-decode and evidence-query tests; replay equality; estimate median at most 0.436 seconds |
| 72 / `5d7d517a` | NotRecorded | small (2 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/72/implementation_prompt.md` | test_tmp_sweep; basedpyright; three named empty-marker and fallback cases |
| 73 / `5bdfbe23` | NotRecorded | small (1 path) | `codex / gpt-6.1-sol / high` (impl) | `git 9a1ced7c4aeec747360a168eeeb9bc0dc7f75b11:docs/plans/builds-resources.md`, Phase 73 | Report test and folder code with file:line and folder size; per-day cause counts or missing-evidence reasons; proposal code, seconds, disk cost, and config keys |
| 74 / `0d82e9a8` | NotRecorded | small (1 path) | `codex / gpt-6.1-sol / high` (impl) | `git f3b92b18e78a357215cf0e3594f028bba3f11664:docs/plans/builds-resources.md`, Phase 74 | Report the Mac checkout and target folder; cause with its record or a missing-evidence reason; repeat count; propose a fix only for two or more cases |
| 57 / `08c575e8` | NotRecorded | small (3 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `/tmp/claude/unit/abea5ffb-4b99-499e-ae41-7ebb04630f9f/phases/57/implementation_prompt.md` | measurement tests; basedpyright; wait-overlap comparison with missing-evidence states |
| 76 / `01ac0ecc` | NotRecorded | small (4 paths) | `claude / opus / xhigh` (review); `codex / gpt-6.1-sol / high` (fix, impl, review, test) | `git 432168bb96d918c90b159c00a4628c49c6b8e882:docs/plans/builds-resources.md`, Phase 76 | test_scratch, test_copies, test_tmp_sweep, test_folder_audit, test_crate_run; basedpyright; distinct task and deadline cases |

### claude-natedev-efficiency

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-efficiency --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-efficiency --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=13; AfterChange n=0; ExposureNotRecorded n=3
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=3; ExposureNotRecorded: next phase starts with a different direct.md hash n=1; NoFollowingPhase n=0; SharedDirector n=13

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median    p90  total
weighted tokens               2    3.2M   3.8M   6.5M
raw input with caches         2   19.3M  20.7M  38.6M
raw output                    2     85K    86K   171K
compactions                   2     0.5      1      1

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median   p90      total    not recorded
first request after contract Read result  1          101,428  101,428  101,428  0
Reload states: NoCompaction n=1 phases; NoReload n=0 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                       n phases  median    p90       total     not recorded
claude-natedev-efficiency  2         41.5 min  49.2 min  83.0 min  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/1ce2e169-3129-4f89-b65d-25ead85f2048.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `1ce2e169-3129-4f89-b65d-25ead85f2048/17z` | `0922b6b4-2fb1-46c8-8936-dd40cd6a8b06` | `2026-11-04T14:21:48.239+00:00` | `2676019.6999999993` | 17865912 | 85326 | 1 | Unique |
| `1ce2e169-3129-4f89-b65d-25ead85f2048/18c` | `f9e6d1c1-4925-4568-bd33-6e36e28e5649` | `2026-11-05T08:14:48.850+00:00` | `3811565.300000001` | 20725805 | 85538 | 0 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 17z / `0922b6b4` | NotRecorded | medium (14 paths) | `codex / gpt-6.1-sol / high` (fix, impl, review) | `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/17z/dispatch_1_prompt.txt`; `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/17z/files_17z` | basedpyright; git diff --check; verify.py hook tests |
| 18c / `f9e6d1c1` | NotRecorded | small (5 paths) | `codex / gpt-6.1-sol / high` (fix, impl, review) | `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/18c/dispatch_1_prompt.txt`; `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/18c/files_18c` | test_scratch_guard, test_codex_hooks, test_hook_dispatch, test_copy_guard in the worktree and baseline clone; basedpyright; git diff --check |

### claude-natedev-unit-board

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-unit-board --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units claude-natedev-unit-board --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=2; AfterChange n=0; ExposureNotRecorded n=0
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: next phase starts with a different direct.md hash n=1; NoFollowingPhase n=0; SharedDirector n=0

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median   p90  total
weighted tokens               1    1.1M  1.1M   1.1M
raw input with caches         1    5.7M  5.7M   5.7M
raw output                    1     11K   11K    11K
compactions                   1       0     0      0

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median  p90  total  not recorded
first request after contract Read result  0          —       —    —      0
Reload states: NoCompaction n=1 phases; NoReload n=0 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                       n phases  median    p90       total     not recorded
claude-natedev-unit-board  1         16.8 min  16.8 min  16.8 min  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/c7e0945c-3a78-4eae-9323-899ca2940c82.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `c7e0945c-3a78-4eae-9323-899ca2940c82/adhoc-reused-phase-reset` | `ee9cdd2a-6fa1-46bb-bcb9-806897dedc11` | `2026-11-04T00:19:47.690+00:00` | `1078853.7000000002` | 5712334 | 11106 | 0 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| adhoc-reused-phase-reset / `ee9cdd2a` | NotRecorded | NotRecorded | `codex / gpt-6.1-sol / high` (impl, review) | `/tmp/claude/unit/c7e0945c-3a78-4eae-9323-899ca2940c82/phases/adhoc-reused-phase-reset/impl_prompt.md`; `git show -s --format=%B d021ff246d48fdc46c8ffed9c6e6afeed8e12853` | test_progress_history.py; test_phase_reservation.py; basedpyright |

### devtools

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units devtools --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units devtools --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=39; AfterChange n=0; ExposureNotRecorded n=15
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=15; NoFollowingPhase n=0; SharedDirector n=53

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median   p90  total
weighted tokens               1    641K  641K   641K
raw input with caches         1    5.3M  5.3M   5.3M
raw output                    1     13K   13K    13K
compactions                   0       —     —      —
not recorded: compactions n=1

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median  p90  total  not recorded
first request after contract Read result  0          —       —    —      0
Reload states: NoCompaction n=0 phases; NoReload n=0 compactions; NotRecorded n=1 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
transcript NotRecorded: invalid JSON at line 13452; n=1
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit      n phases  median    p90       total     not recorded
devtools  1         29.4 min  29.4 min  29.4 min  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/fe59e5e3-0e2d-4361-a843-3881414f5f2e.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `fe59e5e3-0e2d-4361-a843-3881414f5f2e/7n` | `8dee922c-8aad-414f-81ff-286b305950b8` | `2026-11-04T12:42:25.947+00:00` | `641383.7999999999` | 5326477 | 12732 | NotRecorded | Ambiguous |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 7n / `8dee922c` | NotRecorded | small (3 paths) | `codex / gpt-6.1-sol / high` (impl) | `/tmp/claude/unit/fe59e5e3-0e2d-4361-a843-3881414f5f2e/phases/7n/implementation_prompt.md` | test_proposals_table; basedpyright; director merge_gate.py --tests-only |

Ambiguous display label `fe59e5e3-0e2d-4361-a843-3881414f5f2e/7n`: 2 starts fall inside the window.

| Candidate instance | Start UTC |
| --- | --- |
| `8dee922c-8aad-414f-81ff-286b305950b8` | `2026-11-04T12:42:25.947+00:00` |
| `11d57be5-d7c5-4b74-8791-801186db2743` | `2026-11-04T13:12:30.228+00:00` |

### hana_catalyst-build-speed-tests

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units hana_catalyst-build-speed-tests --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units hana_catalyst-build-speed-tests --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.

Trial counts, distributions, and excluded states:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=13; AfterChange n=0; ExposureNotRecorded n=10
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=10; NoFollowingPhase n=1; SharedDirector n=10

Trial measures — eligible phases, natedev only
Director tokens: phase plus gap; compactions: phase
measure                n phases  median    p90  total
weighted tokens               7    1.3M   1.9M   9.1M
raw input with caches         7    8.2M  12.3M  58.8M
raw output                    7     26K    50K   201K
compactions                   7       0      1      3

Context size after reload — raw input including caches | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
measure                                   n reloads  median   p90      total    not recorded
first request after contract Read result  3          134,698  138,372  374,221  0
Reload states: NoCompaction n=4 phases; NoReload n=0 compactions; NotRecorded n=0 phases, n=0 requests.
Weighted states: Unweighted n=0 phases; NotRecorded n=0 phases.
```

Phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                             n phases  median    p90    total   not recorded
hana_catalyst-build-speed-tests  7         82.8 min  3.2 h  12.0 h  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/1454cef1-c532-4ac2-a6bf-60b3c552296d.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/22` | `8a68bbbb-08cc-46df-b6c5-854bf244e2d4` | `2026-11-06T17:56:34.830+00:00` | `1031427.0999999999` | 7580208 | 25806 | 0 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/23` | `c558b946-90dd-4c93-aed2-a67cf604f598` | `2026-11-06T19:20:36.150+00:00` | `773338.9000000001` | 3666435 | 21835 | 1 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/25` | `fbb0dcc8-a6c0-4549-8b3a-71c01eb00bc7` | `2026-11-06T22:05:25.333+00:00` | `1730577.2999999996` | 10354647 | 49763 | 1 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/26` | `d2e18204-d91f-4128-92fc-047cf2153dd0` | `2026-11-07T01:16:37.147+00:00` | `1926798.1000000003` | 12323391 | 27310 | 0 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/27` | `5881a592-5e1a-4873-abfe-2c893fef759e` | `2026-11-07T03:37:06.298+00:00` | `1715623.7999999998` | 10984138 | 36613 | 0 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/29` | `87558be1-2a41-4e50-9bf1-00cd5ecaaf5a` | `2026-11-07T09:00:55.578+00:00` | `1254388.5000000005` | 8197882 | 24625 | 1 | Unique |
| `1454cef1-c532-4ac2-a6bf-60b3c552296d/30` | `c5039427-8e79-404b-8b1d-f2c9bde27ae1` | `2026-11-07T10:57:59.391+00:00` | `692195.1` | 5653013 | 14856 | 0 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 22 / `8a68bbbb` | NotRecorded | small (2 paths) | `codex / gpt-6.1-sol / high` (impl, review) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/22/implementation_prompt.md` | verify.sh test hana: two named tests before/after; steady_readout_precision and conduit motion pixel suites; verify.sh lint hana |
| 23 / `c558b946` | NotRecorded | small (1 path) | NotRecorded | `git dff432ff4905816a0f04ab687ddd16fa6311a37e:docs/hana/tool-based-ui-build-speed-tests.md, Phase 23` | verify.sh test hana --filter tool::command_palette::tests; Change-Review |
| 25 / `fbb0dcc8` | NotRecorded | small (3 paths) | `codex / gpt-6.1-sol / high` (fix, impl) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/25/implementation_prompt.md` | Mac g_framing and opening_gap timing before/after; final g_framing suite; verify.sh lint hana; restore temporary nextest config |
| 26 / `d2e18204` | NotRecorded | small (2 paths) | `codex / gpt-6.1-sol / high` (impl) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/26/implementation_prompt.md` | Mac timing trials; full final hana test run for a kept change; lint for changed non-Markdown files; nextest diff check |
| 27 / `5881a592` | NotRecorded | small (1 paths) | `codex / gpt-6.1-sol / high` (impl, review) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/27/implementation_prompt.md` | Mac timing comparison; natedev G-framing trace comparison; final hana suite; lint |
| 29 / `87558be1` | NotRecorded | small (2 paths) | `codex / gpt-6.1-sol / high` (impl) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/29/implementation_prompt.md` | Mac pocket_quiet_frames and camera-panel timing; final pocket, camera-panel, and frame_work suites; lint |
| 30 / `c5039427` | NotRecorded | small (3 paths) | `codex / gpt-6.1-sol / high` (impl) | `/tmp/claude/unit/1454cef1-c532-4ac2-a6bf-60b3c552296d/phases/30/implementation_prompt.md` | Mac landing/math/card timing; final placement_disk, math_selection_tests, and assembly_face_tests; lint |

### remove-running-section-handler

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units remove-running-section-handler --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units remove-running-section-handler --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.
The selector includes two cargo-liner-handler rows and one remove-running-section-handler row.

Unit-only measures from the exact `--detail trial` rows for run `21496649-0876-4315-8701-05f8943b788f`.
This run records only branch `remove-running-section-handler` among the selector fields.
The cargo-liner-handler run records the same branch.
No accepted selector isolates this run.
The calculation excludes every row from the other run.
It uses decimal arithmetic on the printed values, the usual median, and nearest-rank p90 at `ceil(0.9 × n)`.
A missing value stays missing and does not become zero.
Tokens cover phase plus gap; compactions cover the phase.

| Measure | n | Median | p90 | Total | Missing |
| --- | --- | --- | --- | --- | --- |
| weighted tokens | 1 | 4277661.099999998 | 4277661.099999998 | 4277661.099999998 | 0 |
| raw input including caches | 1 | 27530888 | 27530888 | 27530888 | 0 |
| raw output | 1 | 66708 | 66708 | 66708 | 0 |
| compactions | 1 | 1 | 1 | 1 | 0 |
| context size after reload (requests) | 1 | 129756 | 129756 | 129756 | 0 |

The row records one compaction and one reload request with input size `129756`.

Selector-level exclusions below include both runs and do not supply the unit-only measures:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=1.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=6; AfterChange n=0; ExposureNotRecorded n=9
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=9; NoFollowingPhase n=1; SharedDirector n=9
```

Unit-only phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit                            n phases  median     p90        total     not recorded
remove-running-section-handler  1         98.9 min   98.9 min   98.9 min  0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/21496649-0876-4315-8701-05f8943b788f.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `21496649-0876-4315-8701-05f8943b788f/34` | `f91decaf-0ce8-4242-ba78-c5b9c5d4ba9f` | `2026-11-07T14:31:25.825+00:00` | `4277661.099999998` | 27530888 | 66708 | 1 | Unique |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 34 / `f91decaf` | NotRecorded | small (1 paths) | NotRecorded | `/tmp/claude/unit/21496649-0876-4315-8701-05f8943b788f/phases/34/work_order.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler; no leftover theme folder |

### sdlc-devtools

Frozen invocations:

```sh
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units sdlc-devtools --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z
/home/natepiano/.claude/scripts/lib/py /home/natepiano/worktrees/phases/scripts/direct/phase_process.py baseline --exposure before --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units sdlc-devtools --since 2026-11-03T18:17:52Z --until 2026-11-07T23:32:53Z --detail trial
```

Both commands exited 0.
The selector includes devtools phase 7n and four sdlc-devtools instances of phase 3z.

Unit-only measures from the exact `--detail trial` rows for run `c96e80d9-b13e-4c13-aa6e-acfee5cbf068`.
This run records only branch `sdlc-devtools` among the selector fields.
The devtools run records the same branch.
No accepted selector isolates this run.
The calculation excludes every row from the other run.
It uses decimal arithmetic on the printed values, the usual median, and nearest-rank p90 at `ceil(0.9 × n)`.
A missing value stays missing and does not become zero.
Tokens cover phase plus gap; compactions cover the phase.

| Measure | n | Median | p90 | Total | Missing |
| --- | --- | --- | --- | --- | --- |
| weighted tokens | 3 | 1184759.9 | 2952753.1000000006 | 5124183.7000000004 | 1 |
| raw input including caches | 4 | 13156340 | 19202832 | 53454086 | 0 |
| raw output | 4 | 37687.5 | 60052 | 158095 | 0 |
| compactions | 0 | NotRecorded | NotRecorded | NotRecorded | 4 |
| context size after reload (requests) | 0 | NotRecorded | NotRecorded | NotRecorded | 0 known requests; 4 phase transcripts unavailable |

Weighted tokens have one `Unweighted` row.
All four phase transcripts are `NotRecorded` because the source transcript has invalid JSON at line 13452.

Selector-level exclusions below include both runs and do not supply the unit-only measures:

```text
Trial exclusions before exposure filter, selected units and phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST): mixed n=0; open unmixed n=0.
Trial exposure filter: before; select phase starts in [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST); phase-plus-gap end can follow window end.
Exposure: BeforeChange n=43; AfterChange n=0; ExposureNotRecorded n=19
Phase-plus-gap exclusions (states can overlap): ExposureNotRecorded: direct.md hash changed during phase n=19; NoFollowingPhase n=0; SharedDirector n=55
```

Unit-only phase time from the trial's eligible phase-time section:

```text
Trial phase time per unit — eligible start-selected phases, natedev only | [2026-11-03 13:17:52 EST, 2026-11-07 18:32:53 EST)
unit           n phases  median    p90       total     not recorded
sdlc-devtools  4         45.6 min  71.8 min  3.3 h     0
```

Source records:

- `/home/natepiano/.local/state/plan-delegate/runs/c96e80d9-b13e-4c13-aa6e-acfee5cbf068.jsonl`.

Selected phase instances and exact costs:

| Run / display phase | Instance selected by the reader | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | `6a0e64ae-4f03-4150-8450-b43d2f27fde1` | `2026-11-07T14:50:38.634+00:00` | `Unweighted(reasons=("unweighted model '<synthetic>' at 2026-11-07T15:04:33.511000+00:00",))` | 16569614 | 49306 | NotRecorded | Ambiguous |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | `45f60542-0f85-45e3-930a-fc49f24b1d60` | `2026-11-07T15:40:01.193+00:00` | `986670.6999999998` | 7938574 | 22668 | NotRecorded | Ambiguous |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | `e1aba65f-e698-43b7-af40-a61b7358521a` | `2026-11-07T16:24:39.606+00:00` | `1184759.9` | 9743066 | 26069 | NotRecorded | Ambiguous |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | `7831cad1-29c6-4c9c-adae-243994b25685` | `2026-11-07T20:46:44.300+00:00` | `2952753.1000000006` | 19202832 | 60052 | NotRecorded | Ambiguous |

Matching metadata:

| Phase / instance prefix | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| 3z / `6a0e64ae` | NotRecorded | NotRecorded | NotRecorded | NotRecorded | NotRecorded |
| 3z / `45f60542` | NotRecorded | NotRecorded | NotRecorded | NotRecorded | NotRecorded |
| 3z / `e1aba65f` | NotRecorded | NotRecorded | NotRecorded | NotRecorded | NotRecorded |
| 3z / `7831cad1` | NotRecorded | NotRecorded | NotRecorded | NotRecorded | NotRecorded |

Ambiguous display label `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z`: 7 starts fall inside the window.

| Candidate instance | Start UTC |
| --- | --- |
| `6a0e64ae-4f03-4150-8450-b43d2f27fde1` | `2026-11-07T14:50:38.634+00:00` |
| `45f60542-0f85-45e3-930a-fc49f24b1d60` | `2026-11-07T15:40:01.193+00:00` |
| `e1aba65f-e698-43b7-af40-a61b7358521a` | `2026-11-07T16:24:39.606+00:00` |
| `0e291e13-de19-4d17-a994-2918c2924c33` | `2026-11-07T17:04:05.360+00:00` |
| `53d7ff71-4c79-4c67-9252-70848295e37d` | `2026-11-07T19:47:50.468+00:00` |
| `7831cad1-29c6-4c9c-adae-243994b25685` | `2026-11-07T20:46:44.300+00:00` |
| `fd1efb5d-fd26-4783-8501-3c6e755fe9d7` | `2026-11-07T22:09:01.592+00:00` |


### After sample (Phase 5)

The after sample uses phase starts in `[2026-11-07T23:32:53Z, 2026-11-15T14:00:00Z)`.
The bounds are `[2026-11-07 18:32:53 EST, 2026-11-15 09:00:00 EST)`.
The start is the main time of the route revision `7733bee4cdb9d75cd9680482809eff05c1a788e3`.
The end is the collection time.
The measurement version is the before sample's version: blob `98bef1370ee83586a43f1b0e12cd16b92b30876e` at worktree HEAD `96c882a1e44102e44e24fd1a9a13d41d3490fd91`.
The worktree file changed after that version.
`git archive 96c882a1e scripts config` supplied a copy; its `phase_process.py` hash matches the blob, and its imports resolve inside the copy.

Each unit ran once as a summary and once with `--detail trial`:

```sh
/home/natepiano/.claude/scripts/lib/py <copy of 96c882a1e>/scripts/direct/phase_process.py baseline --exposure after --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units <unit> --since 2026-11-07T23:32:53Z --until 2026-11-15T14:00:00Z
/home/natepiano/.claude/scripts/lib/py <copy of 96c882a1e>/scripts/direct/phase_process.py baseline --exposure after --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3 --units <unit> --since 2026-11-07T23:32:53Z --until 2026-11-15T14:00:00Z --detail trial
```

The units are the nine before-sample units.
All 18 invocations exited 0 on 2026-11-15, and each reported zero source-record read problems.
The full output is `/tmp/claude/unit/29fc6964-2d74-4547-8edd-8764df425c44/phases/5/after_measure.log`.
A second run of all 18 invocations gave the same output, line for line: `after_measure_check.log` in the same folder.
In the after window no selector picks another unit's phase, so each unit's rows come from its own selector.

#### Exposure and exclusions

| Unit | AfterChange | ExposureNotRecorded | NoFollowingPhase | SharedDirector | Open unmixed | Eligible | Weighted known |
| --- | --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 17 | 3 | 1 | 4 | 0 | 12 | 12 |
| claude-natedev-builds-natest | 195 | 12 | 0 | 207 | 0 | 0 | 0 |
| claude-natedev-builds-resources | 1 | 0 | 0 | 1 | 0 | 0 | 0 |
| claude-natedev-efficiency | 6 | 1, plus 2 where the next phase starts with a different hash | 1 | 0 | 0 | 3 | 2 (1 `Unweighted`) |
| claude-natedev-unit-board | 8 | 1 | 6 | 0 | 0 | 3 | 3 |
| devtools | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| hana_catalyst-build-speed-tests | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| remove-running-section-handler | 12 | 5 | 1 | 14 | 0 | 1 | 1 |
| sdlc-devtools | 70 | 8, plus 1 where the next phase starts with a different hash | 10 | 60 | 2 | 6 | 6 |

Mixed is n=0 for every unit.
The exclusion states can overlap.
The after sample has 25 eligible phases and 24 with known weighted tokens.
Five units have eligible phases in both windows: cargo-liner-handler, claude-natedev-efficiency, claude-natedev-unit-board, remove-running-section-handler and sdlc-devtools.
builds-natest has no eligible phase because every after phase shares its director.
builds-resources, devtools and hana have no eligible after phase.

#### Weighted director tokens, phase plus gap (primary measure)

The values come from the exact `--detail trial` rows of both windows.
The median is the usual median; p90 is nearest-rank at `ceil(0.9 × n)`.

| Unit | Before n | Before median | Before p90 | After n | After median | After p90 | Median change |
| --- | --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 2 | 4768147.750000002 | 5387968.200000003 | 12 | 5224967.1 | 7392259.100000001 | +9.58% |
| claude-natedev-efficiency | 2 | 3243792.5 | 3811565.300000001 | 2 | 1966533.4000000004 | 2758278.200000001 | −39.38% |
| claude-natedev-unit-board | 1 | 1078853.7000000002 | 1078853.7000000002 | 3 | 2266444.2999999993 | 3327915.7999999984 | +110.08% |
| remove-running-section-handler | 1 | 4277661.099999998 | 4277661.099999998 | 1 | 2240040.3999999994 | 2240040.3999999994 | −47.63% |
| sdlc-devtools | 3 | 1184759.9 | 2952753.1000000006 | 6 | 1833327.0500000007 | 4530650.999999998 | +54.74% |
| Five units pooled | 9 | 2952753.1000000006 | 5387968.200000003 | 24 | 3043097.0 | 6547595.899999994 | +3.06% |

The pooled median rose 3.06%; it did not fall by 1.5% or more.
The pooled p90 rose 21.52%.
Two units fell and three rose.
The median of the five unit medians fell 30.94%, so the pooled sign depends on the unit mix.
cargo-liner-handler supplies 12 of 24 after rows and 2 of 9 before rows.

#### Compactions and context size after reload (reported, no target)

| Unit | Before compactions n / median / total | After compactions n / median / total | Before reload requests n / median | After reload requests n / median / p90 | After states |
| --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 2 / 1.5 / 3 | 12 / 3 / 29 | 3 / 126,885 | 7 / 102,725 / 202,074 | NoReload n=22 compactions |
| claude-natedev-efficiency | 2 / 0.5 / 1 | 3 / 1 / 3 | 1 / 101,428 | 3 / 113,931 / 119,429 | NoCompaction n=1 phase |
| claude-natedev-unit-board | 1 / 0 / 0 | 3 / 1 / 4 | 0 | 3 / 87,356 / 91,262 | NoReload n=1 compaction |
| remove-running-section-handler | 1 / 1 / 1 | 1 / 1 / 1 | 1 / 129,756 | 1 / 108,489 / 108,489 | none |
| sdlc-devtools | NotRecorded n=4 | NotRecorded n=6 | NotRecorded | NotRecorded n=6 phases | transcript invalid JSON at line 13452 |

`NoReload` means no contract Read after `compact_boundary`.
In cargo-liner-handler, 22 of 29 after compactions have no contract Read after them.

#### Phase time (quality held)

| Unit | Before n / median / p90 | After n / median / p90 | Result |
| --- | --- | --- | --- |
| cargo-liner-handler | 2 / 101.9 min / 114.9 min | 12 / 107.8 min / 14.1 h | median and p90 rose |
| claude-natedev-efficiency | 2 / 41.5 min / 49.2 min | 3 / 62.2 min / 88.8 min | median and p90 rose |
| claude-natedev-unit-board | 1 / 16.8 min / 16.8 min | 3 / 32.1 min / 41.4 min | median and p90 rose |
| remove-running-section-handler | 1 / 98.9 min / 98.9 min | 1 / 945.0 s / 945.0 s | median and p90 fell |
| sdlc-devtools | 4 / 45.6 min / 71.8 min | 6 / 40.5 min / 2.8 h | median fell; p90 rose |

Phase time rose in four of five units.
The quality-held condition does not hold for those four units.

#### After phase instances and exact costs

Source records are `/home/natepiano/.local/state/plan-delegate/runs/<run>.jsonl` for each run below.

| Unit | Run / display phase | Instance | Start UTC | Weighted tokens | Raw input including caches | Raw output | Compactions | Display match |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/2` | `6283f087-7936-44e0-be6a-3c3a5e72a9b6` | `2026-11-11T23:59:15.708+00:00` | `6280172.500000001` | 39312649 | 141961 | 3 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/4` | `17ed5612-5f8a-4364-bb8c-2599a03c06d0` | `2026-11-13T08:34:04.354+00:00` | `5004751.9` | 33948223 | 106804 | 3 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/5` | `1667bee7-34cd-42e7-9546-65051af7870b` | `2026-11-13T14:49:11.034+00:00` | `4918001.200000003` | 33899547 | 122207 | 2 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/8` | `eb6ea901-b26c-46af-a008-ca515d2ae24b` | `2026-11-13T22:24:38.710+00:00` | `6547595.899999994` | 41668715 | 174223 | 4 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/9` | `dc0a2635-a01d-4b0c-8fd4-279bce17951b` | `2026-11-13T23:46:27.288+00:00` | `2604777.4` | 18497053 | 56743 | 1 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/13` | `d8230617-03ef-4f06-882d-66e966644ee8` | `2026-11-14T04:07:48.354+00:00` | `7950049.400000007` | 53241729 | 182947 | 3 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/14` | `f66f9090-b84a-4898-9052-6c54ce5f4d3c` | `2026-11-14T14:13:26.125+00:00` | `2277439.7` | 16517115 | 49320 | 1 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/15` | `9eaff024-7d55-4503-ba65-d44c3d48becf` | `2026-11-14T14:43:58.302+00:00` | `5445182.299999998` | 39955786 | 116951 | 2 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/16` | `5c1491b3-e337-4576-b8bc-f76c1698b4f3` | `2026-11-14T16:25:01.381+00:00` | `6392315.799999994` | 43057661 | 164086 | 3 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/17` | `f993acd1-3223-49b2-93f2-e2ec92a1126e` | `2026-11-14T17:48:48.882+00:00` | `7392259.100000001` | 41576861 | 146185 | 3 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/19` | `ba848bbe-da77-4884-b36c-6623ab27678b` | `2026-11-15T07:54:06.986+00:00` | `3509194.1999999993` | 26533210 | 80148 | 1 | Unique |
| cargo-liner-handler | `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/20` | `28c92f95-5235-43ed-b331-66b46a985e1e` | `2026-11-15T10:55:17.639+00:00` | `4991841.800000001` | 33109500 | 131258 | 3 | Unique |
| claude-natedev-efficiency | `1ce2e169-3129-4f89-b65d-25ead85f2048/20` | `91ef4999-661a-4c5e-857b-da2df424c887` | `2026-11-09T15:02:22.049+00:00` | `Unweighted(reasons=("unweighted model '<synthetic>' at 2026-11-09T15:39:18.567000+00:00",))` | 23169080 | 99658 | 2 | Unique |
| claude-natedev-efficiency | `1ce2e169-3129-4f89-b65d-25ead85f2048/21` | `0cb18e08-5a9d-4f87-8d2e-7094107182cf` | `2026-11-09T16:07:20.317+00:00` | `1174788.5999999999` | 8815638 | 30080 | 0 | Unique |
| claude-natedev-efficiency | `1ce2e169-3129-4f89-b65d-25ead85f2048/23` | `9b4766b7-d41f-482d-b2b0-7ded62c37ae5` | `2026-11-09T17:10:10.070+00:00` | `2758278.200000001` | 15874848 | 85387 | 1 | Unique |
| claude-natedev-unit-board | `e6fe66d2-6674-4a1f-b9ec-6b6c3152b158/1` | `151463c0-731e-43b6-9b6b-ec24c79b8036` | `2026-11-12T22:15:31.532+00:00` | `2266444.2999999993` | 16736451 | 41596 | 1 | Unique |
| claude-natedev-unit-board | `e7c0912e-f757-4711-81ff-578259d1d73f/1` | `51847367-fa5c-4b46-afac-96151d7cfcb2` | `2026-11-13T03:03:57.198+00:00` | `1905966.0000000005` | 13326762 | 37918 | 1 | Unique |
| claude-natedev-unit-board | `60608201-0621-435b-87a7-62f0d3c82a39/1` | `9e9b044e-aaef-438d-92b5-b9a8de0a4895` | `2026-11-14T00:53:31.255+00:00` | `3327915.7999999984` | 21575357 | 82768 | 2 | Unique |
| remove-running-section-handler | `21496649-0876-4315-8701-05f8943b788f/75` | `e6bc7faa-0c8e-496a-ac9f-f9d721bdb726` | `2026-11-09T05:13:10.503+00:00` | `2240040.3999999994` | 16601192 | 38407 | 1 | Unique |
| sdlc-devtools | `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | one of the candidates below | see candidates | `1423465.6000000003` | 7148076 | 17876 | NotRecorded | Ambiguous |
| sdlc-devtools | `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/8s` | `36c12bae-c281-4ca9-b855-bc8c06fc2756` | `2026-11-08T15:12:01.657+00:00` | `2243188.500000001` | 15946162 | 45173 | NotRecorded | Unique |
| sdlc-devtools | `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/8t` | `7052a40e-167f-471b-8e76-09fa4391e6e4` | `2026-11-08T16:47:08.095+00:00` | `4530650.999999998` | 29885059 | 79977 | NotRecorded | Unique |
| sdlc-devtools | `eacd0bed-652c-4588-8132-a49dc07b67bb/1` | `d18c45f0-28e5-472a-81e0-c141368f0dd1` | `2026-11-09T09:15:58.127+00:00` | `2255618.6999999997` | 15673022 | 45035 | NotRecorded | Unique |
| sdlc-devtools | `39d78181-cfe5-4106-9a9d-544a8be4fdd3/1` | `bfbe1fda-3969-48bd-9bdd-d9d46db7342b` | `2026-11-09T15:37:06.390+00:00` | `1164626.5` | 6710737 | 29156 | NotRecorded | Unique |
| sdlc-devtools | `95037808-045b-425b-a548-dd00c41e185a/1` | `929286f8-555a-4a7f-9794-98ef2a596b79` | `2026-11-10T18:58:04.169+00:00` | `658326.9000000001` | 5523849 | 12307 | NotRecorded | Unique |

Matching metadata:

| Run / display phase | Mode | Scope class | Worker model and pass kinds | Source for scope and gates | Gates |
| --- | --- | --- | --- | --- | --- |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/2` | NotRecorded | medium (11 paths) | NotRecorded: `unknown / unknown / unset` (fix, impl, review, test) | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/2/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/4` | NotRecorded | small (4 paths) | NotRecorded: `unknown / unknown / unset` (fix, impl, review, test) | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/4/implementation_prompt.md` | verify.sh test; verify.sh lint (cargo-handler, tui_pane, cargo-tile) |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/5` | NotRecorded | medium (7 paths) | NotRecorded: `unknown / unknown / unset` (fix, impl, review, test) | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/5/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/8` | NotRecorded | medium (7 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/8/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/9` | NotRecorded | medium (7 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/9/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/13` | NotRecorded | small (4 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/13/implementation_prompt.md` | verify.sh test; verify.sh lint (cargo-handler, tui_pane, cargo-tile) |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/14` | NotRecorded | medium (8 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/14/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh test cargo-tile; verify.sh test tui_pane; verify.sh lint (cargo-handler, tui_pane, cargo-tile) |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/15` | NotRecorded | medium (12 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/15/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/16` | NotRecorded | medium (8 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/16/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/17` | NotRecorded | medium (7 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/17/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/19` | NotRecorded | small (3 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/19/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/20` | NotRecorded | small (4 paths) | NotRecorded: no worker pass | `/tmp/claude/unit/54fb1c7e-28f5-4eed-b9ef-08c60ce15bf6/phases/20/implementation_prompt.md` | verify.sh test cargo-handler; verify.sh lint cargo-handler |
| `1ce2e169-3129-4f89-b65d-25ead85f2048/20` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (fix, impl, review) | `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/20/implementation_prompt.md` | NotRecorded |
| `1ce2e169-3129-4f89-b65d-25ead85f2048/21` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review) | `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/21/implementation_prompt.md` | NotRecorded |
| `1ce2e169-3129-4f89-b65d-25ead85f2048/23` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review) | `/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048/phases/23/implementation_prompt.md` | NotRecorded |
| `e6fe66d2-6674-4a1f-b9ec-6b6c3152b158/1` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (fix, impl, review, test) | NotRecorded | NotRecorded |
| `e7c0912e-f757-4711-81ff-578259d1d73f/1` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review, test) | NotRecorded | NotRecorded |
| `60608201-0621-435b-87a7-62f0d3c82a39/1` | NotRecorded | NotRecorded | NotRecorded: no worker pass | NotRecorded | NotRecorded |
| `21496649-0876-4315-8701-05f8943b788f/75` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review) | NotRecorded | NotRecorded |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review, test) | NotRecorded | NotRecorded |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/8s` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (fix, impl, review) | NotRecorded | NotRecorded |
| `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/8t` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (fix, impl, review) | NotRecorded | NotRecorded |
| `eacd0bed-652c-4588-8132-a49dc07b67bb/1` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review, test) | NotRecorded | NotRecorded |
| `39d78181-cfe5-4106-9a9d-544a8be4fdd3/1` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review) | NotRecorded | NotRecorded |
| `95037808-045b-425b-a548-dd00c41e185a/1` | NotRecorded | NotRecorded | NotRecorded: `unknown / unknown / unset` (impl, review) | NotRecorded | NotRecorded |

The efficiency prompts exist but have no `Files` list and no acceptance gate, so scope and gates stay `NotRecorded`.
The unit-board, remove-running and sdlc-devtools runs retain no phase prompt.

Ambiguous display label `c96e80d9-b13e-4c13-aa6e-acfee5cbf068/3z`: 3 starts fall inside the after window.

| Candidate instance | Start UTC |
| --- | --- |
| `0c744ee6-021e-415f-bbd9-f045fad5126e` | `2026-11-08T03:14:42.908+00:00` |
| `43667e97-b180-4e60-b911-d75789467613` | `2026-11-08T12:28:56.397+00:00` |
| `8d9f7b2e-70cb-40a5-9ddb-2c043fc01617` | `2026-11-09T04:13:56.788+00:00` |

#### Matching result

| Control | Before | After | Match |
| --- | --- | --- | --- |
| Mode | NotRecorded | NotRecorded | Not a control; a limit in both windows (showrunner, 2026-11-08) |
| Worker model | cargo-liner-handler and efficiency: `codex / gpt-6.1-sol / high`; others NotRecorded | 15 rows `unknown / unknown / unset`; 10 rows have no worker pass | No: NotRecorded after; the workload also changed |
| Scope class | known for cargo-liner-handler, efficiency and remove-running-section-handler; others NotRecorded | known for cargo-liner-handler only; others NotRecorded | Only cargo-liner-handler has a value in both windows |
| Gates | known for cargo-liner-handler, efficiency, unit-board and remove-running-section-handler; sdlc-devtools NotRecorded | known for cargo-liner-handler only (`verify.sh` test and lint); others NotRecorded | Only cargo-liner-handler has a value in both windows |

The result is **inconclusive**.
It is not a pass and not a failure.
Worker model is `NotRecorded` in every after row.
`progress_history.begin_dispatch` records `called_family="unknown"`, `called_model="unknown"` and `called_effort="unset"` for every pane dispatch.
Its caller is `scripts/production/worker.py`.
This began with `a453a2ca4` (herdr-worker-panes phase 8, 2026-11-05).
The last known `called_agent` in the run records is at `2026-11-07T16:10:39Z`.
The workload also changed.
No-worker mode started on 2026-11-13: cargo-liner-handler phases 8 to 20 and unit-board `60608201/1` have no worker pass, so the director wrote the code.
Director tokens in those phases include implementation work that workers did in the before window.

The likely reasons the measure did not fall:

1. No-worker mode moved implementation into the director's tokens and phase time.
2. Compactions per phase rose (cargo-liner-handler median 1.5 to 3), and phases ran longer.
3. After most compactions the transcript shows no contract Read (`NoReload` 22 of 29 in cargo-liner-handler).
   The measure does not count skill text that Claude Code restores after a compaction, so the cause is not known.
   Where a read is recorded, the context size after reload fell (cargo-liner-handler 126,885 to 102,725, −19%).

#### Changes inside the windows

`trial_exposure` reads only the `direct.md` hash.
The changes below can change director work without changing that hash.
Each line is a first-parent main commit, its UTC main time and the watched files it changed.

Recorder, launcher, hook, wait publisher and `phase_process.py` changes inside the after window (95).
The historical file list included `codex_mesh.py` and `mesh_runs.py` before their deletion at `aac335c11` on 2026-11-09.
The other watched files were `progress_history.py`, `phase_process.py`, `implement.sh`, `review.sh`, `verify.sh`, `merge_checkpoint.py`, `stop-direct-continue.py`, `user-prompt-submit-conversation-pause.py` and `conversation_pause.py`.

```text
270935b38 2026-11-08T01:21:02Z codex_mesh.py,conversation_pause.py,merge_checkpoint.py,mesh_runs.py
e036315ca 2026-11-08T06:11:52Z verify.sh
7f940ee02 2026-11-08T06:13:08Z conversation_pause.py,stop-direct-continue.py,user-prompt-submit-conversation-pause.py
be9a2e260 2026-11-08T11:35:19Z codex_mesh.py,mesh_runs.py,progress_history.py,review.sh,verify.sh
1824aa902 2026-11-08T12:09:30Z mesh_runs.py
fe79b47d4 2026-11-08T14:51:01Z progress_history.py
f4131e77b 2026-11-08T15:31:21Z verify.sh
5a82f5ee5 2026-11-08T19:10:29Z verify.sh
3753da7e6 2026-11-08T19:58:54Z merge_checkpoint.py
1c2398051 2026-11-08T20:27:12Z mesh_runs.py
5f4c1669d 2026-11-09T03:16:06Z progress_history.py
0fd3716d1 2026-11-09T03:56:07Z progress_history.py
ebb2b6cdf 2026-11-09T04:39:07Z merge_checkpoint.py
ce1655f97 2026-11-09T04:45:44Z merge_checkpoint.py,user-prompt-submit-conversation-pause.py
aac335c11 2026-11-09T04:57:18Z codex_mesh.py,mesh_runs.py,verify.sh
21badbab2 2026-11-09T08:22:50Z verify.sh
73b8acacd 2026-11-09T08:26:59Z progress_history.py
782118892 2026-11-09T08:53:30Z merge_checkpoint.py
0620a2fe4 2026-11-09T08:59:02Z verify.sh
419210fea 2026-11-09T08:59:29Z progress_history.py
efd51778e 2026-11-09T10:14:59Z progress_history.py
bc4823759 2026-11-09T11:50:20Z merge_checkpoint.py
ce04fc652 2026-11-09T13:56:49Z merge_checkpoint.py,progress_history.py
4b7ee03d3 2026-11-09T14:25:41Z progress_history.py
1e6353ead 2026-11-09T14:39:57Z merge_checkpoint.py
c5b250e4a 2026-11-09T15:39:58Z merge_checkpoint.py
9215c98e8 2026-11-09T16:30:04Z merge_checkpoint.py
989b483a4 2026-11-09T16:50:31Z merge_checkpoint.py
414da9318 2026-11-09T18:40:01Z verify.sh
648f6f5ef 2026-11-09T19:32:40Z merge_checkpoint.py
3ed8a0515 2026-11-09T21:45:40Z progress_history.py
50f7fef6a 2026-11-09T23:08:58Z review.sh
baa3b664c 2026-11-09T23:40:22Z merge_checkpoint.py,progress_history.py
c2b7550c3 2026-11-10T00:24:29Z verify.sh
f9346625d 2026-11-10T14:15:50Z verify.sh
fbfb2d84e 2026-11-10T14:59:07Z conversation_pause.py,progress_history.py,user-prompt-submit-conversation-pause.py
b345301bf 2026-11-10T16:00:25Z progress_history.py
3a26b7778 2026-11-10T20:12:30Z progress_history.py
18f2d7895 2026-11-10T20:26:43Z progress_history.py
c72083931 2026-11-11T01:45:57Z verify.sh
fb602d0d5 2026-11-11T05:14:41Z progress_history.py
8d347063c 2026-11-11T08:04:57Z progress_history.py,verify.sh
6ea2ca254 2026-11-11T08:22:05Z progress_history.py
fb130b1da 2026-11-11T14:52:15Z progress_history.py
6b2deacbe 2026-11-11T20:10:14Z merge_checkpoint.py
f2b5d7a9c 2026-11-11T20:41:01Z merge_checkpoint.py
428a6fe5e 2026-11-11T21:19:22Z progress_history.py,verify.sh
d6c43303c 2026-11-11T21:32:22Z merge_checkpoint.py
95746504a 2026-11-11T21:46:05Z merge_checkpoint.py
1042dc697 2026-11-11T22:12:34Z review.sh
7271ef1a0 2026-11-11T22:45:45Z merge_checkpoint.py
f4e6ee9f2 2026-11-11T23:34:51Z phase_process.py
669977426 2026-11-12T00:51:25Z conversation_pause.py
a7e497867 2026-11-12T06:14:03Z merge_checkpoint.py
3b7275d0a 2026-11-12T06:49:41Z verify.sh
600e89650 2026-11-12T09:19:33Z progress_history.py
5dd579ca9 2026-11-12T14:17:57Z verify.sh
a416e7732 2026-11-12T16:16:22Z review.sh,verify.sh
677c7e007 2026-11-12T19:05:56Z progress_history.py
9063235fd 2026-11-12T19:30:45Z phase_process.py
ca7d7e3f1 2026-11-12T22:50:07Z progress_history.py,stop-direct-continue.py
82f0164c5 2026-11-12T23:20:16Z progress_history.py
9e3cb0cc4 2026-11-13T01:03:08Z progress_history.py
d22063fc6 2026-11-13T01:24:31Z merge_checkpoint.py
2491d3999 2026-11-13T01:34:30Z merge_checkpoint.py
6f866b024 2026-11-13T02:11:03Z merge_checkpoint.py
be33ee59f 2026-11-13T11:11:24Z verify.sh
9aa7fa219 2026-11-13T11:57:56Z verify.sh
6b0997ba6 2026-11-13T12:56:09Z merge_checkpoint.py
712b81c6f 2026-11-13T15:13:42Z conversation_pause.py,merge_checkpoint.py,user-prompt-submit-conversation-pause.py
8d22359f0 2026-11-13T16:15:12Z verify.sh
92b2403f8 2026-11-13T17:47:37Z progress_history.py
8b656e8ec 2026-11-13T18:07:00Z merge_checkpoint.py
f3e703de9 2026-11-13T18:51:56Z verify.sh
c097234d1 2026-11-14T01:49:15Z merge_checkpoint.py,progress_history.py
34c549e52 2026-11-14T02:28:30Z progress_history.py
d9e701950 2026-11-14T03:31:58Z progress_history.py,stop-direct-continue.py
6eb083384 2026-11-14T04:01:55Z verify.sh
a2799cecd 2026-11-14T04:08:22Z verify.sh
84e097a9d 2026-11-14T05:35:36Z verify.sh
c1c251585 2026-11-14T14:11:02Z verify.sh
44599e211 2026-11-14T16:40:49Z stop-direct-continue.py
7fd52eaa9 2026-11-14T17:01:15Z merge_checkpoint.py
81792c494 2026-11-14T17:51:04Z merge_checkpoint.py
553195712 2026-11-14T19:12:36Z progress_history.py
42e3aa6d1 2026-11-14T19:12:38Z merge_checkpoint.py
fb0042672 2026-11-14T19:41:02Z verify.sh
44909a1da 2026-11-14T19:41:04Z merge_checkpoint.py
fc74d6355 2026-11-15T01:13:11Z merge_checkpoint.py
aa981e3a0 2026-11-15T01:29:57Z verify.sh
13e29cac4 2026-11-15T06:06:49Z verify.sh
4dcb0a6c3 2026-11-15T06:15:09Z verify.sh
5d60575fc 2026-11-15T07:11:15Z merge_checkpoint.py
be9adce60 2026-11-15T08:18:39Z verify.sh
14d97916b 2026-11-15T13:14:57Z verify.sh
```

Changes to `docs/direct/*.md` and `scripts/direct/phase_reservation.py` inside either window (40).
`ba32f25a0` is Phase 21.
`1fc8ae186` adds `no_worker_mode.md`.

```text
before 3fa44fde1 2026-11-03T18:17:52Z compose_work_order.md,write_prompt_contract.md
before 3df974c46 2026-11-04T00:36:15Z phase_reservation.py
before b686f8b6c 2026-11-04T06:29:55Z compose_work_order.md
before c03bf71d2 2026-11-04T09:31:17Z dual_review.md,phase_checks.md,write_prompt_contract.md
before 673d5ebaf 2026-11-04T12:22:52Z write_prompt_contract.md
before 36d6e99ef 2026-11-05T20:07:50Z dual_review.md,launch_implementation.md,phase_reservation.py,run_phase_review.md,write_prompt_contract.md
before 9ba842c60 2026-11-06T02:21:32Z write_prompt_contract.md
before 1531ded7b 2026-11-06T07:29:37Z dual_review.md,phase_end.md
before c7754c2d6 2026-11-06T09:03:00Z run_phase_review.md
before 18322ec3c 2026-11-06T18:40:31Z dual_review.md,launch_implementation.md,phase_end.md,run_phase_review.md,write_prompt_contract.md
before 6b967b587 2026-11-07T00:31:17Z compose_work_order.md,dual_review.md,launch_implementation.md,write_prompt_contract.md
before c2852a093 2026-11-07T05:18:11Z compose_work_order.md,dual_review.md,launch_implementation.md,write_prompt_contract.md
before 1ebfac980 2026-11-07T06:57:55Z compose_work_order.md,dual_review.md,launch_implementation.md,phase_reservation.py,write_prompt_contract.md
before 10ab1f294 2026-11-07T10:15:52Z phase_reservation.py
before 7100fd016 2026-11-07T13:04:40Z write_prompt_contract.md
before 189c7444b 2026-11-07T20:20:53Z write_prompt_contract.md
after 7733bee4c 2026-11-07T23:32:53Z authorization.md,berth_decisions.md,codex_dispatch_wait.md,early_review.md,final_gate_commit.md,held_astra_roles.md,launch_failure.md,phase_end.md,phase_reservation.md,phase_reservation.py,repair_rounds.md,standing_plan_refill.md,ux_review.md,verification.md
after 2660b3729 2026-11-08T00:24:09Z dual_review.md,repair_rounds.md,write_prompt_contract.md
after be9a2e260 2026-11-08T11:35:19Z phase_reservation.py
after 1824aa902 2026-11-08T12:09:30Z phase_reservation.py
after ba32f25a0 2026-11-08T18:08:55Z phase_reservation.md,phase_reservation.py
after aac335c11 2026-11-09T04:57:18Z dual_review.md,launch_failure.md,launch_implementation.md,phase_end.md,repair_rounds.md,run_phase_review.md,write_prompt_contract.md
after 21badbab2 2026-11-09T08:22:50Z final_gate_commit.md
after 73b8acacd 2026-11-09T08:26:59Z dual_review.md,early_review.md,launch_implementation.md
after 3ed8a0515 2026-11-09T21:45:40Z final_gate_commit.md,launch_implementation.md,write_prompt_contract.md
after 1fc8ae186 2026-11-09T23:31:13Z launch_failure.md,no_worker_mode.md
after 5277677db 2026-11-10T00:18:18Z standing_plan_refill.md
after f9346625d 2026-11-10T14:15:50Z verification.md
after fbfb2d84e 2026-11-10T14:59:07Z repair_rounds.md
after 1a6593cd8 2026-11-11T14:46:04Z launch_failure.md,launch_implementation.md,run_phase_review.md,write_prompt_contract.md
after 5aac5284d 2026-11-11T21:19:33Z write_prompt_contract.md
after d6c43303c 2026-11-11T21:32:22Z phase_end.md
after a7aca35f2 2026-11-12T19:47:17Z held_astra_roles.md
after ca7d7e3f1 2026-11-12T22:50:07Z phase_end.md,restart_takeover.md,run_phase_review.md,standing_plan_refill.md,style_unit.md
after f3e703de9 2026-11-13T18:51:56Z write_prompt_contract.md
after c097234d1 2026-11-14T01:49:15Z no_worker_mode.md,phase_reservation.py
after d9e701950 2026-11-14T03:31:58Z write_prompt_contract.md
after d0f58125d 2026-11-14T03:37:53Z phase_reservation.py
after c1c251585 2026-11-14T14:11:02Z verification.md
after 42e3aa6d1 2026-11-14T19:12:38Z no_worker_mode.md
```

#### Proposal

The proposal goes to the user as one question.

1. Keep cheap A.
   The route did not fall by 1.5%, but the no-worker workload and the missing worker model explain the result better than the route does.
   An undo now would also remove the one measured gain: a smaller context after each recorded reload.
2. Record each worker's model at dispatch.
   `begin_dispatch` takes the model, family and effort of the worker the pane launched.
3. Measure cheap A again on at least 20 eligible worker-mode phases from at least two units after that fix.
   Use the same frozen protocol.
4. Start no new step (B, full A, G or I) until that result.
5. In the same phase, find why 22 of 29 cargo-liner-handler compactions show no contract Read, and report the cause.
   A change to the measure is a separate proposal, because the trial keeps its frozen measurement version.

### Worker model and NoReload cause (Phase 29)

The showrunner settled the Proposal on 2026-11-15 without a user question: keep cheap A, fix the worker-model recording now, and measure again after the workers-back notice.

#### Worker model at dispatch

1. `progress_history.begin_dispatch` takes a `CalledAgent` (family, model, effort).
   The default is `CALLED_AGENT_NOT_RECORDED` (`unknown / unknown / unset`).
2. `worker.launched_agent(row)` reads the worker's newest pane launch record.
   It returns the launch kind as the family, the kept `--model`, and the kept effort.
   A Codex launch keeps its effort in `model_reasoning_effort`; a Claude launch keeps no effort, so it records `unset`.
3. A launch with no record or no kept model records `unknown / unknown / unset`.
   The recorder never infers a model.
4. A live check on 607 worker rows: 30 have a launch record and resolve (for example `codex / gpt-6.1-sol / high` and `claude / opus / unset`).
   The other 577 have no launch record and stay `unknown`.

#### NoReload cause

The probe read the cargo-liner-handler director transcript (`fc0ab8f8`) for each `compact_boundary` from 2026-11-07T23:32:53Z to 2026-11-15T14:00:00Z.
It counted every tool call whose input names `commands/unit/direct.md`, inside and outside phase windows.

| After the boundary | Restored skill text present | Restored skill text absent | Total |
| --- | --- | --- | --- |
| `Read` of `direct.md` | 20 | 7 | 27 |
| Bash read only (`cat`, `sed -n`, `head`) | 16 | 5 | 21 |
| No read of `direct.md` | 35 | 3 | 38 |
| Total | 71 | 15 | 86 |

There are two causes:

1. Claude Code puts the text of each invoked skill back after compaction, cut short.
   With that text present, the director often continues without a reload: 35 of 71 boundaries.
2. The director reloads with Bash in 21 of 86 boundaries.
   The measure counts only the `Read` tool, so a Bash reload is a NoReload.

So NoReload does not mean that the director worked with no contract text.
It means that the measure did not see a `Read` of the contract.
The trial keeps its frozen measurement version, so Phase 30 reports NoReload with this cause and does not change the measure.

### Worker-mode after sample (Phase 30)

The after sample uses phase starts in `[2026-11-15T18:18:29Z, 2026-11-20T21:50:00Z)`.
The bounds are `[2026-11-15 13:18:29 EST, 2026-11-20 16:50:00 EST)`.
The start is the main time of Phase 29 (`be8afc2845`), the worker-model recording. The end is the collection time.
The measurement version is the frozen one: `git archive 96c882a1e scripts config`, `phase_process.py` blob `98bef1370ee83586a43f1b0e12cd16b92b30876e`.
Each of the nine before-sample units ran once as a summary and once with `--detail trial`, with `--exposure after --route-revision 7733bee4cdb9d75cd9680482809eff05c1a788e3`.
All 18 invocations exited 0, and each reported zero source-record read problems.
The output is `/tmp/claude/unit/29fc6964-2d74-4547-8edd-8764df425c44/phases/30/after_measure.log`.
The worker model of each row comes from the `pass_started` events of its run record (`after_models.txt` in the same folder).

#### Exposure and exclusions

| Unit | AfterChange | ExposureNotRecorded | NoFollowingPhase | SharedDirector | Open unmixed | Eligible | Weighted known | Worker mode with a recorded model |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 20 | 3 | 2 | 4 | 3 | 16 | 15 (1 `Unweighted`) | 6 |
| claude-natedev-builds-natest | 61 | 19 | 0 | 80 | 20 | 0 | 0 | 0 |
| claude-natedev-builds-resources | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| claude-natedev-efficiency | 10 | 2, plus 1 where the next phase starts with a different hash | 0 | 10 | 2 | 1 | 1 | 0 (no worker pass) |
| claude-natedev-unit-board | 109 | 11, plus 1 where the next phase starts with a different hash | 0 | 97 | 11 | 21 | 21 | 18 |
| devtools | 54 | 0 | 0 | 54 | 0 | 0 | 0 | 0 |
| hana_catalyst-build-speed-tests | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| remove-running-section-handler | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| sdlc-devtools | 93 | 17 | 0 | 110 | 12 | 0 | 0 | 0 |

Mixed is n=0 for every unit. The exclusion states can overlap.
The data gate holds: 24 eligible worker-mode phases with a recorded model, from two before-sample units.
13 more eligible rows with known weights have no worker pass (cargo-liner-handler 9, efficiency 1, unit-board 3). They do not match a before row with a recorded worker model, so they are outside the measure.

#### Weighted director tokens, phase plus gap, worker mode (primary measure)

| Unit | Before n | Before median | After n | After median | After p90 | Median change |
| --- | --- | --- | --- | --- | --- | --- |
| cargo-liner-handler | 2 | 4768147.750000002 | 6 | 2722472.700000001 | 3480591.1000000034 | −42.90% |
| claude-natedev-unit-board | 1 | 1078853.7000000002 | 18 | 1252513.7000000002 | 2310123.4 | +16.10% |

The two units move in opposite directions.
A pooled median is not reported as a result: unit-board gives 18 of 24 after rows and 1 of 3 before rows, so the pool shows the unit mix, not the route.

#### Matching result

| Control | Before | After | Match |
| --- | --- | --- | --- |
| Worker model | cargo-liner-handler: `codex / gpt-6.1-sol / high`; unit-board: NotRecorded | cargo-liner-handler: `codex / gpt-6.2-sol / high` (5 rows), mixed 6.1 and 6.2 (1 row); unit-board: `codex / gpt-6.1-sol / high` | No. The cargo-liner-handler model changed; the unit-board control is NotRecorded before |
| Mode | NotRecorded | NotRecorded | Not a control; a limit in both windows |

The result is **inconclusive**. It is not a pass and not a failure.
The before sample is frozen and older than the worker-model recording.
No later after sample can match it on worker model, so a third measure against it cannot settle cheap A.

#### Compactions, context size after reload and phase time (reported, no target)

| Unit | After compactions n / median / total | After reload requests n / median / p90 | Before phase time n / median / p90 | After phase time n / median / p90 |
| --- | --- | --- | --- | --- |
| cargo-liner-handler | 16 / 1 / 20 | 7 / 105,221 / 117,247 (NoReload n=13) | 2 / 101.9 min / 114.9 min | 16 / 99.1 min / 6.9 h |
| claude-natedev-unit-board | 21 / 0 / 7 | 0 (NoReload n=7) | 1 / 16.8 min / 16.8 min | 21 / 694.6 s / 43.6 min |

The phase times cover all eligible rows of the unit, worker mode or not.
In both units the median fell and the p90 rose, so the quality-held condition does not hold.
NoReload keeps the cause that Phase 29 found: the measure counts only a `Read` of `direct.md`.

#### Next step (to the showrunner)

1. Keep cheap A. No measure shows harm, and the one unit with a worker model in both windows fell 42.90%.
2. Close the cheap A trial as inconclusive. Its frozen before sample cannot give a matched worker model.
3. Lift the hold on the next step (B, full A, G or I). Each new step takes its own before sample, with the worker model recorded in both windows.

The showrunner settled it on 2026-11-20 at 16:59 EST: keep cheap A and close its trial as inconclusive.
B, full A, G and I stay parked here. Each needs the user's own answer, and the showrunner does not ask now.
Each one, when it starts, takes its own before sample with the worker model recorded in both windows.

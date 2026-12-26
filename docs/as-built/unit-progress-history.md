# Unit progress history

Staff records a unit's open run through `OpenRun(path)` or `NoRun`.
`unit_runs.run_is_open(folder)` checks the owner's staff pointer for unit run folders.
Hooks and displays use the local staff record by default.
Lifecycle commands supply a record from `staff.initial_snapshot()`.
`unit_runs.is_unit_run(folder)` tests whether the folder is under a root from `run_roots()`.
Run state has no `status` while the run is open.
After closure, `status` records `completed`, `error`, `stopped`, `interrupted`, or `ended`, with `finished_at`.
Every folder outside those roots is a helper run with no staff pointer.
Their state has no outcome while their run is open.
History events retain outcomes and durations.
Readers select the current unit run from staff.
`start-phase` reopens a closed run or a run whose state still has an outcome.
It removes `status` and `finished_at`, records `reopened`, and writes the state before it claims the staff pointer.


Code reviews now use the unit's persistent `review` and `review2` workers
through `assign.sh --role review`. Any pool maintenance paths described below
remain only for the pending archive cleanup; they do not dispatch new reviews.

`scripts/direct/progress_history.py` is the shared progress recorder for
Claude and Codex implementations of `/unit:direct`. It writes append-only
per-run JSONL files under:

```text
~/.local/state/unit-history/runs/<run-id>.jsonl
```

The live session cache remains in
`/session/<name>/unit/progress_history_state.json`. Its `run_id` names the history file, and each start has its own id.
An older run keeps its state in `<run root>/<run-id>/`. The run root is `/session/<name>/run`, `/tmp/claude/unit` or `/tmp/claude/delegate`.
`work_names` in the state holds the folder name of each phase (`scripts/direct/work_names.py`):

| Work | Folder in `/session/<name>/` |
| --- | --- |
| A List item | `L2899` |
| Second work of the same item | `L2899/reviewer` |
| A plan phase | `rich-text-phase-8` |
| A style ticket | `style-2066` |
| A merge | `merge-415` |
| Other work | `task-<phase id>` |
| The claim of an edit with no phase | `unit/edits/adhoc-edit-<hash>` |

`progress_history.py work-folder` saves the name, makes the folder and prints it.
It also writes the record of open work (`work.json`) when the folder has none, so the cleanup knows each work folder.
Before the phase starts, the record of a plan phase or a style ticket has the kind `task`. The phase start writes the final kind.
An open phase with no saved kind gets a `task` record with no List item, so its folder stays until the phase ends.
 Deleting `/tmp`
does not remove the durable event stream.

The guard refuses old recorder state with a root `phase_last_percent` key.
The warning gives the path to the state file and names no command.

## Configuration digest

`config_digest` hashes the exact model registry text and `direct.conf` bytes at each call. A call costs about 30 microseconds, and verify_helper.py can run many recorder commands in one process.
It uses the inherited [launch configuration](agent-registry.md#configuration-lifetimes) when present.
Without that configuration, it reads the registry through `registry_text` without catalog synchronization or publication.
The same text and direct settings produce the same digest.
An unreadable or invalid source produces an empty digest.
Telemetry does not stop the launch.

## Event model

`owner_staff_id` is the run's owner field.
Owner lookup uses a fixed staff id and reads the current unit or showrunner row.
A scan of past runs (`plan_history.plan_runs`, project timing, `unit_lookup.read_run_states`, `pass_record.staff_directory`) reads an owner with no staff row as `RunOwnerRetired`.
`staff_directory` keeps the recorded fields of that run, so `merge_checkpoint.merged_checkpoints` and `production_lifecycle.py load --resume` read past it.
Retirement removes the rows of a unit and its workers, so one retired owner does not stop the scan.
A live run read still requires the row.
A scan of run folders also reads a retired owner as `RunOwnerRetired`, with no anomaly line: `unit_runs.director` gives no session (so `held_by_session` puts the run under `""`), `tmp_sweep` keeps no such run as an unreadable record, and the worker dispatch scan in `worker.py` skips it.
Fixed owner references resolve current staff facts.
Historical session identities remain event-time data.
Saved event names remain historical text.
Run state stores no current folder, branch, production name, or unit name for a staffed owner.
State reads resolve the folder through staff and read the branch through Git.
Closed states use the same rule.
History keeps the event-time folder and branch.
History reads preserve those recorded values.
Staffed run state stores no director session, director family, or dispatch participant name.
Current reads resolve those facts through the fixed staff references.
Native transcript evidence supplies the director family.
Shared account-home discovery includes numbered Codex accounts when staff has no session home.
Active readers obtain the current folder through `pass_record.staff_directory`.
They do not route through saved folder copies or an absolute plan path.
`start-run` with a plan calls `unit_config.set_plan` on the unit's existing `.unit.toml`.
`start-run` with a different plan on an existing run records that plan and its project clock.
The same plan changes nothing.
Staff stores neither the plan nor the port.

`progress_history.last_dispatch(worker_id)` returns `RecordedDispatch` or `NoDispatchRecorded`.
It finds the newest open or finished dispatch across the worker parent's runs.
A recorded worker id selects the dispatch.
The dispatch history lookup selects workers through fixed staff IDs.
Current readers validate the worker's parent through staff.
`DispatchDetailNotRecorded.UNRECORDED` represents an absent dispatch field.
The result includes the phase instance and status.
It uses no current-role fallback from the role history.
Resume messages use these settings to construct `assign.sh` commands.
`write_review_turn` owns review-turn records.

Supplier lookup resolves a staff member reference or an explicit native id.
It joins the selected row's `current_session` to a live native registry record.
Registry names and former names do not select suppliers.

Schema version 1 records these event types:

- `run_started` / `run_finished`
- `phase_started` / `phase_finished`
- `pass_started` / `pass_finished`
- `activity_started` / `activity_finished`
- `progress_reported`
- `eta_stated`
- `finding_opened` / `finding_batch_dispatched` / `finding_verdict` /
  `finding_gate`, appended by `scripts/direct/findings.py` to the same stream

Every event repeats its query dimensions: run and phase identity, worktree,
branch, working directory, plan doc, project/phase/pass timestamps, current pass
kind and fix count, main-agent identity, and called-agent identity. Only the
window that is *open* stamps an event with its identity. A finished pass stays
in the session state so the next launcher can be told what it replaced, and
stamping it unconditionally attributed every activity — and every progress
report made during one — to whichever worker happened to run before it. Progress
events add the current activity, separate project and phase percentages, each
assessment's unchanged duration, the phase's raw, suggested, and reported
percentages, decision source, override reason, each elapsed clock, and the
calibration evidence used for that report. The phase decision also repeats the
historical bias, suggested adjustment, and chosen adjustment so downstream
analysis does not need to unpack the calibration snapshot.

`eta_stated` records a phase's promised arrival as epoch `eta_at`, its
`basis`, and `eta_phase_id`, the phase the promise names: `--phase-id` when
given, else the active phase. Readers place the promise by `eta_phase_id`,
never by `phase_id`, which names the phase active when it was recorded. A ranged
statement also carries epoch `eta_earliest_at` and `eta_latest_at`; an exact
statement carries neither range key. The event is the only recorder copy of a
stated ETA. The live state does not duplicate it.

## Project clock

`start-run` resolves the project clock without an agent-supplied timestamp.
For a supplied plan, the recorder uses its timezone-qualified `Project started` field.
If the field is absent, the recorder saves the oldest Git commit time for that plan.
If the plan has no Git history, the recorder saves the run start time.
For ad hoc work without a plan, the recorder reuses the most recent plan-backed clock for the exact working directory and branch.
For older events without a folder, this lookup resolves the folder through the fixed staff owner ID.
The lookup preserves a recorded folder and branch.
It does not change the event file.
With no matching history, the project clock starts with the run.

The live state and every event record `project_start_source` and
`project_plan_doc`. `progress` resolves these fields for legacy active runs that
do not have them, so an ad hoc fallback is corrected on its next report. The
agent invokes the recorder; it does not calculate, pass, or edit the timestamp.

Every duration below one day renders as `HH:MM:SS`, including the leading hour
field. Longer durations render as `<days> day(s) HH:MM:SS`.

`phase_started` also carries the Work Order's size when `start-phase` is given
`--work-order-file`: `work_order_lines` (nonblank), `work_order_words`,
`work_order_file_targets` (distinct backticked strings holding a `/` or a file
extension), and `work_order_top_level_bullets`. Nothing enforces a threshold on
these. They accumulate so a later release can answer, from real runs, what size
of phase actually converges — and only then set a limit in
`/plan:to_phased_plan`.

The `finding_*` events are written by `findings.py`, which reads
`progress_history_state.json` for the run's `history_file` and the active
phase's identity. A findings ledger without progress state still works; it just
keeps no durable history. Each `finding_*` event repeats `phase_instance_id` and
`phase_id`, so the fix loop's rounds join to the phase they belong to.

The unit director's exact family, session id, model, and effort come from the
active Claude or Codex transcript. `_main_identity_from_codex` and
`_main_identity_from_claude` each return `KnownMainIdentity |
MainIdentityUnavailable`; `_detect_main_identity()` takes explicit `--main-*`
flags first, then the Codex transcript (`CODEX_THREAD_ID`), then the Claude one
(`CLAUDE_CODE_SESSION_ID`), and falls back to model `unknown`. `assign.py` and `review.sh` provide the
called task, family, model, and effort after resolving `config/models.conf`.

Each recorder command takes a session lock around its state transition. Each
append also takes an exclusive history-file lock, flushes, and calls `fsync`
(`UNIT_SYNC_WRITES=0` skips the `fsync` for disposable test fixtures; the
default is `1`, and `findings.py` reads the same switch);
aggregate reads take a shared history-file lock. Different runs have different
files, while multiple processes participating in one run share its locked
stream and live-state cache.

## Percentage calibration

Only phases with a `phase_finished` event whose status is `completed` become
calibration samples. For each consecutive percentage streak, aggregation knows:

- when that percentage was first reported;
- how long it remained unchanged;
- when the phase actually finished;
- the phase's elapsed fraction at report time;
- the raw estimate and the final reported estimate.

This produces remaining-time, unchanged-duration, percentage-bias, and
raw-versus-calibrated absolute-error distributions. It does not claim that work
advances linearly with time; the time fraction is a consistent outcome signal
for correcting repeated systematic optimism or pessimism.

Each progress event classifies the choice automatically:

- `raw`: insufficient applicable history, so the raw estimate was shown;
- `calibrated`: the statistically suggested percentage was shown;
- `override`: the unit director chose another percentage from stronger current
  evidence.

An override requires a non-empty reason naming that evidence. Aggregation keeps
raw, suggested, and reported error separate, counts each decision source, and
reports whether the suggested and final reported adjustments improved on the
raw estimate. This allows later changes to the bias formula to be evaluated
against both accepted suggestions and rejected ones.

## Stage caps

A percentage is an estimate; a stage is a fact. `progress` therefore requires
`--cap-stage` on dual-layout calls — the script refuses an uncapped one — and
clamps the reported phase percentage to that stage's ceiling:

| `--cap-stage` | Phase cap |
|---|---|
| `implementation` | 75 |
| `initial_review` | 85 |
| `open_findings` | 90 |
| `closure` | 95 |
| `checkpoint` | 98 |
| `complete` | 100 |

Project percent is clamped to 99 at every stage except `complete`.

The clamp is applied **after** calibration, and the decision fields
(`raw` / `calibrated` / `override`, the bias, the suggested adjustment) are all
computed on the uncapped values. Calibration therefore keeps learning from what
the agent actually estimated rather than from what the ceiling allowed. Each
event records both: `phase_percent` / `project_percent` are the reported capped
values, and `phase_uncapped_percent`, `project_uncapped_percent`, `cap_stage`,
and `phase_percent_capped_by` preserve what was clamped and by which ceiling.

Percentages moving backwards is correct behavior here: a phase reporting 92 at
`closure` that reopens findings drops to 90 at `open_findings`.

Before a progress report, `calibrate` first tries history matching the main and
called model/effort plus pass kind. It falls back through called-agent/pass,
pass-only, and global samples. A suggestion requires at least five completed
percentage streaks with the same raw estimate (or within five percentage points
when exact history is sparse). The raw estimate is always retained even when
the reported estimate uses the suggestion, so later aggregation can measure
whether the calibration helped and continue tuning that original estimate.

## Findings ledger

`scripts/direct/findings.py` records findings and controls repair batches for `/unit:direct`.
Stable finding identities preserve accepted verdicts across reviews.

State lives in `findings_state.json` beside the progress state and holds the
ledger of the newest open phase. When the newest open phase changes, its previous ledger is copied to `findings_state-<instance_id>.json` and read back when
that phase is current again; a phase with no ledger yet starts fresh. Every
command takes `--phase <id>`: a named older open phase reads and writes its
parked file, so its repair never moves the newest phase's ledger. A named phase
that is not open exits with `Phase <id> is not open (open phases: …)`; with two
or more open and none named, `<N> phases are open (<ids>); name one with
--phase`. `decision` and `status` also take a closed phase by its newest ledger.
`open` takes a late finding for a closed phase: it writes the parked ledger of
the newest instance that the run started, which `review-trial` reads.
`open --accepted` records a fixed finding for a closed phase and writes a `finding_verdict` event.
It requires the name of the closed phase.
`assign_claude.py` passes the assigned phase to `landed` and `abandon`.
Each finding keeps its ID (`F001…`) across repair rounds.
Repair states are `open`, `repair_in_flight`, `fixed_pending_review`, `accepted`, and `routed`.
The reader skips findings in retired decision states and omits retired lens names from its output.
The ledger keeps those saved entries and labels.
`decision` records a ruling on an accepted finding.
A routed finding remains unresolved outside the gating batch.
Its receiving checkpoint records closure through `close-route`.

`gate` returns one of two verdicts and the unit director follows it — it never
decides on its own whether to run another round:

- `converged` — nothing gating is open; go to the smoke test.
- `dispatch` — repair the whole returned `batch` in one round.

There is no third verdict. The gate does not stop the run, and it holds no
override, because there is nothing to override.

The ledger enforces these batch rules:

1. **Severity narrows.** Round 1 gates blockers and minors; every later round
  gates blockers only. Nits never gate, and are returned as `non_gating_open` so
  they can still be reported.
2. **One batch per round.** `dispatch --covers` refuses a partial batch, so a
  round cannot repair one finding, re-review, and rediscover the rest.
3. **No gate with verdicts outstanding.** `gate` refuses while any finding is
  `fixed_pending_review`; reopening an `accepted` finding requires `--evidence`
  naming the hunk that invalidated it.

Advisories, checked in this order and reported in `advisory` beside a `dispatch`
verdict: a finding reopened `max_reopens` times after being accepted; a finding
that failed to close after `max_fix_attempts` repair attempts; `stalled_rounds`
consecutive rounds with no decrease in the gating-open count;
`max_consecutive_same_kind_passes` passes of one kind in a row; more than
`max_review_cancellations` review cancellations; a spent repair budget; the
`runaway_rounds` backstop.

These advisories describe repair cost and progress.
They do not stop the phase.
The director reports the advisory and continues through the repair rules.
An unchanged open count can describe new findings or repeated failed repairs, so the count alone cannot decide when to stop.

The repair budget is the first round's gating count times
`repair_rounds_per_finding`, never below `min_repair_budget`. All of these
limits are set in `~/.claude/config/direct.conf` and read by `findings.py` at startup.
An absent or unusable required value exits 2.
The budget and convergence limits control advisories.
`routing_from_round=4` and `review_after_failed_fixes=2` enforce repair evidence.
From round four, each kept finding needs its category and evidence.
A due review record applies to the finding's current fix-attempt count.
Every dispatch records affected accepted checks or an explicit reason for none.
The [repair overview](repair-rounds.md#repair-control-and-routed-work) defines these controls and the distinct round measures.

A ledger batch with a started fix pass counts as one repair round. Relaunches of that batch add no round.
A dispatch alone adds no round. Passes without a ledger batch add no round to `repair_round`.
A refused launch spends no fix attempt or repair budget.
`history.py rounds` still reports their overlap groups, including gate, merge and live work.
`dispatch` records the batch before the worker launch. Its `round` is a stable audit number.
`repair_round` uses the fix pass history and its `launch_check.fix_cause.round` ledger number. Missing pass history gives no repair rounds.
`abandon --reason "<launch refusal>"` refunds a refused launch's reserved fix attempt.
Refunded batches spend no repair round or repair budget and do not trigger the runaway advisory.
The history reader uses `finding_batch_abandoned.edits_landed=false` to identify a refund. A later landed event restores the batch.
The first batch without a refund sets the budget's original finding count.
The consecutive-fix advisory counts each ledger batch once per worker. Refunded batches add no fix to that count.

## Commands

`findings.py close-route --from` accepts the exact key printed by the routed-work list.
The key is `<run id>:<phase instance id>:<finding id>`.
A route created before its phase record uses `<run id>::<finding id>`.
The parser requires three parts and nonblank run and finding ids.
It accepts an empty phase instance id and preserves the `finding_route_closed` event format.

```text
findings.py open --session-dir <dir> [--phase <id>] --severity blocker|minor|nit --title <text> --caught-by worker|main|both [--file <path>] [--line <N>] [--detail <text>] [--accepted]
findings.py verdict --session-dir <dir> [--phase <id>] --id <F00N> --state accepted|still_open|reopened [--evidence <hunk>]
findings.py gate --session-dir <dir> [--phase <id>]
findings.py dispatch --session-dir <dir> [--phase <id>] --covers F001,F002,... --accepted-checks "<checks or none: reason>" [--keep F001=<category>:<evidence>]
findings.py status --session-dir <dir> [--phase <id>]
```

```text
progress_history.py start-run --session-dir <dir> --working-dir <dir> [--plan-doc <path>]
progress_history.py start-phase --session-dir <dir> --phase-id <id> --phase-title <title> [--plan-doc <path>] [--work-order-file <path>] [--started-at <ISO with zone>]
pass_record.py start-pass ...        # launcher only
pass_record.py finish-pass ...       # launcher only, or --orphaned-launcher --status canceled
progress_history.py start-activity --session-dir <dir> --label <label> --activity <text> [--started-at <ISO with zone>]
progress_history.py finish-activity --session-dir <dir> [--status completed|error|canceled|interrupted] [--result <outcome>] [--finished-at <ISO with zone>]
progress_history.py calibrate --session-dir <dir> --candidate-percent <N>
progress_history.py progress --session-dir <dir> --project-raw-percent <N> --project-percent <N> --phase-raw-percent <N> --phase-percent <N> --cap-stage <stage> --activity <text> [--phase-override-reason <evidence>] [--tables]
progress_history.py eta --session-dir <dir> --time <t> [--phase-id <id>] [--earliest <t> --latest <t>] --basis stated|checkpoint|eta-command
progress_history.py finish-phase --session-dir <dir> --status completed|stopped|error [--phase-id <id>] [--finished-at <ISO with zone>]
progress_history.py checkpoint --session-dir <dir> --phase-id <id> --commit <full hash> --closed  # Record a missed checkpoint for a finished phase.
progress_history.py drop-phase --session-dir <dir> --phase-id <id> --reason <text>
progress_history.py finish-run ...
progress_history.py review-trial --session-dir <dir> [--phase-id <id>] [--started <ISO time with zone>]
progress_history.py timeline --session-dir <dir> [--phase <id>]
progress_history.py phase-count --plan-doc <path> [--phase-percent <N>]
progress_history.py aggregate [--percent <N>]
```

`review-trial` reports code and UX counts and review times for one phase instance.
The counts include subagent reviews and UX reviews that are not in the findings ledger. A count is `unknown` when such a review has no readable count. The code count is also `unknown` when a subagent review is not closed, was interrupted, or ended with an error. The UX count is also `unknown` when two or more UX reviews name findings.
[Review regime records](review-regime-trial.md) define its sources, output, and checkpoint parser.

`finish-phase --status stopped`, `finish-run --status stopped`, and `drop-phase` release stopped phase claims with `--keep-work`.
Berth keeps the work on its branch. For ticket drops, the ledger handles the release after the recorder saves the drop.
If Berth refuses the release, the recorder keeps the claim and prints the claim ID and reason on one stderr line.

A completed phase keeps its active or pending claim. The recorder prints the claim ID and reason on one stderr line.

`drop-phase` closes an open phase as stopped and records `phase_dropped` with the newest finished instance ID and reason.
It refuses an unknown phase, a completed newest instance, or an empty reason.
A repeat with the same reason retries any outstanding release without a new event. A different reason adds a new event.
The board shows no row for the dropped attempt.

The recorder stores all open phases in `open_phases`.
Each entry owns its start, activity, early review, percent, and calibration.
Passes, waits, and checkpoints identify the phase instance.
The recorder retains the last closed phase for reports on work after closure.
When it reads an older record, it moves the active phase and saved fields into the open list.

Starting another phase leaves every open phase and its work unchanged.
A retry with the same title and start keeps the existing phase instance.
A changed title or start can cause a refusal from a different worktree.
Reopening a phase clears its old worktree and baselines.
A held reservation prevents this reset until its release is confirmed.

Use `--phase-id` to select a phase while several are open.
An unnamed phase command selects the only open phase or lists the open IDs in its refusal.
`finish-phase` closes only the selected phase, its passes, and its waits.
`drop-phase` records the reason for a stopped attempt.
`finish-run` finishes every open phase before it closes the run.
Elapsed time spans each phase's own start and finish.

Use `progress --all` to read each open phase's elapsed time, last recorded percent, and ETA.
Use `progress --phase-id <id>` to assess one phase.
Use `eta --phase-id <id>` to record a time for one phase.

To record a past start or finish, use `--started-at` or `--finished-at`.
Both events carry `backfilled: true` and `recorded_at`.
The time must be in the past or present.
The finish must follow the start.
The phase table excludes those events from gap samples.
`start-activity --started-at` and `finish-activity --finished-at` follow the same rules.
An activity cannot start before its phase starts.
A back-dated start closes the active activity as `interrupted` at that time, or at the present time if the active activity started later.

For production plans, `start-phase`, every `progress` report, `finish-phase`,
and `finish-run` end by asking `phase_table.py refresh` to rewrite the unit's
phase note from the event stream; `eta` asks for it after its append and before
its `ETA recorded:` line. A refresh failure adds one stderr line and changes
neither the command's output nor its exit status. Runs whose plan has no staff unit skip the subprocess. [Phase tables](phase-tables.md)
covers the note, the table built from these events and the hook's limits.

`eta` reads its times in the user's zone setting (`scripts/lib/user_zone.py`):
`<t>` is `HH:MM` (today) or `YYYY-MM-DDTHH:MM`, so a later-day ETA needs the
full date. It appends one `eta_stated` event for `--phase-id`, else the active
phase, and prints `ETA recorded: <HH:MM zone>`; the unit director records every
ETA before stating it and states that printed time. `--basis` is `checkpoint`
(the checkpoint notice's next-phase ETA), `eta-command` (`/unit:eta`,
`/unit:eta_breakdown`) or `stated` (any other message). It exits 2 on a
malformed or past time, a time the local clock skips, a range that does not
enclose the target, one range end alone, a blank basis, or no active phase and
no `--phase-id`. `/unit:eta` and `/unit:eta_breakdown` pass no `TZ=`; the
process `TZ` is not read.

`assign.py` and `review.sh` own pass lifecycle: they set
`UNIT_PASS_OWNER=launcher` on their own `start-pass` / `finish-pass`
calls, per invocation so the agent subprocess never inherits it. The recorder
rejects an unowned call, because a hand-written pass forges one that never ran
and `findings.py gate` counts passes to decide whether a phase is converging.
The exception is a launcher that the unit director killed or that ended before
its prompt arrived. Its pass stays open:
`finish-pass --status canceled --orphaned-launcher` closes it, and only that
status, and only while a pass is open. A review with lens `ux` records no pass: the unit director's `UX review` activity carries that time. Code review
uses the unit's `review` or `review2` slot. Review evidence records `arm: own`;
earlier `arm: pool` records remain readable. No recorded review differs from a
recorded review with zero findings.

`progress` writes the event and prints a short report under a line naming the
worktree, and the branch when it differs: the phase heading, one ETA line, the
verification block's gate notes when there is one, one `- **Agent N**` line per
worker, less a worker whose stretch is `done` with its window and board line both
over 10 minutes old (`FINISHED_WORKER_SECONDS`), the stage line (`▸ **<stage label> - <activity>**`), and the wall clock.
In the dual layout the clocks table prints above the phase heading in every
report. `--tables` adds the round table with its `Earlier:` line under the ETA
line. The legacy layout prints the clocks table only under `--tables`.
`/unit:report tables` passes `--tables`; ordinary reports do
not. The
worktree line carries no position: how far through the plan the run is belongs
to the clocks table's Phases column, and a plan with deferred earlier phases or
retired ids puts the active phase at an ordinal that matches neither number.
The Phases count adds the run's active phase when the run's own plan has no
heading for it, so "Phase 32" never sits beside "of 31". `start-phase` refuses
such a phase: an id other than `ad hoc` that the run's plan does not list exits
and names the heading to add. With `--plan-doc <path>`, the check reads that
plan, for example the plan in a phase worktree, in place of the run's plan. hana cables, 2026-10-19: Phase 32's heading was
only in a scratch clone, and the report read "19 of 31 done" beside "Phase 32".

The ETA line comes from `_phase_eta_line(session_dir, phase_number)`, which
reads only the reported phase's own row and gate from
`phase_table.build_plan`. Its forms are `ETA HH:MM (first HH:MM, +H:MM, moved
N×, …)`, `ETA HH:MM (on its first ETA, …)`, a leading `passed` when an open
phase is overdue, fix rounds as `N fix rounds`, `+ 1 running` or `1 fix round
running`, `gated until Wed 22 Oct 11:47`, `gated by <gate>: <Waits on>`, and
`ETA unavailable` when no plan, state, row or promise exists; a promise on
another local day shows weekday and date. The ETA is the latest stated promise,
never the schedule end an overdue phase is advanced to. The legacy (non-dual)
layout prints its own header lines with this ETA line after the phase line.

The clocks table holds a project row and a phase row carrying the reported
percentage, elapsed, ETA, unchanged, — when the plan's headings can be counted
— how many phases are done, and last the best and worst arrival the
percentage still allows.

The round table sits under the phase heading: one row per round,
oldest first, led by `Stage`, `Start` and `Elapsed`, then a column for each
worker — `Agent 1` and `Agent 2`, the `impl` and `test` slots in that order, then
one `Agent N` per extra worker (`review`, `review2`, `fix2`, …) in the order workers
first appear, numbered so the header carries no role word the cell beneath
could contradict — and closed by the finding result. An extra worker appears when
it records a pass or receives a board `handoff`; the original `review` worker
shows only while a displayed stage assigns it. The first column is
`Stage` rather than `Round` because a row is not always a round: a verification,
a smoke run, or a lone reviewer each own one. A round is nonetheless the unit
that advances: it is dispatched, it lands, and the ledger stamps its number
on every finding it produces, so it is the only row key whose start, elapsed and
result all describe the same thing. The workers working it read across as
columns, each cell naming the role that worker held, how long it held it, and what
it is doing at the end of the row's stretch — `fix 11m running`,
`review 13m waiting`. Under the table sits the running round's activity
sentence, which no fixed-width column can carry, and then the wall clock.

The four worker states answer the question a duration cannot: an open window and a
closed one both render a number, and a number that stopped growing looks exactly
like one still growing. `done` is every stretch already over, which is every row
but the last of a live round. Within that last row, `idle` is a worker whose
window closed while its round did not — free for more work rather than finished
with the phase — and an open window is `running` unless the worker's own last
board line says it is held up, which is `waiting`. Only the board can supply
that last one: a worker blocked on a peer's edit, on the cargo token, or on a gate
has a live process and an open window, so the pass record cannot tell it from
work, and both workers reading `running` while one sits on the other is the
picture the word exists to correct.

The table draws the last three stages only. A stage is one labelled unit of the
phase — a round, a lone review, a run of verification — and a long phase runs
dozens of them: the one that prompted the cap reached ten repair rounds and
eleven verifications, and its table ran sixty rows that were scrolled past
rather than read. Consecutive entries sharing a label count as a single stage,
so a run of verifications between two repair rounds spends one of the three
slots instead of all three and cannot push the work that produced it off the
bottom. Each stage the table keeps renders every row it owns, because a row is
not a unit anyone asks for — the question is what happened over the last few
stages, and a stage answers it whole. What the cap removed is named in one line
above the table, `*Earlier: 21 stages not shown - Impl through Fix 9.*`, so a
phase eleven hours deep cannot read as one that has barely started; `timeline`
still renders the full history on demand.

A row per *pass* cannot do this once a phase team exists. The workers launch
within the same second, so a per-pass table repeats one Start per worker and
learns nothing from it; worse, attributing findings by the interval from one row
to the next gives the first worker a window under a second wide and hands the
whole phase to whichever registered last. Grouping by round settles attribution
rather than narrowing it: `findings.py` already writes `round` on
every event, so the Result cell is counted, not inferred from timestamps. What a
round table cannot show — which model ran which worker, and a review overlapping
the writer as a window of its own — is `timeline`'s question, and `timeline`
still renders one row per window.

A round is not one shape held to the end, so it is split again at every moment
its workers changed role: each stretch over which no worker moved is a row. A phase
opening `impl / test`, its writer finishing early and taking a slice of the
tests as `test / test`, and converging on `review / review` renders as three
rows under one round label. The label is printed once and the
continuations leave it blank — repeating it would read as three rounds rather
than one team moving — and the round's result sits on the row that closes it,
since a round is the granularity the ledger stamps. Each cell carries that
worker's own time within the stretch, so a worker that finished early shows less
than the row's elapsed rather than being backdated to it.

Roles come from `board.log`, not from the launch arguments, because they move
during a phase. `board.sh role` stamps a `role=<name>` field on each `handoff`
line, and the launcher stamps the same field on its `register` line — the pass
kind it was launched with, which is the opening role the Work Order's Workers
field chose for that worker — so a worker reports a role from second zero.
`board.sh post` refuses a `handoff` that does not lead with `role=`, so a move
narrated in prose is rejected rather than lost. The whole history is read rather than the
latest entry: collapsing to the current answer would report the last shape as
though it had held all along. A role a worker never posted is a shape the run
never shows, which is why the verb's contract says to call it the moment the
work changes. A worker whose board never spoke falls back to the kind its pass
recorded; one that has registered without opening a pass shows the role alone,
with no duration — the board knows what it is doing and nothing yet knows for
how long.

Because the recorder places board roles on a timeline built from its own
events, `board.sh` and the recorder read the same clock: both honour
`UNIT_NOW_EPOCH`, so a board stamped from the wall clock can never sit
outside a ledger stamped from an override and drop every role change out of
every round.

Every report carries one line per worker. In the short report it reads
`- **Agent 1** (impl) fix 11m running · <model> <effort> · 3m ago · rerunning
the scoped test`: slot, role, elapsed and state from `_current_worker_cells`,
the worker, and the last thing that worker said on the board, with its age.
`_current_worker_windows` picks each slot's live window, else its most recent
finished one, so the line holds when the unit director opens an activity of its
own. Under `--tables` the line drops the role cell, which the round table
carries, and names the worker only for a window still open:
`- **Agent 1** (impl) <model> <effort> · 3m ago · rerunning the scoped test`.
It is one answer per phase rather than per row, so a column repeating the same
values down every row would crowd out the roles for nothing. The words are the worker's own: the
launcher prefixes its exit posts `launcher:`, and the note keeps the worker's
latest unprefixed line behind the launcher's kind — `done: hana_catalyst tests
240 passed` rather than the launcher's `done:` line on every worker. A worker that never
narrated shows the launcher's words; one that has registered and said nothing
shows `no board line yet`; a fresh `register` clears the previous occupant's
words. The unit director is omitted: the reader is the unit director, and `timeline`
carries both identities per pass for anyone reconstructing a run after the fact.

Windows that sit in no round keep a row apiece, named as they always were: a
unit-director activity, which holds no worker, and every pass that records none — a
solo run's, and a lens-less review `review.sh` runs with neither `--to` nor
`--slot`. A review on an open worker records under that worker, and a broad
review's lens reviewers join the round they read, one row below the writers. Such a workerless pass is drawn in the worker its
kind names — `review 9m` under
Agent 2, `impl 3m` under Agent 1 — so a reader finds a workerless review in a
worker's column rather than a row of dashes; an activity
names no worker and keeps them. These rows keep the per-window finding attribution — the interval
running to whatever opened next — which is wrong for concurrent workers and
exactly right for the sequential windows that still reach it. An early-armed reviewer joins the round it reads when there is
one, and otherwise keeps its own row beside the writer.

A round splits into a further row wherever a worker is occupied a second time,
as when a writer's open worker takes a review after its writing pass closes: a
new pass is a move whether or not the worker posted a `handoff` for it. An extra
worker outside `impl` and `test` opens such a row when its first occupancy
begins, so it does not appear to have worked from the writers' start. The whole wave takes one boundary rather than one per launch,
and each cell reports the occupancy that stretch falls in — so a phase reads
`impl / test / impl` on one row and `review / review / review` on the next,
with the round's result on the row that closes it. A later occupancy reports the
kind its own pass recorded: the role the last occupant left on the board
describes work that is already over.

Window names use the pass kind and its position within the phase: `Impl`, `Fix 1`, `Fix 2`.
A fix also carries its ledger dispatch number for the audit trail.
Relaunches with the same ledger number count as one repair round for convergence.
Refunded batches add no round unless they later land. The repair count can therefore differ from the dispatch number.
A review is named for
the pass whose diff it reads rather than for its own ordinal — `Impl Review`,
`Review Fix 1` — since a review always follows the pass it judges, and an
activity between them is transparent, so verification does not break the pair. A
review with no unclaimed pass behind it, the closure review after verification,
keeps the ordinal `Review 3`. An
activity's name is its `--label`, and its `Worker` cell is empty: the unit
director ran that window itself. Both identity columns are read per window rather
than per run.
`start-pass` and `start-activity` detect the director's model and effort when they open a window.
The fixed run owner reference selects the director through staff.
A worker's detection cannot replace that director's settings.
State stores model and effort as turn telemetry.
Staff supplies the current session and backend family when a state read has a fixed owner.
Events keep their event-time identities for attribution.

A round's result is every finding the ledger stamped with that round: verdicts
make it `N fixed` plus `M open` where those apply, findings opened make it
`N found` alone or `N new` behind a settled count, and a round with nothing
recorded reads `running` while it is open and `clean` once it is not.

A row with no round is attributed the older way, over the interval that starts
at one window and ends at the next: findings opened after a review make it
`N found`, a landed repair batch makes a fix `N landed`, verdicts recorded after
a closure review make it `N fixed`, an activity shows the `--result` its own
launcher recorded, and any non-completed status shows itself. The interval is
what does the attributing there — the unit director opens, dispatches, and settles
findings in the gap after a window closes, not while it runs — and it holds
because those windows are sequential. `timeline` attributes every row this way.

Project and phase percentages have independent unchanged timers. Each row
also carries an ETA, printed as an arrival — `today HH:MM`, `tomorrow HH:MM`,
or `YYYY-MM-DD HH:MM` further out, always on a 24-hour clock. A remaining
duration has to be added to the clock by hand every time it is read, and the
answer changes with every report; an arrival is that addition already done.
The phase row's ETA is the elapsed clock extended across what the displayed
percentage says remains, added to the current time. It is omitted at 0 and
100, where there is no rate to extend or nothing left to extend it over.
Because the projection reads the same capped number the row displays, it never
contradicts the percentage beside it, and it inherits the reporter's estimate's
accuracy. The project row's ETA is the plan chain's finish
(`_project_chain_eta`, from `phase_table.build_plan`), the same finish the
phase table and vault note show: the open phase ends at its latest stated
promise and later phases are predicted from it. Under a gate with no clear
time it reads `after G<k>`.

`eta_band_seconds` returns an `EtaBand` or an `EtaProjectionUnavailable`.
`EtaBand` gives the `remaining`, `earliest`, and `latest` seconds in that order.
`EtaProjectionUnavailable` marks a projection without usable inputs or a usable rate factor.

`ETA low` and `ETA high` close the row with the two arrivals that same
percentage still allows, each followed by its own distance from the ETA as
`(-HH:MM)` and `(+HH:MM)` so the swing reads without subtracting clock times by
hand. Both come from re-running the ETA's own projection over a percentage moved
a plausible distance each way, which makes the band asymmetric on purpose: at
20% a few points of optimism cost far more hours than the same few points of
pessimism save, and a symmetric band would hide exactly that. The distance is
the measured error when calibration has enough samples.
The distance is ten percentage points when calibration has too few samples.
`direct.conf` sets the cap in `plan_history.max_rate_factor`.
The shipped factor of 2.0 limits each end to double or half the reported progress.
Both cells are blank when the projection is unavailable.
The project row's low and high shift the chain's finish by the
open phase's own band: its projection's band, else the range of its stated
promise, else the Phase row's band beside it, so a promise stated with no range
still gets a low and a high (user, 2026-10-26). A finished plan's low and high
are its recorded finish. Under a gate with no clear time, or with no band at
all (the Phase row's cells blank too), both read `—`.

An active phase with no pass or activity open — reviews closed, repair writers
not started — still gets every section. `progress` (`_print_last_recorded`)
reads the phase's last `progress_reported` event and prints the short report
from it, with the clocks table: that call's
percentages, unchanged clocks, and calibration spread, with elapsed and ETA
measured at the event's timestamp and each arrival's day named from now. The
`Phases` cell counts the plan as it stands. A `*Percentages and clocks as of <time>,
the last progress report.*` line under the worktree line names that moment, dated only
when it falls on another day. A phase never reported reads as of its start: 0
for the phase, and the project at the plan's phase count held below 100, or the
last reported project percent when the plan cannot be counted. Under `--tables`
the round table is the phase's windows as they stand, and a phase with none yet
draws one `no stage yet` row. In place of the stage line goes `No pass or activity
is open.` and the warning that the records say nothing about whether a worker
is still running. The percent options are neither required nor checked. The
call appends no event and opens no window, and it writes state only to resolve
a missing project clock.
A missing phase, or a closed phase with no open activity, is refused with
`No active phase to report`. When the last phase is closed and an activity is
still open, `progress` prints the short report from that phase's last recorded
values, clocks table included, and shows the activity as the stage line. The
round table needs `--tables`.

`timeline` renders the stage table alone, for one phase or for every phase of
the run, and needs no open window. It answers the questions asked after the
fact — how many fix passes a phase took, how long each review ran — without
reading the event stream by hand.

The last line is the wall clock: `now <local timestamp>`. The elapsed and
unchanged columns are durations, which say how long but never when, and an ETA
says when the work lands rather than when this report was made; this line is what
tells a reader whether the report in front of them is current. Until 2026-10-19
it also named the next scheduled report; reports now come only when asked, so the
recorder restarts no notifier and names no next report.

`aggregate` calibrates phase estimates by
raw percentage and pass kind and emits raw/suggested/reported error plus
decision-source counts as JSON suitable for further analysis.

### Reopened phase recovery (2026-10-29)

`phase_reservation.enroll` saves the board answer, removes the release marker, then publishes its state through the shared atomic writer. A stop before that last write leaves restore able to repeat enrollment. The state file never marks a phase enrolled while its old release marker still excludes it.

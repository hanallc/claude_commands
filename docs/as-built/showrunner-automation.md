# Showrunner automation: unit start, checkpoint merge, lifecycle, questions and waits

Codex code reviews use the unit's persistent `review` and `review2` workers through `assign.sh --role review`.
Pool maintenance paths do not dispatch new reviews.

## What it is

The Python scripts in `scripts/production/` run production commands with the standard library.
They start units, merge checkpoints, promote results, record questions, and prepare reports.
Staff owns production and unit identity.
The commands read unit settings from `.unit.toml`.
Command documents define decisions that require judgment.

Each command performs repeatable steps and reports a named result.
The showrunner uses those results to decide the next action.

### Steps on a List item

With the new model, a phase records steps on its Working item unless another open phase in the run shares that item.
Implementation, test writing and fixes start Writing. A review starts Reviewing.
A director's test gate starts Testing. A checkpoint starts Merging.
Proving starts when `list-ready` or `live` records that the change is live.
Retries use the original event ID and start time. The phase can finish before delivery.

### Shared conventions

- **Production-doc reader** (`scripts/production/production_doc.py`): `read_production(name, record=None)` finds the showrunner staff row.
  The row's `name` is the production name. Its `doc.path` selects the document.
  `Production` holds `doc`, `name`, `merge_branch`, `checkout`, `log` and `zone`.
  It also retains the resolved staff row as `owner`.
  `ProductionDocument` holds an unbound document; `for_owner` produces a `Production`.
  The reader takes `showrunner_log` from the staff row.
  For a legacy production, Git in the showrunner folder supplies the merge branch.
  `session_staff.showrunner_folder` reads the document's Git top level.
  Resolve the log path from that folder.

Staff supplies unit membership, order, names, parents, and locations.
Git supplies the current branch.
`.unit.toml` supplies the plan, port, and responsibilities.
Responsibilities name duties, such as build check; they do not restrict changed paths.
Production documents contain no Units table.
A plan has no production-name header; its unit's staff parent selects the production.
`unit_lookup.doc_owner` resolves a document owner, and `StaffSnapshot.parent_of` resolves a parent.
Callers share one staff snapshot within an operation.

`agents retire NAME` finds the unit and its workers in one staff snapshot.
Uncommitted work can prevent retirement.
Retirement and wrap also accept commits on `origin/main` when the production merge branch lacks them.
Commits that neither branch contains can prevent retirement.
The recorder's only added `Project started` line does not count as uncommitted work.
Retire removes the unit and worker records before it stops sessions and cleans up the checkout.
It releases build holds, berth reservations, and Mac claims.
For each reservation that stays open, it prints the ID, the reason of cargo-berth without its commands, and the machine and command that end it after the merge.
The command is `cargo-berth resolve` in the main checkout. With an unknown target branch, retire prints no command.
An unreadable board gives one line. A rerun prints the lines again. Neither case stops the retire.
A repository without cargo-berth prints nothing.
It reports cleanup failures and preserved work after staff removal.
Conversation files stay on disk for search.

When workers remain after `wrap`, staff records the unit ID in `pending_retire`.
After staff removes the last worker row, it retries retirement for that unit alone.
The retry checks the checkout, branch evidence and session state under the usual retirement locks.
If a check fails, staff keeps the unit and its pending ID.
`worker.py list` shows one line for each pending unit under the showrunner or for the director's own unit.
`worker.py list --all-parents` shows all pending units, including units with no workers.
The JSON list still contains only workers.
A removed worktree alone does not start a retry.

Status, the board, status reports, waits, and the stall watch omit old retired units.
`unit_lookup.doc_units(doc, record)` includes their rows for merge and production checks.
Resume refuses an old retired unit.
`agents retire STAFF_ID` checks the retired branch and removes the unit and worker records when the checks pass.
The command keeps Git refs and folders.

- **Merged work.** Git ancestry proves whether a checkpoint reached the merge branch. Git merge bases supply the last shared unit commit. Unit checkpoint records supply CI counts. Unit `phase_started` records supply phase starts. Commit subjects supply no state.

- **Named states**: every optional or alternative value crossing a reader boundary is a `NamedTuple` union (`FieldPresent | FieldAbsent`, `PushedTip | NotYetPushed`, `EtaFresh | EtaStale | EtaPassed | EtaNone`, and so on), never a string or `None`.

- **Session state.** `showrunners.session_state_dir(<staff id>)` is `~/.local/state/showrunner/<staff id>/session` (`STATE_DIR` in `produce.md`).
  It holds `showrunner_state.json`, `unit_status/` and `waiting_state/`.
  A session change, restart, reboot or production rename preserves the staff id folder.
  Wrapping a production removes that folder.
  `showrunners.copy_session_state` copies missing scratchpad files through atomic writes and preserves existing files.
  `update_registration.adopt_moved_state` selects the timer owner's current session through staff.
  It copies missing state from `/tmp/claude-*/*/<session id>/scratchpad` and writes no prompt file.
  Registration and the log and question commands call it before their work.
  Scheduled prompt delivery reads the current owner and document schedule without adopting state.

### Unit start: `add_unit.py` and `/showrunner:add_unit`

`add_unit.py` runs through `scripts/lib/py`.
It takes `--production <showrunner name>` and the unit name.
An optional remit follows the name. A remit with no space that contains a slash or ends in `.md` is a plan path; other words are a brief.
Other options include `--account`, `--model`, `--port`, `--resume`, `--cwd`, `--timeout`, and `--check`.
With no remit, `recorded_plan` reads the mode from the unit worktree's `.unit.toml`. With no `.unit.toml`, the unit waits on standby. Only a `.unit.toml` plan of `permanent` makes a permanent unit.

- **Request.** `launch_request` keeps the requested staff name. `UnitLaunchConfiguration` carries the production, branch, worktree, plan, port, session, timeout, and responsibilities. A resumed session requires `--cwd`.
  Shutdown restart resumes staff sessions directly. It does not call `add_unit.py`.

- New work and restores launch without an account hold or admission claim.

- **Preflight.** `preflight(request: RequestedUnitLaunch, selected: UnitLaunchAccount) -> ReadyToLaunch` checks the checkout, staff worktree, branch, plan, and mode.
  The checkout must use the merge branch. Another unit cannot hold the requested worktree.
  An existing unit uses its staff worktree and `.unit.toml`.
  A new launch requires the requested worktree and branch to match the existing unit.
  A rerun must use the recorded mode. `recorded_mode` reads the commit subject, plan, then stub source.
  A missing stub means brief mode. The worktree path must be free or already use the requested branch.
  Existing local or origin branches require the corresponding row and worktree.
  A plan inside the repository must exist on the merge branch.
  An outside plan must exist as a file. Use its absolute path. A plain resume accepts the existing row's recorded plan and transcript.
  A resume with a different plan refuses. An existing brief stub must contain the same words.
  Preflight returns `UnitLaunch(identity=UnitIdentity(unit, session), ...)` with the row and director.
  `session` is the requested launch name and is not recorded.
  A herdr session marked for the unit counts as launched.
  Another live session with the destination name refuses before any write.
  `--check` runs only `launch_request` and `preflight`.
  A resume refuses on `ClaudeUnknown`. It closes a stale herdr session on `ClaudeNotRunning` before launch.
  Preflight does not check Claude trust.
  The shared launch writes trust in the selected account before starting Claude.
  A failed trust write prints one anomaly and prevents the start.

The command skips completed steps.

1. Create the unit worktree from `origin/main` or the separate local merge branch and write `.unit.toml`.
   The first checkpoint push sets the upstream for the unit branch.
   A repository with `.claude/config/berth.toml` uses `branch.<branch>.cargoBerthTarget`.
2. For a brief, write the `.md` file beside the production document. `unit_names.branch` and `unit_names.stem` give its name.
   The `## Source` section contains the local date, time, time zone, and the user's words.
3. Record the brief or the switch to a plan with `production(<showrunner name>): add unit <unit> (<mode>)`.
   The switch to a plan uses an empty commit.
   The unit must be stopped. The new session takes its staff row, and the brief conversation stays saved.
   `add-unit-replaced-briefs/<unit>.session` in the Git directory names that conversation until the new session starts, for a retry.
   On a separate merge branch, the next merge pushes the local commit.
   On `main`, the command builds the commit on `origin/main` with only the requested paths.
   It pushes under the main push lock before it advances the live checkout.
   If publication fails, the command stops before launch and prints the command to retry.
4. Advance the unit worktree to the admission commit and start the herdr session.
5. Wait for `/remote-control is active`. The default limit is 90 seconds.
   On timeout, the command prints the last 15 pane lines.
6. Record `added <unit> (<mode>), worktree <path>` in the log.
   The command prints `<unit> started: herdr session attach <name>`.

- **`--code-mode`** starts the unit in Code Mode. The launch sets `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1`, passes `-n <name> --remote-control <name>`, and waits for `/remote-control is active`. The staff row records `code_mode`, so each restart keeps Code Mode and Remote Control. Without the option, a new Claude session uses the `unit` row of `[code_mode]` in `config/models.conf`, and a missing row gives Code Mode. A new showrunner uses the `showrunner` row in the same way.
 A new unit takes its test status from the parent showrunner.
 The launcher uses the configured units account for a live unit and the saved test route for a test unit.
 Resumes use the pane launch's account when available and the configured units account otherwise.
 `--source-fallback` must name the pane launch's account.
 A resume uses the model and effort from the latest real assistant turn across the Claude homes.
 An explicit `--model` overrides the turn's model.
 If no turn supplies a model, the pane launch supplies the fallback model.
 The director settings supply any model or effort that remains unset.

- **Launch.** `launch_session` starts the shared herdr server and opens the unit's tab in its production workspace.
  The tab title uses the unit name. The agent name uses the production and unit names.
  The environment uses the selected account and the session labels.
  New work uses the plan, brief, or standby prompt. A normal unit resume keeps its existing admission path.
  Shutdown restart bypasses this path and sends no work prompt.

- **Unit run status.** `unit_lookup.read_run_states(record=...)` joins each run owner to its current staff folder.
  `RunStates.state(worktree)` returns `standing-by`, `running`, or `run-finished` from the newest matching run.
  A missing record gives `standing-by`.
  The reader uses the first run event and last valid JSON event.
  It skips a partial first line and ignores a partial final line.
  Unreadable records retain their error for the caller.
  The stall watch uses the current director's held runs, as described under Calibration and gotchas.

- **Callers.** `produce.md` calls `add_unit.py --production <showrunner name> <staff name> [remit]`. A waiting unit gets no remit. `agents cast SESSION unit NAME --showrunner SHOWRUNNER` passes the native ID and live folder to `add_unit` with `--attach` and `--cwd`.

### Shared runtime configuration

`scripts/lib/conf.py` owns Python reads of `config/*.conf`.
`conf.read(file) -> ConfigRead` reads and parses one file for a pass.
Callers pass that read to helpers instead of reading each setting again.
`ConfigRead` provides `text`, `number`, `whole`, `words`, `values`, `keys` and `origin(key, convert)`. `keys()` names each key, from the recovered file when the live file is unreadable, and checks no value.
`UseConfiguredValue.CURRENT` selects a fresh read when a helper receives no operation read.
It lives beside `ConfigRead` in `conf.py`.
Helpers use `ConfigRead | UseConfiguredValue` with that named default.
Each new `conf.read` observes the file again.
Fault recovery occurs when a setting is used.

The reader ignores section headers and comments.
A `#` starts a comment only at the line start or after whitespace.
The first key wins, and `key.<host>` overrides `key`.
The comment immediately above a key defines its whole-number range, numeric range, or allowed words.
An invalid setting warns on stderr and uses the newest usable committed value under that revision's limits.
Recovery prefers a value that also passes the current setting's limit.
No usable value raises `conf.Unusable` with the source, key, and reason.
`ConfigRead.origin` returns live, recovered, or unavailable evidence without printing a warning.
The [accounts configuration section](accounts.md#runtime-configuration-and-constraints) defines repository defaults and explicit-folder behavior.
`conf.sh` supports bash 3.2 and zsh.
Its `conf_value` uses shell builtins for valid integer and text settings and calls Python when validation needs it.

`/tune` saves one user-approved setting through `scripts/lib/tune.py`.
It validates the requested value and preserves the line's comments and spacing.
In a file with sections, `<section>.<key>` selects the row. The key alone selects it only when one section has the key.
`conf.full_name` gives the one name that the live writes, the waiting list, the save orders and the commit use.
Tune accepts a hex value such as `#af875f`.
It refuses a `#` after whitespace and refuses outer whitespace.
`scripts/lib/live_settings.py` writes the value live on natedev before any Git step.
It records the change in `$XDG_STATE_HOME/live-settings/waiting.json` under a lock.
`/tune` starts the readers from `config/live_settings.conf` after the natedev write.
It starts each reader in a transient systemd user service and prints the start result.
`/tune` then writes the value live on the Mac over ssh.
Main synchronization, publish setup and promotion use the same code to move the live checkout.
The code records pending readers by config stem in the checkout's Git directory before it moves HEAD.
It starts the readers after it restores waiting rows.
The journal records successful starts and retains failed starts across rebases.
Main synchronization retries pending readers even when HEAD is current.
`/tune`, `/zone` and CLI row edits do not commit or push. They print `main: waiting; the next merge or the notes timer adds this row`.
The merge push publishes the waiting rows to main under the main push lock that the merge holds.
`promotion.publish` and `publish_legacy_main` call `live_settings.publish_in_merge` after the destinations land, inside that hold.
It publishes only rows of the promoted repository. A failure is one `settings: warning` line, and the promotion stays green.
When no merge runs, the quota part of the notes timer publishes them through `live_settings.publish_waiting()`.
The timer skips while `main_push_lock.merge_running` finds a held `showrunner-merge-*.lock`, so main never moves under a merge because of a Save.
The commit holds only that row and uses `tune(<file>): <key> <old> -> <new>` with `User-Approved:` and `Changed-By:` trailers.
`Changed-By:` names an agent by its staff name and session, `nate at a terminal` when no agent session runs the command, or `nate on the console` for a console Save.
`git log --grep=Changed-By` on main lists who made each setting change.
Other waiting rows in the same file stay live and uncommitted.
A recorded change whose live value has changed again gets no commit; the newest value reaches main.
A refused or busy main keeps the value live and the change recorded; the next publication sends it.
A same-value retry changes nothing.
`scripts/lib/main_publish.py` supplies the shared publication path for `/tune` and `/zone`.
Its preparation and push each take a short [main push lock](repair-rounds.md#shared-main-push-lock).
It accepts unpublished subjects beginning `tune(`, `zone(`, or `user zone: `.
It refuses another unpublished commit before changing the setting.
When a fast-forward fails, it copies each pending publisher commit onto origin/main with `git merge-tree`.
A copy keeps the author, date and message; a copy with no change is dropped.
A conflict or a merge commit names the commit and preserves main.
`scripts/lib/waiting_rows.py` moves the checkout and keeps each waiting row live.
A waiting row is a `config/*.conf` value that differs from HEAD; other edits in those files refuse the move.
Main synchronization, local promotion, the Mac pull and the registry fast-forward use the same move.
The move takes `checkout-move.lock` beside the journal before it writes the checkout or HEAD.
It keeps the journal lock first and checks the move before it takes the write lock.
Recovery also takes the write lock.
The move holds Git's `index.lock` from before Git writes the files until HEAD moves (List 5889).
Git writes the new index to the private `waiting-rows.index`, which replaces the index after `update-ref` moves HEAD.
So another process never reads a new index with an old HEAD, and a Git command or a lock-aware hook waits for the move.
After a stop, recovery puts the private index in place when HEAD moved, or drops it, then removes the move's own lock.
The showrunner fast-forward in `merge_checkpoint.py` and the gate rollback in `gate.py` use the same move, `scripts/lib/index_move.py`.
Outside a merge, publication requests a Mac pull or queues it.
A merge publishes waiting settings without contacting the Mac or queuing a pull.
`scripts/lib/mac_wake.py` sends a queued pull as soon as the Mac answers.
Each queue writer and each quota pass call `mac_wake.start()`.
It starts one watcher on natedev while a pull waits; a lock keeps it to one.
The watcher runs in its own systemd user unit, so it lives after the service of its caller ends.
The watcher probes the Mac over ssh and runs `zone.py drain` when the Mac answers.
`mac_wake_probe_seconds` and `mac_wake_pause_seconds` in `config/live_settings.conf` set its pace.
The watcher exits when nothing waits. A fixture queue starts no watcher.

`showrunners.timer_scratch` uses the showrunner's fixed staff id to find its timer.
It returns `TimerConfigurationUnreadable`, `TimerTargetUnresolved`, `TimerScratchAbsent`, or `TimerScratchFound`.
`adopt_session_state` reports an unreadable timer and continues.

### Unit work queue

`/unit:queue add <text>`, `done`, `clear`, and `show` call `scripts/production/unit_queue.py`.
The queue uses `UNIT_QUEUE_STATE_DIR`, which defaults to `~/.local/state/unit-queue/`.
The map file `<staff id>.list.json` selects the List as the owner's work source.
With this file, `unit_queue_list.py` runs the commands on List items.
The map keeps the rows in order. Each command completes pending rows before it acts.
A unit rename skips the map and the old queue of that owner.

With a map, these programs read the List.

1. `session-start-pane-record.py` calls `session_work.text` at start, resume and compaction. It shows the rows from `owner_work.read`.
2. `stop-direct-continue.py` calls `session_work.queue`. It finds an action other than `nothing` and skips rows in Merging or Proving.
3. `unit_phases.py` calls `owner_work.read_many` for the units table.

The queues, the maps and the List are on natedev, so the Mac cannot see which owner has a map.
On the Mac, these reads run on natedev and carry the caller's session ID.

1. `session_work.py text <staff id>` gives the session start text. `session_work.py queue <staff id>` gives the queue result to the stop hook.
2. `unit_phases.py` makes the full units table on natedev. The Mac sends its pane width with `--columns`.
3. `plan_tool.py format` gives the plan format of the caller.
4. `style_plan.next_phase` sends the ticket count before it returns a repair phase. natedev finds if the owner has a map.

Without an answer, the session start text and the stop hook show nothing. Reads 2 and 3 say `natedev does not answer` with the cause.
They never use the old queue or the plan of the Mac.
`ssh_command.read` sends them through `peer_reach.run`. A failed connection ends after `peer.connect_seconds`.
Its record answers the next reads at once for `peer.not_reached_seconds`.
`natedev_forward_seconds` limits an answer after the connection.
The stop hook then permits the stop. It reports no anomaly.

The take sets the first step. `scripts/direct/item_steps.py` links each tool event to the Working item.
It uses the same event ID and start time on each retry.
`images.py register --list-item` sets Design on a code item at Writing.
`review_link.py` sets Reporting on the caller’s only Working study or the study that `--list-item` selects.

Without a map, the commands use `<staff id>.json`.
`add` appends one normalized text item. `add --after <work>` stores `{"text", "after"}`; an item without a wait stays a string.
`read_items` returns `QueuedItem(text, after)`; `read` returns the texts.
`waits_on.state` finds the state of the work, and does not fetch:
a `<unit>/<phase>` of an active unit is `OnMain` when `origin/main` has its `Merge <unit> phase <phase> (` merge;
else the unit's open run gives `PhaseSent` (a checkpoint commit not on main), `PhaseOpen` (newest stated ETA), or `PhaseNotStarted`.
Any other work is a commit or a branch (`<ref>`, then `origin/<ref>`): `OnMain`, `NotOnMain`, or `NotFound`.
`unit_phases.queued_text` cleans the title and supplies its dependency state.
Satisfied work says `Ready`.
Unmet work says `After <dep>; <short state>`.
A checkpoint outside the merge line gives the dependency state `not in the merge line`.
An open dependency says `started`; an unstarted dependency says `not started`.
A missing dependency says `dependency not found locally`.
`done` removes the first item.
`clear` writes an empty list without reading a damaged old file.
Writes use the list lock and atomic publication.
The queue survives a unit rename because its key is the fixed staff id.

### Director model and effort: `config/models.conf`

Use `/set_model` to update a role's live sessions during a turn or while idle.

- The `unit` row in `[roles]` sets the unit director default. Unit directors launch on Claude.
- `director_agent` resolves the unit profile and adds the model and effort to the launch. `--check` also validates the profile.
- `/default_models unit <model>:<effort>` updates the unit director default.

- **Resume** in `<LaunchUnits/>` uses `add_unit.py` and checks the live session and pane launch.
  It uses the model and effort from the latest real assistant turn.
  An explicit `--model` overrides the turn's model.
  The pane launch supplies the fallback model.
  The director role supplies any missing model or effort.

### Phase end on the unit side

See <PhaseEnd/> in `docs/direct/phase_end.md` for the checkpoint, review, next launch and shrink order.
<NextPhase/> in `commands/unit/direct.md` uses the headings of the current plan.
A moved owner finishes a phased plan through <RunSummary/> before it selects work from the List.
The showrunner does not select its next item: a moved owner takes its top ready item.
A moved owner asks nate about found work while it writes the plan. After development starts, it files a New item. The showrunner settles add-ons only for an owner that did not move.

- For an outside plan, the unit stages neither the plan nor its `-next.md` file and skips the shrink commit.
  For a plan inside the repository, `<ShrinkCommit/>` (`commands/unit/checkpoint.md`) stages only the plan and an approved next-items file.
  It refuses any other staged path. It commits `shrink(<plan-slug>): phase N — <title>` and runs `<PushCheckpoint/>`.
  It holds no reservation.
- The shrink notice is `phase <N> shrink <hash> — plan doc only.` or `… — plan doc and <next-items path>.`
- A failed shrink blocks only `<ShrinkCommit/>`; the next `<CheckpointCommit/>` refuses while an earlier `done` phase still has a Work Order.
- **Closing work in the recorder** (`scripts/direct/progress_history.py`). `start-activity` succeeds whenever the run is active and a phase has been started in it, still active or already closed by `finish-phase`, so work after step 5 with no next phase started (the last phase's `shrink` activity) keeps its row. On a closed phase `activity_started` and `activity_finished` carry that phase's `phase_instance_id`, and the phase's status, `finished_at` and elapsed time stay as `finish-phase` left them; `finish-activity` records status, result and elapsed seconds as it does inside a phase. `start-activity` exits 1 with `Start a phase before starting an activity` when the run has no phase, and with `Cannot start an activity: the run is finished` after `finish-run`.
- **An activity left open.** `start-phase` and `finish-run` close an activity still open, inside a phase or on a closed one, as `interrupted`. A repeated `finish-phase` does nothing: `_finish_phase` returns before any cleanup when the phase in state is not active, so an activity opened after the phase closed keeps running.

### Checkpoint merge: `merge_checkpoint.py`

`merge_checkpoint.py --production <showrunner name> <unit> <phase> <hash> --started <ISO>` accepts these options:

- `--review-trial "<line>"` and `--delivers "<line>"`.
- `--shrink` or `--as-built`.
- `--trailer <line>` (repeatable), `--regime after|trial`, `--holds K`, and `--merge-defects D`.
- `--excluded "<why>"`, `--cancel-prior`, `--tests-after-merge`, and `--scratch <dir>`.

`produce.md` `<MergeCheckpoint/>` sends the command to a merge unit when one serves the production.
Otherwise, the showrunner starts single and batch merges with `detached_runs.py start --session-dir "<STATE_DIR>"`.
The showrunner also uses this start command for child handoffs.
The run continues across an account move. Stop the run with `detached_runs.py stop --reason "<why>" <record>`.
`--as-built` merges a unit's closing documentation commit without tests or a review-ledger row.
It requires an earlier code checkpoint merge for that phase.
It accepts only `.md` paths and requires a change to or deletion of the unit's plan.
Its subject is `Merge <unit> phase <N> as-built (<short>) into <branch>`.
`Promote: none` and an absent field both mean `NoPromotion`.
Each local Promote checkout must exist before the command pushes.

For an enrolled production, use the exact staff document for live policy.
The showrunner starts in the Git checkout that contains its staff document.
The serving merge unit uses the committed tip at `Merge checkout` to start its retained gate checkout.
It reuses that gate for each production it serves in the same Git repository.
Run merges and merge tests in the gate checkout.
Run the enrolled production's gate test commands in numbered test copies of the exact gate commit.
The gate publishes from its private checkout.
After the push, the gate fast-forwards the clean showrunner checkout if its tip is an ancestor of the pushed commit.
Git compares the old tip and updates the named merge branch only while HEAD still names it.
If the checkout cannot fast-forward, the report gives the reason.
A run that stops before publication leaves the showrunner checkout unchanged.
Lifecycle reports and CI points count checkpoints reachable from the local merge branch or its origin tracking ref.
Resolve the staff log path relative to the main checkout.
Removal tools protect both checkouts and their branches.
Sync refuses incoming paths that overlap the live document, LOG, or notes.

- **Origin ancestry:** The checkpoint must occur on an origin branch. The command fetches and checks the unit's Branch first. If necessary, it fetches all origin heads. Machine-readable fetch output identifies current origin refs. Stale tracking refs cannot certify a checkpoint. Neither ancestry checks nor worktree cleanup prune shared refs. This also applies when the checkout normally fetches one branch. The ancestry line names the containing branch. Without a containing branch, the result stays `commit is not on origin`. Scope, conflict checks, and merging use the submitted checkpoint hash. The overlap report checks other units' branches and dirty worktrees. It excludes the submitting unit. Push preparation, publication, batch preparation, and promotion fetch explicit refspecs before they read full origin ref names.
- **Branch cleanup on main.** Cleanup follows promotion or a direct push to main.
  If the phase names a checkout, its worktree record supplies the work branch.
  Otherwise, cleanup reads the worktree records for the standard phase checkout and then the unit checkout.
  The branch must contain the checkpoint on origin.
  The checkpoint keeps this branch name for retries. If the name is unknown, cleanup keeps all branches.
  Each current tip of the work branch must contain the submitted checkpoint.
  Git must prove that the publication and each present branch tip are ancestors of origin main.
  Cleanup keeps recorded unit branches, production merge branches, and branches in use by staff.
  It checks the integration repository for checkouts and rebases that use the branch.
  It reports a retained branch and its reason on one line.
  It deletes the origin ref with a lease and the local ref with its expected commit.
- The showrunner staff row supplies the production name, document path, and log path. Git supplies the document's checkout. Git also supplies the current branch of the integration worktree. Unit staff rows supply the worktrees. `.unit.toml` supplies each plan. The document supplies `Merge checkout` and `Merge tests`. It also supplies `Known flakes` and `Known flaky tests`. Flakes name packages. Flaky tests use the form `` `<path::test>`, `<path::test>` ``. `Push` selects `validate_and_push` by default, or `git`. `Promote` accepts `<checkout>[, mac <path>]`. Its type is `NoPromotion | PromoteTo(checkouts, MacCheckout | NoMac)`.

- **Input rules.** A code checkpoint needs a `--review-trial` line and a one-line `--delivers`; a shrink refuses `--delivers`.
  [Review regime records](review-regime-trial.md) define the line.
  `--cancel-prior` is refused with `Push: git`.
  `MergeRequest.delivers` and `excluded` use `str`, with `""` for an absent value.
- **Tests after the merge.** `--tests-after-merge` accepts only code checkpoints.
  It refuses `--shrink`, `--as-built`, and `--from-child` before merging.
  The normal path checks still apply.
  Checkpoints that require tests run them after the push, including on a retry between merge and push.
  `start_gate` starts `after_merge_gate.py --record <step record>` before promotion.
  The checkpoint does not wait for its result.
  `copies.standing` supplies a checkout of the recorded pushed tip.
  `checkpoint_gate.run_checkpoint_test_steps` supplies the shared test, flake, and retry rules.
  The production checkout retains flake notes, and the gate log retains output.
  The record holds the test plan, tip, runner pid and start, result, detail, and successful recipients.
  A live runner prevents another launch; unknown liveness holds the gate.
  A dead runner without a result permits another launch.
  Completion and delivery compare the current tip, pid, and process start under `checkpoint_gate.record_lock`.
  A replaced runner cannot publish a result or deliver a notice.
  Green results reach the showrunner. Red and blocked results reach the unit and showrunner.
  A bypass failure also reaches the List producer. All three get an urgent notice with the revert commands.
  A gate blocked by a placement fault ran no tests.
  `after_merge_gate.py --record <step record> --retry-placement` starts it once more in a new `builds.slice` scope.
  The command also accepts a blocked gate that records no test start.
  For red results without start data, the log must confirm the failure before completion and show no completed test step.
  The command permits one retry.
  Delivery resolves current sessions from the recorded fixed owner and unit ids.
  Each successful recipient is saved, and a failed send gets one retry.
  `MERGE_CHECKPOINT_SEND` selects the sender for tests.

- **Publication locks.** `scripts/lib/main_push_lock.py` supplies the shared helper.
  The gate-record lock precedes `main_push_lock`.
  Nested calls in one process share the hold for the same repository.
  Only a child with an explicit `held_environment` shares that hold through `MAIN_PUSH_LOCK_HELD`.
  `push_validate` passes this environment to the validation shell.
  Detached gate children receive the plain environment and take their own locks.
  The checkpoint releases the gate-record lock before local promotion.
  It retains `main-push.lock` through the last local push to main.
  The checkpoint delivers the result after it releases the lock.
  Publication records survive promotion failure.
  A style notice becomes complete only after successful delivery.
  A completed child handoff retry changes nothing and sends no second notice.
  Local promotion uses the [shared edited-path check](merge-gate-and-test-speed.md#the-gate-script).
- **Review numbers.** The unit obtains `--review-trial` from `progress_history.py review-trial`.
  The checkpoint command passes `--phase-id <phase id>` for the phase it checkpoints.
  [Review regime records](review-regime-trial.md) define the counts, times, types, and checkpoint parser.
- **Merge tests** are the backticked spans before the first unquoted `(`. A missing field is refused. An empty field means no commands. The nightly run checks types.
- **Steps:**
  1. *ancestry*: the checkpoint exists on an origin branch. Git ancestry identifies a checkpoint that already reached the merge branch. An already merged hash skips steps 2–7.
     For a shrink or as-built checkpoint, the test merge uses the pending commit's first parent as its base.
     Ancestry skips the commit if a clean test merge leaves the fetched `origin/main` tree unchanged.
  2. *scope*: nothing staged in the private gate checkout. Code paths have no responsibility filter.
     `_unit_paths` excludes unchanged paths that an origin merge base contains.
     A path absent from that base remains in scope, including a deleted plan.
     The report gives both path counts.
     A shrink changes the plan doc and can also change `<plan stem>-next.md`.
     A shrink with no paths in scope passes if a clean test merge leaves the fetched `origin/main` tree unchanged.
     The test merge uses the shrink's first parent as its base.
     An as-built commit passes when every changed path is Markdown and the commit changes or deletes `<plan folder>/<slug>.md`, from its `docs(<slug>): as-built` subject.
     The plan folder is the folder of the plan in `.unit.toml`, for example `docs/cargo-tile` in a cargo-liner unit.
     When the as-built step has pointed that plan at an as-built doc, the plan folder is beside the as-built folder: `docs/plans` for `docs/as-built`, `docs/<crate>` for `docs/<crate>/as-built`.
     A standby unit, a permanent unit or a unit with an outside plan uses `docs/plans`. A shrink finds its plan in the same folder.
     It also passes when that plan is absent on the production's merge branch and every changed path matches `docs/as-built/*.md`.
  3. *conflicts*: `merge-tree --write-tree --name-only` exit 1 is held, asking the unit to merge the merge branch and send a new hash.
  4. *other units*: overlap of this change's paths with each other unit's branch diff and its worktree's `status --short`, printed as data, never a stop.
  5. *merge*: `<scratch>/merge_<short>.msg` (subject `Merge <unit> phase <N>[ shrink] (<short>) into <merge branch>`, body `--delivers` or `Phase plan shrink.`, then trailers), `merge --no-ff -q -F`.
  6. *test*: The merge classifies each checkpoint before it checks for the gate executable.
     Git compares the checkpoint with its merge base with the destination.
     Each changed path must be a regular Markdown file under `docs/` or a `README.md`.
     No `*test*.py` file in the checkpoint or destination can name the path.
     Git checks both paths in a rename.
     Child hand-off checkpoints use the same rule. Shrink and as-built checkpoints never run tests (nate: "i do not need test runs for document merges ever").
     A docs-only row skips all checks in the merge test step.
     In a mixed batch, only rows that require tests select gate checks.
     If all rows are docs-only, the merge reports the number of changed Markdown files.
     The full gate includes the role terms audit and the model name scan.
     Main changes do not affect gate selection.
     When tests run, the merge selects every changed path from before the checkpoint merge through the prepared tip.
     The gate runs `verify.sh test alpha,beta` from the shared Cargo workspace root.
     Both packages use one queue step and one nextest call. A land group keeps different known List items separate.
     The gate uses nextest binary IDs to assign failures and retries to each package.
     Only exit status zero proves a pass. A signal counts as a failure.
     The gate tests packages separately for exit status 77, negative statuses, and statuses of 125 or more.
     The gate ignores unfinished rows, including `SLOW`.
     After a failure, the gate runs packages without a final failure row together again.
     If no failure row identifies a selected package, the gate tests each package separately.
     A land group joins only consecutive packages in the authorized order that share a folder.
     After a failure, the planner accepts only commands from the authorized gate in their original order.
     It records no pass or attempt for commands that did not run.
     The land group records each retry with its package. The first package receives retries without a matching package.
     The checkpoint requires one nextest run and one summary for a filtered retry.
     A partial count such as `3/10` prevents a filtered retry.
     The gate reads the final failure rows after the summary. It counts distinct test names without the binary names.
     The count must match all failures in the summary, including timeouts and execution failures.
     For a joined call, the gate checks the count before it separates the packages.
     If these checks pass, the gate retries individual tests only when all failures in that package name known flaky tests.
     Otherwise, it retries the whole failed package.
     A package with its own Cargo configuration below the workspace root runs from its package folder.
     A standalone package runs from its package folder. A separate workspace gets its own Verify call.
     An after-merge gate uses the same joined command to prepare admission and run the first group from the checkout root.
     Only the first Verify command receives the prepared assignment. Later commands and reruns request their own placement.
     When the first group needs another folder, Verify requests admission from that folder.
     Changed examples run through `verify.sh example`.
     Then each configured Merge tests command runs without a shell.
     Gate commands run through `copies.py run --repo <checkout> --commit <tested tip> -- <command>`.
     The gate uses the copy path for `--checkout` and the normal target selection.
     The copy uses the local commit before the push.
     AWS receives the commit in a source pack, or in a Git bundle when the gate deployment record has no `source_tool_paths`.
     Admission uses `BUILDLOG_UNIT` or the calling session's unit from the staff record.
     Before publication, check that the detached gate still points to the tested tip.
     A moved gate tip cancels publication with status 77 and keeps the local changes.
     No publication step uses the showrunner checkout HEAD to select a push commit (List 1122).
     The direct Git push uses the checked commit ID as the source.
     `ValidateAndPush` validates the checked commit in a private copy with `--validate-only`.
     A tested formatter commit from that copy enters the private gate only by fast-forward from the checked commit.
     Then `push_direct.sh --publish-only <tip>` publishes that exact commit, and `--follow-published` follows its CI run.
     A commit added to the gate checkout during tests or validation cancels publication with status 77.
     `parse_merge_tests` reads backticked entries before the first unquoted parenthesis and splits them with `shlex`.
     Each word expands home and environment variables.
     A remaining `$VAR` or an unavailable executable refuses the command by name.
     Output enters `<scratch>/merge_<short>_test.log` with `<name>_EXIT=<rc>` lines.
     A command that cannot start has exit 127.
     A shrink or as-built runs no tests.
     If the gate executable is missing, the batch records a test failure for each row.
  7. *red*: run each failed command once alone.
     A gate rerun uses `copies.py run` with the same commit.
     Use a filtered retry only when the complete summary and final rows meet the rules in step 6.
     Use `verify.sh test [<package>[,<package>...]] --filter <name>` per test, or `-E test(=<name>)` for other nextest commands.
     A pass alone continues with a LOG note in this case, or when Known flakes lists the package.
     For a remaining red, restore the private gate to the tip before the checkpoint merge for the base check.
     A failure names the failed nextest tests or the failed gate modules (`--- <suite>/<module> exit=<rc> ---`).
     A module green on its rerun alone is not a red name. The rerun's names replace the first run's names when it names any.
  8. *base check*: merge the same `origin/main` into the restored tip, and run each red command there once.
     A gate base check uses `copies.py run` with the prepared base commit.
     Limit the run to failed names with `--filter`, `-E test(=<name>)`, or the gate's `--module <suite>/<module>`.
      The log gets `<name>_BASE_EXIT=<rc>` lines.
      The base check restores the private gate only if it still points to the expected commit.
      A green checkpoint runs no base check.
     A name red on the base too goes to the merge director. The run prints `merge director: <commands and names> red on base <commit> without the checkpoint; repair the base, then run the checkpoint again; test log: <log>`.
     The unit gets a repair line only for its own red names.
     If every red also occurs on the base and all red runs use the Mac Linux guest, restore the tested merge commit.
     The check reads `Mac Linux guest gate failed` and named test failures from the checkpoint runs and the base run.
     File one Bug per failed module for the production's showrunner. Print the Bug and module.
     If the filing fails, print the error. Continue to push and promote the tested merge commit.
     For other base-only reds, the stop is `red: held`. The unit's line tells it to send nothing.
     A gate that could not start holds publication.
     A command with no red names is the base's red only when the whole command is red on the base.
     A command that the base does not select, such as a package the checkpoint adds or renames, stays the unit's red without a run.
     A command that cannot start on the base, and a main conflict, also leave the red with the unit.
     A resumed merge whose restored tip already holds the checkpoint runs no base check.
     A batch stops at its first red test step and returns every row with the failed step and the row's test selection.
     A batch rerun can reuse a test result when the batch record names a green test run on that exact tip.
     Otherwise, the gate starts from the current showrunner tip and checks the pending rows again.
  9. *push and promote*: `tested_main_push` acquires `main_push_lock` and fetches main after tests.
     It publishes only when the candidate contains main.
     If main moved, it keeps the lock and merges main. It retests the new paths when the checkpoint requires tests.
     A settings-only main move can publish without a retest under the approved settings exception.
     The first test run is outside this lock. Retests run inside it, so main cannot move under a tested tip.
     `push_git` pushes without another merge.
     A main conflict aborts the merge and reports `push: held` with the conflicting paths.
     A conflict with main ends a batch and sends the conflicting paths to every requester.
     The next queued item can proceed.
     A preparation failure leaves the showrunner checkout unchanged.
     An interrupted promotion and a child handoff use the same gate and test loop.
     `ValidateAndPush` uses `validate_and_push.sh --quick --to <merge branch> --validate-only` with the configured fix subject and optional `--cancel-prior`.
     Once the validation push confirms publication, the gate completes the checkout update and receipts if SIGTERM arrives.
     An enrolled production uses its integration checkout for promotion approval.
     Local promotion fast-forwards each main checkout to the pushed tip and keeps its waiting setting rows live.
     Before it moves the checkout that the running code imports from, `code_pin.pin_before_move` pins later `scripts` imports to that checkout's start commit.
     So a step after the promotion never imports a new module beside old modules in memory. A checkout with local changes under `scripts` is not pinned.
     A group run (`land_queue.py run-group`, and each code reload of it) pins its imports at its start under the shared code lock, so a merge by another run cannot move its code (List 5884). A fast track and its check process do the same (List 6098). So does a cleanup run (`sweep.py --unused-folders`). Each fast-track check is a new process, so it uses the code that is installed when it starts.
     These commands read HEAD before their first import (`code_pin.record_run_start`) and compare it with HEAD under the code lock (`code_pin.pin_run`). A code reload does not read HEAD first, because it inherits the code lock.
     When a merge moved the checkout between the two reads, the command starts again with the same process id, arguments, standard input and descriptors. An error before the pin ends, such as an import from two commits, makes the same comparison first.
     After `NEW_START_LIMIT` new starts the command stops before any work. This stop, a failure to take the lock, an error in the lock modules and an error with no move give exit 2 for a fast track, and exit 1 for a group run or a cleanup run.
     It pushes main only when main holds no foreign commits outside origin main and the production merge branch.
     A merge does nothing for the Mac (nate, Dec 11). The Mac's own 15 minute `claude-sync` job (nixos `modules/common/claude-sync.nix`) pulls main from GitHub.
     A `mac` entry in the Promote line is read and ignored.
  10. Record the code checkpoint's review ledger row and production log line.
     The merge command passes the checkpoint commit as the required `--checkpoint` argument to `review_regime.py add`.
     It also passes the configured plan, unit, phase, merge time, review numbers, and any exclusion.
     The review ledger matches rows by unit, plan, phase and checkpoint.
     The LOG line identifies the checkpoint, merge, tests, push, and promotion.
     An existing matching log line skips the write.
- **Merge report.** Step 9 prints `into: <path> (<branch>) — <why>; unblocks: <what>` as it reaches each place: the merge-branch checkout (`the merge branch collects every unit's checkpoints`; unblocks `<gate id>: <Waiting cell>` for each Gates row whose **Waits on** is `<unit> phase <N>`, else `no gate`), then each Promote checkout (`sessions on <machine> run the installed commands from it`; unblocks `the live gate of <unit> phase <N>`). Only a code checkpoint's first merge names a gate.
- **Rerun.** A published checkpoint resumes its completion steps.
  A published handoff retries the showrunner fast-forward even when the production has no promotion target.
  The gate can resume an unpublished push only when its exact tip has a matching green record.
  If main moves, the gate applies the same retest rule as the first run.
  Otherwise, a run without a matching green record starts again at the showrunner tip.
- **Change review** (`scripts/production/change_review.py`).
  A visible checkpoint line has three fields: `<what changed> | <how to try> | <what you see>`.
  An optional fourth field, `after <step>`, names a required rebuild, restart or deploy.
  An invisible change uses `Change-Review: none — <why>`.
  `problem` reads both visible forms through the shared parser.
  A merge message can carry only invisible lines.
  The hook and the integrate job reject visible lines and `Change-Review-Covers` lines on merge commits.
  A checkpoint that changes more than Markdown needs a valid trailer unless a later plain commit covers it.
  A malformed line holds any unit commit, whatever its subject, unless a later plain commit covers it.
  Other commits need no line.
  `Change-Review-Covers: <hash>` names each covered commit.
  The integrate job retains its staff reads before publication.

  Merge callers use `list_ready` after promotion succeeds.
  A failed required step adds no rows.
  Git publication receipts and style notices retain their existing behavior, including on failed promotions.
  There is no `change-review` receipt.
  `list_ready` fetches `origin main` in the source checkout before it checks ancestry.
  A failed fetch prints one error line, adds nothing, and does not fail the merge.
  It scans first-parent merges on the production's merge branch from 2026-11-06.
  Older merges add no rows.
  It excludes foreign history through origin merge refs and `_publication_exclusions`.
  A descendant with a separate review list has its own scan scope.
  An unreadable descendant document remains in scope and shares the parent's list.
  The scan reads staff parents to identify descendants, including grandchildren.
  It excludes a descendant's first-parent merges only when the scanning branch does not share them.
  For other outside productions, it excludes their complete first-parent merge chains.
  The parent scan retains its merges before a descendant's fork.
  The child scan excludes its parent's merges and its siblings' merges.
  A local gate branch remains eligible when its name differs from the production merge branch.
  `review_commits` keeps every checkpoint and other commits without a descendant checkpoint in that merge range.
  The count includes only selected commits with review lines that parse.
  The row writer uses the same selection and reads its visible lines.
  `list-ready` reports each commit with an invalid supplied `Change-Review` line on stderr.
  Each message names the short merge hash, short commit hash, subject, and reason from `problem()`.
  Invalid lines include malformed forms and missing required images.
  A passing commit's `Change-Review-Covers` line silences the covered commit, as in `missing()`.
  A commit without a review line prints no message here.
  Invalid commits add no rows and do not change the exit code.
  Valid lines on non-checkpoint subjects remain eligible.
  `checkpoint_producers` reads recorded owners through `progress_history.load_events`, using the held staff snapshot.
  Legacy records use `StaffSnapshot.unit_by_worktree`.
  Merge writers record the known producer when they make the merge.
  An inner merge record supplies ownership for handoff commits without a checkpoint owner.
  Commit subjects supply no Producer identity.
  The Production cell uses the producing unit's showrunner staff id.
  Missing ownership leaves Producer empty.
  Promotion-only scans use the promoted checkout.
  The [repair overview](repair-rounds.md#mac-pulls-and-visible-change-ownership) defines these records.
  A row requires its merge to be an ancestor of `origin/main`.
  The row records that merge's short hash.

  A line with `after <step>` waits outside the list.
  The scan prints the merge, the step and the exact `live` command only for uncovered lines.
  The session that completes the step runs `change_review.py live --merged <hash> --step <step> --repo <checkout> --production <showrunner>`.
  `live` requires both arguments and releases only the named step through `list_ready`.
  A step with no matching line gives an error.
  `add --merged` and `live` share the ancestor check and refusal text.
  `append` and `drift` are removed.
  Git trailers hold waiting changes.

  A row in either section covers the same change when its merge contains the checkpoint.
  A row without a known merge also covers the change.
  A row of another merge covers a checkpoint that its merge brought, with any words.
  A merge brought the checkpoint when its first parent lacked it.
  A line whose Mockups page picture has an approved last answer is covered.
  That line adds no row and no verdict; the scan prints `covered: image <id> approved <date>`.
  The date comes from the answer file time, in the user zone.
  A line with an unavailable image and no approved answer keeps the image refusal.
  A later fix can add a new row with the same words.
  `_merge_covered` reserves text matches before pairing unused rows by this merge's hash.
  It pairs ready changes first, in commit order.
  It pairs held changes only when every remaining held change names one step.
  `list_ready` supplies all changes routed to each list, including for a selected `live` step.
  Each unused row covers at most one remaining change.
  Several uncovered held steps prevent hash pairing because a row stores no step.
  That case can add a duplicate row; it must not hide another change.
  The directory lock covers the missing-row check and the row write.
  A merge with one existing line adds only its missing lines.
  A repeated call adds nothing.
  Concurrent calls retain each row once.
  A missing list starts from the existing skeleton.
  The required **Change review** field selects the production's list.
  Each top-level showrunner owns one list; child rows reach the root's list.
  A child without the field uses the merging production's list and keeps its own production credit.
  A different path in the field prints a warning.

  `publication_changes` joins each checkpoint branch to its unit staff row.
  The row supplies the production document and the fixed Producer id.
  An unresolved unit uses the merging production and an empty Producer cell.
  A style production credits its parent.
  Each open Production cell holds the producer's fixed staff id, or the showrunner's id when the producer is unknown.
  Readers follow current staff names and parents.
  Reviewed rows retain the production name recorded at the verdict.
  `/next` shows the selected production and its descendants.

  Each row receives the next C number, the write date, the merge hash and its How to check cell.
  The How to check cell contains `<how to try it> You see: <what you see>`.
  The writer inserts a period when the first part lacks closing punctuation.
  The On the Mac build cell starts as `not yet` when that column exists.
  Writes update `date_modified` and the frontmatter's `productions` list.
  The list skeleton includes date fields, the showrunner, a title, To review and Reviewed tables.
  A directory lock protects every write without a separate lock file.
  A write commits only the list when the list is in a Git worktree.
  It never pushes the commit or changes another staged file.
  Commits share the vault's main push lock with the other Git writers.
  The readiness scan also runs after a merge. It tries the vault lock once per list without waiting.
  If the lock is busy, the list stays uncommitted. The next scan tries again.
  Each failed commit attempt gives one warning with the list path, the number of new rows, and the reason.
  Other list writes report a commit failure immediately.
  The next successful commit saves the complete list.
  The vault's Templater must exclude the change-review folder to prevent concurrent changes to new lists.

  Every new or edited visible row requires a registered image.
  Metadata changes and verdicts can update existing imageless rows; the image rule applies only to new rows and visible content edits.
  This write rule has no date exception; `problem()` retains its date rule for commit checks.
  `add` requires `--image` or `--output` and records ready changes that have no checkpoint line.
  The Console text check reads the change, the check steps, and the result before `add` or a text edit writes the row.
  A batch checks its text edits before any list write.
  The review log records the reason if the model is unavailable.
  `--image` accepts a PNG path or a registered image id.
  `batch` checks all edits before any list write and names every row that needs an image and has none.
  `edit` keeps an existing image and requires an image when the row has none.
  A row with “No visible change” needs no image while it keeps “Nothing to check” and “No change on any page or output”. Its Change text keeps that label.
  In `edit`, a record entry with no check steps can receive them without an image. In `batch`, it needs one.
  Edit and verdict cleanup remove an image only when no row in any known review list names it.
  An image reference lock protects the reference scan and image removal.
  Row writers hold the same lock from the image check through the list write.
  Writers take the directory lock before the image reference lock.
  Image rendering and Git commits run outside the image reference lock.
  Unknown image ids produce refusals and never produce empty image cells.
  A readiness scan reports a refused image of a checkpoint only the first time; later scans do not report it again.
  The merge stays unfinished, so a later scan writes the row when the image is back.
  A commit trailer cannot change. When a line's image is gone and its merge's entry row has a picture that a merge tool put there, the line fills the entry with that picture. The merge then finishes, and no later scan reads the gone image.
  `list-ready` and `live` report imageless visible lines and add no rows, including for historical commits.
  Register an image with `change_review.py image --image <png>` or `--output <text file>`.
  Then pass the returned id with `--image`.
  Invisible `Change-Review: none — <reason>` lines need no image.
  `edit` retains the row id, merge, other cells and position.
  `show` displays the next row only when the user asks.
  `verdict` moves a row to Reviewed; `works` or `fine` accepts it.
  Other verdicts return the change to its unit.
  A showrunner check requires `verdict --validation <id>` with the validation ID from its request message.
  The single verdict command returns a check problem to For you.
  A batch verdict uses the same ID in its `validation` field.
  `list-path` and `showrunner` resolve the list and its root owner.
  `backfill-production [--list L] [--write]` retains its older owner-cell repair.
  It traces an empty cell through the merge's checkpoint, production ownership, then first-parent history.
  It prints unresolved rows and writes only with `--write`.
- **Interrupted checkpoint recovery.** A successful retry scans the same Git history after promotion completes.
  It adds each missing ready line once, including when an earlier call stopped after the list write.
  A failed main push adds no rows.
  The next successful call adds the rows from earlier promoted merges.
- **Overrides for tests:** `MERGE_CHECKPOINT_VERIFY`, `MERGE_CHECKPOINT_VALIDATE_AND_PUSH`, `MERGE_CHECKPOINT_REVIEW_REGIME`, `MERGE_CHECKPOINT_SCRATCH`.
- **Unit targeted tests.** In a Claude session, start the `claude_commands` affected gate with `detached_runs.py start`.
  See [Targeted tests](merge-gate-and-test-speed.md#targeted-tests).
  The gate uses the shared runner with affected-module selection.
- **The `~/.claude` repo's own gate.** `scripts/production/gate.py` checks ancestry and checkout changes before it merges a checkpoint with `--no-ff`.
  The gate runs all test modules under a memory governor.
  The daily service runs basedpyright with `--types-only`.
  Recursive discovery sorts module paths and uses the first folder under `scripts/` as the suite.
  Test modules use `builds.slice` scopes when available.
  After the parallel pass, up to eight failed test modules run once more, alone.
  Runner-killed jobs do not run again.
  The final results decide rollback or push.
  A signal also causes rollback.
  `--promote` sends the green merge to `~/.claude` main.
  See [merge-gate-and-test-speed.md](merge-gate-and-test-speed.md).

Before the call, the showrunner checks the overlap notice, new public items without a consumer, and the design check.
After the call, it runs `<ChangeReviewFeatureLog/>` for the Hana and Claude projects.
The staff document identifies each showrunner folder.
It records one feature log proposal per change review row. See `docs/as-built/feature-log.md`.
It then runs `<ClearGate/>` and `<CrossUnitChange/>`.
It runs `<CIPoint/>` only when `ci_points.py due` reports that CI is due.
It sends the script's `send <unit>:` line and includes each `into:` line in the user update.
It adds an `into:` line for each unit worktree that receives the merge branch.
It puts changes that need a user check on the change review list.
`<CloseChangeReview/>` records the user's verdict for every production.
It calls the feature log only for projects that close work by change review (Hana and `~/.claude`).

### Smoke launch

`smoke_launch.sh` resolves its checkout to an absolute path before any folder change.
The script uses `nix_env.py exec` from the checkout for both Cargo calls and the Hana launch.
The checkout's `.cargo/config.toml` applies even when another folder calls the script.
The caller's working directory stays unchanged.

### Production open, promote and wrap: `production_lifecycle.py`

A new child showrunner takes its test status from the parent showrunner before account selection.
`add_showrunner.finish_publication` completes an unknown staff home through `set_home(..., only_unknown=True)`.
The staff transaction preserves a home that another writer records first.
The admitted receipt keeps staff references and removes its `session_id`, `doc`, and `config_dir` copies.
The [launch receipt contract](build-followups-fn-length-hook.md#production-launch-and-wrap-records) defines pending creation claims and retry behavior.

`production_lifecycle.py load|open|promote-main|wrap --production <showrunner name> [--no-ci] …`. `--no-ci` makes the CI, smoke-launch and Mac-run steps print `<step>: ok — skipped: no CI` and is refused together with a verdict flag.

- `load [--resume] [--scratch <dir>]`: checks the checkout. With `--scratch`, it prints `state-dir: ok — <dir>` after the copy above. On resume or for a running doc, it reads the current state file through `update_registration.judgment_state`. It prints the `next` items, or `no next list`, and each unit's last code merge and session. A refused state file prints one `anomaly:` line; load continues.

- `open --session <name>` (status `planned` only): creates the merge branch, sets the doc to `running`, commits `production(<name>): plans for <N> units` with the unit plans, pushes with upstream, adds `LOG` to `.git/info/exclude` and creates it with `# Production log — <name>`. A re-run resumes at the first step not done.

- `promote-main --ci-green <sha> --smoke-passed <sha>` requires both verdicts to resolve to the merge tip.
  The tip must descend from `origin/main`.
  Each local Promote destination prints `already at <tip>`, `pushed <tip>` or `advanced to <tip>`.
  Without local destinations, the command pushes `<tip>:refs/heads/main`.
  It ignores the Mac destination.

- `wrap [--close-out-done "<exact item>"]…`: a running doc is held first (`children: held`) while a child showrunner staff row has a live showrunner (**Nested showrunners**, phase 6), except a `**Kind:** style` child, which stays attached (`refuse_running_children -> RunningStyleChildren`); each `## Close-out` item must be passed back verbatim, else held; then the verdicts, clean and merged unit worktrees, push, `promote-main`, cargo-berth reservation release (`retire_reservations` reads `berth_board.read_board` and releases each reservation the unit worktree holds; `BoardUnavailable` stops the wrap with `retire: failed — board unavailable (<reason>)`), worktree and branch removal (local and origin), `notifier.sh remove showrunner-<staff id>`, the `children` step (`detach_style_children` detaches each running style child and tells it `<showrunner name> wrapped, so you are a root now: …`), the `tree` step (phase 6), the `tidy` step, the `phase-notes` step (`phase_table.py archive`, reporting `archived N phase note(s)` or `no phase notes to archive`; a failure exits 2 with the doc still `running`, so a rerun repeats it), status `wrapped`, a doc kept in a `productions/` folder moved to `archive/<repository>/<showrunner name>/` beside it, commit `production(<name>): wrapped` and push, and a final `| Area | Result |` table. A doc already `wrapped` (a failed final push) resumes at the doc commit and push. The staff row supplies the archived document path for a repeated command.
  Before it removes a unit checkout, wrap requests normal release for all Berth reservations of the checkout and checks the corresponding phase records.
  An unavailable board or a reservation that stays open stops the wrap before checkout removal. The line names the reservation and the reason.
  An unconfigured repository needs no release.

- Before `wrap` promotes, it checks the local tip and the tip at each origin URL against the integration tip.
  After promotion, it checks these tips against main on origin before retiring the unit worktree.
  Each check requires commit ancestry, including for a protected origin tip.
  A tip outside that history holds retirement and names the branch on one line.
  Wrap can remove the retiring unit's own branch after it reaches main.
  Before each removal, it checks other units' saved branches, Git worktrees, and Git operation markers.
  The origin lease and the local expected tip protect branch updates during removal.
- `produce.md` names each subcommand in `<LoadProduction/>`, `<OpenMergeBranch/>`, `<PromoteMain/>` and `<Wrap/>` and keeps the close-out approvals, the live smoke verdict and the CI, smoke and mirror text.

### The List: `the_list.py`

The List keeps one Markdown record at `<SHOWRUNNER_STATE_DIR>/<List producer staff id>/list/L<n>.md`.
The default root is `~/.local/state/showrunner`.
The CLI requires a producer staff row for commands other than confirmation.
The fixed staff ID of the List producer (`page.list.owner` in `config/console.conf`) selects the folder for each new item.
The item's `owner` field names its showrunner.
`nate` and `Not recorded` identify items without an assigned showrunner.
The item's `producer` field stores the assigned producer's fixed staff ID.
Old records without the field use their record keeper.
`record_store.NumberedRecords` supplies the folder, frontmatter, file lock, and atomic replacement for both stores.
Both stores use `file_lock.exclusive` and the shared `record_store.state_root` function.
`update_registration` also uses this root function.
Investigations retain their existing format and command behavior.

`ListItem` stores the number, title, owner, unit, state, next check, ETA, unread time, and parked time.
It also stores dependencies, related numbers, requester, opened time, updated time, closed time, and closing words.
The body stores the next step, latest status, evidence, completion condition, and log.
The CLI checks text fields with the fast Console text check before saving them.
This includes closing words, the text of Go requests, and answers to List questions.
Length fields preserve headings and line endings inside each text section.
The log keeps dated changes in file order, newest last, with the source on each line.
The Added line preserves initial field values, including state, ETA, next step, and latest status.
Quoted log values preserve line endings as JSON escapes.

States are `New`, `Working`, `Scheduled`, `Blocked`, `Needs me`, `Delivered`, `Done`, `Paused`, and `Closed`.
Parking stores a time or a delivery condition and keeps the current item state.
The List ends a delivery park automatically when the producer sets the item state to Delivered.

Only `the_list.py deliver --id L<N> --how --where --proof` moves an ordinary item to Delivered.
A report item goes to Delivered when its repair is ready to check, and the Studio **Works** button closes it.
`deliver` writes a fixed status, one line each: `Done.`, `How:`, `Where:`, `When: Delivered <time>.` and `Proof:`.
The script takes the time from the clock. It sets the next step to `Nothing is open.` and the ETA to `Delivered`.
The Studio **Works** status says `When: Live since <time>`, with the time the report item became Delivered.
An item that went Delivered without the fixed status gets it once from `deliver --proof`.
That When line gives the time of the first log entry that set Delivered.
Without `--proof`, the item stays Working, and the status starts with `Live, not proved yet.`
`add` and `update` refuse `--state Delivered`.
`add` and `update` follow the item model (item 941):

- Only a Working item goes to Needs me, Blocked or Paused. `add` starts an item New, Working or Scheduled.
- A Working item needs an owner and an ETA. The tool accepts a date, `No ETA yet`, or a saved legacy ETA description.
  A wait mark permits a Working item without an owner. An explicit ETA still must be valid for Working.
  Add and update save `No ETA yet` when a wait mark permits Working without an ETA.
- A Needs me item needs `--needs-me-sentence`, one sentence on what nate does. The item drops it when it leaves Needs me.
  For a question with fixed answers, name the answers with `ask --kind choice`.
- A Blocked item needs `--blocked-by` with the numbers of the items it waits for.
- A report item follows the same model. Only a Working report goes to Delivered, and a Delivered report leaves only through Works or Not fixed.

When an item becomes Delivered or Closed, each Blocked item that waits only for Delivered or Closed items goes to Working.
That write uses the source of the write that finished the item.
`update` refuses a new latest status or next step on a Delivered item, and `deliver` refuses a second delivery.
`the_list.py not-fixed --id L<N> --words --reason` records nate's Not fixed said outside the Studio.
It accepts only a Delivered report item and sets it to Working.
It writes the Studio button's state change under the producer's name, never as nate's click.
The latest status becomes `Not fixed: "<words>" <reason>`, and a Delivered ETA becomes `No ETA yet`.
To change a Delivered item, move it to another state first.
A producer runs `deliver` only on items it produces.
The Studio shows the fixed status first in the left panel, with a green Done mark, in place of the latest status.
Linked changes supply review information on the List.
The List shows a waiting panel while each unanswered question has a pending send or confirmed delivery.
If a question send fails, the item shows Question not delivered.
The `the_list.py list` command still shows the item when it is in the folder of the List producer.
The `the_list.py answer` command accepts answers from the saved recipient, the record keeper, or the List producer.
A saved answer marks the item unread.
Use `answer --keeper` to select the item's folder.
Without `--keeper`, `answer` uses the caller's List folder if it holds the item, or the folder of the List producer otherwise.
The fast check and model review run before the write lock.
The save checks the question ID and the caller's permission again.
`update` uses the folder of the List producer by default.
For a legacy item, use `the_list.py update --keeper <keeper> --id L<N> --next-step "<step>"`.
A producer can name any keeper in `update`, but it updates only its own fields on items it produces.
Each command refuses a `--keeper` that has no List folder.
In a keeper folder other than the List producer's, `update` refuses `--producer` and `--owner`.
Add and update accept `Mon D`, `Mon D HH:MM ZONE`, `No ETA yet`, and `Delivered` as an ETA.
The command selects the date nearest to today in the user's time zone.
The record and log store a date-only ETA as an ISO date, such as `2026-11-20`, with kind `time or status`.
A date-only ETA becomes late at the start of the next day in the user's time zone.
A time becomes late at that time.
A range becomes late at its end.
A status or text description never becomes late.
Put the reason in `--latest-status`.
The store still reads ISO times, ranges, text descriptions, `Not asked`, and `Pending` from existing records.
The `eta_kind` field marks text descriptions as `text` and other estimates as `time or status`.
The store validates text descriptions as one nonempty line and never parses them as times or ranges.
Next check accepts a time or a text condition.
Unknown opened and updated times remain empty.
Other time fields accept offset ISO times and read a date as local midnight.
An empty optional time removes that time.

1. Add an item with `the_list.py add --item-type <type> --owner <showrunner staff id> --title <text> --source <source>`.
2. Use `add --number <n>` as the List producer to advance the sequence to a specified number.
3. Change fields with `update --id L<n> --source <source>` and the corresponding field options.
4. Park or unpark an item with `park --id L<n> --until <condition> --source <source>`.
   Use a time or `delivered` to park. Use an empty condition to unpark.
5. Close an item with `close --id L<n> --words <closing words> --source <source>`.
6. Restore a Closed item as New with `reopen --id L<n> --source <source>`.
7. Clear its unread time with `mark-read --id L<n> --source <source>`.
8. Print the table with `list`.
9. Ask nate for a Go or an approval with `ask L<n> --kind go|approval --target <staff id> --what <text> --why <text> [--config]`.
   Use `--kind go` only when work stops until the answer. Otherwise use `--kind approval`.
10. Withdraw an open ask with `withdraw-ask L<n> --ask A<k> --reason "<text>"`.
    `withdraw-ask` works on a closed item and keeps the item closed.
11. Show your top priority item with `top-priority`.
    The command prints the item number and title, state, ETA, owner, and latest status on five lines.
    It prints one line when the producer has no priority or the item is Closed or unavailable.
    If the item now belongs to another producer, the command prints that producer's name or staff ID.
    Set the item with `top-priority --id <n> --user-words "<nate's words>"` and get the same five lines.
    Clear the item with `top-priority --id <n> --clear --user-words "<nate's words>"`.
    Set and clear require `--id` as the first argument after `top-priority`.
    Set and clear require nate's words and save them in the item log.
    A producer can name only its own item. The List producer can name the item of any producer.

`ask` adds an `Ask` to the item's `asks` field and prints `L<n> A<k>`.
The ids are `A1`, `A2` and on for each item.
The item producer and the List producer can open asks. The target must have a staff row.
See the-list.md, Commands and callers, for choice labels and owner permissions.
`--config` marks a settings.json, CLAUDE.md or config change. The page shows the same button for it.
Each ask stores the kind, What, Why, the target, the config flag, the opened time, the closed time and the go id.
The frontmatter stores the asks as JSON. Old records without the field load with no asks and are not written.
An open ask makes the item unread, and the log gets an “Ask opened” line.
The item producer and the List producer can withdraw any open ask.
Withdrawal closes the ask without a go id and saves a withdrawal flag.
The log records “Ask withdrawn” with the ask, the caller's staff name and the reason.
The List removes the button for the withdrawn ask. `go_check.py` refuses it.
The List page Go closes the ask with its go id and logs a “Go given” line; see review-links.md, [Asks for nate's Go](review-links.md#asks-for-nates-go).
When no ask that shows a box stays open, the item becomes read if it has no other unread change.
An ask whose target has no staff row shows no box.
When a Go or Mark read clears Needs me, the notice gives the current state and requests the next step.
A Go message that does not reach a recipient adds a “Go not delivered” log line.
nate's Go counts as his go for the one named change only after `go_check.py` prints `go ok` for the target session.
The target runs the check directly before the action. When no part of the action ran, only the target can send `go-result --state not-started`. The same Go is then valid again.

Add or update a Scheduled item with `--state Scheduled --start <time> --do <words>`.
Use an ISO time with an offset or an IANA zone in brackets.
For example, use `--start '2026-11-30T09:00[America/Los_Angeles]'` to keep 09:00 across daylight-saving changes.
Use `--repeat 'FREQ=WEEKLY;BYDAY=MO'` to repeat on Mondays.
The CLI prints the rule in words before it saves the schedule.
The schedule stores its start and instruction in the `schedule` field.
A series also stores its RRULE, run allowance, and run progress.
It stores changes and skips by run number.
Delivery uses the saved allowance.
Old records without the field have no schedule.
The `list` command shows the start, repeat rule in words, and next run.

Use `--scope this|following|all` to change or remove a repeat with `update`, `park`, or `close`.
Use `this` to change the next run's start or words, or to skip the next run.
The run limit counts skipped runs.
If you skip a run with `close`, the skip record keeps the closing words.
Use `following` after a run occurs to apply the change from the next run.
Use `all` to change or remove the series.
Use `--repeat ''` to remove the repeat and keep the pending run.
Supply a new start if the pending start is in the past.
Use scoped `update --state Working --eta <date>`, `park`, or `close` to remove a repeat schedule.
A manual state change, including reopening, settles all runs awaiting confirmation in one save.
The same save clears their deadlines.
Runs awaiting the owner instruction keep their delivery state. A close also settles a run whose instruction the List sends at that time.
A close does not stop the instruction of a saved run whose send did not start. The next check sends it, and the run then awaits its confirmation.
The next run stays scheduled.
The record keeps its earlier log entries when the schedule changes or ends.
A producer can change its own schedules. The List producer can change all schedules.
Herdr upkeep starts the List check on natedev after it restores the shared server.
The check runs as the systemd user unit `the-list-scheduled` (`the_list.py fire-scheduled`), so it does not use the upkeep time limit.
Only one check runs at a time: upkeep starts no second unit while one is active.
The unit stops after four notice time limits and one more for cleanup.
It reads the next check time from each item header.
It loads the item when a run, notice, or confirmation deadline is due.
The next scan gives a deferred item an earlier turn.
If no deferred item has priority, a scan that reaches its time limit resumes after the last item it inspected.
Delivery has separate time limits for a notice, an item, and the whole check.
The notice time limit is the full `send.py` budget, because a session send can take 40 s.
The item limit is 1.5 notice limits, and the check limit is 4 notice limits.
The first send attempt for each item can use less than the notice time limit.
The List checks the time left for a later notice before preparation and before launch.
If the time is shorter than the notice time limit, the notice stays ready for the next pass.
The watchdog keeps the sender group's deadline after upkeep or the sender exits.
It stays active until the sender group exits or the deadline expires.
The List reports a group timeout separately from the sender's result.

On the first check at or after the start, the List saves the run and sets the item to Working.
The owner receives the instruction. The producer receives a copy in the same pass or a later pass.
An owner who is also the producer receives only the instruction.
The instruction is an urgent message, so it does not wait for a message group. It also passes the review hold of a producer.
The producer's copy and the timeout message are normal messages.
The List opens the capture files before it saves the notice as sending.
If a file cannot open, the notice stays ready for the next check.
The List calls the sender after it saves the notice as sending.
If the deadline prevents the sender from starting, the List restores the notice to ready.
If the List cannot confirm acceptance, it records one uncertainty entry.
If another process has the List when the result is due, the next check finds the notice as sending.
That check saves an owner instruction as held if the sender's records say that the copy waits or are unreadable. Otherwise it records the uncertainty.
The List calls `send.py` at most once per notice, except for a held instruction.
The sender can hold an instruction, for example while its owner is paused or offline.
The List then saves the notice as held. The sender keeps one copy.
At each check, the List reads the sender's delivery records. While they show that the copy still waits, the List starts no `send.py`.
When the copy no longer waits, or the record is gone, the List starts `send.py` with the same key.
If the sender answers that it holds the instruction again, the notice stays held and the same rule applies.
If that call fails and the records on natedev name only a direct send to the owner, the List marks the delivery uncertain.
If they name none, or the copy entered the queue to the Mac, the notice stays held and the next check calls again.
The other notices of the item go before such a call.
If the List cannot read the sender's records, each held instruction stays held and the check prints one line.
An arrival, a confirmation with the run key, a closed item or a change by hand ends the hold.
With 10 held instructions, one check reads the records once: 0.23 s of CPU on natedev, plus about 0.45 s to load `send.py`.
The sender on natedev has no record of a copy that waits on the Mac, so such an instruction starts one `send.py` at each check.
A List version from before this rule cannot read an item with the word "held" in its `run_deliveries` field.
Before you go back to such a version, confirm each such run with `the_list.py confirm --id L<n> --run <run ID>`, or wait until its confirmation time ends.
A finished run leaves that field.
If the instruction is still held after `confirm_wait_minutes`, the producer gets one message that says so. A producer who is the owner gets none.
The List starts runs due within two upkeep intervals in order of their saved start times.
It keeps the latest due run even after an outage.
The same save records the other runs older than two intervals as missed.

Use `the_list.py confirm --id L<n>` to confirm the latest active run.
The start message includes `--run` to select that exact run.
The owner saved for that run or the List producer can confirm.
On the Mac, the command forwards the confirmation to natedev.
The confirmation time starts when the sender delivers the owner's instruction or the List marks its delivery uncertain.
For a held instruction, it starts at the first check after the arrival.
A confirmation with the run key is accepted while the instruction is held or the sender still runs, because only the instruction gives the key.
If the confirmation time passes, the List sends one message to the producer and logs "No confirmation" on the item.
It sends no phone text to nate.
A run saved before this change can still hold a phone notice; the List never sends it.
The List stores the result on the run's start line.
Each future run can start while an earlier run awaits confirmation.
After the active runs finish, an item still in Working returns to Scheduled if runs remain.
The item stays open when the series ends.

Use `--include-parked` to include parked items or `--all` to include parked and closed items.
Use `--latest-status` to show the latest status column.
The List page and the command show the saved update time beside the latest status in the user's time zone.
They include the date for updates from another day.
The page shows the time of each log entry beside its source.
The command refuses a `--source` that ends with a clock time.
The List producer can use every command.
A unit or showrunner can update the latest status, next step and ETA of its own item.
It can also use `--title` on its own item that nate filed with New item, until the first title change.
After any title change, only the producer, the List producer or nate can change the title.
The owner update marks the item unread and sends no message to the producer.
A field update on a Question leaves the unread mark.
Other producers can add items assigned to themselves.
The command uses the caller's staff name as the source for those items.
On add, producers can use `--related-to` for any existing List item.
They can use `--blocked-by` only for their own List items.
Other producers can list only their own items, including with `--all`.
If the directory or a record is unreadable, the producer's list reports an incomplete result and exits nonzero.
The command shows any readable items in scope and omits details of the read error.
Producers can use `--title`, `--done-when`, `--unit`, `--latest-status`, `--next-step`, `--eta`, `--state`, and `--next-check` on their own items.
They can also use `--owner`, `--producer`, `--related-to`, `--blocked-by`, `--evidence`, `--add-evidence`, and `--description`.
Their updates use the caller's staff name as the log source.
Their `add` can set `--producer` to their own name or staff ID. The item goes to the caller by default.
The CLI refuses another producer and `--number` on their `add`.
The CLI saves new items in the store of the List producer on the machine where it runs. Every producer runs on natedev.
`park`, `unpark`, `close`, and `reopen` use the folder of the List producer. Producers can run them on their own items.
These commands require `--source` and use its words as the log source.
Close clears the parking time.
The writer checks the assigned producer under the same lock as the save.
A producer can assign its own item to a different producer with `update --producer`. The List producer can do this for every item.
Only the List producer can run `mark-read`, `clean-evidence`, `link`, and `unlink`.

The List producer can use `--producer <name or staff id>` on add to assign an item to any producer.
New items that the List producer adds without `--producer` default to the List producer.
An assignment to a different producer sends two notices after the save.
When another producer adds their own item, the CLI sends only the showrunner notice after the save.
The producer gets the title, showrunner, and List commands.
The current showrunner gets the title, producer, and where to send design questions.
The sender checks the fixed staff ID, required role, and current session before each delivery attempt.
If the recipient is offline, the notice fails and stays unsent.
If the assigned producer retires before the staff refresh, the CLI reports the failed producer notice.
The showrunner gets a notice that the saved assignment needs a new producer.
When the Owner has no current showrunner row, the CLI reports a failed showrunner notice.
When the staff refresh fails, the CLI reports the saved item ID and the notices it could not send.
The CLI exits nonzero if a notice fails. The saved assignment stays in place.
An unchanged producer or an assignment to the List producer sends no notice.

Add and update accept `--unit`, `--state`, `--next-check`, `--eta`, and `--requested-by nate|<staff id>`.
They also accept `--next-step`, `--latest-status`, `--evidence`, `--add-evidence`, and `--done-when`.
Update also accepts `--description` and logs the change.
Only nate can change a Description that he saved in Studio.
Use `--done-when` to name every result the item needs before it can close.
`--evidence` replaces the evidence text. `--add-evidence` appends one line.
The CLI reads character limits in `config/the_list.conf` when add or update sets the applicable field.

| Config key | Limit |
| --- | --- |
| `max_chars.latest_status` | 200 characters for the latest status or a CLI Description |
| `max_chars.next_step` | 160 characters for the next step |
| `max_chars.evidence_line` | 300 characters for each replacement or appended evidence line |
| `series_run_limit` | 730 runs per series, including the start |
| `confirm_wait_minutes` | 15 minutes for the owner to confirm a scheduled run |

The CLI refuses a write if the applicable text setting is missing, invalid, or too small for the supplied text.
The limit applies when the CLI next sets that text. Existing text stays readable at any length.
`--blocked-by L<n>:<condition> ...` records dependencies.
`--related-to L<n> ...` records related items.
Either option with no values clears its field.
References use numbers in the folder of the item that the command edits.
On update, a producer can link its own item to another producer's item.
A link update writes only the item that the producer edits.
Add and update check references when they set dependency or related fields.
The store refuses missing references, self-dependencies, and dependency cycles.
Other changes, including mark-read, do not read referenced records.
Closing or delivering a prerequisite keeps its dependents' conditions and moves a Blocked dependent to Working (see the item model rules).

Use `the_list.py tag --id L<n> --add <tag>` to add a tag. An item has at most `max_tags` tags (`config/the_list.conf`, 3); a save refuses one more.
Use `--remove <tag>` to remove it.
The List producer supplies `--source`. For other producers, the command uses the caller's staff name.
The writer checks the assigned producer under the write lock.
Tags use lowercase text and one space between words.
A tag cannot contain a comma or a line break.
A tag cannot contain a Unicode control character (`Cc`) or a lone surrogate (`Cs`).
The record keeps tags in the order added.
Each tag change writes a separate note with the full tag list.
An empty tag list writes `Tags: none`.
The tag type reserves `none` for an empty tag list.
A tag change preserves the unread state.
`the_list.py tags` lists tags and counts open items in the caller's List scope.
Repeat `--tag <tag>` on `the_list.py list` to require all selected tags.

Closed and removed records remain on disk with their time, closing words, and log.
The `.next-number` record in the List folder of the List producer stores the next number.
The `.list-handoffs.json` index in the showrunner state folder names each List row with a filed exchange key or a report key.
Each List save updates the index under `.list-handoffs.lock` and writes it only when its content changes.
Review handoffs read the index and load only the rows that hold a wanted key, so the status line does not watch every List row.
The `.list-handoffs.stamps` file holds the stamp of each List folder at the last index update.
A changed stamp means a write that the index did not record (old code, a crash).
The next status line read or Review build then rebuilds the index from all List rows under `.list-handoffs-rebuild.lock`.
A List save does not wait for the scan of a rebuild. The rebuild keeps each row that a List save records during the scan.
A page request reads the saved index without a check of the stamps, and it reads the opened List item from its own file.
It starts no rebuild and waits for no index lock. An open item gets the new handoffs at the refresh after the next Review build.
If a rebuild fails, the server log gives the reason, and the next Review build tries again.
A reader does not create a missing index: it scans all List rows, and the next List save writes the index.
A search of all List rows for a key (`scan_list_records` with `naming`) reads the text of each row and parses its header.
It decodes only the rows that hold the key and the rows with damaged links. A key that the row text can escape selects every row.
The text reads and the header parses are the 1.6 s that such a search took on December 22, 2026 (List 5980).
The sequence is per machine, and the List's machine is the one source.
The List for Go pushes is on natedev.
The Mac forwards the Go push request before natedev reads the item and selects the ask.
If the counter is missing, the allocator reads the record names and the migration log in all existing List folders.
This scan includes invalid and Closed records and the migration entries for removed records.
The first number is one more than the highest recorded number.
The allocator advances the counter under the List store lock before it publishes the item.
An explicit number must be at or above the next available number.
A failed write after reservation leaves a gap in the sequence.
Exact repeated operations change nothing.
An update appends a log line and marks the item unread if it is not Closed.
Closing clears the unread time.
Loading a Closed record clears its unread time in memory.
Reopening creates a new unread update.
Mark-read clears the unread time without sending a message.
Update and park refuse Closed items until reopen restores them.
The table uses `# | Owner | Producer | Item | State | Next step | ETA | Update`; Producer shows the producer's name.
It sorts Needs me first, unread items second, and next check times third.
State cells include the check time and identify overdue checks.
Items with active parks and Closed items remain hidden by default.

`load`, `records`, `table`, and the write functions share this store with future console callers.
`records` watches the folder and record paths, reports invalid records, and preserves their files.
`create_records` validates a complete typed batch before writing into the empty List folder of the List producer without a counter.
It reserves the highest number in the batch before it writes any records.
It checks forward references and cycles under the same lock as other writes.
The one-off converter lives outside the repository and uses this API.
It preserves item numbers, source sections, and each item's JSON data in Evidence.
Removed items become Closed records with their recorded removal times and words.
A completed apply run records source and record hashes; an exact rerun prints `unchanged`.
A partial apply run refuses another apply run.
The converter reads question counts but does not create items from them.
The List producer writes items only through `the_list.py`; the old source files remain read-only.
The page and feedback delivery belong to later phases.

### Investigations: `investigation.py`

An investigation records an answer that the user wants a session to find.
The command resolves the caller's staff row from its current session.
A caller without a staff row receives one refusal line.
Units, showrunners, producers, and workers can own records.

The investigation route selects the record and the number that `investigation.py file` prints.
The default root for `SHOWRUNNER_STATE_DIR` is `~/.local/state/showrunner`.

- With `source`, the command prints `I<n>`. All owners share the investigation number sequence.
  The record path is `<SHOWRUNNER_STATE_DIR>/<owner staff id>/investigations/I<n>.md`.
  A file lock protects number selection and state changes.
  Number selection preserves existing files, including invalid records.
  Atomic replacement keeps each record complete.
  The header stores the ID, fixed owner ID, title, state, and filing, answer and read times.
  The body contains the question and an `## Answer` section.
  A question length field preserves text that contains an Answer heading.
- With `moved`, the command prints `L<n>`. The List item holds the investigation.
  Its report key is `investigation/<owner staff id>/L<n>`.
  The command uses only the List number sequence.

The states are `open`, `answer ready` and `read`.
Review maps them to Waiting, For you and Done.
Ask question returns an answered investigation to Waiting and preserves its previous answer in the log.
Send feedback finishes it with the result **feedback sent**.
The owner answers a Review question with `change_page.py answer-question --item investigation/<staff id>/I<n> --question <id> --text "<answer>"`.
The request message supplies the question ID.
The answer returns the record to For you.
An exact repeat of an answer-ready or read operation changes nothing.
Other state changes receive one refusal line.

1. File an investigation with `investigation.py file --title "<one line>" --question "<full question>" --waiting-why "<reason>"`.
2. For an `I<n>` record, save its answer with `investigation.py answer --id I<n> --text "<answer>"`.
   The Console text check runs before the answer is saved. The review log records any model outage.
3. For an `I<n>` record, mark its answer read with `investigation.py read --id I<n>`.
4. List waiting investigations with `investigation.py list`.
5. Include read investigations with `investigation.py list --all`.
6. Remove an entry from Review with `investigation.py remove --id I<n>`. Use `--owner <staff ID>` for an entry that a descendant owns.

The remove command keeps the native record as List evidence. It refuses a missing entry.
The owner or a parent can remove the Review entry without changing the List item.
Outside that chain, use `--owner <staff ID>` for a report you filed in error.
The List must name your staff ID as the requester. The item must be New.
The command refuses questions, scheduled items and items where nate wrote or made a page edit.
It closes the List item before it removes the Review entry. Repeat the command if the Review write fails.

Answer and read commands accept `--owner <staff id>` to select another owner's record.
The native answer command accepts an initial investigation answer without a Review exchange.
An open Review exchange requires the shared answer command and its current question ID.
`records`, `load`, and `mark_read` provide the same store operations for console callers.
`records` skips invalid records, reports each path and cause on stderr, and watches those paths for cache refresh.
Invalid UTF-8 receives the same refusal as invalid record fields.

The console's Review page shows investigations with Owner and Show filters.
The terminal footer shows no investigations count.
The user selects Mark read on an answer-ready card to remove it from the default view.
New answers mark the navigation entry until the user visits the page.

### Updates, time, log and questions: `update_registration.py`

- `time <ISO or HH:MM>` prints `time: ok — HH:MM <zone>` in the user's zone, never UTC.

- `log "<event>" [--state <file>] [--before-compaction]` appends the event with the user-zone time.
  Each line names one event and its actor. `production.log_event_max_chars` limits the full line.
  The default is 200 characters in `config/production.conf`.
  A multiple of ten events or `--before-compaction` makes `log` replace the final STATE block.
  The block shows held merges, open user items and next actions.
- Code writers use the same lock and keep their event text. Each event goes before STATE.
- `log-compact --production <name>` saves and prints a copy at `<log>.before-764`.
  It keeps all event lines and moves the three fields from the latest STATE block to the end.
  The first append to a legacy log saves the same backup before it removes old STATE blocks.
- **Compaction hooks**: `scripts/hooks/showrunner-compaction.py` acts only for a session named by a production update timer (`showrunners.production_of`). On SessionStart `compact` or `resume`, it names `/showrunner:produce <doc> resume`, unless the resuming prompt already runs it. The command prints the current `next` list from the state file. The showrunner acts on that list first. PreCompact writes no state block. A showrunner can still run `log --before-compaction` by hand. Compaction runs by itself during work. The per-call context message is off in `config/context_usage.conf`. With `message = on`, the hook uses its existing thresholds and showrunner text.

- `questions [--state <file>]` applies the state's `open_for_user` items.
  Questions use `QuestionRecord` files; reminder strings use `OUTSTANDING`.
  `OUTSTANDING` is `<SHOWRUNNER_STATE_DIR>/outstanding/<showrunner staff id>.json`.
  A missing `open_for_user` key preserves the existing items.
  A new question requires its full text.
  When a title occurs more than once, the command uses its first entry.
  For an open question or a reminder, the command keeps the stored fields.
  A rewrite needs a title free of conflicts with open items, sibling entries, and other rewrites in the submission.
  The title check includes the legacy questions that the list writer keeps.
  A submitted question without a live record needs review, even if its title and body match a legacy entry.
  The command ignores outer whitespace when it checks for title conflicts in rewrites and resends.
  The `questions` command uses the same fast check and model review as `ask`.

- `ask --ask "<one line>" [--context "<why now>"] [--item "<entry>" ...] [--recommend "<choice and why>"] [--choice "<answer>" ...] [--unit <unit>]` files a reviewed question without a reply to the user.
  The [Console text standard](../console_text_standard.md) applies to `ask` and to answers and replies from the writer.
  The fast check tests text patterns before the existing model reviewer reads the draft.
  For a draft without separate parts, the reader gets the draft last, so it reads no tool line as draft text.
  The model checks how the parts of a structured question relate and returns a draft verdict.
  The cache reuses the saved result when the title, exact draft text, rules, date, time zone, and caption layout match.
  This applies to drafts with or without parts and to results that hold the draft.
  A change to the draft, including spaces between parts, requires a new draft verdict.
  The cache reuses independent verdicts for unchanged parts with the same rules, date, and time zone.
  The check keeps passed sentences across edits.
  After a refusal, the check can keep earlier findings that still match sentences that need review.
  The rewrite request includes those findings. An accepted draft clears the findings for later drafts.
  On each save, the cache removes verdicts more than seven days old and verdicts without a valid save time.
  It removes the record of a draft inactive for seven days.
  If a cache lock stays busy until the deadline, the filing command holds the draft.
  The review allows at most three questions for missing facts across all verdicts.
  The filing command returns the failed rules and quotes to the writer. The hold keeps the draft.
  A filing with a stable key can receive one refusal by the model.
  A fixed-rule refusal is that one refusal and also gives the model findings. The next draft that keeps the fixed rules passes.
  A limit that the filing command checks itself, such as a title limit, counts in the same way.
  The save of an answer of nate is different: it is never refused, so a fixed-rule finding goes directly to the rewrite.
  The sentence count reads a quoted text as one word, so a "?" inside the quote ends no sentence.
  Fixed rules apply on every retry.
  A model refusal also names every fixed rule, so a second refusal of the edited draft names no new rule.
  Each refusal of List fields and `/new_item` also names the length limits.
  List fields and efficiency candidates show the original refusal.
  For other drafts, the check can ask for one rewrite after a code or model rule fails.
  The rewrite keeps the `ask` title and the proposal file stem exact.
  A finding in one of those fields gives the original refusal without a rewrite.
  The check runs the code rules again. It sends the original draft and the entire rewrite to the model.
  The model must confirm that the rewrite preserves every fact, number, name, and choice in a valid verdict.
  The rewrite and its check must preserve quoted words exactly.
  If the rewrite passes, the refusal shows it and asks the writer to send it again only if it is clear and accurate.
  The registration command prints the rewrite verbatim after its report line.
  The writer can also send their own corrected text.
  The cache accepts the checked rewrite for the request without a model call on the same local date.
  A rewrite with a revised `questions` title uses the key for that title.
  The filing command prepares the rewrite with the same field rules it uses for submitted drafts.
  Image answers trim outer whitespace. The file checker converts line endings to LF.
  If the command cannot file the prepared fields, it shows the original refusal.
  The approval key uses the exact title. It converts CRLF to LF and removes outer whitespace from the full draft.
  The file checker distinguishes opening prose from an indented code block.
  If a lock or write fails during cleanup, the check reports the error and accepts the approved draft.
  An edit to the rewrite follows the normal check.
  If the rewrite fails or its model is unavailable, the refusal shows the original findings.
  The command saves an answer to Nate's question on the first call.
  If the review confirms that a rewrite keeps the original facts, the command saves the rewrite.
  If the first review fails without rule findings, the command saves the original answer.
  The command also saves the original answer if the rewrite check fails, times out, or returns an invalid verdict.
  If the initial model check is unavailable, filing records that result. A cached verdict for an unchanged part can still hold the draft.
  Mark read checks the words for a question under the List write lock. That check uses only the fast rules.
  A quote that differs from the draft keeps the draft on hold.
  A quote can join lines from several parts with `; ` or a line break. Each piece must be in the draft.
  If the model is unavailable, `ask` records the reason.
  The record keeps the parts in `parts` and their full text in `question`.
  The Review page shows question parts as sections: the items as a numbered list, links as links, and each choice as a radio item that fills the answer box.
  `--ask` is required and holds one line; `--text` defaults to it. There is no `--question` option.
  A question with `--choice` needs at least two of them and a `--recommend`; otherwise `ask` refuses before the review.
  A question stored as one text before the parts form keeps its `question` text, and the page still shows it.
  A showrunner `questions` write keeps the stored parts of an item that it lists again.
  The unit must belong to the production in staff.
  The writer stores the asker's fixed staff id in `asked_by`.
  A held review refuses before any write.
  `QuestionRecord(path, owner, asker, item, status)` stores the canonical question.
  `question_folder` uses the owner row's document to resolve its Proposals folder.
  Without that field, it uses `<SHOWRUNNER_STATE_DIR>/<showrunner staff id>/questions`.
  A producer runs `update_registration.py ask --ask "<question>" --context "<why now>"` without `--production` or `--unit`.
  `ProducerQuestions` retains its staff owner and user time zone without a production document.
  Its records use `<SHOWRUNNER_STATE_DIR>/<producer staff id>/questions` and pass the same question review.
  Its status count, `/next question`, and Review page filter read those records.
  Answers, Send feedback and Ask question use the existing retry, alert and recovery paths.
  Send feedback closes the question; Ask question waits for the owner's answer.
  The owner runs `change_page.py answer-question --item <Review key> --question <id> --text "<answer>"` to return it to For you.
  The request message supplies the question ID.
  The canonical question log keeps the user's words after the 48-hour replay archive expires.
  A missing showrunner owner gives `QuestionOwnerUnavailable`.
  A unit rename rewrites no question record.
  `questions-table` lists the open questions for `/showrunner:questions`.
  `migrate-questions` converts legacy outstanding questions once; a repeated conversion changes nothing.
  Wrapping a production closes its questions before state cleanup.
- `answer --item <words>` removes one matching item from this production or a production below it.
  The item's text must equal or contain `<words>`.
  More or fewer than one match exits 2.
  It prints `relay: to <unit>`, `relay: to the showrunner of <showrunner name>, for <unit>`, or `relay: none; …`.
  It then prints `answer: ok — <showrunner name>: <text>`.
- `reply --item <text> --text <reply>` answers a native followup without a tracked Review exchange.
  An open Review exchange requires the shared answer command and its question ID from the request message.
  A question with a follow-up that waits for its reply is not due: `open` lists it as `waiting for the asker's reply since <time>`, and `/next` and the page leave it out.
  `reply` finds the one question with exactly that text and a waiting follow-up, in this production or a production below it.
  It keeps the follow-up and the reply in `followups`, and the question is due again with both shown.
  If the reviewer is unavailable, the reply record keeps the reason in `review_unavailable`.
  The Python `followup` API requires `waiting_why`; the Review action uses the user's question text automatically.
  It prints `reply: ok — <showrunner name>: <text>: back on the open-questions list with the reply`.
- `withdraw --item <text>` removes one open item with exactly that text from this production or a production below it.
  Use `update_registration.py withdraw --item <text>` when the cause of a filed item is gone.
  It writes a `withdrawn` time to the history and writes no answered record.
  It sends no relay line.
  It prints `withdraw: ok — <showrunner name>: <text>`.
- **Filed items stay.** Registration retains an omitted item that has `asked_by`.
  Only `answer` or `withdraw` removes that filed item.
  The item lock uses the showrunner's fixed staff id beside `OUTSTANDING`.
  Each operation reads one staff snapshot and resolves current names from fixed ids.
- `--state` selects `showrunner_state.json` in the production session state directory.
  It accepts unit judgments, held merges, and `open_for_user` items.
  Reminder items contain one line.
  Question objects can contain text, a due time, and the full question.
  Unknown keys or wrong types refuse before writes.
  New questions require review.
  The showrunner carries the reviewed text in its reply.
  The [question review design](message-clarity.md#question-review-in-showrunner-replies) defines the review.

### Production status

`/showrunner:units` shows production status.
The report renderer, report schedule, child report rows, and report interval command are retired.
`unit_status.py` owns the shared unit-status parser.
`update_registration.py` owns question types, reading, and due filtering.
Registration retains a stopped timer for discovery and session ownership.

Timer folders and targets retain the showrunner's fixed staff ID.
Discovery uses the staff row's current session and current name.
Registry names do not affect registration or discovery.
Scheduled timer configurations store no sender name.
`delivery --owner <staff id>` derives the sender and prompt from one current staff snapshot.
The [notifier contract](session-notifier.md#delivery) defines framing and delivery failure behavior.
The herdr session list classifies showrunner panes through native session identity and the owning staff ID.
Quota notices retain staff IDs for named recipients.
Current staff names resolve at notice creation; former names do not resolve.
Explicit `session:` and `uds:` recipients retain their native addresses.
Worker completion notices resolve the director's staff ID after the worker lock releases.
Consultation waits use the native process and the last transcript prompt's reply address.
Consultations need no staff row.
Unrelated panes with another agent kind do not stop the hook.
Pane labels do not identify a consultation.

- **User zone.** `scripts.lib.user_zone` supplies `user_zone`, `user_zone_name`, and `zone_label`.
  `config/user_zone.conf` supplies the configured zone.
  `USER_ZONE` overrides that value, and `CONF_DIR` selects a test folder.
  Production documents do not select a zone.
  Scripts use package imports; shell displays call the helper through `scripts/lib/py`.
  A stored time retains its original zone when that zone identifies the recorded instant.
  Tests select a private zone when their expected output requires it.
- **`/zone`:** `commands/zone.md` runs `scripts/lib/zone.py`.
  Bare, it prints the configured zone, label, UTC offset, and current time.
  `set NAME` resolves an IANA name, city, or current seasonal label.
  Ambiguous or unknown names exit 2 with the candidate offsets.
  It runs on natedev through `live_settings`, the path `/tune` uses.
  It writes `zone=` live on natedev and on the Mac at once, while preserving comments.
  The broadcast then reaches both machines. The commit of only that row, the push and the Mac pull follow.
  A failed publication keeps the zone live and exits 2; the notes timer publishes it later.
  A failed Mac write queues its notice in `<XDG_STATE_HOME>/zone/mac.json` and broadcasts locally.
  Pending pulls retain each Mac path and source.
  A bare call drains the queue before it returns.
  Promotion runs `zone.py drain --pulled <path>` after a successful pull.
  The drain skips only that path and pulls every other pending target before sending the notice.
  Clearing one target preserves other targets and an undelivered notice.
  A legacy queue without `pulls` represents one default `~/.claude` pull.
  `ZONE_SSH`, `ZONE_BROADCAST`, and `ZONE_STATE` select private test dependencies.
  A repeated request commits an uncommitted zone even when its stored value already matches.
- **Status line assignment.** `scripts/statusline/statusline.jq` finds the staff row of the native session ID in `staff.json` at each draw. See `docs/as-built/statusline.md`.
  The row supplies the current name, kind, and parent name.
  A showrunner displays `<name> showrunner`; a worker displays `worker`.
  A producer displays `<name> the producer`.
  A unit displays `<name> unit`, with `for <parent>` when the parent exists.
  Its first line displays `<assignment> | <folder> | <branch>` when the branch is available.
  Branch lookup starts at `workspace.current_dir`, else `cwd`, else the process folder from `--arg pwd`.
  It resolves symbolic links in that folder before the parent search.
  It searches parent folders for the first `.git` entry and reads `HEAD` without a `git` process.
  A `.git` folder contains `HEAD`.
  A `.git` file supplies an absolute `gitdir` path or a path relative to its containing folder.
  A `ref: refs/heads/<name>` value supplies the branch name.
  A detached `HEAD` displays `detached <first 7 characters>`.
  A missing repository, an unreadable file, or a folder resolution failure omits the branch field.
  `statusline.sh` reads the branch itself at each draw, so a branch change shows at once.
  Other roles keep their first line unchanged.
  Missing or damaged staff data displays `unassigned`.
  Copied `STAFF_ID`, timer targets, folders, and names do not select a row.
  Quota and notifier refresh paths keep their own behavior.

- **Codex status line.** `scripts/statusline/codex_footer.py` serves the footer through an MCP resource.
  Set `features.tui_extensions_statusline` and select `local-statusline` and `statusline` in `tui.status_line_provider`.
  The provider uses the displayed thread ID, folder, model, effort, context use, and quota from Codex.
  It gets the account label from the local Codex home and account notes.
  The provider holds only the standard library (List 2924).
  It starts `statusline.sh` with `os.posix_spawnp` and reads it with `select`, because the `subprocess` module costs about 0.5 MB.
  `statusline.sh` takes the account label from the shared rows. The Claude footer uses only the age and the comparison time of those rows.
  The provider reuses its last footer for 5 seconds when the inputs and the minute are the same.
  `codex.render_timeout` in `config/statusline.conf` sets the render time limit to 30 seconds.
  A read that waits for new shared rows can take over five seconds under load.
  One background thread runs the renders, so a slow render never holds a reply (L5670).
  A read waits `codex.reply_wait_ms` for a new footer, then gives the last good footer of its thread and folder.
  The first read of a thread and folder waits `codex.first_wait_ms`, then shows "Status line unavailable".
  A failed render keeps the last good footer. The next render starts after `codex.retry_delay` seconds.
  A footer older than one minute ends its first row with a gray age, such as "| 3 min old" (L5670).
  The next read after a render shows its footer.
  `STATUSLINE_CODEX_HOME` names the Codex home. The shared rows carry the account label of each Codex home in `codex_accounts`.
  On natedev, `mcp_servers.local-statusline` looks for the provider in `~/.claude` first and uses the rollout worktree if necessary.
  The registration uses `/run/current-system/sw/bin/python3 -I -B -S` to skip startup hooks and bytecode writes.
  The launcher puts the selected checkout first on `sys.path` and uses its module as the entry point.
  It passes `-c 'import runpy, sys; sys.path.insert(0, sys.argv[1]); runpy.run_module("scripts.statusline.codex_footer", run_name="__main__", alter_sys=True)'` and the selected checkout path.
  Codex reads `.codex/config.toml` in the launch folder as project settings, and refuses this server if a field comes from a project.
  In the home folder, `~/.codex/config.toml` is such a project file for `codex1` and `codex2` (List 6054).
  `accounts.py exec` then passes the full server table of the selected Codex home as one `-c mcp_servers.local-statusline=...` option.
  `scripts/agents/codex_status_line.py` adds the option only if the launch folder holds another Codex home that defines the server.
  Other starts get no option, because the read-only proof of a worker pane accepts no extra setting.
  Merge the provider to main, then check the footer in a fresh Codex session.
  After the check passes, remove the worktree fallback from `~/.codex/config.toml` and `~/.chatgpt-app/codex/config.toml`.
  Codex draws its own shortcut hints and limits the space for status rows.
  Codex 0.174.0 shows one status row in inline mode when the shortcut hints are visible.
  Fullscreen mode can show three status rows with the shortcut hints.

- **Review row.** The status line `Review:` row shows only the session's adhoc review items (List 1096, nate 2026-12-01).
  It shows no production counts in any role, and the status line does not run `counts_row.py`.

- **Configured zones.** The status line reads `USER_ZONE`, else `zone=` from `user_zone.conf` in `CONF_DIR` or the repository config folder.
  `send_later.py --at` reads the user's zone and sends UTC to systemd.
  `verify.sh` uses the user's zone for recorded results.
- **Display times.** User displays use `scripts.lib.user_zone`.
  Stored instants keep their offsets.
  Tests select a private zone when their assertions need one.

### CI points in `ci_points.py`

`ci_points.py due | ci start [--cancel-prior] | ci collect | notice clear <gate> | notice lift <gate> --log <path>`

Each command requires `--production`. The `due` and `ci` commands require `--state-dir` and accept `--no-ci`.

The 2026-11-24 change removed the review watch and its push.

- `due` counts distinct recorded unit checkpoints that reached the merge branch. Five checkpoints after the last CI point produce `CiDue`. A collected point saves the count and tip in `ci_points.json`. Shrink commits and child hand-offs have no unit checkpoint record.
- `ci start`: validates the merge-branch tip with `validate_and_push.sh`, publishes it with `push_direct.sh --publish-only`, follows the CI run with `push_direct.sh --follow-published`, and writes `ci_run.json` (`repo`, `run_id`, `tip`), the only handoff to `collect`. The run's repository and head commit must match the push remote and the published commit.
  - Trigger: before validation it reads every workflow file at the tip and keeps the ones that run the `Test Suite` job. It reads all workflow registrations of the push repository (`gh api …/actions/workflows`).
    1. Exactly one such workflow has a push trigger that covers the merge branch (no `paths` or `paths-ignore` filter), and its registration is active or absent: CI starts on push.
    2. None covers the branch, and exactly one has `workflow_dispatch` and an active registration: `ci start` dispatches it after the push.
    3. Otherwise it refuses before validation with one line: no trigger, a disabled registration, or several candidates.
  - Validation reuse: `ci_validation.json` holds `input_tip` and `validated_commit`. A rerun whose tip equals either one skips validation.
  - Dispatch: under the merge lock, `push_direct.sh --dispatch-published` checks that origin's branch tip is the published commit. It lists `workflow_dispatch` runs of the workflow on that branch and commit (`--repo`, at most 100). It follows the newest unfinished run, reuses the newest completed run when it succeeded, and otherwise dispatches once. The follow step polls outside the lock with the same selection and never dispatches. A run list that lags can let a later retry start a second run on the same commit.
  - A failed run still runs the `--cancel-prior` step before `ci start` exits with the failure.
  - An `ssh.github.com` (SSH over 443) remote uses `github.com` for GitHub API calls and run links.
- `ci collect`: takes the tip and its code-merge count before `gh run watch --exit-status`, then `gh run view --json headSha,status,conclusion,jobs`. It passes only when `headSha` equals the validated tip and the current tip, the run is `completed` and concluded `success`, job `Test Suite` succeeded, and every other job succeeded or was skipped. Then it records `{count, tip}` and prints `--ci-green <tip>` as the last line, which `promote-main` and `wrap` take as is. Anything else is `ci collect: failed — rerun <check> on <tip>: …`, with no flag; a missing or empty `headSha` is never a pass.
- `notice clear <gate>` requires the code merge.
  It drafts `send <waiting unit>: <gate> clear — <unit> phase <N> is on <merge branch> as <merge hash>. Merge <merge branch> and continue.`
  `notice lift <gate> --log <path>` drafts `send <waiting unit>: <gate> lifted — your tests pass without <unit> phase <N> (<log>). Continue.`
  Each gate row has the form `| <id> | <waiting unit> phase <N> | <unit> phase <N> | … |`.
- Tests can use `CI_POINTS_VALIDATE_SCRIPT` to select the validation script.

### Unit configuration formatting

`unit_config.py` owns the unit's `.unit.toml` and its parked configuration.
`UnitConfig` carries the plan, port, responsibilities, retirement state, and formatting choice.
Formatting is `RepositoryTaploConfig(text)` or `DefaultTaploConfig`.
It does not change configuration equality.

The writer reads `.taplo.toml`, then `taplo.toml`, from the repository when present.
It formats through `taplo fmt --no-auto-config` with an explicit input path and the selected configuration.
It validates the decoded values before publication.
It never publishes an unformatted fallback after a formatter failure.
`Published` and `AlreadyCurrent` distinguish changed bytes from matching bytes.
Matching values in differently formatted text still produce `Published`.

A parked configuration saves the repository formatting text as `taplo_config`.
A later write uses the present worktree's formatting when available, then the saved formatting, then the caller's formatting.
`repair_port` compares the recorded old port under the writer lock before it publishes the settled port.
A different concurrent port produces a conflict instead of an overwrite.

### Unit lookup: `unit_lookup.py`

Staff holds each member's current name and native session ID.
The lookup resolves live process evidence through that native ID.
The [staff identity contract](staff-accessors.md#staff-identity-and-backends) defines the stored facts.
Saved progress state uses the fixed staff reference instead of a copied session name.

- **Readers.** `live_units.py <showrunner>` joins the production's staff units with their current sessions. It prints the unit, its pane, `live|stopped|unknown|gone` and its session name, separated by tabs. `unit_status.sh`, `broadcast.py`, `stall_watch.py`, `waiting.py` and `production_lifecycle.py` take a unit's pane or name from the lookup at the moment of use. Saved state (judgments, status blocks, decisions seen, stall stretches) is keyed by unit id.

  `unit_status.sh` recognizes peers by their staff name, fixed staff id, and current session id.
  A replaced session therefore keeps its peer-wait classification.
  Registry display names do not select these peers.

`agents cast` selects a live Claude or Codex session by tab title or native ID. An ID requires a unit name.
`agents promote UNIT [NEW_NAME]` and `agents demote SHOWRUNNER` read the parent from staff.
Promotion records the parent name in the child launch receipt, including when a terminal starts the command.
A retry uses the original unit name for the promotion journal and the new showrunner name for the staff row.
Demotion saves the source row before it detaches the child. The saved parent identifies the journal during detachment.
After conversion, the unit row identifies the parent. A retry continues at the first incomplete step.

- **Unit phases (`unit_phases.py [--production <showrunner name>]`, `/showrunner:units`, user 2026-10-28).**
  The phase board prints the count line, the status table, then one Markdown block per production staff unit.
  It includes paused units, stopped units, and units without a session.
  The style table keeps one row per unit.
  Without `--production`, `showrunners.own_name()` selects the production.
  `read_production(name)` reads its staff document; a missing owner or document exits 1.
  Unit names come from staff.
  Native Markdown wrapping preserves complete text within each unit block.
  Print the output without code fences or HTML line breaks.
  The style table uses `display_cells.fitted(headers, rows, *, cuttable, columns, cut_order)` before escaping cells.
  `cuttable` contains original column indexes, so equal header text does not change the selected columns.
  `cut_order` uses `CutOrder.LISTED` by default and accepts `CutOrder.WIDEST_FIRST`.
  The helper omits columns whose cells are all `—`; a table without rows keeps its columns.
  The style caller reads `units_table_columns` from `config/production.conf` at use; the default is 170.
  The helper measures display columns with `terminal_cells.terminal_width` and allows four columns for the terminal margin.
  Row width is `1 + sum(width + 3)`, with each width at least three columns.
  The helper cuts text until the rows fit or each cuttable column reaches its header width.
  `LISTED` cuts columns in the listed order.
  `WIDEST_FIRST` cuts the widest cuttable column by one character per step and uses the listed order for equal widths.
  A cut adds `…` and never splits a wide character.
  Fixed columns and minimum text widths can exceed a smaller configured width.
  The command never reads pane contents.
  - **One read per command:** `unit_phases.main` takes one `staff.snapshot()` and opens `plan_history.history_snapshot(snapshot)` inside `herdr.observation_snapshot()`.
    Inside that scope, `plan_history.staff_record()`, `run_starts()` and `read_run_events(path)` return the shared staff record, run headers and run events.
    Each run file is read once per command.
    The live-unit reader thread runs `live_units.read_units(name, record=snapshot, ...)` through `copy_context().run`, so it uses the same snapshot.
    A thread started without `copy_context()` does not see the snapshot and reads everything again.
    Render time depends on the live source reads and machine load.
  - **Status and anomalies:** The phase board uses census evidence and staff hold fields; the style table keeps the shared status classifier.
    `live_units.read_units(name)` returns `UnitListing(units, anomalies)`.
    `units_of(name)` uses that reader and prints its anomalies on stderr.
    `units_in(name, every)` joins supplied observations and adds each unit's staff status.
    `session_staff.anomalies` collects diagnostics and preserves other callers' stderr output.
    The command prints read failures below the table on stdout when they make the table wrong or incomplete.
    Staff name conflicts also produce lines. Each process has at most one line.
    Detached run checks share one process snapshot when needed.
    A process with an identity but no staff row produces no line and cannot use a unit's pane placement.
    A process without an identity reports an unreadable thread when its pane holds staff.
    One staff candidate retains its pane placement with unknown status.
    `CodexProcessThreads.thread` reads resume arguments, the native pane session, and the thread environment in that order.
    A child Codex inherits its parent's `CODEX_THREAD_ID`, so the environment value never comes before the other two.
    It then reads the terminal title with daemon names.
    These pane sources require this process to be the sole foreground process.
    A client that shares the foreground with another process has no thread. It prints one line and refuses nothing.
    The worker scanner uses this reader before it joins the current thread to its staff row.
    A missing pane launch record does not make a resolved staff worker unknown.
    `scripts/message/list_keeper_identity.py` supplies the native ID on the List producer's staff row (`staff.list_keeper_id()`).
    `CodexProcessThreads` reads it one time for each report. A process with that ID produces no anomaly.
    `unit_phases.send_anomalies` sends all lines once to the holder of the duty in `unit_anomalies_to`.
    The same text to the same recipient sends once inside `units_anomaly_repeat_minutes`.
    A failed send adds one anomaly line and preserves the table and exit code.
  - **Pause and exit:** `agents pause <unit> --why "<why>"` records `paused: {since, by, why}` and stops the workers.
    The director finishes its current turn and holds at the prompt.
    `agents exit <unit> --why "<why>"` records `exited: {since, by, why}` and stops the director and workers.
    Both commands retain the staff rows and tabs.
    Add `--finish-step` to wait for the workers' current tasks before stopping them.
    `agents pause --production <showrunner name> [--except <unit>...] --why "<why>"` uses the production membership reader.
    `agents resume <unit>` removes a pause and sends one continuation. Failed delivery restores the pause and returns failure.
    For an exited unit, resume starts its retained conversation on the role account. Success removes the exit record.
    `agents resume --production <showrunner name>` resumes the production's units.
    `since` uses the user zone. `by` uses the caller's staff name.
    Staff row copies retain the hold fields.
  - **Phase productions:** The count line, status table, Progress bar, legend, and ETA cells retain their existing behavior.
    The top table names its session column `Director`; its census status values remain unchanged.
    `table()` creates one unit block from the same cached plan and run records that supply the bar.
    `UnitTaskFacts` retains the plan source, plan phases, and scoped run attempts.
    `PlanSource` distinguishes absent, unavailable, readable empty, and readable populated plans.
    A failed fallback plan read retains its unavailable state.
    Without a fallback plan, the configured source remains unchanged.
    `TaskAttempt` retains the phase ID, plan scope, title, instance, outcome, and recorded stop reason.
    The reader does not convert a stopped attempt into an unstarted task.
  - **Unit rows:** Each title precedes a blank line and an `Item | Work | State` table.
    `display_cells.wrapped(..., keep=(0, 1, 2))` preserves each cell before `display_cells.escaped` escapes it.
    Rows follow this order: Now, Also, Next, Later, Stopped.
    Now names the current task and its recorded worker, director action, resource wait, or merge state.
    The open phase takes priority over merge tasks for Now.
    Each current task has one row with no equal states; `state_sentence` joins its actors' states with semicolons.
    No task row has an empty Work cell; a cell longer than the line limit continues on the next row.
    A busy session does not prove that the director works on a phase.
    The board shows census shell commands when the conversation, machine, PID, and process start match the checked director.
    It compares the start from the owner proof in the format from `scripts/lib/process_start.py`.
    A matching empty shell list confirms no shell work when the checked director reports no shell activity.
    When the checked director reports shell activity, an empty list leaves shell work unverified.
    If no row matches the checked director, a census row for the conversation leaves shell work unverified.
    This includes empty shell lists and older rows with no process identity.
    A shell name that contains only whitespace appears as `Unnamed background command`.
    A missing machine field gives `CensusMachineUnreported` on a legacy row.
    A reported process identity requires a PID, a process start, and a nonempty machine name.
    An unreadable census leaves shell work unverified for a checked live owner, including a paused unit.
    If the census cannot reach the local machine, the board cannot verify shell work for its units.
    A remote machine timeout leaves the local census evidence usable.
    Unverified shell work prevents an idle result.
    With readable sources and no current task, open phase, pending merge, hold, or next work, the unit is idle.
    The director's busy status does not change this result.
    Its only current row is `Now | Nothing to do | The plan is complete and the queue is empty` for a complete readable plan.
    Otherwise, its only current row is `Now | Nothing to do | No plan or queued work`.
    The block has no Next row.
    Only events from an open phase can supply a finished-step fallback.
    Unreadable sources never produce `Nothing to do`.
    A missing plan file in an existing local worktree is an absent plan.
    A missing plan file keeps its unavailable state when the worktree is missing or remote.
    Other plan read errors keep the plan unavailable.
    An unexplained task names the missing step and the latest matching finished step with its time, when recorded.
    Also names each additional current task.
    The first queue entry supplies Next; otherwise, the first unfinished plan phase supplies Next.
    Every remaining queue entry and plan phase has its own Later row and dependency state.
    Queue text uses the description after its first colon as the title and the prefix as the ID.
    `queue_title` removes balanced notes, including nested notes, and clauses after the first semicolon, with or without a colon.
    If cleanup leaves no title, the board uses the entry text with single spaces.
    `capitalized` gives a capital only to a plain lowercase first word; file names and IDs stay as written.
    A matching finished activity produces a queue conflict instead of an unstarted claim.
    Missing next work uses `Not recorded` and `The director has not chosen the next task`.
    Only a readable plan with every phase done permits `Nothing queued; the plan is complete`.
  - **Stopped history:** `past_tasks` retains one row per unresolved stopped task in the selected run.
    A stopped attempt shows a Stopped row until a later completed attempt has the same plan scope and phase ID.
    Then the board shows no row for that stopped attempt.
    The board does not infer replacements from equal titles.
    A newer unfinished attempt remains current after an earlier completion.
    Unresolved attempts say `Stopped; reason not recorded` when the stop event supplies no reason.
  - **Merge and wait facts:** Each merge phase has its title in Work.
    State names the live merge rank, the production that merges it, or the short failure cause.
    An open sent phase with a successful final merge state has no merge row and contributes no pending merge.
    A checkpoint on main has no merge row even when its phase remains open.
    `SentCommit` retains the checkpoint's `timestamp_epoch`, or `CheckpointTimeUnrecorded` when the event has no time.
    A checkpoint outside the line uses `Checkpoint <9 hash characters> at <time>; not in <production>'s merge line`.
    Without a production name, the text ends with `not in the merge line`.
    Each local checkpoint file with a report time supplies one row for its unit and phase.
    The row shows the checkpoint hash, checkpoint time, and report time.
    The board reads the files without changing them.
    A finished phase counts as merged through checkpoint ancestry, a successful result for its unit and phase, or a matching merge subject.
    A finished phase also counts as merged when main has a non-merge commit with the same author time and subject as its checkpoint.
    The board reads main's non-merge commits once per render and caches each unresolved checkpoint's identity check.
    The Git checkout that contains the staff document supplies the repository for main and carried-commit checks.
    A named phase dependency uses its owning production's checkout.
    The board caches repository evidence and shares copied-checkpoint decisions with dependencies.
    Exact successful results and matching merge subjects resolve open checkpoints before additional Git checks.
    An unreadable checkpoint stays unmerged.
    A successful result for the exact checkpoint hash counts, with or without a valid result time.
    Other evidence needs a result time or merge commit time at or after the latest checkpoint time, when recorded.
    Without a checkpoint time, the merge subject must name a prefix of the checkpoint hash, in any letter case.
    The board ignores an invalid result time.
    `waits_on.merged_phase_subject` requires the subject prefix `Merge <unit> phase <phase> (<hash>)`.
    `waits_on.landed_phases` reads these subjects once per render.
    Merged phases omit their checkpoint rows and older failed results.
    Their rows use normal merge states when the checkpoints are in the merge line or currently merge.
    `completed_unit_phases` supplies these checkpoints without a unit wait and excludes activity records after phase completion.
    Carried work uses `merges with <owner> <name>`; queue work uses the production from its merge-line label.
    Without a recorded owner, carried work uses `merges with <name>`.
    A second phase in the same merge names the first phase by ID (`Merges with phase 40`).
    A phase's shrink and repair items have no separate rows.
    The phase's live state takes priority over older failures from those items.
    Merge grouping and bucket evidence retain the existing shared merge view.
    Resource waits preserve the resource and holder; unit waits preserve the actor, condition, and target.
    A resource wait held by the same unit counts as working.
    A resource wait held by another unit, or without a recorded holder, counts as waiting on other work.
    Phase ETA text retains its first-task placement and the production time zone.
    Dependencies use local `origin/main` without a fetch.
    Queue and plan dependencies use `After <dep>; <short state>`.
    Queued dependencies show their line position and carrier, when present, without text from earlier failed attempts.
    Queue and plan dependencies share `wait_state` and `dependency_state_text`, including main checks and recorded holds.
    Plan references to this unit lose their unit prefix before the completed-phase filter.
    A queue dependency on main uses `Ready`; a plan dependency on main has no wait.
    A dependency outside the merge line says `not in the merge line`.
    A local dependency uses its ID, with `phase` before a numeric ID.
    An external dependency uses `<unit> phase <id>` without its title.
    A bare commit dependency uses `After commit <first 9 hash characters>; <short state>`.
    A missing commit, or a commit or branch not on main, uses `not on main yet`; other missing dependencies retain `dependency not found locally`.
    A git ref that is not hexadecimal, with or without `/`, uses `After branch <name>; <short state>`.
    A recorded phase ID keeps its phase form, even when it contains only hexadecimal characters.
    Recorded unit waits and plan `waits_for` conditions retain their text.
    With no current task, the first blocked pending task supplies Now with its own Work and State.
    Next and Later contain only the remaining tasks, so they do not repeat that wait.
    The board adds no reads for historical outcomes, titles, or finished queue activities.
  - **Style productions:** `Kind: style` selects `style_units.table` for all staff units.
    Other productions use it for units named in their `Style units` table.
    `style_config.has_style_units` detects that table; `style_config.read_config` reads its assignments.
    It prints `| Unit | Status | Ticket | Step | ETA | Findings built | Last 24 h | Findings left |`.
    Ticket shows `#<number without unit prefix> · <rule stem> · <crate> · <ticket work>`.
    An empty rule uses the first rules-list stem plus `+<extra count>`.
    `ticket_work` gives `<n> findings` for a proposal ticket, `<n> sites` for a listed ticket and `<n> files` for read or structure.
    A count of 1 uses the singular.
    The table shows the oldest assigned or checkpointed ticket.
    Otherwise, it shows `idle (<HH:MM>)` with the last refill time, else `idle`.
    `NoTicket` represents a unit with no such ticket.
    The table cuts Step before Ticket to fit the width.
  - **Style step:** `format_step(step, ticket, idle)` says in words what the unit does now. It takes `open_step` on the newest run. When the step's activity text is not empty and is not a generic word, the cell shows that text, for example `building 5 frontend-boundaries moves`. Otherwise it maps the label: `impl` → `writing <ticket work>`, `fix` → `fixing review findings`, `review` → `reviewing`, `test` → `testing`, `checkpoint sent` → `waiting for the showrunner to merge`. Another label shows as it is; an empty label shows `—`. With no open step, an assigned ticket shows `starting <ticket work>`, a checkpointed ticket shows `waiting for the showrunner to merge`, and a unit with no ticket shows `idle — <last refill outcome>` or `idle`. Step includes the refill outcome and any sync wait reason, subject to the table width. The cell never shows a bare `impl` or `checkpoint sent`. ETA (`eta_cell`) is `current.eta.time` as `HH:MM`, else `—`.
  - **Style counts:** The production's `Style units` table assigns families to each unit.
    `style_units.table` sums `FamilyCounts` across those families for each unit row.
    Findings built counts all built findings; Last 24 h counts findings first built in the last 24 hours.
    These columns and Findings left align right; text columns align left.
    The recent count uses `built_at`, which the Rust operation `unit_report` returns (`style-showrunner.md`).
    Findings left (`left_cell(approved, filed, split, now)`) counts filed findings with approved decisions.
    `FamilyCounts.filed` counts every filed finding in one family.
    Equal counts show `<approved>`; unequal counts show `<approved> approved of <filed> filed`.
    A recorded split appends `: ready <a> · changed <b> · structure <c> · other <d> (<age>)`.
    Age counts whole minutes below 60 (`<n> min`), whole hours below 24 (`<n> h`), then whole days (`<n> d`), since `split_at`.
    A split row with no refill outcome leaves an idle unit as `idle`.
    The reader reads each distinct proposal file once.
    `proposal_issue.decision_answer` determines approval; the pinned rule blob determines the finding's family.
    A built finding with no decision file uses its build ticket's family.
    The total line is:
    `All families: <built> findings built · <approved> approved findings left[ of <filed> filed] · <r> built in the last 24 h · ETA at that rate <YYYY-MM-DD>`.
    `of <filed> filed` appears only when the counts differ.
    `<filed>` sums `LedgerSnapshot.total_filed` across distinct ledgers, including findings with no resolvable family.
    The date is now plus `approved / r` days.
    Zero recent builds gives `no ETA: nothing built in 24 h`.
    Numbers use thousands commas; times and the date use the production zone.
    A ledger that cannot be read gives `unavailable` in Ticket and the three finding cells.
    SQLite errors and reader errors stop the read of that ledger only. The other rows keep their data.
    Step then shows the open step from the run records, or `unavailable`.
    The total line is `All families: unavailable`. An anomaly line gives the cause of a failed ledger read.
  - **Style reads and tests:** `unit_phases.main` passes each unit's staff worktree to `style_ledger.ledger_location`. A missing plan folder does not affect this lookup. A unit has no ledger path when its worktree is absent, is on another machine or cannot be resolved. Its row shows no ticket and zero counts, and the total line does not change. It passes the explicit unit-to-database map to the renderer even when phase records are unavailable. One read-only SQLite connection serves each distinct database; a missing database file gives an idle row with zero counts. No ledger lock or migration runs. The command overlaps independent reads. `display_cells.py` owns the shared step and escaping helpers used by both tables. `style_units.table` requires the keyword argument `ledger_paths` (unit id to database path); it never reads ledger paths from phase records. It also accepts `now`, `zone`, and `decision_folder` for fixed test inputs. Relative proposal paths use that folder; absolute paths stay absolute.

- **Open proposals table (`proposals_table.py [--production <showrunner name>]`, `/showrunner:proposals`, user 2026-10-12).** The command prints a table of open proposals with the columns Proposed by, Proposal, Date, and State.
  It resolves the production document through staff and reads these three sources.
  - **Issues** (2026-10-15, replacing the `proposals/index.md` table and the `docs/plans/proposal-*.md` scan): each `*.md` directly in the issues folder that the optional `- **Proposals:**` line names, of the production doc only (`proposals_folder.scope_docs`; the productions below list their own, user 2026-10-27), a file read once (`issues_folder`; a relative folder is taken from the showrunner checkout; without the line there are no issue rows). Subfolders hold research notes and are not read. `issues.py` reads the frontmatter between the leading `---` lines, a list inline (`[issue, proposal]`) or as `- item` lines, and strips quotes and a wiki link's brackets, keeping its alias over its target (`"[[2026-10-09]]"` reads `2026-10-09`). A row shows while `status` is `open` and `tags` holds `proposal`; rows sort by `date_created`. Proposed by is `proposed_by`, else `—`; the Proposal is the file's name; the Date is `date_created`.
  - **The plan backlog**: each line ending `proposed` or `deferred` of the ledger the `- **Improvement queue:**` line names (`proposals_folder.ledger`), for the doc only (user 2026-10-27); a production with no such line has no backlog rows. A file a line names is beside its ledger. The proposer is the `Proposed <date> by <who>` words of the file the line names, else `plan backlog`. Proposed lines join the issues waiting for review in `/next proposal` and the For-you proposals count; accepted and deferred lines do not count.
  - **Add-ons**: each top-level entry of `next_items_pending.md` in `<run root>/<run id>/` for each run root `unit_runs.run_roots()` reads at use (`/session/<name>/run`, `/tmp/claude/unit`, `/tmp/claude/delegate`), for every run of the unit's plan (`plan_history.plan_runs`), with the list's last change as its date. A plan that has moved to `docs/as-built` is also looked up under `docs/plans`, the path its runs recorded. An entry's text is its `Title:` line, else its bold lead, else the words after its action word, else the first sentence of its `Proposed`, `Need`, `Why needed` or `Why` line. An action word alone (`add`, `change`, `remove`) is never the text (user 2026-10-12, after two rows read `add`).

  **State** says what the user can do, never a bare `next` (user 2026-10-12: "next after what?"). An issue that `proposal_issue.proposal_progress` reads as `InProgress` (its approval is recorded, or it has no answer and its `stage` is `active`) reads `in progress by <unit>` (`in progress` with no `unit`); else `waiting for your review`, as does a backlog line marked proposed. The waiting rows (issues and proposed backlog lines) come first in `scripts/lib/urgency.py` order (level from `review_urgency`, value the score of the proposed stars, prerequisite the first `depends_on`), then the in-progress ones, oldest first. A deferred backlog line reads `deferred until you ask for it`. An add-on is the showrunner's to settle (user 2026-10-12, below), so it reads `the showrunner decides: build, save for later, or drop`: the unit sends its add-ons to the showrunner, which answers `current`, `next` or `drop` for each.

  Staff supplies the unit's worktree.
  `proposals_table.table` reads `title_width` and `state_width` through one `conf.read("proposals_table")`.
  The configured values are 110 and 140 characters.
  With no rows, it prints `no open proposals`.

- **Nightly list (`scripts/nightly_review/candidates.py`, user 2026-10-12).** Prints one Markdown table, `| Pick | Night | Area | Candidate | Gain per week | State |`, of every nightly-review candidate still open. The ledger (`nightly-review/ledger.md` under `XDG_STATE_HOME`, else `~/.local/state`) is the one record. A night's proposal and each of its Also found and Noted items is a line of its own, `- <night> <scope>[, also found|, noted]: <title> [gain/week: <gain>] [by: <staff id>] — <state>`, open while it ends `proposed` or `deferred`. `record()` writes the ` [by: <staff id>]` tag only when the caller is a unit director. Printing changes no file but the vault note below.
  The fast Console text check reads each new candidate's title, target, and gain.
  A failed draft leaves the ledger and note unchanged. A deferral also checks its reason before saving.
  Recording prints and flushes new entries before it publishes the complete ledger atomically. An interrupted print leaves them available on retry. A partial final candidate from an interrupted append is replaced on rerun; proposed, deferred, accepted, declined, done and relayed states count as recorded, including the dated outcomes written by `/next`.
  - **Order.** `rank` reads the tag: `N min` or `N h` is user-visible time, `N%` is a share of tokens, and a line with no tag or other words is unmeasured. Time comes before tokens, each largest first; unmeasured lines come last, in the ledger's order. `/next efficiency` takes its candidates and their order from this table.
  - **Pick.** Row one reads `recommended` only when its gain is measured; with nothing measured no row is marked.
  - **Settings.** `config/nightly_review.conf` holds the candidate list's tunables: the state folders, the table cell width and the note path. The nightly review that wrote proposals was removed (List 917, 2026-11-30); the ledger and this list stay. Each value is read when it is used. `XDG_STATE_HOME` and `NIGHTLY_REVIEW_NOTE` still override the state base and the note path.
  - **Vault note.** `write_note(body)` rewrites `~/rust/hanadocs/nightly improvement list.md` after the table prints and after every `record` that exits 0; `NIGHTLY_REVIEW_NOTE`, read at each write, replaces the path. The note is the line `Read <YYYY-MM-DD HH:MM> <zone label> from the nightly review's ledger on <short host>. The nightly review rewrites this note; edits made here are lost.`, a blank line, then the table as printed or `no open candidates`. The read time is in the user's zone, and the host is `socket.gethostname()` up to its first dot. The write is a dot-named temp file in the note's folder, mode `0o644`, then `os.replace`. The ledger stays the one record and the note is a copy: nothing is written when the note's folder is missing or this machine holds no `ledger.md`, so a machine without the ledger never replaces natedev's note. Every step after the path is chosen sits in one `OSError` handler, the two existence checks included, because `Path.is_dir` and `Path.is_file` can raise: a failure prints `candidates: cannot write <path>: <error>` to stderr and leaves stdout and the exit status as they were. The note sits at the vault root, outside the excluded `showrunners/` folder, so the vault's Git sees every rewrite. A test keeps `NIGHTLY_REVIEW_NOTE` on a temp path, because the default is the live vault.
  - **`record <report>`.** The watcher runs it on `Nightly proposal ready: <path>`; the night is the report's folder name. It appends the proposal (`# <title>`, `**Target:**`, `**Gain per week:**`) and each item under `**Also found:**` or `**Noted:**`: a `- ` or numbered line, whose bold lead is its title and whose closing tag is its gain. A paragraph closes the item list, so a list of what was denied that night is no candidate. A line whose start (`- <night> <area>: <title>`) the ledger already holds is not written again: a second run adds nothing, and a decided line keeps its outcome. A report with no title or target exits 1 and writes nothing.
  - **`outcome E<n> <state>`.** Writes one outcome on ledger line n, the `E<n>` id that the Review page and `/next efficiency` show; an `<owner>/` prefix is allowed. The states are `accepted --applied '<repo> <sha>'` (`accepted <date>, applied (<repo> <sha>)`), `declined`, `deferred`, `done` (`done <date>`) and `relayed` (`relayed <date>`). Only an open line takes an outcome; the same outcome again prints `unchanged`. `--ledger <path>` selects another production's ledger; only the nightly review's own ledger rewrites the vault note. No session edits the ledger by hand.
  - **Earlier lines.** Before 2026-10-12 a smaller item's outcome was written on its night's line as `; from Also found: <title> — <outcome>`. Those stay as written; every item still open then got a line of its own.

- **Queued messages.** `sessions.addressed` resolves a staff name through its fixed staff ID and `current_session`. Explicit `session:` and `uds:` addresses select native records. Registry names and former names do not select recipients. A named recipient uses `STATE/queue/staff_<staff id>.jsonl`. An explicit session address uses `session-<session id>.jsonl`. A session drains its native keys, its socket key, and its fixed staff key. Queue entries retain their stable owner across session changes. A delivered keyed message removes its queued copy. `send.py retire` removes the selected queued messages. The one-off `convert_queue_keys.py` program moves current staff-name queue files into their staff ID files. Its default mode only prints the moves.
  Unit names also accept the form from `copies.unit_owner`.
  The List producer uses its staff row. Without that row, `send.py` refuses its name as it refuses each name without a row.
  Postmaster replies use explicit session addresses.
  `postmaster`, `sdlc-merge-gate`, and `natedev` have staff rows.

- **Not moved.** Native session queues and natedev holds retain their session ID keys. Staff-name queues need the one-off conversion described above. Old stall-watch files remain under their original names. Each unit starts a new stretch.

### Waits, renames and alerts: `waiting.py`

Each subcommand takes `--production`.
`main` catches `checkpoint_gate.Stop` and reports a bad doc on one line.
A unit uses its Unit value or its current session name.
`units_from_doc` reads `unit_lookup.doc_units` and the lookup.
`search` and `agenda` skip retired units.
`agenda` uses the latest unfinished phase from each unit's progress history.
`named_unit` (`scratch-test`, `eta-request`) refuses a retired unit as `unknown unit <name>`.

### Status and stall watch

A checkpoint command writes the run history event first.
On natedev it then saves one local JSON file per unit ID, phase, and commit in the stall-watch state directory.
The command reads the unit ID and checkout path from local run data.
It writes one diagnostic on stderr if the file write fails.
A failed file write leaves the history event in place and the checkpoint command succeeds.
When an older event lacks a repository path, the recorder and seed check the saved worktrees for the commit.
They record the repository that contains the commit.
On natedev, `void-checkpoint` restores the latest valid event for the same unit, phase, and commit.
It excludes events at or before the latest phase drop.
It removes the file when no valid event remains.
If the earlier history is unreadable, it removes the voided file and prints a diagnostic.
Run the seed command after the history becomes readable to restore proven checkpoints.
`drop-phase` removes local checkpoint files for the phase that are no newer than the drop.

Showrunner registration can install stall-watch on natedev and the Mac.
Only natedev runs the checkpoint check, using its local files and merge line.
The checkpoint watcher is off on the Mac.
Mac checkpoint commands write the history event and skip the local checkpoint file.
Mac checkpoints get no stranded notice.
The natedev board can show Mac checkpoint history through its usual sources.
It shows no Mac report time from the checkpoint watcher.
The child process starts after pane alerts and RCA reminders.
It has a separate deadline that leaves time before the notifier watchdog.
It limits the time for each repository check and resumes after the last attempt on the next tick.
The watcher defers the notice while the unit director or a unit worker has a live detached `gate.py` or `verify.sh` run.
The watcher uses the saved finish time for each gate that ends.
If a dead gate has no saved finish time, the watcher uses the modification time of its log.
If the watcher cannot read the log time, it uses the modification time of the run record.
If the watcher cannot read either time, it skips that run's end time.
When the watcher detects the end of gate activity, it uses the later of the detection time and the latest gate end.
The stall timer starts at the later of the checkpoint time and the gate end time.
If the gate scan fails, the watcher prints a diagnostic and applies the stall timer with no live gate.
A checkpoint must exceed `stall_minutes` at two consecutive ticks before it needs a fetch.
The watcher follows the local move journal to resolve the repository path.
The watcher checks the merge line before it fetches.
It skips the checkpoint check if it cannot read the merge line.
It fetches `origin/main` once per repository for eligible checkpoints outside the merge line.
It removes a file when its commit is on `origin/main`.
A reported file can close when the local tracking ref shows its commit on `origin/main`.
A reported file does not cause a fetch.
Main ancestry proves closure without a queue ancestry check.

The watcher reads the merge line and active urgent claims before it fetches main.
For a direct land, the watcher reads the repository from the land process's open merge lock.
The watcher defers checkpoint notices and closures for that repository during the land.
If the watcher cannot identify the land repository, it prints a diagnostic and defers all checkpoint decisions for that tick.
The watcher checks exact hashes before it opens destination documents.
The destination identifies the repository for each merge row.
The watcher can check ancestry in the destination checkout when the checkpoint repository lacks a tip.
Each malformed row keeps its error and readable hashes.
The watcher tries each destination checkout lookup once per tick.
When a row has no verified repository scope, the tick sends no notices and closes no files.
An unreadable batch for a known repository defers its notices.
A failed file, Git, or queue read defers checks that need that evidence.
An unreadable checkpoint file does not stop checks for other files.

A checkpoint outside main and the merge line can get one notice.
The watcher groups checkpoints by their unit's current showrunner.
For a retired unit or a unit without a showrunner, it sends the notice to each showrunner that matches the repository.
If the watcher finds no match, it prints a diagnostic.
The board lists overdue local checkpoints without a unit showrunner when the merge line does not carry them.
It verifies the repository and commit before it shows a pending report.
It uses the local `origin/main` to hide pending reports for merged commits.
It uses the Send check timeout for Git reads.
It names the repository if a Git read times out.
It shows recorded report times without a fetch.
It sends one group per showrunner per tick.
The watcher rotates the first showrunner and bounds each attempt with the configured Send timeout.
The existing `director_batch_bytes` limit sets the message size.
When the full list exceeds the limit, the message names the first checkpoint and counts the rest.
If the limit cannot fit the full hash, the message uses a short hash or the checkpoint count.
The watcher saves the report time after Send confirms delivery or durable handoff for each owner with a route.
When the watcher saves the report time, it prints one diagnostic for the owners without a route.
After a timeout or an unconfirmed result, the next tick checks main and the merge line before retrying.
The Send key uses the sorted checkpoint file names.
For a shared checkpoint, the key also uses the recipient's staff ID.
A retry of the same group uses the same key and can recover durable acceptance.

Run the seed command on natedev to recover files from its local histories.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/stranded_checkpoints.py seed
```

The command reads local run histories to find repositories.
It uses local Git refs for each check and leaves all refs intact.
It skips a repository if it cannot resolve the local `origin/main` commit.
It uses the Send check timeout for Git commands.
The seed selects the newest checkpoint for each unit and phase.
It creates a missing file only if that commit is the checked-out branch head and is outside `origin/main`.
The seed checks the verified unit worktree and registered phase worktrees of active units on natedev.
It reads the histories again outside the checkpoint lock after it creates files.
It removes files it created for events that the history no longer permits.
It locks each file operation separately.
It preserves existing files and their report times.
It prints one count for checkpoints with missing or removed worktrees.
It prints the number of files it creates.
Read errors make the command exit with status 1.
The watcher closes the files when their commits reach main.

Add `--dry-run` to list the missing files without creating them.
Each row gives the unit ID, phase, full commit hash, and branch name in tab-separated fields.

The stall watch reads each live showrunner pane from the shared pane scan, including panes for wrapped productions.
It checks the screen for a permission prompt and uses the same notice delay and phone alert grace as for a unit.
For a child showrunner, it sends the prompt notice to the parent and assigns the RCA case to the parent production.
For a top-level showrunner, it skips the parent notice and opens the RCA case for its own production after the phone alert.
The phone alert names the blocked showrunner.
A prompt notice shows the waiting command up to its first secret value.
For a `REPL` or `Poll` call, the command comes from the screen. If the screen shows none, the notice shows the script description.
Showrunner RCA cases group by staff ID and commands.
New prompt alerts use a key that includes the staff ID and host name.
The watcher sends and retires an older prompt's alert under its saved key.
It can repeat the send under that key if it exits before it saves delivery confirmation.
`migrate-staff-ids` moves old files to staff ID paths and preserves their saved keys.
`rca.py fixed` retires each alert key that joined the case unless a newer saved prompt holds the key.
The watcher checks for a pending tool call when an idle or done pane no longer shows the prompt.
The watcher retires the key when the prompt clears or the scan confirms the pane is gone.
The watcher checks live producer, showrunner, unit, and worker panes for permission prompts.
It checks a live unit for permission prompts even when the unit has no unfinished run or its showrunner is unavailable.
After `prompt_alert_seconds` plus `prompt_grace_seconds`, the watcher checks the pane owner and reads the prompt again.
The watcher compares the visible dialog with the recent physical lines before pressing Escape.
It compares unwrapped text with unwrapped text when it checks for changes or verifies the Bash command.
The watcher leaves the pane alone if the owner or prompt is uncertain.
A password, passphrase, or token input field in or after the dialog prevents the watcher from pressing a key.
The watcher saves the skip reason and time. It writes the reason to stderr.
It logs each new decision on a prompt one time in `~/.local/state/notifier/stall-watch/fire.log`, which stays after the prompt ends.
The decisions are `Escape sent`, `not refused: <reason>`, `refused` and `no refusal notice: <result>`.
It logs no `not refused` line when it sees no prompt, or after it saves an Escape or a refusal.
A logged reason holds no command text. It names the last line of the prompt when the watcher cannot read that line.
It saves a screen excerpt only if the screen shows a verified permission dialog.
The watcher accepts wrapped choice text below its numbered choice.
It reads the last line of a prompt as key hints between `·` marks, such as `tab to amend · esc to cancel`.
One hint must cancel or confirm. The order, the capitals, the other hints, a cut hint and a wrapped line do not matter.
A border below that line is no text. In a Claude pane, the last line can be a border with the name of the session.
Other text below that line means that the pane shows no prompt.
The watcher records Escape against the dialog and tool call.
It sends the notice only after the dialog clears and the transcript proves refusal before execution.
Codex can expose an approval request ID in its event stream.
The watcher uses that ID when it appears in the transcript and uses the tool call ID otherwise.
With only a tool call ID, a changed dialog starts a new attempt.
The new dialog keeps its first-seen time while the watcher retires the previous alert.
The watcher recognizes the Codex 0.178.0 permission grant choices.
The watcher accepts structured declines for command execution and patch apply.
If a legacy Codex rollout omits the command completion event, the refusal notice remains unsent after Escape.
Ordinary Codex rollouts can omit approval events. Equal screens for the same tool call cannot identify separate approvals in that case.
The existing owner notices and phone alerts still apply to unit and showrunner prompts that the watcher cannot refuse.

A producer or worker question that the watcher cannot refuse causes one notice, with no phone alert and no RCA case.
A test producer or a test worker causes no such notice.
The watcher saves the time of the first failed refusal of the question as `refusal_failed_at`.
It sends the notice when a refusal still fails `prompt_alert_seconds` after that time.
A skipped refusal also counts as a failed refusal, because the question is still on the screen.
A question that stays on the screen after Escape also counts. The Escape removes the saved time, so the wait starts again.
The notice for a worker goes to its staff parent, which is its unit director or its showrunner.
The notice for a producer goes to the holder of the duty `missing-agent-questions`.
If that holder is the producer that waits, or if no one holds the duty, the notice goes to `owner.default` in `config/console.conf`.
If `owner.default` is also the producer that waits, there is no recipient.
If the watcher finds no recipient, it writes one line to stderr in each pass and continues the scan.
The notice gives the agent, the machine, the start time of the question and the skip reason.
It never quotes the last line of the prompt, because that line can hold command text.
The watcher tries a failed send again under the same key. The `told` mark stops repeats, also after a restart.
A new question gets its own notice.
The Permission prompt switch on the Alerts page also stops this notice.
A credential prompt that the watcher sees at the start of a pass causes no such notice.
A credential prompt that appears during the check before the key press counts as a failed refusal.
A top priority prompt and a delegate prompt cause no such notice.

Nate replaces the old top priority rule with these Bash rules in `permissions.ask` by hand.

```text
Bash(~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py top-priority --id *)
Bash(/home/natepiano/.claude/scripts/lib/py /home/natepiano/.claude/scripts/production/the_list.py top-priority --id *)
Bash(/Users/natepiano/.claude/scripts/lib/py /Users/natepiano/.claude/scripts/production/the_list.py top-priority --id *)
Bash(/Users/natemccoy/.claude/scripts/lib/py /Users/natemccoy/.claude/scripts/production/the_list.py top-priority --id *)
Bash(scripts/lib/py scripts/production/the_list.py top-priority --id *)
Bash(./scripts/lib/py scripts/production/the_list.py top-priority --id *)
```

The rules cover set and clear on natedev, the build Mac, and the MacBook Max.
The relative forms apply from the `~/.claude` directory.
Claude Code checks each command after a separator such as `&&` and strips leading assignments for ask rules.
The installed Claude Code 2.1.334 Bash matcher removes `env` and `/usr/bin/env` with or without a separate `-C` directory argument.
See https://code.claude.com/docs/en/permissions#compound-commands and the installed Bash matcher's `GL`, `_3`, and `_St` functions.
The watcher checks each outer simple command for a listed prefix, with the same assignment and `env` forms.
The rules leave the show command and the List page buttons available.
Claude Code's trailing wildcard can also ask for a malformed call that ends at `--id`.
The List CLI requires an item ID.
The prefixes do not cover `python3`, other launcher or script paths, or the Python API.
Claude Code can also ask for a nested command or for other wrapper forms.
The watcher treats those prompts as ordinary permission prompts when it cannot identify a listed call.
Quoted text in a grep pattern, a message, or a quoted heredoc does not match a listed prefix.
After `prompt_alert_seconds` plus `prompt_grace_seconds`, it verifies the pane and compares the displayed command with the pending call.
It recognizes the `Bash command`, `Bash command (unsandboxed)` and `Run command` layouts.
If two dotted rules enclose the command, it compares the text between them without spaces and line breaks.
Otherwise it uses the pane's text style to separate the description from the command.
It excludes the ask-rule explanation and the auto mode countdown from the command comparison.
It saves a pending attempt before it presses Escape.
It logs the latest skip reason and time in the attempt and writes the reason to stderr.
For a delay skip, it saves a plain excerpt if it verifies the permission dialog.
It marks Escape as sent after Herdr acknowledges it.
It sends an urgent message to the caller and one note to nate after the dialog clears and Claude Code records refusal before execution.
A Claude Code result with `toolDenialUnanswered: "stream-closed"` also permits both notices as an unanswered refusal.
A classifier block or an explicit manual refusal sends no notice.
It retries delivery from the saved refusal if the transcript becomes unavailable.
This path replaces the normal permission prompt alerts for that call.
A result that shows the command ran causes no refusal message.
Claude Code can deny the prompt before the first watcher tick sees it.
In that case, no refusal note goes to nate. The priority change still does not happen.
If the watcher stops after the note push and before it saves the push, the next tick can send nate the same note again.
If the watcher stops after the caller send and before it saves delivery, the next tick can repeat the caller text once.
If the watcher stops after Escape and before it saves the acknowledgement, it cannot credit itself with the refusal.
If Nate answers No between the final pane read and Escape, the watcher can send the refusal notices.

### Delegate

`/delegate` lets any Claude session type Nate's exact words into one live agent session on the same machine.
The session runs it only on Nate's own message in that session.
The Bash prompt shows the target and words.
Nate answers it in the pane of that session.

The tracked `settings.json` holds these six entries in `permissions.ask`.

- `"Bash(~/.claude/scripts/lib/py ~/.claude/scripts/production/delegate.py *)"`
- `"Bash(/home/natepiano/.claude/scripts/lib/py /home/natepiano/.claude/scripts/production/delegate.py *)"`
- `"Bash(/Users/natepiano/.claude/scripts/lib/py /Users/natepiano/.claude/scripts/production/delegate.py *)"`
- `"Bash(/Users/natemccoy/.claude/scripts/lib/py /Users/natemccoy/.claude/scripts/production/delegate.py *)"`
- `"Bash(scripts/lib/py scripts/production/delegate.py *)"`
- `"Bash(./scripts/lib/py scripts/production/delegate.py *)"`

Delegate checks for all six entries before it types.
The rules match the start of a command after Claude separates shell commands and removes supported assignments and `env` options.
The watcher uses the same prefix check as Top priority.
It reads the target from `--to` before `--words`.
A grep pattern, quoted example, message text or record body does not start a Delegate command.
The words must appear in a human prompt of the newest turn in the caller's transcript.
The newest turn starts at the newest typed prompt. A typed prompt with unreadable words refuses the words.
Queued prompts after the turn start also count, for example a prompt that Nate types while Delegate runs.
An enqueue without a human attachment has no source proof. It does not count and does not refuse.
The matching prompt must have a ledger entry of type `typed` or `queued` with the same digest, within the match time.
The comparison joins each run of spaces, tabs and line breaks into one space, in the words and in the prompt.
Delegate refuses empty words and other control characters. It types the words as one line.
It refuses a Codex caller, because the words proof reads a Claude transcript.
The rules exclude `python3`, other launchers, unlisted paths and direct Python imports.

The command matches one live staff name and proves the recipient session and pane.
Herdr submits one line immediately to an idle or working Claude Code or Codex pane that accepts input.
A busy agent can queue the words for its next turn.
Herdr checks the composer before and after it verifies the session and terminal.
It refuses a blocked pane, an unknown composer or any unsent text.
Nate can still type between the last check and submission.
Herdr records the words as script input for the hooks.
Delegate reports delivery when the target transcript contains a new enqueue or user turn with the exact words.
If the transcript does not confirm delivery, Delegate reports the failure and does not submit again.
It saves the outcome, words, sender, and target in `~/.local/state/delegate/uses.jsonl`.

The watcher uses the same pane and dialog checks for delegate and top priority prompts.
It applies the delegate notices only to Claude producer panes.
The watcher sends the urgent message and note after its own Escape clears the dialog and the transcript proves refusal before execution.
It skips both notices if the use record shows a delivery from that producer session after the call began.
The notices report the refusal. Delivery can remain unconfirmed if Escape interrupts the command before it saves the use record.
If Claude Code denies the prompt first, the producer gets the tool refusal.

Unit and child showrunner permission prompts notify their owning showrunner after 60 seconds, retrying until delivered; the saved `told` mark stops repeats. A still-blocked prompt alerts the user at its start plus 60 seconds plus `prompt_grace_seconds` from `config/stall_watch.conf`, independently of owner delivery. Missing or invalid grace prints an error and uses zero grace. A prompt cleared during the grace sends no push. When a unit's showrunner is unavailable, the watcher checks the unit only for refusal. A notice does not grant permission to answer a prompt. Prompt state stores the owning session id, an immutable wall-clock observation-start time (taken before the pane and blocked-status reads), and its alert key; `since` only measures the wait. Stop and move call `stall_watch.retire_session_prompt`, which atomically publishes `{session_id, at}` without any lookup, watcher lock or send. At tick entry, the watcher scans saved prompts for that session and retires their stored keys only when `created <= at`. A prompt observed after a completed stop is untouched; a pane read that spans stop/resume can be retired, and the next tick observes the resumed prompt afresh. Launch deletion or parent changes cannot lose the old alert. The local write is synchronous; a failure is printed on its own line and never fails stop or move. Requests are removed after confirmed retirement, or when no matching prompt and no unresolved ownership remain. One reader classifies current, legacy and invalid prompt files for all consumers, reporting each bad file once per tick. Recoverable legacy ownership is migrated; orphan alerts with known keys retire independently of live unit discovery, and unusable keyless state is removed with a warning. Unreadable content and its cancellation obligation remain for retry without blocking identified retirements; each malformed request is reported and retained independently, including timestamp overflow, while other requests and alerts continue. Relays share the `sender_batch_seconds` limit (90 seconds in config), capped before the pass's 110-second deadline to leave `sender_cleanup_seconds` (two seconds in config) for cleanup. Showrunner discovery, owner socket lookup and RCA case locks share that deadline; failed work remains for the next pass. RCA first notices and reminders send concurrently within the remaining budget, below the notifier's 120-second watchdog.

The pass shares one absolute monotonic deadline across discovery, pane text and agent-status reads, sends and RCA work. Each discovery lookup receives a share of the remaining time, reserving time for later productions and inspection; a failed lookup prints once and leaves healthy results available in the same pass. The discovery result carries each failed production and its reason alongside the rows; one formatter renders log diagnostics, while single-value callers receive reason text without the command prefix; the showrunner listing, name, address and tree commands, and stall-watch, finish their healthy work before returning non-zero when a lookup failed. Single-name and address APIs still raise on unknown liveness rather than treating it as a stopped showrunner; incomplete registrations keep their existing warning-and-skip behavior. Herdr caps each pane command at the smaller of its usual 10 seconds and the remaining pass time. Once inspection time expires, each skipped unit prints one line and retains its saved prompt and idle state for the next pass. A status read that exhausts the budget also leaves that unit unchanged. Inspection ends `delivery_reserve_seconds` before the pass deadline (10 seconds in `config/stall_watch.conf`, read at use). This leaves time to deliver alerts found in that pass. The process snapshot shares the inspection deadline and reserves the configured cleanup time within it. A failed, timed-out or unavailable `ps` produces one process-snapshot diagnostic and unknown liveness, never an empty process table. That pass retains pane prompt and idle state, sends already pending deliveries and retires, then exits non-zero. Snapshot and sender children start in separate process groups. On timeout the watcher signals the owned group through the shared checked process-group helper, bounds pipe draining and child reaping by the cleanup deadline, and closes pipes that still remain open. A timed-out retire keeps its state for retry; neither inherited output pipes nor sender cleanup can extend the pass deadline. The pass reads and validates both sender limits once from `config/stall_watch.conf`, then shares them between the snapshot and delivery batch. An invalid override prints one sender-config diagnostic and uses the packaged limits, so pending relays and retires still run within the pass deadline; the pass returns non-zero after that work.

The watcher sorts eligible unit and showrunner panes by production.
It stores the first attempted pane for each pass in `inspection.cursor` before the read.
It starts the next pass after that pane and returns to the start at the end of the list.
The cursor stays at its saved position when a pass starts no inspection.
With a stable set, each eligible pane goes first within one pass per eligible unit or showrunner pane.
The watcher preserves alert state for each skipped pane and each pane that exhausts its inspection budget.

A partial discovery retains watchdog recovery evidence for unobserved productions and blocks safety decisions about children with unknown liveness. Inventory callers that require completeness reject the partial result with its plain reasons; observational reports keep the healthy rows with their visible failure status.

- **Paused units and external waits.** `stall_watch.status_defers_bump` checks the latest assistant turn-end status in the transcript. The pane supplies a fallback when the transcript has no usable status. A pause or an explicit external-owner wait resets the stretch without a bump or report, including near compaction. A unit with a pause record in its staff row (`row.paused` is `staff.Paused`) also gets no bump, and its showrunner gets no idle notice. The watcher resets its stretch and logs `inspected <showrunner name>/<name>: paused`. The watcher reads `paused_status_pattern`, `external_wait_pattern` and `external_owner_pattern` from `config/stall_watch.conf` at use. The `owner` group identifies the dependency. Live peer names and the showrunner's staff name also match. Matching ignores case. Other `holding:` lines prevent a bump only when they name an outside party anywhere in the line. The watcher reads those party words from `holding_party_pattern` at use and also checks the same peer names. The unit's own name, pane label, Claude session name and full session address do not count as outside parties. A party occurrence inside a complete own name does not count. A separate occurrence or a longer peer name still counts. The watcher reuses the pane labels from discovery through the shared pane snapshot. It makes no extra herdr read for labels. A failed label read produces one diagnostic per session per pass. Prompt checks continue without the label. Both checks keep the status text unchanged. Hyphens join words, so `user-interface` does not name the user. A sentence period ends a name; `.v2` continues it. Such a hold gets only the per-unit log line `inspected <showrunner name>/<name>: holding`. It sends no delivery to the unit or showrunner. The hold leaves `tell_sent` false, so a later idle unit can receive its bump and tell. A hold naming only its own worker, work order, tests or build receives the normal idle bump when nothing runs. Running work resets the stretch, and the unit reads `running`. Running work is one of these: a process that `work_running` finds; a busy pane worker whose staff parent is the director (`worker_panes.worker_state(observed) == "busy"`); or a live detached run of such a worker (`detached_runs.live_runs(<held run folder>/detached_runs, <worker name>)`). The watcher checks pane workers only for a unit with no process work, and detached runs only when no pane worker is busy. `read_busy_pane_worker_parents` makes one `worker_panes.observe_parents` read for all directors of the pass, on first need, and makes none when no watched director has staff workers. The held run folder is `unit_lookup.HeldRun.folder`, which can be a verified marker target outside `unit_runs.run_roots()`. A worker that waits on its own detached run reads idle in its pane, so only the detached-run check finds that work. A failed pane read or detached-run read counts as no work. It prints one `stall-watch: pane workers:` or `stall-watch: detached runs: <unit>:` line, and the pass continues. A resumed unit gets a fresh idle stretch. An override may omit status patterns; the watcher reads those patterns from the packaged config. Prompt grace still requires a valid value in the selected file. Invalid status rules print a diagnostic and suppress the unit's bump for that pass. Other units and pending deliveries continue. Missing, unmatched or empty `owner` captures are invalid. Run records still control eligibility. Herdr's `blocked` status follows the permission-prompt path above. Shutdown adds no unit-pause flag; stopped directors fail the live-session check.

- **Expired login.** The watcher reads `login_limit_pattern` from `config/stall_watch.conf` at use.
  `login_limited` checks the session's latest assistant transcript entry before the idle stretch.
  Only an API error that matches the pattern establishes a login limit.
  A successful assistant reply clears the limit, including after a resume on another account.
  A process start newer than the error also clears it.
  Old pane scrollback and saved stretch records cannot establish a login limit.
  A successful usage read for the current account clears an error older than that read.
  The usage read does not need to follow later transcript activity.
  While the limit remains, the unit gets no bump.
  The showrunner gets one tell: `<unit>: the Claude login reached its time limit and needs /login.`
  The saved stretch keeps `login_since`, `login_pid` and `tell_sent` across pane changes, including a missing pane match.
  The idle clock stays reset, and the log line reads `login limit`.
  After recovery, the normal idle clock starts again.
  A later login limit can send a new tell.
  Old stretch files remain readable.

- **`unit_status.sh` units.** `unit_status.sh <state-dir> <user-zone> --production <showrunner name>` takes its units from `live_units.py --production <showrunner name>`. Each block is headed by the unit id, and its text is read with `session_pane.py read unit <showrunner name> <unit>`.

- **`unit_status.sh`** `waiting_on_user`: nothing when a spinner shows in the last 12 lines; `FORM WAITING on you in <unit>: …` for `Enter to select`. Otherwise it reads the last turn-end line (`^\s*(— )?(holding|gate|decision|blocked|done):`). `decision`, `gate` and `blocked` are waits on the user: first sight prints `=== DECISION for you from <unit> ===` … `=== end <unit> ===` and records the key in `decisions_seen`; a repeat prints `STILL WAITING on you, <unit>: …`. A wait naming `showrunner` or a peer unit (whole word) is the showrunner's: no wait line, and only `blocked:` prints `BLOCK in <unit>, open <age>: …`, aged from `blocks_open`. Any other turn-end clears the block entry.

- **A hold with a stated end (2026-10-17).** A `holding:` turn-end with a future time stays silent until that time, including near compaction. The idle clock starts after the hold ends. The outside-party rule then decides whether the unit receives a bump. `stated_hold_end(line, now, zone)` takes the latest `HH:MM` in the line. An optional `YYYY-MM-DD` or `MM-DD` can precede it. The time uses the production's zone unless `UTC` or `GMT` follows it. A time without a date, or a date without a year, uses the occurrence nearest now (`hold_days`). Thus, `until 01:00` read at 23:00 means tomorrow. `since 23:50` read at 00:10 means yesterday. `Thu 10-22 11:47 EDT` means the nearest 22 October. A hold has no upper limit because real holds can last days. The watcher bumped a unit at 05:32 during a measurement window whose stated end was 16:09.

### Staff relationships

The staff record stores showrunners, unit directors, and workers as rows.
Each row has a fixed staff id, a name, a kind, and its current native runtime id.
The native runtime id is a Claude session id or a Codex thread id.
A row's parent identifies its manager by staff id.
Readers join runtime observations to rows through the current native runtime id.
They read names and manager relationships from the selected rows.
Copied pane marks do not select rows.

## Invariants

- `production_doc.py` owns production field reads.
  Staff supplies membership and order; `.unit.toml` supplies unit settings.
  Reports retain `UnitMetadata.problems` when only some unit facts are available.


- Git and the unit records supply merged state. Unit renames do not require a commit subject reader. The checkpoint command still writes merge subjects for people.

- Every refusal comes before any write: `add_unit.py` refuses in `launch_request`, the shutdown-state check (before `preflight`), `preflight` or the live herdr session name check before the stub, row or commit, and a shutdown refusal ends no session. The attach path checks the director profile in `preflight` before it stops the source.

- On red, `merge_checkpoint.py` restores the tip before the checkpoint merge when origin still has its old tip.
  After the Mac-only base check accepts the red, the merge uses the original tested tip.
  Rollback includes main merges from this run and preserves earlier unpublished work.
  Promotion targets the pushed merge-branch tip.
  Main is pushed only when it holds no commits outside `origin/main` and `origin/<merge branch>`.
  Publication never uses force.


- All callers share `eta_seen.json` in `WAITING_STATE_DIR` to record each phase once.

- `then` reaches the renderer unchanged; the renderer refuses, it never rewrites.

- An activity on a closed phase leaves that phase's record as `finish-phase` wrote it: status, `finished_at` and elapsed time. The printed `review trial:` line keeps its form, which `merge_checkpoint.py` parses.

- The stall watch skips standing-by units, finished runs and retired rows before any bump or idle notice. A pause or external-owner wait always resets the stretch. Waiting kinds and future stated holds also reset the stretch. Only `COMPACTION_WAKE_KIND` (`blocked`) can enter the idle path at or above `context_usage.handoff_threshold(window)`. That path sends one bump and one showrunner tell per stretch. The watcher reads `context_near_compaction` only for a blocked turn. It uses the context hook's bounded transcript-tail reading and model-specific handoff threshold from `scripts/hooks/context_usage.py`. Missing or unreadable usage keeps the wait quiet. The turn-end pattern uses `WAITING_KINDS` and `HOLDING_KIND`, so the pattern and wait test use the same kinds. A one-line reply can have a `●` or `⏺` bullet before the turn end.

- **Outside waits.** The stall watch reads every active showrunner name from the pass's staff snapshot.
  It also reads the unit's sibling names, excluding the unit itself, once per parent.
  `PaneInspection.peers` carries those names with the configured session and production name.
  A holding or waiting status that names one of those outside parties prevents a bump.
  Complete own names still take precedence.
  Unrelated unit names are excluded because common names can hide the unit's own work.
  A common-word sibling name can still defer a bump.

- Unit directors launch on Claude. `claude --resume` uses the resolved model and effort.

- `models_config.sh` is bash only (call it through `bash -c`) and must keep working under `/bin/bash` 3.2 (no associative arrays, no `${var,,}`).

## Calibration and gotchas

- `config/models.conf` is shared by both machines.
  The [model registry](agent-registry.md#registry-publication) owns publication, concurrent edits, and catalog additions.

- A fresh launch or editor read can synchronize the Codex catalog before its registry snapshot.
  Sourcing `models_config.sh` only defines functions.
  The [configuration lifetime](agent-registry.md#configuration-lifetimes) keeps settings consistent across helper processes.
  Tests use private `MODELS_CONFIG_FILE`, `CODEX_CONFIG_FILE`, `CODEX_MODELS_CACHE_FILE`, and `CODEX_CATALOG_SYNC_STATE_FILE` paths.

- A new start of a stopped Claude or Codex unit that keeps its conversation refuses before it changes a record or opens a session.
  The refusal reads "UNIT is stopped and keeps its conversation. Run agents resume UNIT."
- A re-run of `add_unit.py` must name its original mode; the mode comes from the commit subject, then the configured plan, then the stub.

- `merge_checkpoint.py` accepts a Merge tests command only with status zero.

- A CI point is due at five code merges. `ci collect` requires the job named `Test Suite`.


- The renderer exposes no list of required fields, which is why the builder names five itself.

- Agenda threshold is 8 hours; waits act at 60 minutes open or 30 minutes past the clear time; the weekday ETA window is ±3 days.

- `log_events` dates a date-less LOG line by walking backward across midnights; a gap over 24 hours between timestamped lines is invisible.

- `unit_status.sh` routes `gate:` exactly as `decision:` and `blocked:`. The stall watch keeps `done`, `gate` and `decision` silent at every context level. Only a blocked turn can receive a compaction wake. The status script still flags a gate to the user.

- `unit_status.sh` is zsh.

- `test_unit_status.py` copies `add_unit.py`, `live_units.py` and `showrunners.py` into its test tree, so a new import in `live_units.py` needs a new entry in that list.

- `waiting.py waits` rebuilds waits from the LOG alone, so filtering the doc's rows never reaches it; it filters on the waiting unit's name through `retired_units`.

- The stall watch reads units from the staff record. It checks Claude and Codex units in the same way. A Codex unit receives its bump at `codex:<session id>`. A unit's run is the run its staff `current_session` directs. `unit_runs.held()` lists that director's runs, with its marker first. Recorded director changes take priority over the original director. The watcher selects the first held run whose history is unfinished. A missing or finished run does not make the unit eligible. The watcher scans run folders once per pass and reads each folder's director once. It verifies the marker's director, including markers outside the scanned roots. It reads only held histories, once per history per pass. An unreadable held history makes that unit's state unknown. The watcher preserves its saved state and prints one stdout line with the unit and history path. Unheld histories cannot stop inspections. The watcher checks the inspection deadline before each run lookup and before changing saved state afterward. Units beyond that deadline keep their saved state. Staff and document worktree paths do not select the run. Pane, status and work checks use the current director's live session and pane, without a worktree lookup. The document still supplies production registration data. Showrunner discovery and unit lookup share one staff snapshot. Each attempted inspection prints one stdout line: `inspected <showrunner name>/<unit>: <decision>`. RUN mode writes this line to `~/.local/state/notifier/stall-watch/run.log`. The line never enters a message path.

- Idle: `IDLE_LIMIT` is 80 characters; `idle.until` is a naive local time in the report's zone, compared with the renderer's naive local now.

- Recorder: `_event` stamps the phase in state on every event, active or closed; nothing else carries an activity's phase. When the last phase is closed but an activity is open, `progress` prints the short report from that phase's last recorded values, clocks table included, and shows the activity as the stage line. The round table needs `--tables`. `No active phase to report: …` remains for a missing or closed phase with no open activity.

- The recorder other units run is the main checkout's copy under `~/.claude/scripts/direct/`; a change in a worktree reaches them, and their `review-trial` line, only when promoted.

- `showrunners.py` is mode 0644: call it through `scripts/lib/py`.

- `already at` in a promote line means main was at the tip before the run; no other line uses it.

- In an enrolled repository the shrink's first plan-doc write goes through the Edit tool; a write from a script is never claimed by the first-touch hook.

- Sandboxed workers have no writable temporary directory and cannot run the stall-watch suite; run it from the main tree.

## Why

## Session hosting

Unit lookup reads only herdr. `Place` is `HerdrPlace(session, pane)`;
`LabeledSession(unit, claude, place, process, identity)` exposes the server name as `place.session`.
`every_labeled_session()` raises `OSError` when herdr cannot be read, and
`labeled_sessions(name)` selects one production. A live Claude joins native identity evidence from
its exact PID. Other processes retain their panes as `ClaudeNotRunning` for recovery, resume, and status. Live or unknown
Claude holders take precedence over stopped panes; only those holders count
toward duplicate faults. With only stopped holders, the first pane is retained.
Duplicate live or unknown processes produce a fault with each PID, command, and pane.
Registry records join by PID through `herdr_processes` and `herdr_place_of`.
An unreadable directory preserves placement.
An unreadable registry preserves `ClaudeUnknown(reason)`.
A registered Claude without its messaging socket also remains unknown.

Units launch in herdr and restore through `add_unit.py --host-session`.
Resumes use the latest assistant turn's settings with the overrides and fallbacks described above.
Native runtime ids select staff rows.
New launches carry no copied staff identity.
Promotion waits for Claude to exit before it starts the replacement.
Registration creates the showrunner update and the run-only stall-watch job.

### Rerun recovery (2026-10-29)

`showrunners.py attach` accepts the same parent again and repeats the routing notices. A different parent still requires detach. `ci_tick.sh` prints an error cell for a failed run read, reads the other runs, and returns nonzero after the table. `ensure_git_filters.sh` skips a driver only when clean, smudge and `required=true` all match.

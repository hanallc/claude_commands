# Build memory admission: builds that fit in memory

## What it is

Build admission keeps CI and session builds within available memory on natedev.
The target is a normal working day without an earlyoom kill.

The queue counts each Cargo grant or live claim once against the four slots in `lanes.cargo-aws.cargo-liner`.
Only cargo-liner unit and merge tests can use these slots. The switch `enabled.cargo-aws` defaults to off.
A full lane, a Spot price above 0.157 USD per hour or a missing verdict lets the next target take the step.
The queue retains each pending claim until the worker ends and the ledger confirms cleanup.
On 2026-10-04, 58 earlyoom SIGTERMs failed build steps and CI jobs.
Two admission systems previously could not see each other.
CI ran outside steve in a slice whose limit counted page cache.
Session compilers grew after steve admitted their slots.
Full swap caused earlyoom's swap condition to remain true.
A build hold released every session at once.
Session builds and compilers now share one bounded user slice.
CI uses a smaller slice and slot pool, with a lower kill priority than sessions.
Build steps sit above both, so earlyoom kills the largest build first.
Every compiling step and BRP launch waits for free memory.
A build-hold release sends held sessions through those memory gates.
The build log records slice samples, snapshots, memory reports, waits, kills, and CI freshness.
This work also hardened the example-test guard, Cargo token recovery, CI queue accounting, BRP records, disk alerts, Codex capacity handling, and session broadcasts.

## How it works

`lint/invoke.sh` exports `BUILDLOG_RESERVED_STEP` only into a reserved command.
The marker contains the reservation ID, its holder PID, and the queue state folder.
`admission_client.py` checks the marker against the current queue and its durable `state.json` before a new admission.
It refuses a nested verify step while the same reservation and holder (pid and start time) remain live.
The memory and cargo-token entry points use the same check before waiting.
Markers for other queues, dead holders, reused pids, and released reservations do not block a step.

The Builds page feed reads the Stevie pool, Steve reload, and Steve journal limits from `config/waits.conf`.

### Installed writers and private test state

Only the installed scripts under `~/.claude/scripts` may change shared build state.
Checkout scripts may change private test directories.
`override_guard.shared_state_access()` checks the actual paths, including paths reached through symbolic links.
`SharedStateWriteRefused` stops an imported mutation before it writes shared state.
The CLI prints the refusal and returns status 2.
The installed scripts retain their environment override refusal.

`AdmissionServer` validates its state directory before restoration.
`ServiceStateWrites.register()` checks saved paths during restoration and new paths when a reservation enters state.
These checks include maximum, wave, history, lifecycle, and sidecar paths.
Later requests and passes reuse this validation.
`StateIntents` uses this same boundary.
Cancellation recovery retains its saved time and queue identity.
The client still obtains its initial estimate through `step_estimate()`.
The estimate cache has no writer.

`release_lock()` validates both hold directories before it creates the lock.
It yields `ReleaseLockHeld`, bound to those directories and the open lock.
Receipt migration and damaged record recovery require this capability.
The helpers do not acquire another lock.
`cycle_path()` and `read_cycle()` return `NoCycle` when no current cycle exists.
Hold status reads records without a lock or a mutation capability.
The hold stop guards the real process root and hold, release, and enforcer directories before any signal or record write.
The stop still targets the command group and preserves supervisor result delivery.

`override_guard.helper_root()` and `build_helper_root()` select the helpers for Python and shell callers.
A caller with any `OVERRIDE_VARIABLES` name set uses the helpers beside its own file.
An empty override value also selects those helpers.
Other callers use `$HOME/.claude/scripts`.
This rule covers admission, hold, target, release wait, detached run, recipient registration, and unit retirement helpers.
Test fixtures create no helper links in the real home.
`gate.py` uses the hold reader in the installed copy.

Service waiters retain `repository_name` separately from `step`.
Reservations retain `repo` separately from `step`.
Queue queries use these recorded fields without a repository prefix parser or a required live `.waiting` file.
This rule changes no Builds page layout.
The guard obtains each shared root from its owner's default.

The admission service keeps `/proc/vmstat` `pswpin` samples in memory.
`agent_swap_window_seconds=600` sets the sample window.
The window total is the newest page count minus the oldest page count inside the window, multiplied by the page size.
The first sample establishes the baseline.
The reserve cannot exceed current swap outside builds and CI.
`agent_swap_share_percent` applies to that amount.
Idle swap with no swap-in needs no reserve.
An unreadable or missing `pswpin` reading returns `ReadingUnavailable` and stops new admissions.
The service publishes `HostMemory.swap_in_window_bytes` in its existing queue snapshot.
The feed, evidence text, and CLI use that snapshot and the shared `memory_room` calculation.
The page keeps `agent_swap_demand` and `swap_covered_bytes` as its reserve fields.
Each new host reading still reads `MemAvailable`.
The pressure limits remain unchanged.

The service measures each handled request's wall time and thread CPU time.
`request_slow_seconds=0.25` sets the logging threshold in `config/build_admission.conf`.
A request above that threshold logs its request kind, wall seconds, and CPU seconds to stderr.
The service reads the threshold when it loads the admission configuration.
An unusable threshold logs once through the existing configuration diagnostics.
Requests and cleanup continue when this logging setting is unusable.

### Build filesystem space

The natedev service reads `free_floor_gib` from the `disk` group of `build_admission.conf` each pass.
The service measures available space at the build root (`build_folders.conf` `roots.build`, `/build` on natedev) once per pass.
If space is below the floor or the reading fails, new local steps wait in order.
Running steps continue.
Eligible remote steps can start on a remote target.
The Builds page and the queue head alert show the measured GiB and the floor or the read error.
Older clients read the disk wait as a wait behind the build space floor.
Waiters can refresh expired estimates during the hold.
The next pass can start local steps when a successful reading reaches the floor.
A missing floor leaves the space check disabled.
If a reading fails, the service logs the error.

### Placement status

`PlacementStatusRequest(episode, attempt)` reads the saved assignment without changing state or launch permission.
`PlacementStatusReply` contains a `KnownPlacementStatus` or an `UnknownPlacementStatus`.
A known status includes the assignment, its current or closed state, and its provider claim reference or `NoProviderClaim`.
The assignment identifies the destination target, owner, and session.
A closed state includes its reason.
An unknown status means the service has no saved assignment for that episode and attempt.

Run `admission_client.py placement-status --episode E --attempt A` for one tab-separated line.
The fields are state, target, owner, session, claim ID, and reason.
The owner uses `host:pid:start_time`.
Absent fields use `-`.
The command returns 0 for current, 1 for closed or unknown, and 2 for a check without a placement answer.
For a service that gives no answer, the state is `unreachable` and each other field is `-`. The Mac cargo gate reads this record as a failed link.
A refusal of the service, an invalid answer and an unusable memory configuration return 2 without a record.
A live service that answers slowly makes it wait, as the placement requests do. A missing socket or a refused connection returns 2 at once.
A service that stays silent until `unreachable_limit_seconds` returns 2 with "build queue unreachable for <time>".
A query holds no step and no cargo token, so its reason does not say "step stopped; cargo token given back".
`_query` does not print a refusal. The caller prints the reason once.
The Mac cargo gate runs this check over ssh. A failed check refuses the call with the status and the last error line of the check.
When the link of the check fails in a queued Mac step, the step goes back to the queue. See "Cargo gate without an answer" in `mac-test-offload.md`.
The check grants no permission and records no caller version.

### cargo-berth on Mac return

The admission service starts `mac_queue_run.py` after the Mac answers its return probe.
The install requests a cargo-liner placement and builds the fetched `origin/main` in a detached Git worktree.
The Mac cargo gate checks the placement for that build.
It accepts a current placement on `mac` or on another target with `platform.<target>=macos`.
Only the installer that the service starts can pass the return hold.
If the install fails, the service saves the failure text and shows it on the Builds page until the next try.
One alert goes to the `build-queue-alerts` duty holder for each failure text in one hold. A new hold alerts again.
The hold file `admission/mac-berth-pending` keeps the reason, the start time of the hold, and if an alert of this hold was sent.
The start time and the sent alert stay through new attempts, lost connections and service restarts, until an install ends the hold.
The next install starts after a new cargo-liner main commit, a new `~/.claude` commit on the Mac, a Mac return or a service restart.
An install that the queue refused sends no alert, and the next probe that confirms the Mac answers tries it again.
While a hold with a sent alert stays, the Mac idle watch and the machine watch send no message about an idle Mac.
When the install succeeds, the service releases the hold on new Mac work.
natedev admission continues during the hold.

### Placement lifetime

The status and replay paths share the same placement lifetime check.
An ended local reservation or run returns closed even when its saved assignment still says current.
Without a terminal report, claim release requires a later provider reading, an ended holder, and no pending start.
A pending dispatch report usually keeps the placement current after an empty provider reading.
A completed Mac attempt with a pending dispatch path can settle while its submitting owner stays live.
The queue requires consumed permission, confirmed holder exit, and an absent pending-start marker.
Fresh provider evidence must start after the report and omit the exact claim from both active and cleanup claims.
A claim directory or file read failure makes the provider evidence unavailable.
The queue preserves the command status, ends the startup hold, and closes the assignment.
A Mac claim whose holder and submitting owner ended can free its assignment while the claim stays for cleanup.
For a kept claim with a pending start, the queue requires fresh provider evidence for the exact claim.
Both the holder and the submitting owner must end.
The Mac probe must complete the process scan for the exact claim and find no work.
The scan checks process commands, working directories, and open files in both checkout paths.
It uses the legacy mirror and the checkout in the claim's saved folder record.
If the claim has a saved machine ID, the probe must report the same ID.
A claim scan with a diagnostic supplies no idle result for that claim.
The probe reports a process from either checkout even if the other checkout scan fails.
The probe keeps process results and clean idle results from the other claims.
The assignment stays current if the machine ID check fails or the scan gives no clean result.
The next eligible step for the scope takes the claim and checks the exact pending start and leftovers before launch.
The service watches each claim holder, so its end wakes the service loop.
A settled decline requires provider evidence at or after the report time.
The status check uses cached provider evidence and starts no probe.
Status and settlement apply the same evidence expiry check.
Both paths compute the evidence key from the submitted request and current configuration.
Settlement schedules the probe before it reads the shared evidence result.
Local placements release their reader subscriptions when their reservations end.

The service has no repository slot request.

### Cloud gates

`AdmitRequest.place` defaults to `LocalPlace()`.
This tree supplies the queue API and the cloud progress file.
The aws route integration belongs to a separate tree.
That route calls this API with `CloudPlace("aws")` for a `gate` or `test-affected` step.
The route process owns the reservation.
The service releases the cloud slot when that process ends.
An explicit release also ends the reservation.
A route that returns to natedev releases its cloud reservation before it requests local admission.

Cloud reservations need zero local memory.
They do not consume memory room, CI room, head protection, start spacing, or progress memory.
Direct cloud requests and scaler placements use the same admission order.
The order includes the move pins for placement requests.
The Builds page reads this order from the service.
The page shows reservations that wait for cloud launch before the waits for admission.
The wait text includes the used slots and the slot limit.
`lanes.claude-aws.claude_commands=8` sets the limit in `config/build_targets.conf`.
The used slots count cloud reservations and current scaler assignments.
The view publishes that count as `cloud_slots_used`.
The service reads the limit through its configuration check before each pass.
The pass uses the checked values if the file changes during that pass.
The next check handles an unusable cloud setting like other unusable settings.

When a gate waits for natedev, its wait line and Builds row also show a known AWS refusal.
The text is `AWS: off` or a count such as `AWS claude_commands: 8 of 8`.
The count uses the same slot use and limit as AWS admission.
The service saves the refusal at local admission in the `aws_gate_state` field of the admitted record in `queue_times.jsonl`.
A gate that excludes AWS by request has no AWS refusal text or field.

Merge checkpoint gates, batch module probes and Rust merge steps submit the merge test run kind (List 1670).
Each machine puts merge test runs first and standard runs second.
Within each group, the service sorts by first run arrival, step arrival, and PID.
It then applies moves from the Builds page and `/build:move`.
A move across the group boundary stops at the edge of the group.
The reply reports the resulting place and explains the group boundary.
The run kind changes only the order in a line. It does not change the targets of a run.
A Claude gate follows the AWS-first rule, and a Hana or Rust merge step uses its usual targets.
After the AWS daily limit stops new runs, a merge test run waits like other runs.
A gate with `--outside-daily-limit` keeps its usual right to start AWS past the limit.

`cloud_progress.publish(sidecar, progress)` writes `<sidecar>.cloud.json` with the shared atomic writer.
`CloudProgress(state, size_vcpus, failed_modules, updated_at)` stores the cloud state.
`CloudState` names `requesting`, `setup`, `running`, and `uploading`.
`cloud_progress.read(sidecar)` returns `CloudProgress` or `NoCloudProgress`.
`NoCloudProgress.reason` distinguishes missing data from unreadable data.
The API supplies `progress_profile.publish_counter` for the route to write module counts.
The service removes the progress files when the reservation ends.

The Builds page shows each cloud gate in the main table.
A running row shows machine `aws` and its vCPU count.
On the build page, a cloud row with a module counter draws the local rows' progress line.
Small text under the line shows the module count and failed modules.
The page omits the state `running` and shows any other state first.
A waiting row shows `cloud` in the # column and its slot wait text.
Its machine cell stays blank, and the waiting table has no vCPU column.
When no step waits, the build page's queue summary hover shows `AWS: N of M slots in use`.
Missing progress and module counts have explicit display states.
`cloud_gate_stale_pushes=3` sets the update age threshold in `config/build_admission.conf`.
The queue reading carries the checked threshold to the display.
The display reads the push interval from `conf.read("cloud_gate").number("log_push_s")`.
An older update shows `no update for <age>` in red.
The Builds page uses one age formatter for its rows.
`CloudPushIntervalUnavailable` names an unavailable push interval.
The display omits the stale age when the push interval is unavailable.

The wire envelope uses protocol version 3 and keeps the existing admission code version rule.
The service accepts client versions 1, 2 and 3.
The service sends a version 1 refusal when it cannot determine the request version.
All three client versions can decode that refusal.
Version 1 view and mine replies carry plain `QueueRead` records without cloud rows.
Version 2 replies can carry `CloudQueueRead` records.
The shared codec encodes the new place field and its frozen dataclasses.
Old requests default to local admission when they omit the place field.

Version 3 supplies placement messages for converted verify, offload, copy-watch, and shared lint callers.
`PlacementRequest` carries the episode, profile, fixed constraints, checked coordinator, run identity, and local admission context.
The context carries the actual arguments, sidecar, call identity, test width, and fresh-test state.
Missing context becomes `LocalAdmissionUnavailable` at the wire boundary.
Configured candidates remain in the request through disk, busy, hold, and reachability changes.
Fixed pins, platform rules, tree writes, local artifacts, and final-step rules restrict those candidates.
Dynamic exclusions remain refreshed evidence.
Saved disk exclusions remain diagnostic evidence.
`SourceKeyKnown` carries an available source key.
`SourceKeyUnavailable` preserves the existing copy path when neither source key is available.
An unavailable key permits placement and sends no source key with the copy.
`PlacementWait` carries the original queue time, position and candidate eligibility.
`wait_for_placement` polls after each configured waiting interval, which is one second by default.
The timer controls polling even when the queue, view, hold, or release files change.
`placement_wait_command` gives the same wait with no Python process alive between checks (List 2710).
The caller saves its request and replaces itself with `scripts/lib/wait.sh` (exec).
The waiter installs its stop traps before it parses arguments or opens the pause pipe.
At each interval, wait.sh sources `queue_place_step.sh`, which compares the episode line with shell builtins.
It runs `queue_place.py place-once`, which sends the request once, in these cases:

- the first check
- a changed line
- a line other than `waiting <kind>`, or no line
- an outage
- a stop
- half of `estimate_refresh_seconds` since the last ask
- a clock that went back to before the last ask

After a wait reply, place-once makes a new estimate in two cases: the estimate expired, or a build step has an estimate older than the build history.
Limit: each finished build makes the line of each waiting build step a bare `waiting`. So it starts one ask in each waiting build step.
Exit 0 means the request waits. Exit 10 means the grant is in the assignment file.
Exit 2 means the queue ended the placement with no machine; the `.refused` file holds the reason.
A stop cancels the placement and writes the `.stopped` file, so no later check asks for a place.
An outage leaves its start and last line time in the `.outage` file, and the next check continues it.
While this file exists, each check asks. A waiting run sees an outage only at its next ask.
`read_placement_end` reads the result from `WAIT_END` and these files.
The service caches placement waits after each pass.
It hashes poll bytes with SHA-256 before it fills in the caller identity or resolves the Cargo folder.
A poll can reuse a wait when the request digest and input event count match and no configuration change is pending.
An episode with a current assignment or local grant takes the regular request path.
An unchanged poll that reuses a wait needs no pass, state write, or configuration file read.
A poll from another account still checks the owner's account in `/proc/<pid>/status`.
The timer refreshes waits at the larger of `waiting_pass_seconds` and `min_pass_gap_seconds`.
The next poll sees the new result after the pass.
`Assignment` carries a saved destination and attempt. Launch permission requires a separate request.
`ClaimFailure` closes the exact assignment before another placement decision.
`ConsumePermission` carries the exact assignment, adopted provider claim reference, and checked claim-holder identity.
The coordinator remains separate from its offload child.
The service checks the local process tree before it accepts that child as the holder.
When the last system reading does not show the holder, the service reads the local processes again for this check.
It does the same when the reading shows the holder pid with another start time.
This read of the full process table costs about 16 to 19 ms with about 1300 processes, at most once for each consume, when the last reading does not show the holder with its start time.
For a `mac-linux` assignment, the guest probe reports no claims.
The service accepts the consume when the holder holds the named claim in the local Mac claim state (`mac_run.claim_held`).
Cleanup takeover supplies no launch authority.
The first valid consumption returns `FirstAuthorization` after the state write completes.
Every repeated consumption returns `DispatchStatus`, including a retry with a different transport request id.
Unknown, changed and closed attempts grant no authority.
`ExecutionReport` supplies typed outcomes and execution evidence without creating another durable provider lifecycle.
`DispatchPathSettled` confirms that the adapter has resolved its pending claim and start operations.
An empty remote observation cannot establish that condition.
A settled prelaunch refusal permits retry only after fresh provider evidence confirms that the exact claim has departed.
The service retains terminal reports while cached evidence still contains the claim.
Later passes reevaluate those reports after provider evidence refreshes.
An exact settled Hana journal can confirm a prelaunch refusal with no command start.
The first pass after service replacement can use this journal to close a saved refusal.
The step can then use another eligible target in the same episode.
A pending Hana refusal with unused permission returns the same assignment so the adapter can finish settlement.
A repeated request for an assignment with consumed permission returns a wait.
The saved terminal report preserves the outcome, dispatch settlement, and original report time across restart.
Execution observations remain reconstructed evidence.
The retry deadline uses the original report time.
`AttemptDeclined` preserves caller policy for no-tests results and lost runs after confirmed cleanup.
An unavailable observation cannot substitute for confirmed cleanup or a settled dispatch path.
The queue records a Mac busy refusal and requests a new reading at once.
This rule applies before and after launch authorization, including while settlement is pending.
Verify can retry in the same episode after a busy refusal.
A final busy refusal ends the direct offload episode on receipt.
Provider evidence controls when the next grant can take over a claim kept for cleanup.
Every waiter on that Mac needs a free reading taken after the refusal before it can get a grant.
Blocked and disk refusals retain normal polling.
A Mac that `free_now` reports busy is a busy exclusion in placement evidence, even though routing keeps it eligible.
The step then waits for the Mac, or takes natedev when natedev is a candidate, and no attempt starts until the Mac is free.
Before this rule, a waiting Mac step made one refused attempt each second.
A kept Mac claim is not busy, because the next claim takes it over.
Before this, a dead copy's kept claim held the Mac with no work until the claim watcher released it after 15 idle minutes.
The service also freed the dead copy's placement only when the claim watcher released the claim. On 2026-11-14 this held the Mac with no hana step for 16 minutes.
Other temporary Mac refusals delay that destination for `remote_decline_wait_seconds` (180 seconds in `config/build_admission.conf`).

Each AWS decline before launch has a kind (`placement.DeclineKind`):
1. `temporary`: AWS is closed to the run for `remote_decline_wait_seconds`. The run takes the next machine in its placement, or waits. After the wait, AWS also needs a new reading. A decline with no kind, such as the text of an old tree, is temporary.
2. `aws_closed`: AWS is at fault, for example the main switch or the registry target is off, the stack or image is absent, AWS refused the launch, or a retry limit is reached. AWS is closed to the run for good. The run takes the next machine, and ends only when no machine is left.
3. `run_ends`: the request or the tested tree is at fault, for example a run word that the worker cannot read or a tree that must merge main first. The run ends at once.

A Hana step on `hana-gpu` or `cargo-aws` that `daily_limit` or `monthly_limit` refused asks AWS again after `remote_decline_wait_seconds`.
The step keeps its place in the natedev line and can start there at any time.
After the wait, the queue asks its own spending check, which adds the booking of one Hana run.
All such steps share one answer, and a refused answer stays for the same wait.
The step goes to AWS only when the check has room, so a retry prepares and sends nothing while the limit is reached.
Each other refusal of these targets is final, except a busy target, a hold and a full Hana lane.
A step that names AWS as its only machine ends with the reason.

The AWS worker saves `aws closed` or `run word refused` as the status in its `outcome.json`. The queue reads that status through the claim journal, so a decline from an old tree that sends only text gets the same kind.
A settlement that the queue asks for is not an AWS decline: the run places again at once, with no wait.
When a run ends, the gate prints `Gate placement blocked.` and the reason. An old tree prints no reason; the queue record holds it.

Across passes, a current Mac assignment blocks a grant that overlaps its scope.
A whole-Mac scope overlaps every repository scope on the same target.
Placement, status, and replay use the same assignment state.
The queue allows one step to take over a kept Mac claim for cleanup.
A live cleanup holder or an observed Mac process keeps the claim busy.
Only an open step of the claim's own repository keeps the claim busy (L3119).
The ended step that left the claim does not, when the probe shows no start for the claim.
The same rule holds for a Mac claim of an attempt that ended as `unreachable`, for example after a lost link. The queue waits until the holder ends.
After each other refusal, the steps wait until the claim goes. Examples are a process in the mirror and a takeover that found leftovers.
A normal step can take the place of a live speculative copy that can give way.
An older Mac waiter's busy reading expires after its own `probe_timeout_s` plus `waiting_pass_seconds`.
When both waiters want the same destination, an earlier or equal free reading from another key cannot grant the younger waiter during the hold.
A strictly newer free reading for the same destination can advance the older waiter.

A missing or stale `mac-linux` reading returns `EvidenceNeeded`.
Placement waits before it considers any later candidate.
A reading taken before the last backoff failure is also stale.
The queue allows 30 seconds for the reading, including time spent in the reader's queue.
The SSH probe shares the same 30-second limit across its connection attempts.
The guest main probe and the background end check share the `mac-linux` backoff.
A connection failure starts the backoff for `mac_test.unreachable_backoff_s` seconds.
Both checks skip SSH during the backoff.
The first good guest answer clears the backoff.
The queue holds the slot until it gets the exact end proof.
The usual queue pass and client poll still apply after the reading or deadline.
A current `mac-linux` assignment of another episode makes the guest busy.
The guest gate consumes its launch permission before the guest run starts, so its assignment stays current while the gate runs.
A guest gate that took no run sends its claim failure after the gate process ends, and the queue closes the attempt with the guest delay.
While `copies.py` lives, a pass that reads the ended gate does not close the attempt.
Only `copies.py` knows if the gate took a run, so its claim failure or its end closes the attempt.
So the claim failure finds the attempt current, and the queue places the episode only once.
When the gate ran and ended, the attempt stays current until `copies.py` ends. Then the next pass closes it as lost with `RetryAt(now)`.
Final command results remain terminal.
A retry keeps the episode, queue time, and run place.
Each retry receives a new attempt identity.
A late report cannot close a replacement attempt.
Version 1 and 2 requests retain their existing local or scaler destinations and reply shapes.
Placement messages require version 3.

Converted local candidates and fixed local waiters use the same queue order and memory planner.
The next placement pass applies approved moves.
The planner evaluates continuation memory, pressure, spacing, starts-alone admission, and head protection.
Remote selection removes the local projection before local effects commit.
It releases that waiting step's unused continuation claim.
It changes no local start spacing.
`LocalPlacementGranted` carries the existing local reservation and execution controls.
The adapter uses that grant without a second admission request.

`TokenRequired`, `TokenHeld`, and `TokenNotRequired` describe the local execution prerequisite.
`PrerequisiteReport` updates that state separately from fixed constraints.
Restart requires fresh token confirmation for requests that need a token.
A placement waiter holds no cargo token.
A step that waits for placement to choose a Mac Linux guest has the reason `MachineChoiceWait`.
Only a queue row carries it, and the Builds and Limits pages show it as `waits for a machine choice`.
`_placement_row` marks every `TokenRequired` row token-waiting, so `memory_admit.py` does not admit it.
`verify.sh` sends `--token after-grant`: it takes the token after a local grant.
Its first pass sends `TokenRequired(TokenReadinessUnchecked)`.
That pass starts nothing on natedev, so a free remote target can take the step.
The client shows no memory wait for that pass, and `verify.sh` sends the next pass at once.
Later passes send `TokenNotRequired`, because the service needs no token before that grant.
These are existing wire values, so a new `verify.sh` works with a service that started before this change.
An older caller sends `--token required` (`TokenUnavailable`) and gets no local grant until it reports `TokenHeld`.

Remote rows carry execution evidence and the assigned host.
Physical grouping includes the host, generation, PID, and start time.
Unavailable remote identity remains uncertain.
Remote memory contributes zero to local admission accounting.
A Mac host run shows on the Builds page as its Mac build row; the page hides its queue row, so the run shows once.
A `mac-linux` gate row has machine `mac-linux` after the gate consumes its launch permission.
The service sets the remote `started_at` when the gate consumes its launch permission.
The queue confirms the attempt when it receives matching execution evidence for that permission. The confirmed row has `guest_run`.
The feed adds the guest setup allowance and `query_timeout_seconds` to `started_at` to set the deadline.
Before the deadline, an unconfirmed row shows `starting`.
At or after the deadline, it shows `not confirmed`.
The Builds page shows both attempts in Running with the recorded job, unit, and caller.
The page shows the guest attempt name and `cleanup unconfirmed` above Running when the terminal report needs cleanup or both local owners end.
This also applies when the start report is missing.
The page also shows `cleanup unconfirmed` when a guest slot needs end proof for `unreachable_wait_seconds`.
The queue reads the end proof journal for the attempt before it sends a Placement recovery alert to the `build-queue-alerts` duty holder.
A `proven` or `not started` row gives `EndProofSaved` and prevents the alert, including after a service restart.
A live launch holder can still prevent settlement.
The alert names a missing Mac hardware UUID when the journal does not identify the Mac.
The alert links to one For-you action for the attempt.
The action shows `~/.claude/scripts/lib/py ~/.claude/scripts/build_targets/mac_linux.py end-guest <row-id>`.
Use the eight-character attempt ID from the alert or `build_targets.py status`.
The ID must match exactly one saved attempt, including closed attempts in the search.
The matching attempt must hold the guest slot.
The command checks that the launch holder ended.
It reads QEMU processes on the saved Mac route.
If the journal identifies the Mac and the QEMU process, the Mac UUID must match and the saved process must have ended.
For a legacy row, all running QEMU processes must start after the arm time.
The Mac UUID must match if the legacy row has one.
If the legacy row has no Mac identity, the end proof rests on Nate's hand check.
The queue uses the proof when the pending start marker clears.
The command reports whether the saved queue state still holds the slot.
The queue completes the action after it saves slot closure.
It saves pending action completions across restarts and retries failed writes on each pass.
The queue limits successful reconcile starts to one per attempt per `unreachable_wait_seconds`.
A failed start or an existing unit does not use the interval.
The queue saves each successful reconcile start in the admission state at once.
A saved start later than the current wall clock permits an immediate retry.
The queue releases the slot after it settles the attempt with end proof.
The existing outage rule can also close the attempt after a full outage and a confirmed coordinator exit.
Before launch permission, the gate saves the physical Mac's hardware UUID and the managed QEMU PID and start time.
It saves these values when the managed process serves the recorded guest.
The arm request checks the Mac UUID and checks the process before and after SSH.
If a different machine ID answers, recovery checks the recorded Mac route.
Recovery checks the Mac hardware UUID saved for the same attempt.
A replacement guest cannot release a slot when the attempt has no saved Mac UUID.
Launchd must own the only current QEMU process.
If the record identifies the saved QEMU process, that process must have ended.
For a legacy row without a saved QEMU identity, the current process must start after the last `awaiting arm` row.
An unreadable QEMU start or an invalid saved identity leaves the slot held.
Recovery records each warning reason once per attempt across service starts.
The guest on the current process's loopback port must report a different machine ID.
The manager and process must stay the same during this check.
The end proof journal records retirement as a proven end, including when recovery has only the launch record.
Recovery uses the existing run lock checks when the original machine ID answers.
The Machine cell shows one bright Apple icon with a small Tux badge.
The cell shows the unconfirmed state next to the icon. A confirmed row shows the icon alone.
The tooltip shows `Runs on` and `Targets`.
The tooltip keeps label words intact. Long values wrap or clip in the value column.
In a running row with no recorded Folder and no program memory charts, the title stays on one line, and a long title ends in an ellipsis.
In a waiting row with no recorded Folder, a long title wraps.
On a viewport 900 px or wider, a step tooltip with a Folder can grow to 36rem, so each label and the title use one line.
A step tooltip with a Folder or a program memory chart is as wide as its longest line, up to 36rem (List 1086).
The longest line is the larger of the title with its status and the widest label plus the widest value.
The title spans the label and value columns, so a long title does not widen the label column.
The title and each label stay on one line in this tooltip.
The chart draws again at the measured width, so its text keeps its size. The caption and long lines wrap inside it.
The Free label sets a floor for the chart label column, so a change to the waiting rows does not move the table columns.
The tooltip has no `Program memory` line. The color key starts the chart group. It shows `Past run · none recorded` when no run is recorded.
The tooltip fits the visible viewport when it opens, its content changes, or the window changes size.
The Running tooltip uses space above, below, or beside the rows when the viewport has room.
Machine names in the tooltip use its foreground color.
The tooltip clips content that exceeds the available height and lets clicks reach the rows beneath it.
The guest reads the gate process tree's RSS every five seconds.
The guest sends a sample on the reply pipe when the pipe can accept it immediately.
The gate continues if the sampler cannot start.
The caller stamps the sample with the natedev time and saves it with the placement progress files.
The service publishes confirmed guest memory only for the current attempt and only while the sample is less than 15 seconds old.
The feed also checks the sample age on natedev before it writes a new or retained reading.
The page displays the memory reading from the feed.
The Builds page shows the guest's measured memory in the same bar as a Mac run.
The guest tooltip shows Reading age and In queue cap `no`. The row memory bar shows the use (List 1086).
When the guest has no fresh sample, the memory column shows the row's Stage word, such as `testing`, or nothing when the stage is unknown (List 913).
Every row with no memory sample follows the same rule, and its tooltip title shows the run state. No Builds page row cell says unavailable. The Mac reading row with no reading yet keeps its tooltip status `Mac reading is old · age unavailable`.
The guest uses the same progress bar as other runs when it has a counter.
The gate caller saves the CPU count from the guest request with the placement attempt.
The vCPU column shows the count after the service confirms the attempt.
The column shows `—` before confirmation or when the count is unavailable.
The admission service reads the module counter from the current guest's placement request sidecar.
It publishes the counter before and after the guest confirms the attempt.
The Builds page uses the AWS counter format for Stage, Done, and the module count in the tooltip.
Without a counter, Stage and Done show `—`.
If a queue read fails, the page keeps the guest row from the last successful reading.
`memory_feed.step_key` uses `mac-linux` and the consume time.
The key stays the same when the queue confirms the attempt, so the tooltip stays open.
A run that the queue assigned to a scaler target, such as `claude-aws`, shows in Running too.
Its row has `scaler_run` with the target name and the state `running`.
While the scaler assignment is current, the queue keeps the natedev fallback place of the run until the remote start hold ends.
That place keeps the run's own need in the natedev room.
It is not a head hold: rows behind it start in the room that is left (List 705).
The first box log that the AWS gate pushes moves the run's cloud progress past `requesting`.
That progress, written after the launch permission, proves the start and ends the hold and the place (List 1027).
Without it, the hold ends when the run ends or `remote_start_hold_seconds` passes.
The view leaves that place out of Waiting, so the run shows one time, in Running.
The Machine cell shows the cloud icon with a small Tux badge.
One run has one box, so the box memory is the memory of the run (List 864).

The queue keeps the route, job and target on each remote step.
Without a recorded job, the queue uses the Verify verb or the request kind, in that order.
While an SSH claim holder does local preparation, Running shows one row with the repository and remote job.
The Machine cell shows the local machine icon and an arrow to the assigned target.
The Kill action uses the local build reservation.
After the local reservation ends, Running shows the remote assignment and hides the same run’s held slot.
The slot still counts toward the memory totals. Launch permission alone gives no proof that the remote worker started.
The feed uses the recorded session when the run has no unit. The step name can stand alone when the owner is unknown.
Other local rows show the current step name. A remote row can show the repository and job.
The Machine cell shows the execution host.
Without a memory sample, the chart shows the Stage word when available.
For a remote row with no sample or Stage word, the chart and tooltip show **no memory reading**.
Cloud rows keep their own status line.
The AWS gate writes the newest box `memory_used_bytes` from each pushed log into the run's remote use record.
The feed puts that value in `used` and its time in `read_at`.
The record also keeps the box CPU: the newest `cpu_busy_percent` and the mean of all samples. The feed puts them in `cpu_share` (List 1024).
The memory column shows the used bar in the same form as a Mac or guest row.
The tooltip shows `Runs on`, `Targets`, Reading age and In queue cap `no`. The row memory bar shows the use (List 1086).
The admission service reads the module counter of a consumed scaler assignment from its placement request sidecar.
The AWS gate worker writes that counter. Stage and Done show it. Without a counter, they show `—`.
The console server sends `X-Builds-Page-Version` on GET and HEAD for the published Builds page.
The server puts the same version in the HTML. Nanosecond file times distinguish writes in the same second.
At startup and on its timer, the page compares the HEAD version with its loaded version.
The page checks again when the tab becomes visible. It reloads once when the versions differ.
Manual pause and a hidden console frame stop these checks.
A speculative local parent retains its actual reservation.
The queue selects the newest eligible speculative copy by call start time, then call identity.
The watcher keeps result collection and loser stopping.
`CloudSlotWait` carries the used slots and slot limit in wait replies.
`CloudQueueRead` extends the local queue reading with cloud rows and the slot limit.
Local queue readings keep their existing wire form when no cloud row exists.

AWS admission requires the spending guard.
Each Linux caller except `verify-mac` uses the local admission and hold checks.

### Temporary build folders

`scripts.lib.build_folders.create_build_folder(request) -> Path` allocates temporary build folders.

1. `UniqueBuildFolder(prefix, parent)` creates a private folder atomically with mode `0700`.
   When another run holds the name, it takes a new name at once and does not wait for the lock.
2. `StableOwnerFolder(name, parent, mode)` retains the owner's folder, contents, and existing permissions.

`FOLDER_PREFIXES` defines each build kind's prefix.
Dynamic prefixes use an `owner` field for the process, module, review, version, or cache key.
`MKDTEMP_SUFFIX_PATTERN` defines the allocator's eight-character suffix rule for cleanup readers.
The sweep also reads old six-character shell suffixes until 2026-12-03.

`InheritedTemporaryParent` reads `TMPDIR` at each allocation.
`inherited_temporary_parent()` exposes that same rule to callers that retain their own folder creation.
`ExplicitBuildParent` retains an explicit parent.
`SystemTemporaryParent` uses the short system parent for socket and index folders.
`UnitRunParent` uses the run root in the director's session folder, from `unit_runs.new_run_root()`.
The gate checks the checkout’s `test-runs` parent before admission.

Shell callers use these forms:

1. `unique --kind KIND [--owner TEXT] [--parent PATH | --system-temp]`
2. `unique --prefix TEXT [--parent PATH | --system-temp]`
3. `stable --name NAME (--parent PATH | --unit-root)`
4. `stable --path PATH`
5. `stable --run-temp RUN`
6. `run-temp-path RUN`

The CLI prints one path on success.
Shell callers request allocation only when a stable folder is missing.
`verify.sh` first sources `invoke.sh --prepare-temp` to create a missing inherited `TMPDIR` before environment loading.
This mode uses the same allocation block as a normal `invoke.sh` call.
`unit_runs.RUN_TEMP_NAME` defines the run temporary folder name.
`staff.set_run()` stores the open run path in the director's staff row.

`temporary_build_folder()` yields a `Path` and uses the standard library's cleanup and permission repair.
Other callers retain their cleanup traps, owner records, task records, and release order.
The three shell verify allocations retain the CLI cost required by the Work Order.
The promotion check sent over ssh uses a self-contained standard-library temporary folder.
It imports no repository modules before the Mac fetch.

The director removed the unused task and scratch-parent wrappers during repair round 1.
This decision departs from Spec items 6 and 8.
`scratch.new()` and `scratch.target()` retain task registration and task naming.
`copy_record.root()` and `copy_record.copies_root()` retain the scratch and copies root rules.
The sweep reads those authorities and `unit_runs.run_roots()`.
An explicit private sweep root selects its own `copies` folder instead of the live copies root.

Stable session folders retain their short paths and mode `0700`.
The session hook defines the session temporary root.
The admission fixture uses `shared_socket_directory()` for a private subfolder of the short socket folder of its process.
The service keeps `state.json`, `queue.json`, and `view.json` in the admission folder outside temporary build folders.
`step_estimator.is_fresh_test()` and the disk sweep read `tmp_sweep.state_dir()` at use.
`tmp_sweep.TARGET_DELETES_NAME` defines the shared deletion record name.

### Machine side (`/etc/nixos`, natedev only)

Not in this repo; listed because the code here reads it.

| Piece | Setting |
| --- | --- |
| `builds.slice` (user slice, `modules/linux/development.nix`) | `MemoryMax=44G`, no `MemoryHigh`, `MemorySwapMax=4G`, `CPUWeight=20` against `app.slice`'s 100, so the sessions and their panes get the CPU first. CI's `hana.slice` sits at 5 against `user.slice`'s 100 (`modules/linux/hana-runners.nix`). Holds every recorded step's scope (`run-*.scope`), the `sccache.service` user service, and the `buildlog` unit (nightly Rust trial, `OOMScoreAdjust=200`). |
| `builds-detached.slice` | Holds detached commands under `builds.slice`, whose limits still apply. Detached Python memory appears in Other without a queue row. A direct cargo call takes the hold check and enters a new scope in the run's own slice. A cargo call in a queued step or a queued program starts at once. Its memory counts once as build memory through the step's reservation. |
| `sccache.service` | Runs the server in the foreground with `SCCACHE_NO_DAEMON=1` and `SCCACHE_START_SERVER=1` on `ExecStart` only; takes the port from an already running server on start; `RestartSec=5`. Every compile handed to sccache therefore runs inside `builds.slice`. `OOMScoreAdjust=500`, so its compiles rank with the build steps. |
| `hana-ci.slice` | `MemoryMax=18G` only, `MemorySwapMax=2G`, no `MemoryHigh`. Runners `OOMPolicy=continue`. |
| CI slot pool | `/dev/steve-ci`, 14 slots, separate from the sessions' `/dev/steve` (31 slots). Runners: `CARGO_MAKEFLAGS=--jobserver-auth=fifo:/dev/steve-ci`, `BindPaths=-/dev/steve-ci`, `DeviceAllow` `char-rtc r` and `/dev/steve-ci rw`, ordered after `steve-ci.service`. No `CARGO_BUILD_JOBS`. |
| Build and CI kill order | Build steps and sccache at 500: each step's `builds.slice` scope sets `oom_score_adj=500` before starting the step, and `sccache.service` has `OOMScoreAdjust=500`. Session processes at 200 (rust-analyzer, builds outside `invoke.sh`). CI jobs at 100: `PIPELINE_JOB_OOMSCOREADJ=100` in the runners' `extraEnvironment`. earlyoom kills build steps first, then sessions' processes, then CI, the largest first within each level; the processes `--avoid` names go last. |
| Swap and earlyoom (`modules/linux/memory.nix`) | zram (zstd, 50%, priority 100), `vm.swappiness=100`. earlyoom decides on available RAM alone (SIGTERM at 5%, free-swap thresholds 100). Its score is roughly usage‰ of RAM plus swap, plus oom_score_adj, so the kill order comes from oom_score_adj. No `--prefer`; `--avoid` takes 300 from remote access, the desktop and the sessions themselves (`sshd`, `tailscaled`, kwin, plasmashell, `claude`, the tmux server and `herdr` among them). |
| Timers | `buildlog sample` every 60 s, `buildlog disk` every 600 s, `buildlog hourly` every 3600 s. No disk-floor timer: nixos 03c7c81 removed it on 2026-11-21 (nate: no automatic deletion). `buildlog disk` runs the floor check, which alerts and removes nothing. |

The two ceilings (44G + 18G) deliberately exceed physical RAM together; decisions rest on kills and stall, not their sum.

On 2026-10-06 06:54 PDT, two hung hana tests in one local `verify.sh test` step held 11.4 GB and 15.5 GB; earlyoom first sent SIGTERM to 26 other processes, including six CI compilers (four hana CI jobs failed), and killed the tests last. `builds.slice` peaked at 37.7 GiB, under its 44G, because zram (10 GiB), sessions (8 GiB) and CI (3.4 GiB) had already taken the machine to earlyoom's 5% line.

### The verify run place

On Linux, `verify.sh` and the full CI check in `validate_ci.sh` use the same initializer in `scripts/lib/buildlog_run.sh`.
`verify.sh` calls it after detachment. `validate_ci.sh` calls it when the validation shell starts.
The initializer retains an inherited `BUILDLOG_RUN`. Otherwise it exports the shell PID and its start time from `/proc/<pid>/stat`, separated by `:`.
Every validation step inherits this identity, including commands in the repository's `.claude/config/local_ci.sh`.
On the Mac, the initializer creates no identity and reads no `/proc` data.

`queue_place.py admit` inherits the exported `BUILDLOG_RUN` through `memory_gate.sh`.
The client parses the value once into `RunIdentity` or `NoRun`.
A missing or malformed value gives the step its own place.

The first step creates one `RunPlace` with its arrival time and its `Owner`.
The service sets `order_since` on snapshot row copies from the run place.
It uses the earlier of the run time and the step arrival time.
When a returning step uses the saved rank, its first step's arrival time and PID break ties on `order_since`.
Durable waiter records retain only the step arrival time.
An absent wait retains its run identity so it can use the run place while it exists.
Each step retains its own `since` for reconnects, waiting age, token reacquisition, and AWS eligibility.
Each step also retains its own owner, episode, and reservation.
A CI step uses the same `order_since` field for its job start; see "CI cargo admission".

The service retains the run's process watch between steps.
If a run starts with a local gate request, the grant saves its queue row ID and repository name in `RunPlace`.
Each later step receives its own queue row ID.
The service uses the rank to sort queued steps of the run.
A planned run keeps its memory hold until the next grant, including a grant on another target.
The hold ends earlier when each waiting step of the run can use only another machine (see the verify run slot).
An earlier request can take the memory from a later continuation that claims a hold.
The last step releases the hold when it ends.
A caller can end its plan early. Later releases from the active reservation create no hold.
The caller's exit also releases the hold.
Requests from older callers use the 10-second gap. The run holds no CPU token during the gap.
A younger run that fits in memory can start during the gap when no step ahead of it waits.
The service logs each such grant once with both run IDs, the earlier gate's repository, and the machine.
When the run ends, waiting steps use their own arrival times for order again.
The service persists run places with waiter places through the generic codec in `state.json`.
After a restart, the service restores live run places and removes ended run places.
Older run records use empty defaults for the queue row ID and repository name.

### Waiting runs of one unit

A unit can have several waiting runs in one repository.
The start message of a detached run shows the run number, for example `20261225T082204-1464073-96dd`.
Only this number names a run in `--replace` and `queue_place.py withdraw`. A staff ID after the number changes nothing.
A run in an open shell has no start message, so it has no number. No command can name it in `--replace` or `withdraw`.
`scripts/lib/run_number.py` owns the form. It reads the number of a process from the command scope in its cgroup.
The service reads the number when the run enters the line, and keeps it with the run place and the kept place.
Without `--replace`, a new run replaces no waiting run.

1. Add `--replace <run number>` to `copies.py run` or `verify.sh` to change the tests of a waiting run.
2. Repeat the option for each run to replace.

Verify sends the numbers with its first placement request, including when it starts through `copies.py run` or detaches.
For another command, such as `cargo nextest run`, `copies.py run` keeps the numbers in a file in the private folder of the run.
`pending_replacement.py` owns this file, and `step_request` reads it.
Each request of the same run sends the numbers until the first grant of the run. That grant removes the file.
The service ignores the numbers of a run that has its place, so a repeated request changes nothing.
A refusal keeps the file, so a later step of the refused run gets the same refusal.
Later steps of a run with a grant, and a program with its own run identity, send no numbers.
A nested `copies.py run` with no `--replace` is part of the same run and can use the numbers.
If the command passes and no step of it got a grant, the run ends with `copies: --replace had no effect: this run took no place in the build queue`.
On a host with no `/proc`, `copies.py run` refuses `--replace` for such a command before it makes the copy.

With `--replace`, such a command also has a run identity (`pid:start`) in `BUILDLOG_RUN`. This identity has four more effects:

- The service can keep the run's slot between its steps.
- `memory_gate.sh` does not declare the plan 1/1 for the command.
- The build log rows have the run identity.
- If the command runs `verify.sh` two times, the first call ends the step plan of the run, so the second call keeps no slot between its steps.

The numbers do not change the command match, the build key or the saved result.
The option works in each line, the AWS line included.

Each number must name exactly one waiting run of the same unit and repository.
If any number fails this check, the service refuses the new run before it enters the line.
The runs of one detached command share its number. After one of them gets its first grant, `--replace` refuses the number.
`withdraw` refuses the number only while one of them works now.
After the started run of the command ends, the number names the run that still waits, and both commands take it.
A refused Cargo step or direct Mac run prints the reason of the service one time and ends with status 2.
A direct Mac run with `--replace` sends its local part, because the service gives a place only to a request with one.
The `macos` fact keeps the run off this machine.
A direct Mac run that a newer run replaces prints that reason one time and ends with status 2.
The new run takes the earliest place of the named runs, regardless of job.
A run with no job, such as a plain Cargo command, has a unit place only when it uses `--replace`.
Another run can replace it while it waits. It keeps no place when it fails.
Each old run ends with `Replaced: a newer run of <unit> took the place of this run.`

At the first wait, the copies client reads the queue view once.
It shows the total number of waiting steps and the other waiting runs of the unit in the repository.
Each entry gives the run number, job, place and the message `Submit with --replace <run number> to keep place <N>.`
An entry has no such message in these cases:

- Its run has no number.
- Two of these runs have the same number.
- A running step of another run has the number.

The withdraw command follows when at least one entry has a run number.

Use `queue_place.py withdraw <run number>` to remove a waiting run or a kept place of your unit.
The command sends a `RunWithdrawRequest` with the service account.
A run between two steps is a waiting run. A run works while it holds a grant, a machine, its Mac Linux guest or its AWS place.
The service frees the memory and the verify place of the run at once.
The next step request of the run gets the refusal. Its process then ends and releases its numbered copy.
The same number removes a waiting step outside the unit line, such as a plain Cargo command or a launch.
The service finds the number in the command scope of the process.
A run with an identity can also leave between steps.
Without a run identity, the service refuses only the withdrawn step. The script can request a new step.
A withdrawn run ends with `Withdrawn: <unit> removed this waiting run with queue_place.py withdraw.`
For a kept place, use the number of the failed run.
The service records the unit and command when it removes the place.
The service refuses a run of another unit, a run that works now or an ended run without a kept place.
If the number names more than one waiting run or kept place of the unit, all of them leave together.

A failed run keeps its place for the next run with the same unit, repository and job kind.
If several runs match, only the oldest takes the place.

### The admission service

`scripts/build_queue/admission_service.py` is the only live admitter. Its epoll loop owns the queue and reservations.
`admission_protocol.py` defines every request and reply. `admission_client.py` handles connections, retries, wait output, and bounded queries.
`step_estimator.py` owns the estimates. `admission_records.py` owns the shared records, configuration, and wait phrases.

Each Builds page row and each queue wait line shows `<owner>: <what>`, such as `nateroids: nextest`.
`snapshot_codec.row_text(owner, what)` is the one function that makes this text.
`snapshot_codec.ROW_SEPARATOR` is `: `. A row with no usable "what" shows only the owner.
On the Builds page, `queueRowLabels` in `memory_live.html` gives the row start and the small line under it. A row with a unit starts with the unit.
A unit at the row start always shows in the unit color, by its role, also when it has no staff entry. `StaffNames.unit_open` makes the opening tag of that span with `role_span_open`, the same code as `StaffNames.html`. The feed sends it as `unit_open`, and `staffNames.unit(text)` in the shared script adds the name.
A row with no unit starts with its owner. Mac rows carry the owner and step in separate fields.
For other rows with no unit, the text before `: ` gives the owner. The text after `: ` goes in Step.
An owner with a staff entry shows in its staff color. An owner without a staff entry shows in plain ink.
For natedev and Mac CI, the feed sends the showrunner from the text before ` CI` in the `ci_label` setting.
The current setting gives `hana`.
A CI row shows the step in the heading, for example `CI nextest`, and `hana` below it.
The runner and job appear only in the tooltip title.
Other rows with no unit leave the small line empty.
The "what" is the caller's own text when the request identity has a `what` field, and else the step name. `mac_queue_run.py` writes its `--what` text as the `what` field of the `--assignment-file` JSON, next to `episode` and `pid`. `place-step` reads that field before placement and the queue record keeps it, so a Mac run row shows, for example, `cargo-liner: run 6 installs`. An assignment file with no `what` keeps the step name.
`snapshot_codec.owner_name` gives the owner of local, remote, and cloud rows in this order.
1. The recorded unit, then the staff unit.
2. The staff showrunner, or the session name for a session with no production.
3. The fallback names from the caller.

Mac rows use this owner lookup order.
1. Use the submitting session or source checkout from the placement. After the placement ends, use the completed Verify call and its host. A known Verify call that is not yet in SQLite shows `unregistered session` until the next refresh after the index update. The steps below do not apply to it.
2. If there is no source record, use the Mac process session or checkout to find the staff owner.
3. If the Mac staff lookup gives no owner, use a claim that matches the checkout or submitting session.
4. Use the checkout folder name if the staff owner is unavailable. Prefer the source checkout when available.

A CI row uses `hana CI` as the owner.
A gate job that the feed cannot read shows only its owner, from `owner_name`, on a local, remote or cloud row.
So each of these rows removes the showrunner prefix in the same way, for example `merge-gate` for `sdlc-merge-gate`.
`queue_wait.QueueRowName.owned` and `memory_feed.row_name_parts` use `row_text`, so the name and its parts agree.
An absolute repository path does not supply a project name.
Matching and history retain the original step name.
The queue omits a live unowned scope when its run has no reservation and keeps no memory.
A run with a memory hold shows through that hold.
One run has one row. When a run's current step runs on another machine, the view leaves out the run's natedev scope row, and only the row on that machine shows.
A live run that is really between steps and has no memory hold or step row shows as its own row, with its owner and the detail "between steps".
The "unowned processes" group holds only processes with no live run.
The services block and the block for processes from ended builds remain visible.
The memory page keeps this memory in Other.
`memory_admit.py` owns the readers, pure admission rules, projection, and finalizer.

[Free memory, head protection, and step slots](#free-memory-head-protection-and-step-slots) defines the room, keep-asides, and cap.
The first two minutes use the same calculation. A run never counts its use twice.
The display shows zero room for a shortfall. The cap explanation shows the shortfall.
These readings never reduce a promise from history.

Waiting steps follow the order of their group, arrival times, and PID before the service applies moves.
A step that waits for memory holds back all later local steps, also a later step that fits in the room.
A step that also waits for a GPU test slot holds back only its repository.
The first step starts without sufficient room only when its need is above total memory less the safety reserve and nothing else runs.
Readable host memory, clear readable pressure, and a current estimate remain necessary.
New starts have five seconds of spacing through `recovery_start_seconds`.

An ended step with another planned step retains its slot until the next grant.
The service restores a planned slot when a restart completes a saved release.
A request with no plan retains its slot for `next_step_gap_seconds`, currently ten seconds.
A continuation reuses that slot without start spacing, even under pressure.
A larger continuation requests only the extra memory before waiting runs.
That extra requires sufficient room and clear readable pressure.
The run's process exit releases an unused slot. The deadline also releases an unused slot with no plan.
A closed connection ends its wait and releases its claim. A planned slot remains available to the run.

Every pass reads one `MemoryConfig` from the `memory` group in `config/build_admission.conf`.
`read_admission_configuration()` returns `UsableAdmissionConfiguration` or `UnusableAdmissionConfiguration`.
`read_memory_config()` resolves each key through `ConfigRead.origin()` once.
It collects recovery diagnostics and emits them only after a successful read.
Estimates receive the cargo peak and history factors from that configuration.
A recovered setting remains usable and produces one warning per process.
An unavailable setting stops grants.
The following paths check the watched sources before they can return a refusal for an unusable configuration.

1. An admission pass checks before it can refuse admission waiters or Verify run slot waiters.
   A `ServiceEstimateRequest` runs that pass before it can return the configuration refusal.
2. A `VerifyRunSlotRequest` checks before it processes the request and any Verify run slot waiters.
3. `ViewRequest`, `ExplainRequest`, and `MineRequest` use the check in a pending pass.
   With no pending pass, they check the sources before returning a cached configuration refusal.
4. The request size limit path checks before it can refuse an oversized request with the configuration error.
   That path uses the configuration error only before the first usable configuration read.

A configuration refusal reports the configuration read error.
The service listens during a refusal and watches the nearest existing configuration directory.
`scripts.lib.inotify` reports directory replacement, permission repairs, completed writes, and overflow events.
Each relevant event re-arms the watch before a configuration read; no stamp filter discards repairs.
Watch registration tries each ancestor and tolerates filesystem errors.
When no ancestor accepts a watch, the service retries after the last usable source-check interval or the protocol cleanup interval.
Only configuration resolution decides usability; watch errors do not stop cleanup.
The service retains the last usable `MemoryConfig` for transport bounds, timers, and replay retention.
Cleanup requests have bounded strings and a protocol size limit, independent of the configured request limit.
Persistence reads no admission configuration.
Program places retain their acquisition configuration for reservation endings and scope cleanup.
Standalone cleanup uses the timing saved with its grant, or the fixed protocol timing when no saved timing exists.
The service removes its AWS queue snapshot during a configuration refusal.
The pass uses that policy for readings, decisions, and explanations. Its stored inputs preserve the evidence for counterfactual release advice.
Queries project the stored `PassResult` through `queue_read_from_pass`. A release marks the stored result stale; the next query computes its evidence once without granting a step.
`queue_read()` supplies one `QueueRead` for the complete queue page.
A failed query raises `AdmissionUnavailable` within the query bound. Commands print `build queue: admission service unavailable: <reason>` and exit 2.
`/build:page` shows running and waiting steps, memory use, wait reasons, moves, and cloud slot counts.
The Builds page shows the saved Mac idle alert first, in red.
The feed reads it through `mac_idle.view_alert_line()`, which also checks the live Mac state, and sends its text in `mac_idle_alert`.
An empty value hides the alert on the page.
`enabled.<machine>` in `build_targets.conf` is the switch for a machine (List 2531).
An off switch stops new work and notices.
List 2949 permits alert 76 when an off Mac answers after a failed probe.
The senders that read it through `mac_test.machine_switched_off` are the machine watch, the Mac idle watch, the `hana_shot` Mac lock push, and the Mac disk floor push of the lint sweep.
On: a machine that does not answer is an error, and the machine watch reports it. The Alerts page row Machine down turns that report off for every machine.
The default is `on`.
`off` stops a new push only. A push that was already sent can repeat until its alert clears.
The Builds page continues to use the saved alert.

The Machines page shows and saves the lane limits and the target switches.
`docs/as-built/builds-aws-target.md` describes its controls.
The shared AWS gate limit covers scaler assignments and direct cloud reservations.
The configured default scaler route serves `claude_commands`.
The total Hana lane and the GPU test lane each default to four across all regions.
AWS also applies `hana_gpu_runs_per_region`, which defaults to one, in each region.
Each save of a lane limit or a target switch includes the displayed value and the requested value.
The console checks the displayed value under the settings journal lock before it writes the new value.
If the value changed, the console returns the current value and leaves it in place.
A kept claim (`mac_test.run_is_kept()`: the leftovers of a stopped run) still counts in the Mac limit.
The feed rebuilds the target switches when the file stamp of `build_targets.conf` changes.

A waiting step's hover puts each field on its own line: the wait time, the reason, and `Runs on`.
`Runs on` is one line that names the targets that can take the step now.
A local wait can list both natedev and the Mac, either machine alone, or neither machine.
`MacRoutes.fit()` in `target_availability.py` gives the Mac answer, and `memory_feed.local_runs_on()` makes the line.
A waiting row with several candidates shows why each machine must wait.
The feed reads the published placement evidence and uses the local memory decision only for a candidate with the `local` provider.
When natedev must wait for an AWS answer, the row shows that wait as the reason for natedev.
The row and its tooltip show the local memory wait before the other machines, even below the first row.
The candidate note omits the same memory wait and keeps other restrictions on natedev.
The hover table shows the reason for each machine, including natedev.

| Row reason | Text for a follower |
| --- | --- |
| `natedev: needs 15.2 GiB of memory; 9.5 GiB is free` | `which waits for memory on natedev` |
| `natedev: memory pressure` | `which waits for memory pressure on natedev` |

A retry after a memory stop has its own reason.
When a current Mac assignment blocks a candidate with an overlapping scope, the candidate names the run that holds the assignment.
The reason marks cleanup when the submitting owner has ended or the final report shows pending cleanup.
The queue sends the same reason to `PlacementWait` and the waiting row, including rows with only a Mac candidate.
Publication checks that the assignment still holds the Mac. Settlement clears the reason before the next placement pass.
A candidate can show a busy hold from an earlier waiter. Retry decisions and Mac busy holds use the original eligibility.
The note and hover use the same wording for AWS spending limits.
A spending limit wait reads, for example, `aws: the daily spending limit has no room for this gate now` (List 3070).
The wait means that this gate does not fit in the limit now. A gate that ends early frees its reserve, and a waiting gate can then start.
Claude gate rows show the reason for each excluded machine in the existing Because field.
The feed reads the gate's target selection and the queue's eligibility for each candidate.
The feed keeps a busy candidate in the waiting row and shows its reason.
The feed omits candidates with a `FixedExclusion` from the list of machines.
A running gate shows its actual machine in the Machine column.
For scaler and legacy AWS gate rows, the feed reads `launched_at` from the box's `launch.json`.
The field holds the AWS `LaunchTime` in epoch seconds.
The feed uses `aws_launch_clock_tolerance_seconds` in `build_queue.conf` to check launch times ahead of the feed clock.
The feed omits elapsed time beyond that limit.
It calculates `launch.elapsed_seconds` from the launch time and the queue snapshot time, with a minimum of zero.
The feed uses local files for AWS launch timing and prices.
The Cost cell shows `—` when the launch time or price is missing.
A named module gate that uses a parent reservation reports `GateTargets` from the gate process.
The parent row shows natedev while the reporting socket is open.
The Because field shows `runs on the machine of its main run` for Mac Linux and AWS.
The queue restores the parent's targets and reasons when the socket closes.
The queue groups a wait for one remote gate target with that target.
When memory holds the first step in line, its hover adds a `First in line` table.
The table starts at free RAM and subtracts each term that is not zero: the safety net, swap coming back, build reserved, and RAM held for other waiting steps.
It ends with free and the need.
`queue_evidence.room_terms()` gives the memory amounts to the Builds page.
The memory bar divides the machine's RAM into three groups, in this order:
1. Builds: build tools, queued builds, and hana CI.
2. Free RAM: build reserved, free, and system reserved. System reserved is the safety net and swap coming back.
3. Everything else: the desktop, agents, other programs, the kernel, the cache, and RAM that is not attributed.
Brackets above the bar name each group and the three parts of free RAM.
A bracket under the bar shows the queue cap, from 0 to the end of free.
`RamBlocks.cap_bytes` is that cap: builds, build reserved, and free. The page's taken amount is the cap less free.
The hana CI amount is its swap-backed use from `ci_cap_use`, the same amount that admission counts.
The legend shows each group under its own heading, and the queue cap rows sit under Builds. The key for waiting steps and build progress sits at the bottom of the Running and Queued card, under the chart it explains.
The status line under the free amount names one cause, in this order:
1. An unavailable reading.
2. Memory pressure.
3. Nothing free: a shortfall, or reserves that use all free RAM.
4. The GPU test slot. When free does not cover the step's need, the line also names the need and free.
5. One running build that leaves too little free.
Use `/build:page` for the queue view and admission evidence.
Use `/build:move <position|session|folder> [--place <n>]` to move one waiting run to a named place with nate's approval.
`queue_evidence.py` formats the recorded memory amounts for the Builds page and memory reports.
Admission and release calculations remain in `memory_admit.py`.
The codec supplies an inactive legacy `QueueInputs.override` field for pinned clients.
An expired estimate requires a client refresh through the service.

| Request | Result |
| --- | --- |
| `admit` | Wait, refusal, or a durable grant with reservation id, `.max`, `.wave`, and sampling context |
| `launch` | Wait, refusal, or launch permission without a reservation |
| `release` | Finalize one reservation |
| `width` | Record the requested test width |
| `token_wait` | Finalize a reservation and preserve its queue place |
| `view`, `explain`, `mine` | Read the stored pass |

### Approved moves (List 408)

`/build:move` selects one waiting run or one kept place by position, session, or folder.
Each selector needs the complete published queue view.
The command uses the place numbers on the Builds page, including kept places.
A GPU safety floor wait has no place number.
The command refuses a session or folder selector that matches such a wait.
The command appends one record to `admission/queue_moves.jsonl` under a file lock, syncs it, and prints its id.
The command uses no service socket.

A record is one of three actions in `approved_moves.py`:

1. `MoveRun`: the run's queue key, its place when recorded, the approval, and `to_place` (`--place`, default 1).
2. `GrantMoves`: a staff id, its units, a start, an end or a count, and nate's words.
3. `RevokeGrant`: the grant id and nate's words.

A move's approval is nate's words (`--words`) or a grant in force (`--grant`).
A plain shell without words stores `typed by nate in a plain shell`.
`queue_command_actor()` uses the first available value from `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, and the default `user`.
The record includes the actor and the staff ID if staff identifies the actor.
The command uses the recorded unit of a waiting step.
If the step has no unit, the command checks the session's staff record.

Each pass reads new records in file order before it orders the waiters.
It saves the byte offset, the applied moves, the refusals, and the grants in `state.json` (`moves`).
A restart resumes at that offset, so no record applies twice.
An applied move pins the run with the same drop and pin as a page drag to that place.
`to_place` counts the numbered rows of the Builds page. A place past the end puts the run last.
A move stays in the group of its run: merge test runs come first, and all other runs come after them (List 1670).
Each new step of a Merge first change gets one approved move to place 1 from the service, with the words of that order.
Before the first published line after a restart, the count uses each run that has not started.
A new move of the same run replaces its earlier move.
The move ends when its row starts or leaves the line.
A pending remote start keeps the move note and refusal while the hold keeps the row in the line.
A replacement run takes the place, its pin, its followers and its move note.
The refusal ends with the previous run. A pending move for the same queue key can apply to the replacement.
Other runs of the same unit keep their places.
The Builds page tables have no Moved column (nate, 11-30, List 919).
The service ignores a move if the run already left the line.
The service refuses a move for these reasons.

- The run lost its start and keeps its place at the head.
- The move has no words of nate.
- The grant is unknown, revoked, ended, not started, out of moves, or names another agent or unit.

The revoke command checks saved grants and pending records.
It exits with status 3 without a record for an unknown or revoked grant.

A grant with a count debits one move in the same state write that applies the move.
The Builds page shows the saved time of each pending record and the reason for each refusal.
A refusal stays on the page only while the run or kept place waits, including after a restart.
A later record that the service applies for the same actor also clears the refusal.
An applied move shows on its row as `moved to place <to> from place <from>`.
The hover adds the time, the agent, and nate's words. The note leaves when the move ends.

Mutation requests have replay ids. The service persists each terminal reply before delivery.
A replay returns the same reply. Live grants remain in the ledger until their reservation ends.
Ended replies expire under `replay_retention_seconds`. Wait replies remain only on their connection.
Each state write also removes an ended placement episode: no current attempt, an owner that is not live, and no request or attempt report newer than `ended_placement_seconds` (600 s).
It removes the request and every closed attempt of that episode.
`Wait` carries the decision, readings, need, policy, and `ConfigurationDiagnostic` records from the same pass.
Client commands print each recovery warning once per process.
Unavailable settings produce refusals rather than replacement policy values.

### Durable state and lifetime

`admission/state.json` holds reservations, waiter places, episodes, moves, queue pins, start spacing, and the replay ledger.
It also holds placement requests, assignments and current attempt keys.
Each change that a restart needs is on disk before the reply.
A new caller version, or a newer estimate time of a waiting request, starts no write by itself (List 203).
The next send of that caller gives both again. They go to disk with the next write, and always before a reload.
`admission/episodes/<episode>` holds one line for each placement request with a safe name. The wait of that request (`verify.sh`, or `queue_place_step.sh` for a direct command) compares this line, so a change wakes only its own run.
The line has one of these forms:

- `waiting <kind>`: the service changes the line when the kind of the wait changes, or when the run must ask. The kind is `memory`, or the resource name of a placement resource wait. The line has no reason, holder or position.
- `waiting`: only a new ask moves the run on. The reply is not a wait, the placement ended, the estimate expired, the estimate of a build step is older than the build history, no queue order holds a fresh test, or the queue configuration is unusable. A new episode also has this line until a pass names its wait.
- `assigned <provider> <target>`, or `available <provider> <target>` while the attempt may start.

A short passing reason (start spacing, ready) keeps the line of the wait, also a bare `waiting`.
A `verify.sh` run that gets such a reason in its reply asks again after the short wait time, so its wait text does not keep the old reason.
A direct command keeps the text of its last ask until the next ask.
The service replaces a file only when its line changes, and removes the file of an ended request. A restart keeps the line of a wait.
`SavedPlacementAssignment` retains assignment state, launch permission, exact provider reference, consumed holder identity, and retry decision.
It also retains a terminal report intent until fresh provider evidence permits settlement.
The consumption ledger key contains the episode and attempt, independent of the transport request id.
The ledger stores status, never a replayable authorization.
Current attempts retain their ledger entries through the existing replay retention path.
A pruned or unknown attempt cannot create another permission.
Restart restores unconsumed and consumed attempts without changing their identities or queue times.
Only checked local submitting owners receive process watches.
Remote execution identities retain their host and generation, separate from those submitting owners.

Each provider evidence key includes the session, destination, scope, command policy and configuration generation.
Each background reader publishes immutable evidence through the service wake path.
A reading that repeats the refusal before it, with only a new observation time, does not wake the loop.
The next due pass reads it. A changed answer, an allowed host, a dispatch reading or a Mac Linux guest reading still wakes the loop at once.
A natedev reading lives two `waiting_pass_seconds`, so it does not expire before the next reading arrives. Each pass also reads the natedev holds itself.
An AWS availability reading keeps the last run history of its thread while the launch journal version and the rows in the run window stay the same.
The loop takes no provider lock and performs no remote probe.
Evidence expires after the existing waiting poll interval plus the target probe timeout.
Stale evidence prevents a new decision that needs it; it never releases a provider claim.
The Mac Linux worker keeps the last placement probe result for each pair of SSH hops and guest account.
The worker records an answer for a commit or an empty guest main branch.
It records no answer for a timeout or an unusable reply.
An inner SSH refusal still counts as no answer if the next SSH launch fails.
The last completed placement probe supplies the result.
The worker keeps the result across switch changes and removal of a policy key.
An off, blocked, busy, or backoff reading leaves the result as it is.
Skipped probes, bundle probes, and end-proof probes leave the result as it is.
When the reading expires, a last result of no answer keeps natedev available.
The service keeps one deadline per waiting episode and Mac Linux destination.
The service sets the deadline with its monotonic clock when placement gives `EvidenceNeeded`.
If placement still needs evidence at the guest probe time limit, it can choose natedev.
A different placement answer clears the deadline.
The service also clears deadlines for episodes that are no longer active.
Mac and SSH records retain their claim id, episode, attempt and submitting session through adoption.
Release compares the exact claim identity under the provider lock.
Native Mac and mac-linux each allow one claim per repository across all its checkouts.
Mac Linux claims use a separate file in the Mac claim directory.
Adoption and cleanup can still use saved numbered claim files.
The Mac resolves the repository before it takes the claim lock.
A stop signal ends the wait of a queued Mac command for this lock (`mac_run.repository_claim`). The claim itself completes before the signal acts.
The key follows local clone origins to the upstream repository. Git alternates supply objects only.
The Mac runner reads the step history key from the submitting checkout. This read includes Git worktree URL rewrites.
The Mac runner uses the shared origin to find the mirror and set the claim key.
Each new work claim saves its claim key, history key, claim file, mirror name, and start fence directory.
The key determines the file name for a new claim. The mirror name identifies the directory the runner uses.
The runner, release, cleanup, and execution observer use the saved identity. Handoff retains the reservation file and its start fence.
A handoff can adopt an exact cleanup claim after the checkout is gone.
A legacy Mac claim with no key blocks all repositories. Any Mac caller can take the exact claim for cleanup after the saved owner ends.
A claim without a proven mirror or history key authorizes cleanup only.
The runner takes the execution lease before it replaces an incomplete local reservation.
The claim child publishes the replacement and removes the old reservation under one provider lock.
The runner keeps the execution lease through the run.
Cleanup uses the saved mirror lease when the claim identifies the mirror. Otherwise, it takes the host lease and counts processes in all mirrors.
The idle watcher reads an expired remote claim again under its cleanup lease before release.
If a cleanup lease cannot open or its mirror root is invalid, the watcher skips that claim for the current pass.
Shell and Python runners take a shared host lease before they take a mirror lease.
The host-wide count sends no process signals. Unrelated mirror work can keep the claim pending.
The Mac build log and the queue use the same Git root key for history when a repository has no origin.
Held slots and waiting extras remain in memory. A restart removes them and retains the run's queue place.
The service replaces this file atomically. Reservation records retain accepted needs, run identities, scope paths, and finalization intent.
Width and call absence use named variants. `RequestedTestWidth`, `UnspecifiedTestWidth`, and `NoTestWidth` describe the width.
`CallRecord` and `NoCallRecord` describe the call.

`reservation_stem` gives each grant its `.max` and `.wave` paths. `invoke.sh` uses the grant's paths and sampling context.
The sampler reads no reservation file. It marks the nextest test phase through `record.py test-phase-context`.
The service watches owner pidfds and scope events. A populated scope retains its accepted need after its owner ends.
An empty scope and ended owner permit finalization. A reused scope path gets a new watch.

`finalize_reservation` is the one finalizer. `StateIntents.save` persists its evidence before the history append.
The finalizer matches `reservation_id` to prevent a duplicate history row after a crash.
`StateIntents.clear` removes the reservation after the append. Startup completes any saved intent.
A release writes `state.json` two times. The intent save also writes the ending, which `_end` holds in memory until then.
`clear` changes memory only. The last save of `_end` writes the removal and the reply entry together.
A stop before the intent save leaves no ending: a live caller repeats its release, and a gone caller's step ends as `owner_gone`.
A release that fails with an error before the intent save writes its ending, so a restart finishes the step.
The finalizer records completed measurements for history. A first-step handoff records none: its peak is the preparation, not the step. Release creates the run slot without changing the accepted need.

At startup, the service reads `admission/state.json` if it exists.
If the file is absent, the service saves its initial state.
There is no admission lock.
`hold_enforcer.admitted_processes()` reads durable grants through `admission_state.read_state`.
Importing `build_hold` or `build_targets` does not load the admission service.
`admission_state.py` defines `ServiceState` and `read_state`.
The service imports `argparse` inside `main()` and the reading alert message helpers inside `deliver_reading_alert()`.
The service publishes `admission/queue.json` and `admission/view.json` atomically through `scripts/build_queue/queue_snapshot.py`.
`SnapshotFile` writes each file at most one time in each `waiting_pass_seconds`.
A state that comes sooner waits for the end of that time, and only the last waiting state is written.
A stop or a reload writes a waiting state at once.
No program decides a start or a release from the contents of these two files.
The pass stores the current input event count with its placement waits before it replaces the view file.
The file holds the publication time, `fresh_until`, and the encoded socket reply.
`fresh_until` adds the longest configured pass interval or minimum pass gap, and one `waiting_pass_seconds`, to the publication time.
The service makes the text of the view only for a file write or for a socket request.
A socket `ViewRequest` returns the last published view without starting a pass.
Consuming a Mac Linux permission advances the input event count and marks the pass stale.
The next eligible pass publishes the guest row.

The Builds feed reads `view.json` and uses its publication time as the data time.
The page shows `Late` when the time since `fresh_until` exceeds `status.builds.age_limit_seconds` in `config/console.conf`.
A missing or unreadable view file gives the queue read error.

The service saves a `HeldPlace` when a failed run qualifies to keep its place.
The record keeps the failed step, the run identity, its targets, and the expiry time.
An older record can omit the failed step.
The record also keeps a queue id and the session and folder of the failed run's caller.
The view uses the arrival time of each kept place to put it in the waiting order.
A move can change the position of a kept place or a waiting step (List 835).
The next run with the same key takes the kept place and inherits its pin and move note.
The refusal for the kept place ends at this transfer.
A `KeptPlaceEndRequest` from the service account ends one kept place by its queue id (List 1010).
`admission_client.end_kept_place(kept_id, actor, words)` sends it; the Builds page Kill uses it.
The request needs an actor and words. The `held_place_ended` line in `queue_times.jsonl` adds `killed_by` and `words`.
A kept place that is already gone gives `Refused`.
The service supplies the full waiting order for moves, including waiters without a display name.
The Builds page uses that order to number the preview and the confirmed move.
The Builds page shows the unit in its role color in the row label.
The Machine cell uses the same dim target icons as a waiting row.
The deadline cell shows `until HH:MM` in the user's time zone.
The row has no reorder control or memory bar.
The hover shows the failed run, step, failure time, and deadline.
The hover includes the time zone in the failure time and deadline.
The hover shows the match rule for the saved job.
`build_move.py` finds a kept place by number, session, or folder.

The snapshot contains the pass readings, its policy, and the remaining waiters.
The AWS controller reads this snapshot without a live queue request.
It refuses a start when the snapshot is missing, stale, or incomplete.
Queue views continue to use the service.

### Queue lifecycle and calibration

The service records queue events in `admission/queue_times.jsonl` through `append_queue_time`.
The same record holds Cargo, `test-affected`, and `gate` steps.
The append function locks the file and removes incomplete rows before an append.
At 8 MiB, it retains the newest events from the last 14 days in less than 6 MiB.

1. `admitted` records the original arrival, admission time, wait seconds, need, need source, `is_head`, and `passed`.
2. `left` records a cancelled waiter or a waiter whose owner is gone.
3. `ended` records the reservation's end time, outcome, end kind, and sampled peak state.
4. `token_gap` records when the step left for tokens and when it returned to the queue.

`is_head` is true when the step was the first queued row in queue order.
A token-waiting row is not a queued row.
A false `is_head` does not show that the step went past a row that waits for memory.
The first queued row is often a step that waits for its repository run limit.

`passed` is a `PassedRows` object. It counts the earlier rows that the step went past, by cause.
`passed_rows` reads the walk of the pass that admitted the step.
The walk records on each row that its own repository holds it, as `HeldByRunLimit` or `HeldByGpuSlot`, so `passed_rows` does not repeat rule 8.
A row that the same pass admits is not a passed row.
Each passed row has one cause. The first cause in this list that applies is the cause:

1. `run_limit`: the row waits for its repository run limit, or waits behind such a row (rule 8).
2. `cargo_token`: the row left to wait for the Cargo token.
3. `other_machine`: the row is not routed to natedev, or a remote start is pending for it.
4. `gpu`: the row waits for a GPU test slot, or waits behind a row that waits for that slot (List 5996).
5. `folder`: the row waits for a busy Cargo folder.
6. `memory`: any other held local row.

The walk never starts a step past a local row that waits for memory, so `memory` is always 0.
A nonzero `memory` is a walk fault.
A cloud admission is not in the local walk and has no `passed`.
`read_queue_lifetimes` reads a row without `passed` as `PassedNotRecorded`, not as zero counts.

Each event identifies the logical step by `pid`, `start_time`, and the original `since`.
Each admission and end also identifies its reservation interval by `reservation_id`.
A token wait ends an interval with `TokenReturn`. It does not complete the step.
A first-step handoff ends its grant with `HandOff` and outcome `handed_off`. It ends this run's lifetime but does not count as a completed step; the command's own admission has its own lifetime.
A normal end uses `StepEnd`. An exit before a positive sample records `NoPositiveSample`.
The saved finalization intent retains the facts for the end event across retries.
The event identity prevents a retry from publishing the same end twice.
The service saves pending admission and cancellation facts with each durable state transition.
One lifecycle outbox publishes these facts after the state write and during restart.
Reservation removal and removal of its non-token place use the same state write.

`read_queue_lifetimes` joins these events into `QueueStepLifetime` records.
Each record retains its reservation intervals, token gaps, and final end state.
Memory wait includes the first wait and each wait after a token returns.
It excludes the token gaps and running time.
A missing return time gives `MemoryWaitIncomplete`; an unfinished step gives `StepStillOpen`.
The Phase 16 comparison is due 24 hours after these lifecycle records reach main.
It compares Cargo waits and pressure holds with and without overlapping gate intervals.

`head_policy` resolves the deployed head rule and ordered walk from one frozen snapshot.
Admission, queue readers, blocker searches, and release searches use that result.
The head keeps its accepted need while it waits.
While the head waits for memory, no later local step starts.

The Phase 20 calibration has insufficient evidence.
The calibration requires seven days under the deployed Phase 39 configuration.
The phase review found no eligible days or cohort budget after that deployment boundary.
Recorded wait minutes, replayed wait minutes, and their ratio are unavailable.
The main reference has a 24 GiB build budget; this is not a calibration cohort.
The comparative replay does not run. The capacity rule is not adopted.

### Estimates and keep-asides

The client imports `step_estimator` inside `step_request`. It calls `step_estimate` before admission and after `EstimateExpired`.
`system_clock.py` owns the shared `SystemClock`. Cleanup commands load no service or queue view.
Before each new build estimate, it reads `build_history` from the service, then reads history.
`StepProfile.build_history_generation` keeps that generation through reconnects and delayed replies.
The service grants a build only when its estimate generation equals `ServiceState.build_history_generation`.
A missing generation or a different generation gives `EstimateExpired`.
A matching pending finalization also gives `EstimateExpired` until history publication finishes.
`StateIntents.published` advances the durable generation after the history append and before intent removal.
A publication retry also advances the generation. The service never prunes or resets the generation.
A refresh uses the open admission connection. An unregistered client uses a read-only `build_history` query.
A pass retries a retained finalization intent even while its owner remains alive.
It preserves the first `since` and episode across refreshes and reconnects.

With `--wait-events`, the client emits `first`, then `holder <json>`.
It emits another holder event only when the holder changes.
The JSON identifies a session (`kind`, `session_id`, `session_name`), a unit (`kind`, `unit`), or no holder (`kind=none`).
The pass records the holder in `AdmissionWaitSnapshot.holder`.
An order hold names its protected waiter, including a continuation that requests extra memory.
A room wait names the run with the largest recorded charge, including held slots.
A held slot keeps the run's recorded unit after its reservation ends.
The charge uses grouped swap-backed use and the current keep-aside.
Unavailable run use retains the full keep-aside charge.
Unregistered CI jobs never become holders.
Pressure, unreadable host readings, start spacing, and estimate refresh report no holder.
The holder defaults to `NoHolder` when an older service omits the field.
An older client ignores the added field and keeps its wait.
At a service restart, the client reconnects with the same episode and arrival time.
It prints `admission service restarted; waiting again` once when the connection closes.
The existing unreachable limit still applies until a valid reply arrives.
`QueueInputs` and the queue snapshot version remain unchanged.

A fresh nextest estimate expires after one running-pass interval. Other history estimates expire after `estimate_refresh_seconds`.
A program uses its history estimate and refreshes it under the normal estimate policy.
The gate reads `program_first_peak_gib.gate` at use. Its first need is 4 GiB.
Legacy gate peak records do not size that need. A matching anonymous progress profile supplies the first pass's look-ahead window.
The gate removes its progress counter before reruns, which keep the full need.
The gate progress profile key includes `shape` (`tests` or `types`).
Earlier profiles do not match, and nightly runs use separate profiles.
It reads `gate_memory_limit_gib` when the gate starts; the initial value is 4 GiB.
The governor bounds module starts when a CPU slot is free; with no job running, it always permits one job.
Memory peaks do not kill jobs or fail the gate.
The gate reports its first need as a fallback and explains any matching anonymous progress window.
The queue model reads the step names once from `config/build_steps.conf`.
Renderers use its `StepNames` value without file reads.
Other sentences read the step names when they need the text.
The Builds page uses the configured step name, including `test affected` for `test-affected`.
`step_promise` gives every admitted step a `LifetimePromise` until it ends.
The run calculation uses the accepted need before tests start.
For nextest, an observed test phase can select the frozen test-phase need instead.
With a current swap-backed reading, a Hana test step that is not proved fresh keeps its accepted need while its counter shows a compile.

Other programs retain `HistoryPeakSizing` and `program_peak_estimate`.
Cargo estimates separate compile history from no-compile history.
`index_step_evidence` joins each anonymous peak by host, call id, and step.
`StepEvidence` keeps its shape and compile count independent.
For a test step (`TEST_STEPS`: `nextest`, `test`, `t`) or a `check` step, it also keeps the decoded argv as `arguments`.
`history_selection` reads it for test steps, and `same_check_targets` reads it for check.
`history_selection` gives each anonymous row its package, scope and filter set.
A recorded field wins. Only a missing field is parsed from `arguments`, once, through `test_selection`.
A row with neither keeps the recorder defaults: no package, `full`, no filters.
Missing argv does not remove a compile count. A saved shape does not prove compilation.
`CompiledCrates` identifies a compile run. `NoCratesCompiled` identifies known zero-count attempts.
The join combines repeated attempts. Any positive count keeps the call in compile history.
An unknown count or a missing join keeps the peak usable until the index supplies a known count.
The peak's completion time controls its history window, including failed-build floors.
The estimate reader decodes only rows that can be in the window (`HistoryWindow` in `step_estimator.py`).
Rows append when steps end, so a binary search finds the first row that ended one day before the window.
The day covers rows that came late; on 2026-11-15 the latest came 19 minutes late. A damaged row stops the search there.
A row whose bytes do not hold the host and a requested step is not decoded.
Gate peaks keep their separate class and remain in the anonymous history.
The gate uses its own cap, so Cargo estimates do not use those peaks.

Five keyed rows exclude the older unkeyed rows for the same repository.
`scripts/buildlog/repository.py` owns the repository identity rule for the recorder and estimator.
A Git tree keeps its normalized origin key or its first root commit key.
A local clone has the folder of its source as origin. It uses the origin key of the source, so both have one history.
The clone keeps the folder path as its key when the source is bare, is gone, or has no origin.
A directory without Git uses `manifest-path:<real Cargo.toml path>`.
The step's `--manifest-path` selects its manifest folder when present.
Otherwise, the reader selects the nearest `Cargo.toml` in the current folder or its parents.
The reader starts no command for a manifest identity and does not require Cargo on `PATH`.
Each manifest keeps its own key; the reader does not resolve a workspace root.
The identity resolves symbolic links and keeps separate manifest paths separate.
A folder without a manifest keeps the unknown identity.
An empty Git repository keeps its unknown identity until a remote or root commit supplies a key.
The estimator uses the manifest folder name without matching older rows by name alone.
The first build keeps the configured Cargo fallback of 12 GiB.
A recorded peak supplies the next estimate through the same identity and build shape.
The estimate retains the configured headroom rules.
Remote verify mirrors retain a supplied source identity when the local identity is unknown or comes from a manifest path.
With one to four own rows, a non-build estimate uses their largest peak or a lower ranked pool peak.
A repository without own history keeps the pool and fallback order.
A full test estimate with a package keeps only rows whose package and scope match.
Other steps, and requests with no package, keep the recorded scope rule.
A check estimate keeps only rows whose check targets match the request (`check_targets`): `--all-targets` or named targets.
Test code raises the check peak, so an all-target check never takes its need from lib and bin checks.
A check peak without recorded arguments has unknown targets, so no check estimate uses it.
A new peak joins its estimate when the buildlog index records its arguments.
A filtered compile estimate (`filtered_history_peak`) takes the larger of two ranked anonymous peaks:
the exact filter set's rows and the package's filtered rows.
It then tries indexed peaks and the package's check and build peaks.
Without a package estimate, filtered nextest uses the highest ranked workspace peak from check, build, or nextest.
For each step, it uses indexed peaks times `ANON_SHARE` when anonymous peaks are unavailable.
A full-suite estimate does not cap a filtered compile estimate.
For Hana, the full-run estimate is a lower limit: see "Full-run need of a Hana test step".
The workspace estimate has a 1 GiB floor.
Fresh nextest estimates retain `fresh_test_peak` and its 1 GiB floor.
Freshness still requires both Cargo output roots to survive.

The Phase 18 replay found no gain, so no estimate splits its history by build feature or commit.

#### Phase 19 source shares

Run date: 2026-11-05.
The snapshot ends at 2026-11-05 13:07:40 UTC.
The requested window starts at 2026-10-29 13:07:40 UTC.
The lifecycle file retains 571 events across 4.92 days, including older token-gap records.
The 220 admissions cover 2026-11-04 20:45:52 through 2026-11-05 13:03:36 UTC: 16.30 hours.
The anonymous file retains 46,262 rows from 2026-10-07 through 2026-11-05.
The requested window contains 5,205 anonymous rows.
Replay reconstructs 4,267 estimates and keeps 815 gate cap rows separate.
Another 123 rows lack their own dated index match.
Recorded intervals and reconstructed estimates are separate populations. Do not add their counts.

| Population | Step kind | measured | pooled | buildlog | fallback | shape | cap |
|---|---|---:|---:|---:|---:|---:|---:|
| before Phase 60 | full nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | filtered nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | clippy | 6 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | check | 0 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | build | 0 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | doc | 2 | 0 | 0 | 0 | 0 | 0 |
| before Phase 60 | other | 6 | 0 | 0 | 0 | 0 | 9 |
| before Phase 60 | **Total** | 14 | 0 | 0 | 0 | 0 | 9 |
| after Phase 60 | full nextest | 6 | 0 | 0 | 1 | 0 | 0 |
| after Phase 60 | filtered nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| after Phase 60 | clippy | 20 | 0 | 0 | 0 | 0 | 0 |
| after Phase 60 | check | 0 | 0 | 0 | 0 | 0 | 0 |
| after Phase 60 | build | 0 | 0 | 0 | 0 | 2 | 0 |
| after Phase 60 | doc | 4 | 0 | 0 | 0 | 0 | 0 |
| after Phase 60 | other | 19 | 0 | 0 | 0 | 0 | 145 |
| after Phase 60 | **Total** | 49 | 0 | 0 | 1 | 2 | 145 |
| before queue 10z | full nextest | 6 | 0 | 0 | 1 | 0 | 0 |
| before queue 10z | filtered nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| before queue 10z | clippy | 26 | 0 | 0 | 0 | 0 | 0 |
| before queue 10z | check | 0 | 0 | 0 | 0 | 0 | 0 |
| before queue 10z | build | 0 | 0 | 0 | 0 | 2 | 0 |
| before queue 10z | doc | 6 | 0 | 0 | 0 | 0 | 0 |
| before queue 10z | other | 25 | 0 | 0 | 0 | 0 | 86 |
| before queue 10z | **Total** | 63 | 0 | 0 | 1 | 2 | 86 |
| after queue 10z | full nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | filtered nextest | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | clippy | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | check | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | build | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | doc | 0 | 0 | 0 | 0 | 0 | 0 |
| after queue 10z | other | 0 | 0 | 0 | 0 | 0 | 68 |
| after queue 10z | **Total** | 0 | 0 | 0 | 0 | 0 | 68 |
| Replay | full nextest | 655 | 23 | 0 | 3 | 0 | 0 |
| Replay | filtered nextest | 475 | 0 | 10 | 49 | 0 | 0 |
| Replay | clippy | 1429 | 20 | 0 | 0 | 0 | 0 |
| Replay | check | 426 | 13 | 0 | 0 | 0 | 0 |
| Replay | build | 0 | 0 | 0 | 0 | 149 | 0 |
| Replay | doc | 215 | 7 | 0 | 0 | 0 | 0 |
| Replay | other | 765 | 28 | 0 | 0 | 0 | 815 |
| Replay | **Total** | 3965 | 91 | 10 | 52 | 149 | 815 |

The Phase 60 boundary is its first origin/main ancestor at 2026-11-04 21:52:05 UTC.
The queue 10z boundary is its first origin/main ancestor at 2026-11-05 07:24:57 UTC.
Git merge times delimit cohorts. The records contain no process version, so these boundaries do not prove deployment times.

| Fresh tier | Full nextest | Filtered nextest |
|---|---:|---:|
| measured | 162 | 49 |
| buildlog | 0 | 0 |
| NoFreshHistory | 14 | 7 |

The fresh table contains replay subsets, not extra estimates. Recorded events contain no fresh-tier field.
A zero indexed compile count selects a fresh scenario; the records cannot prove that both output roots survived.
The 21 NoFreshHistory cases take the compile estimate. Fresh buildlog includes the fresh floor.

No recorded admission uses ANON_SHARE: 0 of 220, and 0 of 66 without caps.
Reconstructed ANON_SHARE share: 10/5,082 (0.20%); without caps: 10/4,267 (0.23%).
The 10 ANON_SHARE promises have 0 under-half cases and 1 over-three cases against their measured anonymous peaks.

| Replay step kind | ANON_SHARE share | Share without caps |
|---|---:|---:|
| full nextest | 0/681 (0.00%) | 0/681 (0.00%) |
| filtered nextest | 10/534 (1.87%) | 10/534 (1.87%) |
| clippy | 0/1,449 (0.00%) | 0/1,449 (0.00%) |
| check | 0/439 (0.00%) | 0/439 (0.00%) |
| build | 0/149 (0.00%) | 0/149 (0.00%) |
| doc | 0/222 (0.00%) | 0/222 (0.00%) |
| other | 0/1,608 (0.00%) | 0/793 (0.00%) |

Request selection evidence: 11 recovered legacy test rows and 1,204 rows with recorded fields.
Available fourteen-day test history: 3,655 recovered legacy rows, 1,250 recorded rows, and 39 rows with unknown selection.
All 149 replayed builds have shape evidence. ShapeFallback supplies 31 promises; these remain shape sources, not ordinary fallback sources.
Observed waits: 225 logical steps have recorded totals of 1,162.98 minutes.
3 steps have incomplete waits and contribute no value.
4 intervals remain open. No ended recorded interval has NoPositiveSample.
Phase 18 and Phase 68 are absent from origin/main at this snapshot, so their deployed cohorts are unavailable.
No evidence reaches 2026-11-12, when the legacy rows leave the window. An after-expiry share is unavailable.
The current estimator and configuration reconstruct earlier requests using only evidence available before each request.
The replay assigns each indexed attempt to at most one sample, including samples before the requested window.
Eight samples without their own indexed attempt are unresolved. The replay excludes them instead of using another attempt’s request time.
The earlier repairs corrected retry times and used the production repository identity rule.
Queue 10s changes no estimator function or configuration value in this comparison.
The showrunner stopped this phase at Spec 2 because the overall ANON_SHARE share is under 5%.
This measurement changes no estimator tier.

#### Phase 11 replay comparison

The replay covers 2026-10-21 through 2026-11-04 with the same frozen inputs.
It evaluates 15,053 runs and omits 195 runs without an index match.
Another 617 gate rows retain their separate cap class.
Each estimate uses its historical budget: 21 GiB or 24 GiB.
Under-half means below half the measured peak. Over-three means above three times the measured peak.

| Compile class | Budget GiB | Runs | Under-half before | Under-half after | Over-three before | Over-three after |
|---|---:|---:|---:|---:|---:|---:|
| compile | 21 | 11,360 | 458 | 402 | 1,162 | 1,152 |
| compile | 24 | 2,300 | 18 | 12 | 332 | 358 |
| no compile | 21 | 1,185 | 12 | 12 | 937 | 937 |
| no compile | 24 | 208 | 3 | 4 | 174 | 173 |
| **Total** | | **15,053** | **491** | **430** | **2,605** | **2,620** |

These repositories have a higher count. Each row combines their steps, compile classes, and budgets.

| Repository | Under-half before | Under-half after | Over-three before | Over-three after |
|---|---:|---:|---:|---:|
| cargo-liner | 27 | 8 | 1,754 | 1,804 |
| check-only | 1 | 2 | 5 | 3 |
| clone | 1 | 2 | 15 | 14 |
| clone85 | 1 | 2 | 0 | 0 |
| fix | 3 | 3 | 20 | 22 |
| hana | 71 | 31 | 592 | 595 |
| lintproof_fix | 0 | 1 | 6 | 1 |
| p31-gates-834aebb04-8015c7caf3 | 1 | 2 | 3 | 1 |
| src | 0 | 2 | 46 | 40 |
| work | 1 | 2 | 0 | 0 |

Bar missed: under-half falls by 61, but over-three rises by 15.
At least one count rises in 10 repositories and 19 repository, step, and compile-class groups.
The largest rise is cargo-liner nextest compile runs at 21 GiB: under-half 27 to 7, over-three 101 to 166.
A filtered compile run takes its estimate from compile history, and the full-run estimate no longer caps it.
The showrunner accepted the miss (2026-11-04): an under-promise risks an out-of-memory kill; an over-promise only delays parallel starts.
Phase 60 found the promise source of these over-three runs and fixed it there; see the Phase 60 replay below.

#### Phase 60 replay comparison

The Phase 60 replay (`phases/60/replay.py`) rebuilds the Phase 11 replay with the same frozen inputs.
It classifies each call through `index_step_evidence` and `combine_compile_counts`. The baseline is `82f5c90d4`, the Phase 11 checkpoint.
The shared classification moves 51 runs from no compile to compile, so its class totals differ from the Phase 11 table.

The cause is in the selection of history rows, not in the tier order:
1. Anonymous rows recorded before 2026-10-29 have no package, scope or filter fields.
   `filtered_peak` rejected them, so 90 high promises came from indexed peaks times `ANON_SHARE`.
   Indexed peaks count memory outside the anonymous peak, so those promises were too high.
2. A full test estimate with a package mixed every package and older filtered rows: 79 high promises.
3. Three high promises came from large earlier samples. The fix keeps them.

The selector recovers missing fields from the indexed argv.
It selects full test rows by package and scope.
It uses the larger exact-filter or package ranked peak before any indexed tier.

| Compile class | Budget GiB | Runs | Under-half before | Under-half after | Over-three before | Over-three after |
|---|---:|---:|---:|---:|---:|---:|
| compile | 21 | 11,411 | 402 | 367 | 1,171 | 1,071 |
| compile | 24 | 2,300 | 12 | 12 | 358 | 361 |
| no compile | 21 | 1,134 | 12 | 12 | 918 | 920 |
| no compile | 24 | 208 | 4 | 4 | 173 | 173 |
| **Total** | | **15,053** | **430** | **395** | **2,620** | **2,525** |

Bar met: cargo-liner nextest compile runs at 21 GiB go from under-half 7 to 0 and over-three 166 to 65 (bar: 101 or lower, under-half 7 or lower).
At 24 GiB, the same group goes from over-three 6 to 2.
Hana over-three rises 595 to 607 while its under-half falls 31 to 23. Six other repositories rise by one or two runs in one count.

#### Phase 17 compile-band measurement (not adopted)

Phase 17 replayed nextest promises split by compile count (bands 1–5, 6–20, 21–50 and more than 50 crates) against checkpoint `e88fb841d`.
The band chosen from the last compile count of the same worktree and step was right for 54% of compile requests.
Promises under half the peak rose from 395 to 423, and ten repositories got worse. Promises over three times the peak fell from 2,525 to 2,485.
The adopt rule needs fewer under-half promises in total and no rise in any repository, so bands are not adopted and the estimate is unchanged.

Build estimates use completed same-shape history from the last 14 days.
Ten or more earlier runs supply a ranked peak. One to nine earlier runs supply their largest peak.
`ShapeRankedPeak` records the run count and the share used to select the peak.
Stored `shape_ranked_peak` records retain that share; the decoder reads older `shape_p90` records as share 10.
The wire uses protocol version 3 and retains decoding for versions 1 and 2.
The encoder writes share-10 bases with the older `ShapeP90` tag and no share field.
The wire decoder reads older `ShapeP90` tags as `ShapeRankedPeak` with share 10.
Other shares use the `ShapeRankedPeak` tag and retain their recorded share.
A config change introduces those shares after deployment of the new service.
The newest failed-build floor can raise that base.
Each new estimate reads the `memory` group in `config/build_admission.conf` through `memory_config()`.
A dev build uses `ceil(base × dev_size_factor + margin_bytes)`.
`dev_size_factor` is 1.1. `dev_size_margin_gib` is 1.1 GiB, rounded upward to bytes.
The Phase 39 replay uses the original 126-build cohort and the 64 measured builds from the latest three days.
The cargo-berth increase sets the margin. The measured S2 build sets the factor.
The S2 history peak of 6.3 GiB gives a promise of 8.03 GiB without truncation.
Release builds use `release_headroom`, currently 1.314. Release test runs also use it until they have release history
(see [Test selection and fresh-build evidence](#test-selection-and-fresh-build-evidence)). A build without same-shape history retains the same-profile fallback without headroom.
The retry after a memory kill stays unchanged.

Each estimate stores its history rule, factors, and failed-peak floor.
`DevSizeHeadroom` stores its factor and margin.
`LegacyDevMultiplierHeadroom` reads older saved multipliers through the existing `dev` wire tag.
New estimates remain uncut. Historical `CappedAtBudget` and `CapNotRecorded` values remain readable.

Each pass reads the resident working set and swap for service reports.
Unregistered CI use and unowned scopes reduce host free memory. They do not create a run promise.
`ci_memory_slice` names the CI slice. A missing CI reading remains a labelled diagnostic.
`MemoryRoom.ci_use` stores readable unregistered CI use separately from admitted swap-backed use.
`MemoryRoom.kept` includes only run keep-asides.
Registered CI jobs reserve memory through admission.
An unregistered CI job has no memory reservation. Its limit is the systemd `MemoryMax=34G` setting, or 34 GiB.
CI RAM already reduces host free memory. The room calculation never subtracts it again.
The service does not require `memory.max` for admission.
[Free memory, head protection, and step slots](#free-memory-head-protection-and-step-slots) defines the cap.
The page shows registered CI use with admitted runs and unregistered CI use inside the cap.
The page and the queue text show CI use under 0.1 GiB in MiB, so idle CI never reads 0.0 GiB.
The page counts each CI job once in its taken total.
`RunningServiceJob` and `IdleService` retain the CI job state.
`AnonymousRunUse` stores resident swap-backed memory: anonymous memory plus shared memory, which includes tmpfs files.
Scope readings use `memory.stat` `anon + shmem`.
Process readings use `/proc/<pid>/status` `RssAnon + RssShmem`.
`ProcessAnonymousUse` retains each process's contribution. Both keep their names because the snapshot and protocol codecs use the class name as the record kind.
The resident working set stays `max(0, memory.current - inactive_file)` and already includes shmem.
The reader does not add shmem to that working set again. It records swap separately.
Missing, invalid, or negative counters return `RunUseUnavailable`.
The shell peak sampler uses the same `anon + shmem` basis for step and test-phase peaks.
The queue-place sampler uses this basis for scoped programs and unscoped runner programs.
Its other unscoped program peaks retain their resident-memory basis.
CI subtraction removes registered scope use on that same basis, including shmem.
Nested registered scopes enter the subtraction once. Process subtraction excludes members already covered by those scopes.
An unavailable reading keeps the full accepted need aside and makes the cap unavailable.
The service freezes `TestPhaseNeed` and its margin when it writes a nextest reservation need.
A width update selects history again at the recorded width.
`test_phase_need` reads the history window through `step_estimator.nextest_history`, which keeps release rows apart.
A release run uses the finished release rows. Without such a row, it uses the normal test-phase need times `release_headroom`.
The selector uses the ranked test-phase peak from matching repository, scope, package, filters, and width history.
When the exact filter set has no history, the selector uses the rows of any filter set, unfiltered rows included.
It applies the same width rule to those rows and holds their highest peak, not less than 1 GiB.
The need record then carries `"history_filters": "any_filter_set"`. A record without the field means `same_filter_set`: the exact filter set has history.
With no row of the repository, scope and package, the run keeps the full step estimate.
`test_phase_margin=1.2` has range `1..`. Missing or invalid values use `TEST_PHASE_MARGIN_FALLBACK`, which is 1.2.
The config reader resolves the margin once. Each reservation retains its selected margin.
`record.read_test_phase` supplies the observed test window and test peak.
On natedev, the sampler also recognizes nextest test binaries under `build/<crate>/<hash>/out/`.
It requires `--exact` for this layout so that nextest's test listing does not start the test phase.
After tests start, need equals `max(test peak so far, stored test-phase need) × stored margin`, rounded up to a whole byte.
The service keeps this charge on the reservation, and the history row carries it as `test_phase_charge_use`.
A matching `test:1` progress window with a current swap-backed reading replaces that need with `window peak × stored margin`.
The test peak so far does not raise it: the window peak covers the tests that remain, the same rule as a check step.
Without a stored need or observed test window, need remains the full step estimate.
For a Hana test step that is not proved fresh, no progress window lowers that need while the counter is in a `build:` phase.
A `test:` counter also proves the test start. The window then lowers the need, also without a stored test-phase need.
`cargo test` gives no `test:` counter, so such a step keeps the full need until it ends.
The existing keep-aside formula remains `max(0, need − swap-backed use)`.
With no matching window, a 12 GiB step with 3 GiB test use and 3 GiB stored need uses 3.6 GiB at margin 1.2.
That run keeps 0.6 GiB aside instead of 9 GiB.
The Builds page uses the keep-aside from the last admission pass.
Build-why explains the selection: `tests started: need X (test peak Y, history N x 1.2)`.
No test-phase estimate worker remains.

### Clients and program places

`memory_gate.sh` starts one foreground client for an admission wait. The client writes quoted grant assignments for the shell.
Its stdout remains one protocol grant. Release, width, and token handoff use client commands.
The Mac branch retains claim admission without a socket or `/proc` read.
BRP launches use `launch`; launch permission creates no reservation.

Transport failures never permit a start and never select another admitter.
The client reconnects with its first request identity. It reports unavailable transport periodically and waits.
The client checks the staff name, the exported name, and the session folder name in that order.
`admission_records.request_owner(worktree)` finds who started a request. It uses the first rule that matches:
1. A session (`CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`), `BUILDLOG_OWNER_STAFF_ID`, or `CLAUDE_SESSION_NAME`.
2. The process family, through `family_owner(pid, proc_root)`: a state-root script, a terminal, or a desktop or login scope.
3. The recorded owner of an absolute worktree, through `copies.recorded_owner`: an active gate, the copy record, or the staff worktree.
   `admission_records.folder_owner` reads with `RemovalIntentAccess.READ_ONLY`, so a queue request never clears a removal intent.
   `copies.source_owner` keeps the default `RECOVER` read, so its other callers still clear a stale removal intent.
4. Otherwise the result is `OwnerNotGiven(program)`, which says only which program asked.
`family_owner` reads the process and its parents in `/proc` once, with the cgroup unit of each process.
The read stops at the first `claude` or `codex` process, so a session launcher never names the work.
A read error stops the read, and the next rule applies.
The script of a process is its first argument that is not an option and ends in `.py`, `.sh`, `.zsh` or `.bash`.
The read skips the value of `-X`, `-W`, `-o`, `+o`, `-O` and `+O`.
A relative script path starts at the `/proc/<pid>/cwd` folder of that process.
The function returns one type for each result, and uses the first rule that matches:
1. No process can be read, for example on macOS, which has no `/proc`. The result is `TERMINAL_OWNER`, named `terminal`.
2. A family process runs a script under the showrunner state root, in `<root>/<id>/...`.
   The result is `StaffOwner(member_id, name)`, for example the staff member `cargo-liner`.
   `request_owner` and the service resolve the staff id, so the row keeps the staff unit.
   When no staff member has that id, the result is `StateSessionOwner`, named with the first 8 characters of the id.
   `scripts/lib/showrunner_state.py` `state_root()` gives the root for this rule, `record_store` and `showrunners`.
3. A family process has a tty, and the read did not stop at an agent: `TERMINAL_OWNER`.
   A user terminal can run under a service, such as the `herdr-agents.service` terminal server, so this rule comes first.
4. A family process runs in a systemd `.service` unit. A timer that runs `systemd-run --user --scope` matches here.
   For a unit that `systemd-run` made (`run-*.service`), the result is `OwnerNotGiven("systemd · <outermost script file>")`,
   else `systemd · <folder of the process cwd>`. For another service, the result is `OwnerNotGiven("systemd · <unit>")`.
5. The process runs in an `app-*.scope` or a `session-*.scope`, and the read did not stop at an agent: `TERMINAL_OWNER`.
   A desktop app or a login session started the work, so the user owns it.
   For example, Zed starts rust-analyzer through `queue_place.py` in an `app-dev.zed.Zed-*.scope` with no tty.
   A desktop that starts an app in an `app-*.scope` puts no service in the family.
   KDE starts some apps as an `app-*.service`. Rule 4 matches that family, so it does not say who started the work.
   The flycheck cargo calls of rust-analyzer run in its `builds.slice` scope, so the cargo wrapper starts them with no queue request.
6. Other callers: `OwnerNotGiven("script · <outermost script file>")`, else `script · <command of the process>`.
The service uses the same function for a scope with no recorded caller, and shows the program text.
It reads the family of the oldest scope process.
`admission_client.refuse_unowned` refuses an `OwnerNotGiven` request in `step_request`, before the request enters the queue.
`admission_client.py place-step` prints `OWNER_REFUSAL` and exits 2. The text names the program and says to set
`BUILDLOG_OWNER_STAFF_ID` to a staff id, or `CLAUDE_SESSION_NAME` to a name when no staff member owns the work.
`queue_place.py`, and the cargo wrapper through it, prints `memory admission check failed (<OWNER_REFUSAL text>); step refused`
and `queue place: ...`, and exits 1.
The client refuses these callers when they set no owner variable and the worktree has no owner record:
- A family with a process in a systemd `.service` unit and no tty, such as an agent probe under `systemd-run` or a timer.
- A family under an agent with no session.
- A family in another scope, such as a `run-*.scope`, with no tty.
The documented probe form `systemd-run --user --scope ...` passes: the scope keeps the environment of the caller,
so the session variable of the caller names the owner.
The service form `systemd-run --user --wait --pipe ...` starts with the environment of the user manager, which has no owner variable.
For raw cargo or `verify.sh` in a folder that has no owner record, add `-E CLAUDE_CODE_SESSION_ID` or `-E CLAUDE_SESSION_NAME`.
These callers always give an owner, also under systemd or with no session:
- The gate and the nightly gate: `default_owner(<unit>)` around the suites.
- `gate.py --tests-only` and `gate.py --affected` use `default_owner(copies.source_owner(repo))`.
  In a Claude session, start the affected gate with `detached_runs.py start` from the unit worktree root.
  See [Targeted tests](merge-gate-and-test-speed.md#targeted-tests).
  `run_tests_only` reads `copies.source_owner` only when `request_owner("")` gives `OwnerNotGiven`:
  the caller set no owner variable and its process family names no owner, so a run from a terminal keeps `terminal`.
- `cloud_gate_run.service_command`: `owner_environment()` passes the owner variables to the systemd unit.
  A state-root staff caller started the work, so it passes its staff id in `BUILDLOG_OWNER_STAFF_ID`.
  Another family owner passes `CLAUDE_SESSION_NAME`.
- A gate test module: `test_module_environment` sets `CLAUDE_SESSION_NAME=gate module` when it inherits no owner.
- A test fixture: `verify_test_environment` and `gate_isolation_environment` always set `CLAUDE_SESSION_NAME=test fixture`.
  `gate_isolation_environment` also sets `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID` and `BUILDLOG_OWNER_STAFF_ID` to empty.
  `verify_test_environment` copies only an allowed list of variables, and no owner variable is on it.
  So these fixtures never read the owner from the environment around them.
- A child process of `admission_test_support.caller_admission`: the fixture sets `CLAUDE_SESSION_NAME=test fixture`
  in its environment when that environment names no owner.
`verify.sh` and the cargo wrapper give no owner variable of their own.
Their requests take the owner from the caller variables, the process family, or the worktree owner record.
`default_owner(reference)` sets `CLAUDE_SESSION_NAME` to the staff name of the reference, or else to the reference.
When the reference is a staff unit or a worker of a unit, it also sets `BUILDLOG_UNIT` to that unit if `BUILDLOG_UNIT` is empty.
It never sets `BUILDLOG_OWNER_STAFF_ID`. `hold_enforcer.restart_entry` reads that variable for a run with no session.
A hold that stops the run sends a restart notice to that staff member when the hold ends.
The default owner did not start the run, so it must not get that notice.
It does nothing when an owner variable is already set, and it puts back the earlier values at the end.
`snapshot_codec.wait_line_name` names a waiting step for the client wait line, the service head label, and the Builds page "behind" text.
`owner_name`, `row_what` and `wait_line_name` are in `snapshot_codec`, because the admission client loads it at start and the AWS guest ships it.
It takes the owner from `owner_name`, with the staff labels when the caller has them, so a wait line and a row show the same owner.
It uses the folder name, and then the head name, only when `owner_name` finds no usable name.
When the stored name is empty, the Builds page shows the staff name or `unregistered session`.
The service, snapshot decoder, and Builds page use `resolve_queue_caller`.
The resolver uses the first usable name from the record, the reservation, and the staff snapshot.
It returns `unregistered session` when no candidate is usable.
A later read can replace this fallback with a usable name.
The service refuses new admissions and placements that resolve to this fallback.
A terminal, CI runner, named timer, or named session can still submit work.
A showrunner needs no unit.
The service sends the `build-queue-alerts` duty holder one source refusal alert per cause through the outage alert ledger.
The first hash uses only the resolved absolute working folder.
The second hash uses the given ID or name and the command program.
The key has no process ID or time.
The source alert sender claims and clears ledger entries outside the admission pass.
The service sends a failed alert or clear again at the next source check (`source_check_seconds`).
The alert shows the command, process, and parent program names.
The alert shows the repository and folder. The sender reads the repository name if the request does not give it.
The alert shows `Given: not resolved.` in place of a caller ID or name.
A named admission clears alerts sent before the admission for that folder, even if the repository changes.
The service saves pending alerts and clears in the lifecycle outbox.
The service resumes that work after a reload.
After upgrade, an old delivery can cause one more alert for the same cause under the new folder key.
The sender processes entries in order for each folder.
A refusal after a clear keeps its own entry, even if it matches an earlier refusal.
A failed entry leaves other folders eligible.
The shared name check rejects blank text, dashes, raw IDs, text with `$`, and the fallback label.
The queue uses the staff unit's name for the unit and its workers.
A showrunner keeps its caller name and has an empty unit.
A valid wait resets checker-failure time. Checker failures after a wait retry until `BUILDLOG_MEM_CHECK_RETRY_S`.
A first checker failure or explicit refusal stops at once. A launch deadline applies during transport and checker retries.
A zero launch limit refuses its first hold and accepts an immediate grant.
The leave hook runs during held waits and returns `LeftQueue` when another machine can start the step.

`detached_runs.py start` starts each command independently, even when the worker already runs the same command.
The launcher accepts `--kind python-tests` before `--` and defaults to `detect`.
It records the kind and creates the scope `detached-<kind>-<run-id>.scope` when systemd is available.
The scope name omits the worker suffix from the run ID.
The Builds page reads the kind from the scope name.
For a `detect` scope or an unmarked scope, the page estimates memory use from live Python test processes and their descendants.
Orphan reaping uses the same runs-folder lock as start, including the `reap` verb and launcher reaping.
The reaper cannot finish a record while start publishes its supervisor PID.
An exclusive `<runs>/.start.lock` covers the checks, record creation, supervisor creation, and PID publication.
Exit 3 still means the caller is not a registered worker; only that exit permits attached execution.

`queue_place` uses the client in process. Its public call retains `before_check`.
The build queue has one way in. `queue_place.request_place` is the one requester, and `queue_place.release_place` is the one releaser.
`request_place` takes a `RefreshedRequest` (a step or program request, local or cloud), a `RefreshedLaunch` or a `ServiceEstimateRequest` (a CI cargo call).
`release_place` defers cleanup signals while it releases.
`queue_place.held_reservation` uses both. It waits for the grant, then releases it with the holder's status when the holder exits, also after an exception.
`queue_place`, the cloud route's `cloud_reservation` and `ci_cargo_front.py` use `held_reservation`.
`memory_gate.sh` runs `queue_place.py admit`, `launch` and `release` (`BUILDLOG_QUEUE_PLACE_SCRIPT`) for verify steps and BRP launches. These shell actions use the same two calls.
`admission_client.py` has no `admit`, `launch` or `release` action. It keeps the placement actions, `width` and `token-wait`.
A first refresh that fails maps to a checker refusal. A queue exit during it maps to `LeftQueue`, and an unreachable queue maps to a refusal.
`test_queue_place.OneQueueEntryTests` fails when code outside `request_place` and `release_place` calls the client's wait or release functions.
`release()` and `token_wait()` take explicit cleanup timing or the place's acquisition configuration.
`Admitted.cleanup_timing` supplies `CleanupTiming`; the shell retains it in `BUILDLOG_MEM_CLEANUP_TIMING`.
Stored `Admitted` replies without cleanup timing receive `PROTOCOL_CLEANUP_TIMING` before strict parsing.
Existing stored timing and valid shell timing retain their values.
The hook runs before each attempt and after a grant. An exception after a grant returns the reservation before program startup.
`popen` starts the program in its own scope, nested when the holder already runs in `builds.slice`.
Without a scope, it raises `QueuePlaceRefused` before the fork.
Only `BUILDLOG_SCOPE=0` enables process-tree sampling for tests.
`finish()` rereads `cgroup.procs` until empty before release. It sends TERM, then uses `cgroup.kill` after `program_stop_seconds`.
After the kill, it waits for the same time. Then it prints the processes that still run (`ProgramStillRuns`).
The place is then released with the status that the holder has, and the queue counts the memory of that scope as unowned memory.
The wait for the program leader and the wait for the memory sampler have the same limit.
The record of a program that still runs stays, and `cleanup_program_starts` tries again at a later start.
The scoped wrapper requires a published sidecar and a live holder before program execution.
A place that holds a reservation gives `--scope-start` the word `--reserved` (`program_start.ScopeReservation.HELD`).
For such a place, the scoped wrapper exports `BUILDLOG_STEP_SCOPE`, the published scope folder, before program execution.
A cargo call of the program then starts at once in that scope, also under `builds-detached.slice`.
`memory_admit` charges the compilers that sccache runs for the program to the program's reservation.
An `UnreservedProgram` place, such as the rust-analyzer editor server, exports no value.
No reservation pays for its scope, so its flycheck compilers stay in the global sccache figure.
`test_queue_place.test_transient_scope_sidecar_and_sampler_use_the_program_scope` proves the exported value.
`test_queue_place.test_editor_server_starts_while_builds_wait` proves that the editor server gets no value.
`QueuePlace.popen` installs no signal handler.
It masks TERM, INT, and HUP until program publication and the `on_started` callback finish.
A masked signal that the holder does not ignore gives the program `program_stop_seconds` to publish. Then `popen` stops the program, and the signal ends the holder.
Without a signal, the wait for publication has no time limit.
It then restores the caller's previous signal mask.
The program wrapper unblocks these signals before exec.
The program wrapper atomically publishes a `ProgramStart` record before execution.
The record contains the holder identity, program identity, and memory scope.
The wrapper checks the holder's PID and start time before and after publication.
A dead holder prevents program execution.
A later interruption leaves the complete record in the build log's `program-starts` directory.
The next start stops recorded scopes or program groups with dead holders before it requests admission.
It removes their records after their scopes or process trees become empty.
Normal cleanup removes the record after the program and its descendants stop.
Temporary queue-place folder names contain the holder's PID and start time.
The next start removes this account's folders after those exact holders end.
Folder allocation and removal use a signal mask and install no handler.
SIGTERM uses its default action and can leave cleanup for the next start or service read.
Python's default SIGINT raises `KeyboardInterrupt` and runs the existing cleanup blocks.
`defer_cleanup_signals` retains its signal mask during normal cleanup.
It uses `pthread_sigmask` and installs no handler.

### Tests outside the queue

The Builds page lists live command trees above the direct test CPU limit if they contain a test runner.
The test runners include Python unittest, pytest, `test_*.py`, `gate.py`, `verify.sh test`, `cargo test`, `cargo nextest run`, and `node --test`.
The table includes tests that run through `cargo-tile-real`.
The table excludes `gate.py --promote-only`.
It scans agent and detached scopes and excludes session launchers, agents, bare shells, and queued work.
It also excludes commands with waiting or admitted descendants in a separate scope.
The table shows Command, Owner, Age, Current CPU, and CPU total, then the Kill control at the row end (List 1076).
The tip of Kill shows the PID with a copy icon.
An empty table shows “No test runs outside the queue now.”
Each outside row, each kept place and the Mac offline row has a **New item for <name>** button, as a queue row has. The new item carries the row fields as evidence (List 595).

Current CPU shows a whole percent from the change in live process CPU between readings.
The first reading shows a dash.
CPU total shows whole seconds from live process CPU and the root command's reaped child CPU.
Detached scopes use the cgroup CPU counter for both readings.

### Startup, cut-over, and rollback

The system socket starts the system service as the user. The service runs outside `builds.slice` with `OOMScoreAdjust=-900`.
It sends `READY=1` after listener setup.
The main loop clears the outage claim once after `silence_seconds` of continuous operation.
It uses the last usable configuration and retries a failed clear on a later loop.
A shorter service start preserves the claim.
As before, a service that starts with an unusable configuration has no scheduled source check until it reads a usable configuration.
The first deployment must load the new service code before the reload guard can apply.
If a check before a configuration refusal finds a pending source change, the service saves its state and stops for immediate reload.
After the reload decision, the service sends no replies and writes no more queue state.
The journal gives the unusable configuration as the reason for skipping the settle interval.
If no source change is pending, the pass preserves the next scheduled check time.
With a usable configuration, the service waits for the settle interval before it reloads.
A missing source also counts as a change.
Under systemd, the service then runs the new code in the same process with `execv`, and keeps the inherited socket.
It sends `RELOADING=1` before `execv` and `READY=1` when the new listener is ready, so the systemd restart delay does not apply.
One case keeps the delay: a source change found while the service restores its state at start, with an unusable first configuration, stops the service before it takes the inherited socket. systemd then restarts it after its normal delay.
The service logs the changed source paths before `execv`.

A producer or a showrunner can ask for the same reload in place with `/build:reload "<reason>"` (List 1066).
The skill runs `admission_client.py reload --words "<reason>"`.
The client sends one `service_reload` request with its session id and the words.
The service reads the staff record and accepts only a `producer` or `showrunner` row.
It refuses any other session with "Refused: only a producer or a showrunner can reload the build queue. Send the reason to your showrunner."
It also refuses empty words, an unreadable staff record and a caller with another uid.
On acceptance the service writes the actor, the staff id and the words in the journal and sends `Ok`.
It answers no other request after that.
When the `Ok` has left the caller's connection, it saves its state and runs the same `execv` reload.
The journal line before `execv` names the actor and the words.
The client then reads the view from the new process.
The new process answers only when it is ready, so the client asks again each `query_timeout_seconds` until `unreachable_limit_seconds` ends.
It then prints three lines:
the request time in the user zone with the actor and the words,
the reload time and the source revision,
and the waiting and running run counts before and after the reload.
The replacement sends `READY=1`, then hashes the Python sources under `scripts` and logs the hash.
The hash includes sources that load only after startup.
A failed start of the new code exits, and `Restart=always` starts the service again.
A service started without `LISTEN_FDS` stops on a source change and does not run `execv`.
`down-alert` waits `silence_seconds` and claims `build-admission`.
It sends the outage message to the `build-queue-alerts` duty holder first.
The message names the journal command and the restart command.
If the result is not `sent`, it sends an `alert.blocked` phone push.
The phone action is `systemctl reset-failed build-admission.socket build-admission.service && systemctl start build-admission.socket build-admission.service` on natedev.
It needs no sudo: a polkit rule in the nixos module `modules/linux/development.nix` permits only `reset-failed` and `start` on these two units.
The push clears when `admission_client.py view`, through `scripts/lib/py`, succeeds.
The sender releases the claim only when both sends return `failed`, `refused`, or `retry`.
Every other outcome preserves the delivered claim.
The sender prints each send outcome header to the journal.

A waiting placement whose client stopped asking keeps its place, but it holds no row behind it (List 1188).
A live placement asks again when its episode line changes, and at the latest after half of `estimate_refresh_seconds`. A `verify.sh` placement also asks when a hold changes. The service keeps the time of each client's last request in memory.
A client that has not asked for 2 × `estimate_refresh_seconds` has stopped. The factor 2 is a rule of the code, not a setting.
A service start or reload keeps no request times. A loaded placement counts from the later of its estimate time
and the load time less one `estimate_refresh_seconds`. Its client surely asked at its estimate time, so a reload
does not restart the silent time. Each client still gets one refresh time after a load to ask again.
Limit: after each load a dead head stops no sooner than one refresh time later, so loads closer than that, without end, keep it.
The pass gives such rows to the walk in `QueueInputs.stopped_clients`. The walk does not make such a row the queue head or the first held row.
The row cannot start, so it takes no memory. When its client asks again, the row is the head again at once.
The service tells the owner session one time for each stop, through `send_admission_alert` with a once key.
The notice is row 67 "Head with no client" on the Alerts page. It names the run and the time of its last request.
An admission client with a socket never counts as stopped: a closed socket already ends its wait.

`build_queue/head_stall.py` watches for a stalled queue head. `buildlog sample` runs it each minute on natedev.
It reads `queue.json` and the tail of `queue_times.jsonl`. It does not ask the service.
`head_stall_times.json` in the buildlog store saves how far the last pass read `queue_times.jsonl` and the newest admission it found.
The next pass reads only the bytes added after that point. A new file (another inode) or a shorter file is read again from its tail.
An admission counts only while it is in the last `head_stall.times_tail_bytes` bytes, as in a full tail read.
The watch uses `head_stall_alert_minutes` from `build_admission.conf` as the stall limit.
The head must wait at least that long. At least one step must hold memory.
The last admission or step start with a memory need above zero must also be at least that old.
Gate jobs start with a memory need of zero.
The watch skips snapshots older than `silence_seconds`. `down-alert` covers a silent service.

The watch sends one alert per stall to the `build-queue-alerts` duty holder.
The alert names the head and lists each holder's time since admission, memory promise, and memory use.
It adds a note when an incomplete sccache scan can make the use values too low.
The stall key is the most recent admission or step start with a memory need above zero.
A head change keeps the same key. A new admission or step start ends the stall.
The sender uses the stall key to keep one queued copy.
The watch accepts `SENT`, `SKIPPED`, `QUEUED`, and `KEPT` as delivery outcomes.
After an accepted send, the watch records the duty and stall key in `~/.local/state/buildlog/head_stall.json`.
If a state write fails, the watch reports the write error.
If the stall continues, the watch retries an unaccepted send the next minute.
The `build-queue-alerts` duty holder also gets a notice when `/build` space falls below the floor and when it recovers.

The 2026-11-17 stall held the head from 00:36 to 03:46 EST. No alert reached anyone.

The builds showrunner owns cut-over. Workers do not change live units or admission state.

1. Stop and disable the socket and service before the prerequisite rebuild.
2. Remove the old `/var/lib/build-admission` state after its service drain succeeds.
3. Hold natedev and require quiet builds plus `admission_service.py drain-check` reporting `drained`.
4. Merge the cut-over alone.
5. Enable only the socket and rebuild the system configuration.
6. Check the service command, live view, cgroup, and OOM score.
7. Release the hold.

`drain-check` counts live imported waiters, reservations, and processes that retain old admission functions.
`drain-check --service` counts live service waiters, reservations, and clients through the same process list.
Both commands only read state. A nonempty count refuses the drain.
`state-check` reads `state.json` with the same strict reader as `serve`, from the same directory: `--state-dir`, which defaults to the live admission directory `serve` uses. It exits 0 when the file reads or is absent, and 2 with the error otherwise.
Promotion runs it from the target tree, so code that cannot read the live state does not reach main.

1. Hold natedev before rollback.
2. Require quiet builds and `drain-check --service` reporting `drained`.
3. Stop and disable both units before the rollback rebuild.
4. Before an older service starts, move `admission/person_actions.jsonl` out of the admission folder if the file exists.
   The older service reads the file from the start and can repeat actions.
5. Revert the service change and rebuild.
6. Release the hold.

A bare revert can hide live service charges from the restored checker. Never revert before the drain.
The drain check leaves `admission/state.json` in place. The service reads it at the next start.

### Cargo wrapper (natedev only)

`scripts/build_hold/cargo` sends building cargo commands from shells, scripts and TUIs to the build queue.
This includes `cargo mend`, which builds the workspace.
For builds in a FIFO job pool, the wrapper sets `MOLD_JOBS=1` so that mold links one program at a time.
The wrapper uses the first other cargo on PATH. It keeps the exit status, and the arguments of each command except `fmt`.
Non-building commands such as `metadata`, `fmt` and `tree` run immediately in Bash, with no Python and no queue request.
`test_cargo_wrapper.test_non_building_commands_start_with_no_python_and_no_queue_request` proves this.
`cargo fmt` runs as `cargo +nightly fmt` in each repository, as the lint check does (List 6103).
The stable rustfmt ignores the nightly settings of a `rustfmt.toml` and writes a format that the lint check refuses.
A `+<toolchain>` word or a set `RUSTUP_TOOLCHAIN` selects the toolchain, and the wrapper then adds nothing.
`test_cargo_wrapper.test_fmt_uses_the_nightly_toolchain_unless_the_caller_selects_one` proves this.
Before a building command, the wrapper reads `LoadState` and `ActiveState` of `sccache.service` with one `systemctl --user show` call.
When the unit is loaded and not active, the wrapper runs `systemctl --user start sccache.service`. Its `ExecStartPre` stops a stray server first.
Reason (List 890): a client that finds no server starts one in its own cgroup. That can be an agent pane with a memory limit, and a stop there ends the cache for all builds.
sccache puts each variable that starts with `CARGO_` into its key.
Verify, the numbered copies and the gates give Cargo the build folder of one worktree in `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR`.
So the wrapper sets `RUSTC_WRAPPER` to `scripts/build_hold/shared_keys/sccache` when the nearest Cargo config with a `rustc-wrapper` names `sccache`.
That script removes the folder, route and session variables and starts sccache, so worktrees share the compiled crates of the registry.
With no `sccache` on PATH, it starts the compiler directly.
Cargo and the tests keep the variables. A wrapper that the caller chose stays, also an empty one.
`test_cargo_wrapper.test_worktrees_give_sccache_the_same_cargo_variables` proves the variables and the choice of the wrapper.
sccache also puts the value of `OUT_DIR` into its key. A library of the registry or of Git that includes a file from `OUT_DIR`, such as `serde_core`, gets a copy of this folder.
The copy is in `$XDG_RUNTIME_DIR/sccache-out-dirs`, and the hash of its content is its name, so the same generated files give the same key in each worktree.
A copy stays only while a compile holds a shared lock on it. The end of each compile removes the copies with no lock, also those of a stopped compile. The cleanup removes a path only while it is the folder that it locked. The script writes the `OUT_DIR` of the build back into the `.d` file.
A signal such as Ctrl-C ends the script with the same signal, and no second compile starts.
These crates compile with their own `OUT_DIR`: a workspace crate, a proc macro, a crate that uses `OUT_DIR` for more than `include!`, `include_str!` or `include_bytes!`, and a crate that writes into the folder. The copy is read-only, so such a write fails and the crate compiles again.
Each compile that cannot use its copy leaves one journal line with the crate name and the reason `copy not made` or `copy compile failed`. Count the lines with `journalctl -t sccache-out-dirs`.
`test_cargo_wrapper.test_worktrees_give_sccache_the_same_generated_files_folder` proves this.
The wrapper removes the `-rpath` words that end in `/outputs/out/lib` from `NIX_LDFLAGS`. A Nix development shell adds them, and they name the worktree in each proc macro.
The content of a proc macro is a part of the key of each crate that uses it. `test_cargo_wrapper.test_a_build_links_with_no_run_path_into_the_worktree` proves this.
A call already in `builds.slice` runs at once, unless it runs under `builds-detached.slice`.
Such a call comes from a queued step or an editor scope, so it has no second queue place.
A queued step or a reserved `queue_place` program of a detached run also runs its calls at once.
The wrapper finds such a scope when its cgroup folder equals `BUILDLOG_STEP_SCOPE`.
Each step scope of `invoke.sh` and each reserved program scope of `queue_place` exports this variable.
A stale value from another scope does not start cargo at once and does not skip the folder step.
`cargo_folder.folder_step_due` uses the same rule.
Any other call under `builds-detached.slice` follows the same hold and queue path as a call from a shell.
On Linux, the wrapper refuses a building call of an agent with status 2 (List 847).
The check runs before the build scope check and the hold check.
An agent is a process in `app-agents.slice` with a `claude` or `codex` process above it in the same cgroup.
The check reads the cgroup and the process tree, not a variable, so no variable turns it off.
`CARGO_WRAPPER_CGROUP_FILE` can add the agents slice for a test, but never removes it.
A direct call would become a queue job that only natedev can take (`admission_records.DIRECT_CARGO`).
The refusal prints the `verify.sh` command for the call: `check`, `lint` (clippy and fix), `test` (test and nextest, with `--filter` for a test name), `build` or `doc`, with the `-p` package.
`run`, `bench`, `miri`, `install` and `mend` have no `verify.sh` step and keep the queue route.
Four scripts run cargo where they start: `smoke_launch.sh`, `update_workspace_deps.sh`, `rust_generate.sh` and the self-mend build of `validate_ci.sh`.
A call passes when a `bash` process above it runs one of them as its first argument and the file equals the wrapper checkout's copy.
That process must have no `BASH_ENV` or `ENV`, because a startup file runs other commands inside it.
The scripts still set `BUILD_QUEUE_LOCAL_REASON` for the queue route; the wrapper does not read it.
A call of nate's terminal is outside the agents slice and keeps the queue route.
A verify step runs in `builds.slice`, outside the agents slice, and starts cargo at once.
These building calls check `hold_applies.py` when the hold directory has an entry.
An applicable hold refuses the command.
Unreadable state prints a note and allows the command.
An empty hold directory starts no hold check.
The wrapper then runs `scripts/build_queue/queue_place.py -- <cargo> <arguments>`.
The queue place waits for admission, starts cargo in its own `builds.slice` scope and releases the place when cargo exits.
A scoped cargo step waits for its admission in Bash (`wait_for_grant_in_shell`, List 2710 phase 5).
It sends a check-once admit: a placement request whose local part has `admit_only` set.
An admit is a request of a process on its own machine.
The queue gives an admit only the local machine and the route that an `AdmitRequest` shows (`DIRECT_CARGO`); no caller names a machine (L5641).
After admission, a scoped place replaces its Python holder with Bash (`QueuePlace.wait_in_shell`, List 2710).
The holder keeps its pid, its start time and its `queue_place.py` command line: it runs `bash -s -- queue_place.py -- <cargo> <arguments>` with `BASH_ENV` naming `queue_place_wait.sh`.
Bash starts cargo, waits for its ownership record and waits for its end.
After a stop signal, Bash waits `program_stop_seconds` for the ownership record and then ends the place.
A second Bash process samples anon plus shmem of the scope into the peak `.max` and near-peak `.wave` files.
Each keeps to `config/waits.conf` `wait_memory_limit_kb`.
At the end Bash runs `queue_place.py --shell-wait-end`, which stops the scope, releases the place with cargo's status and removes the place folder.
A stop signal gives status 128 plus the signal number. A cargo killed by a signal gives the Bash status, 128 plus the signal number.
With `BUILDLOG_SCOPE=0`, with no scope, or when Bash does not start, the wait stays in Python.
A complete cargo command sizes from its step history, as a `verify.sh` step does; `program_first_peak_gib.cargo` is the first peak.
Without a user bus or `systemd-run`, cargo runs directly.

Install on natedev from the repo root with `scripts/build_hold/install_cargo_wrapper.sh`. It links `~/.local/bin/cargo` to the wrapper and refuses to replace another file. `~/.local/bin` must precede `~/.cargo/bin` on PATH. On macOS, the installer makes no link and the wrapper calls cargo directly. Tests use `BUILD_HOLD_DIR`, `CARGO_WRAPPER_CGROUP_FILE` and `XDG_RUNTIME_DIR` to select temporary state.

### BRP launches

`scripts/hooks/pre-tool-use-brp-launch-gate.sh` is a `PreToolUse` hook on `mcp__brp__brp_launch` (`settings.json`, timeout 960 s). It sets `CLAUDE_CODE_SESSION_ID` from the hook input, clears the call id and asks `build_targets.py check-local` first. A launch from the session whose hold file is the only hold in force is admitted. A hold or unreadable hold state prints a deny answer with its reason and exits 0 without memory admission; the session launches again after release. An allowed launch runs the memory gate. A launch's build runs in the session's own scope, not `builds.slice`. A launch after release enters the memory gate without another release message.

### Memory kills in `verify.sh`

`run()` wraps `run_once`. A failed step is a memory kill when its output shows `SIGKILL|SIGTERM|signal: (9|15)` and the journal shows, inside the step's window, earlyoom's `sending SIG(TERM|KILL) to process` (`journalctl -u earlyoom`) or the kernel's `Memory cgroup out of memory` / `Out of memory: Killed` (`journalctl -k`). The query lives in `memory_kill_in_journal` so tests can stub `journalctl`. A memory kill is never the tree's failure: the step re-runs once (`killed for memory: <step>; retrying once`), and a second kill exits 137 with `killed for memory twice: <step>`. Each kill appends a byte to `MEM_KILL_FILE`; the second creates `<file>.stopped`. `note_event` passes `BUILDLOG_MEM_KILLS` and `BUILDLOG_MEM_KILL_STOPPED` to `record.py call`.

`verify.sh` also times the `cargo` board-token acquisition and passes it as `BUILDLOG_TOKEN_WAIT_S`. The clock is Bash's `$SECONDS`, or the integer in `UNIT_TOKEN_CLOCK_FILE` when set, so a test advances a file instead of sleeping. A wait that times out exits 1 before any call is recorded, so its time is in no row.

Durable `Waiter` rows keep their join and token clocks.
One guard handles errors in token wait intents and reservation cleanup for dead owners.
The service logs the path and keeps the record for the next poll.
Other cleanup and admission continue.

### Cargo token reclaim (`scripts/direct/board.sh`)

A local compiling attempt waits for placement and memory without the board's `cargo` token.
A token from an earlier step of the same call is released before the next placement.
After a local grant, `verify.sh` takes the token, then runs cargo. The grant keeps its reservation during that token wait.
So a memory wait no longer holds the cargo token. The token wait after a grant lasts only while a peer of the same unit runs cargo.
A step placed on the Mac or an SSH target never takes the natedev token.
`acquire_token()` waits in the existing FIFO queue and reuses a token that this call already holds.
When the token wait after a grant ends without the token, the call cancels its placement or releases its reservation.
A natedev hold that starts during that wait ends it: the call releases its reservation and places the step again.
The execution guard still checks the token owner before cargo starts.
`unreachable_limit_seconds` limits missing-socket and refused-connection retries to 60 seconds by default.
The client reports the retry interval once when a connection fails.
A successful connection resets that interval.
At the limit, the client exits with status 2, and verify starts no cargo.
The client writes one line to the shared limit record when the configured `unreachable_limit_seconds` stops or refuses work.

Cancellation, a hold, and departure for the Mac release the token.
A later local attempt takes the token again after its next grant.
Each `run()` path releases tokens that it acquired, as required by verify Phase 36.
Noncompiling local steps retain their existing token path and request no memory.
The wait log names the holder and its PID, including holder files without a final newline.
It says `this call holds it` when the recorded PID equals the call's PID.

Old shells can still send `admit`, `token-wait`, and a second `admit` with `BUILDLOG_MEM_TOKEN_BACK_AT`.
The service keeps this compatibility path and records its token gap.
New shells generate neither the second request nor a token gap.

A hold releases the token until the hold ends.
A call that waits again keeps its original FIFO position through its `.again` waiter file.
The hold wait and token wait retain separate history records.
Verify enters `wait.sh` once for a blocked token wait.
A small Bash worker checks the queue, owner, and hold before each retry.
The board records the Verify PID as the token owner.
The worker reports one result and updates the phase record when the holder changes.
Resumed Verify handles a stop before it uses the result.
If the worker took the token at the handoff, the stop returns it to the board.
`TOKEN_WAIT_FILE` carries a step's token wait to the call record.
`TOKEN_WAIT_FILE.given_back` records a subshell release for its parent.
INT, TERM, or HUP during the token wait stops the acquire and returns any token it took.
The worker checks the Verify PID and its start time before each retry.
`board.sh acquire --pid N` also returns status 4 if PID N ends during the wait.
An orphaned wait removes its queue entry, prints the reason, and exits 1.

The board accepts a positive integer for `--pid N` and records it in `locks/<res>.d/holder_pid`.
A missing or malformed PID waits for the hold to expire.
The board checks for a dead holder before it checks for an expired hold.
The holder is dead if `ps -p N -o stat=` reports a zombie or returns status 1 with no output.
Other results, including errors from `ps`, leave the holder alive for this check.
A manual holder stays until its hold expires.
If Verify dies before cleanup, the board can reclaim its token at the next poll.

Each waiter records its slot, key, start stamp, and PID in `token_waiters/<slot>.<key>.<start>.<pid>`.
A newer call in the same worktree marks older first-time waiters from the same worker that have the same verb and arguments.
The lint key omits its package. The wait file of a plain lint holds the package.
A newer plain lint of one package supersedes only an older lint of the same package. A newer workspace lint supersedes each older plain lint.
A superseded waiter returns any token it took, prints the reason, and records `superseded` with status 76.
`detached_runs.py` reports `SUPERSEDED` even when the call has a done message.
A call that already took the token keeps its queue position on later waits.

The board uses an exclusive flock on `locks/<res>.guard` for reclaim and release.
A Perl call locks descriptor 9, and the shell retains the lock.
The kernel releases the lock when the shell dies.
Reclaim reads the lock again under the guard to check that the holder still matches.
Reclaim skips a busy guard.
Release retries the guard for up to 10 seconds, then reports an error with status 1.

Reclaim of a dead holder sends SIGKILL to the recorded step group in `locks/<res>.d/owned`.
If the board cannot inspect or stop the group, reclaim returns status 1 and leaves the token in place.
Reclaim of an expired hold from a live holder in the same slot leaves its step running.
Release copies live entries from `reclaimed_holders` to `locks/<res>.reclaimed`, and acquire moves them to the next lock.
A reclaimed holder that releases late gets status 3, even after another holder took the token.


### Build log: records and schema

Index `SCHEMA_VERSION = 33` (`scripts/buildlog/index.py`). `open_for_update` rebuilds the index on a version mismatch.
Memory and coordination columns:

| Table | Column | Meaning |
| --- | --- | --- |
| `steps` | `mem_wait_s` | seconds the gate held the step (`BUILDLOG_MEM_WAIT_S`) |
| `steps` | `slice` | `builds` (scope ran), `fallback` (scope failed, ran without one), `none` (no scope tried) |
| `calls` | `token_wait_s` | cargo-token acquisition seconds; 0 when absent or not a whole number |
| `calls` | `mem_kills`, `mem_kill_stopped` | memory-killed attempts; 1 when a step was killed twice |
| `samples` | `builds_anon_bytes`, `ci_anon_bytes` | the `anon` line of each slice's `memory.stat` (process memory); NULL when absent |
| `samples` | `sccache_in_service` | 1 when `builds.slice/sccache.service/cgroup.procs` holds a process, 0 when empty, NULL without `builds.slice` |
| `samples` | `zram` | JSON zram storage at the sample time; NULL in older rows |
| `memory_snapshots` | `src, host, at, slices, zram` | JSON slice counters and zram, indexed on `at` |
| `ci_jobs` | `run_state` | `JobRunState.RAN / SKIPPED / CARRIED_OVER` |

`steps.wait_s` keeps metadata and pass-record lookup time plus the ordinary build wait; `mem_wait_s` is memory admission. `calls.hold_wait_s` records held-target waiting separately, including each declined Mac retry, and `calls.target` names where the call ended. The Waiting table keeps `Held target` apart from `Memory admission`.

### Slice snapshots

`scripts/buildlog/memory.py` supplies the slice snapshots.
Each `buildlog sample` tick writes one sample row with slices and zram.
`memory_snapshots` holds standalone snapshots and the zram-only tick rows of older logs, so the memory window reads both tables.
The standalone `buildlog snapshot` row keeps slices and zram.
Each slice (`builds` or `ci`) stores its events, peaks, limits, and memory pressure total.
An absent slice has `state: absent`. An unreadable pressure total has the value `unavailable`.
The zram reading stores the data and compressed bytes from `mm_stat`.
It takes the nearest slices value, then the nearest zram value, each from both tables.
With no slices in range, the result is unavailable.
Snapshot rows have priority on equal distances.
`BUILDLOG_BUILDS_CGROUP`, `BUILDLOG_CI_CGROUP`, and `BUILDLOG_ZRAM` select fixture paths for tests.

**CI jobs.** A job is `carried_over` when its attempt is above 1 and `started_at` precedes `created_at`, else `skipped` when its conclusion is `skipped`, else `ran`. Only `ran` rows store `duration_s` and `queued_s`; `queued_s` is `started_at - created_at` when both parse and the result is zero or more, else NULL. `elapsed_seconds(start, end) -> float | None` is unrounded; `seconds_between` rounds to 3 places. `ci_job_days` excludes `carried_over` and keys days by the run attempt's `started_at`.

**CI poll freshness** (`scripts/buildlog/ci.py`). Each poll that reached GitHub writes `<root>/ci/polled.json` `{repo: {polled_at, complete}}` atomically; a cold-credential skip or `GhError` writes nothing. `read_poll_state(repo) -> CompletedPoll(polled_at) | CappedPoll(polled_at) | NeverPolled()`; a malformed or zone-less stamp is `NeverPolled`.

**GitHub sign-in refusal.** On natedev, the CI poll checks GitHub sign-in during its regular requests.
On the Mac, `main_sync.py` checks sign-in after each sync attempt, including a blocked sync or a checkout that needs no update.
If `github-warm-status` reports a warm agent, the Mac runs one `gh api -X GET rate_limit` request.
The check does not change the sync result.
An HTTP 401 or `Bad credentials` response for the stored credentials sends one alert to the `unrouted-alerts` duty holder.
The alert names the machine. A local record keeps one delivery key for retries.
A successful request with the stored credentials clears the record and permits a new alert.
A cold GPG agent skips the sign-in check. The existing `github-warmup` notice still applies.

**BRP launches** (`scripts/buildlog/launches.py`). `collect() -> LaunchCounts` turns each `brp_launch` result in `~/.claude/projects/*/*.jsonl` (`BUILDLOG_TRANSCRIPTS` replaces the root) into a `build` step with caller `brp-launch`: `ended_at` = `metadata.launch_timestamp`, `started_at` = that minus the launch duration, argv `cargo build --workspace --bin|--example <target> [--release]` (`--bin` only when `metadata.launched_as` is `app`), no memory fields. It reads `mcpMeta.structuredContent`, list `tool_result` items and `<task-notification><result>JSON</result>` strings, and skips any line lacking `brp_launch` or one of those markers before parsing. `launch_record(line, transcript, *, backfill=False) -> RecordedLaunch | LaunchOutcome` takes the location from `parameters.path`, else `metadata.working_directory`, else `LaunchOutcome.NO_LOCATION`; repo and worktree come only from `record.git_facts(location)`. Each launch is `launch-<sha256(session:timestamp)>.jsonl`, written only when absent (temporary file, hard link). `launches_state.json` holds each transcript's offset and marks; an entry without `reread_complete` is re-read once from the start, launches before its saved offset recorded with `branch` and `sha` null. `LaunchCounts.summary()` prints on stdout for `buildlog launches` and on stderr for `buildlog report`. `day_report` collects before `index.update()`.

### AWS costs on the Builds page

The report feed reads saved AWS bills, the cost ledger, and launch records. It makes no AWS calls.
The pane groups amounts by UTC bill day and uses the user time zone for times and CSV exports.
A late read shows the last read date and the saved reason, when available.
Days with fixed costs and no runs show the cost and zero runs.
The job view shows Hana attempts and machine time outside those attempts.

### Build log: commands and report

| Command | Output |
| --- | --- |
| `buildlog snapshot` | writes one snapshot |
| `buildlog memory START END` | window report; ISO instants with offsets, else `usage: buildlog memory START END (ISO 8601 instants with offsets)`, exit 2 |
| `buildlog launches` | collects; prints the counts line |
| `buildlog sync pause <why>` / `resume` | see Mac sync below; other arguments: `usage: buildlog sync [pause <why> \| resume]`, exit 2 |

**Window report** (`memory.window_report`), host-scoped (`store.host_name()`), times in PDT:

```
Memory, <date time PDT> to <date time PDT>
earlyoom kills: N            (then one "<HH:MM PDT> <comm> pid <pid>" line each)
kernel OOM kills: N (builds B, CI C, elsewhere E)
builds: high +N, max +N, oom_kill +N; stall +N.N s; peak X GiB, limit Y GiB; swap peak ...
CI: ...
memory waits: N steps, total T, longest L, K reached the 15-min limit | memory waits: none
sccache in its service: every sampled minute | sccache outside its service: N min — <runs> | sccache service: unavailable
unsliced steps: N fell back to a plain run, M never tried a scope | unsliced steps: none
memory kills: N calls passed after a re-run, M failed later, K stopped after a step was killed twice | memory kills: none
zram: X GiB stored in Y GiB (R:1) | zram: unavailable
```

Slice lines use the snapshots nearest each edge within `SNAPSHOT_DISTANCE_S` (120 s), else `<slice>: no snapshot within 2 min of <time>`. A journal error or nonzero exit prints `journal unavailable`, never zero kills. A peak that did not rise in the window reads `at most X GiB (no new high in the window)`. A counter that falls in the window is a reset: `<slice>: reset in the window; since the reset ...`. Edges round up to the next millisecond (`stored_bound`) to match stored records.

**Daily report** (`buildlog report [day]`, `scripts/buildlog/report.py`). Every step-based section counts natedev's steps only (`host = 'natedev'`); `### Mac` holds the Mac's (`docs/as-built/mac-test-offload.md`). Order: `## Builds, <day>`; `### Waiting`; `### Rebuilds` (where compile time goes; `docs/as-built/build-followups.md`, Rebuilds section); one section per kind; `### Memory pressure`; `### CPU and disk pressure` (`docs/as-built/buildlog-memory-stalls.md`); agent calls; test builds; `### Power profile` (`docs/as-built/build-targets.md`); Tests by target; `### Mac`; port-lint; `### CI`; `### Tests per edit`; Disk; summaries; one-line totals and notes.

- `### Waiting`: a `Wait | Longest | Over 5 min | Waited | Total | Worst` table, always present, in this order: `Build-folder turn, behind another worker`, `Build-folder turn, behind its own call`, `Held target`, `Memory admission`, `CI queue`. Held-target seconds come from `calls.hold_wait_s`; memory seconds from `steps.mem_wait_s`. `Longest` names who and its time; `Over 5 min` counts above 300 s; `Waited` is the count out of the day's population; `Total` is worker-hours or job-hours; `Worst` gives the top three. Each row uses `wait_row`; an empty kind reads `none`.
  - **Build-folder split.** `build_folder_waits(connection, day) -> (another_waits, own_waits)` returns two `ReportedWait` lists (`tuple[float, str, str, str]`: duration, owner, name, started_at), one entry per call in each, with the call's part of the wait as the duration and the worktree as owner and name. It reads the day's `tool = 'verify.sh'` calls and the token holders: verify.sh calls with a `unit_session` and an `ended_at` on the day or later. `token_holders()` turns each into `TokenHolder(call_id, unit_session, worker, starts_at, ends_at)` over `[started_at + wait_s, ended_at]`, grouped by session so each call scans only its own session's holders.
  - The cargo token is held per worker session, so only calls of the same `unit_session` can cause a token wait. A positive `token_wait_s` on a call with a session goes through `attribute_token_wait(call_id, unit_session, worker, starts_at, wait_s, token_wait_s, holders) -> TokenWaitAttribution(behind_another_worker_s, behind_own_call_s)`; a call with no `unit_session` puts its whole wait in the another-worker row.
  - `attribute_token_wait` takes the wait interval `[started_at + wait_s - token_wait_s, started_at + wait_s]` and splits it at the boundaries of the overlapping same-session holders other than the call itself. A segment is own only when every holder covering it has the call's worker; every other segment, uncovered included, counts as another worker. Own is capped at `token_wait_s`; another worker is the remainder.
  - A NULL worker reads `(unknown worker)`. Session calls with no worker never wait but can hold the token, and a worker waiting behind one counts as another worker.
- `### Memory pressure` always has its heading. It carries `memory waits: N steps, total T, longest L (<caller>)` or `memory waits: none`, the three instrument lines (sccache, unsliced steps, memory kills; natedev's samples, steps and calls only), the stall table, and `60 s samples: peak used memory X, peak swap Y; peak builds B, peak CI C (process memory); machine stall: ...` (`unavailable` per slice without samples).
- A `p95` follows every average: the kind tables (`COMMON_HEAD = Runs, Failed, Avg, p95, Range`; `COMMON_SQL` fetches `group_concat(duration_s)`), each `AverageColumn` (`<title> p95`), the summaries, Tests per edit (`p95 to next green`) and the CI queue clause. `nearest_rank(values, percent)` uses sorted index `(percent*n+99)//100-1` and also serves the Test builds p75 and the Rebuilds package p50 and p95.
- `### CI`: head `Workflow, Runs, Failed, Cancelled, Avg, p95, Range`; the summary names `<n> cancelled` only when nonzero. The queue clause is `jobs queued <avg> on average, p95 <p95>`, plus `, <N> without a known queue time left out` when any, or `no job has a known queue time` (`(<N> left out)`). Days key on the run attempt's `started_at`. Both CI summary paths end with `ci_freshness(day)`: `; CI never polled`, or `; CI recorded through <time>`, plus `, no poll since` when older than `min(now, day end) - CI_STALE_AFTER_S` (2 h) and `, the last poll was capped` for a capped poll.
- `brp-launch` steps show as `example launches (brp)`; launches from temporary folders group under their worktree, not as scratch (`GROUP_AS_SCRATCH`).
- The Mac note starts `Mac: sync paused since <time> (<why>).` while paused.

### Mac sync pause (`scripts/buildlog/sync.py`)

The hourly task exchanges records with every configured SSH peer.
`sync_target(target)` exchanges records with one target. No program calls it.
This exchange contacts only that target and preserves its configured host paths, including `aws-build/`.
It skips a paused sync and never waits for the sync lock.
It uses the configured connection, reach, and rsync timeouts.
If the push fails, the task still tries the pull and records `ok: false`.
The task prints one line for each failure and preserves the step result for the caller.
The hourly task can retry the exchange.

The push to a peer sends only the new rows of a month file (`<host>/<YYYY-MM>.jsonl`, `<host>/samples-<YYYY-MM>.jsonl` and the `ci/` month files).
`copied_ends.py` runs on the peer in the reach command. It prints the size of each copy and the bytes at its two ends.
Natedev sends new rows with `rsync --append` only when all of these conditions are true:

- the peer copy ends with a whole row and is shorter than the source;
- the source holds the same bytes at the two ends of that part;
- the source has the inode that the last complete exchange saved in `sent_files` of the peer status.

Each other changed file gets a full rsync copy, so a rewritten source or a damaged, missing or cut copy is replaced.
A stopped append leaves source rows and at most one unfinished row, which readers skip. The next exchange then sends the full file.
A change inside an old part that keeps the inode and the two ends is not found; no writer makes such a change.

`buildlog sync pause <why>` writes `<root>/sync_paused.json` `{since, why}`; `resume` removes it. `sync()` holds an flock on `<root>/sync.lock` for its whole run; paused, it contacts nothing, prints `buildlog sync: paused since <time> (<why>); buildlog sync resume ends it`, returns 0 and leaves `sync.json` alone. `pause` takes the same lock (printing `buildlog sync: waiting for the running sync to finish`), so once it returns nothing contacts the Mac. `hourly` still polls CI while paused. `read_pause -> SyncPaused(since, why) | SyncRunning()`; `read_status -> SyncStatus(at, peer, ok, last_good: LastSynced | NeverSynced) | NeverSynced`. The reach check runs `mkdir -p <REMOTE_ROOT>; echo "rc=$?"` and judges the printed `rc=`; nonzero or missing (`reported rc=<n>` / `no rc= line in command output`) writes `sync.json` `ok: false` and exits 1. ssh exit 255 is a peer that did not answer (one line, exit 0). `rsync` keeps its exit-status checks.

### Build hold (`scripts/build_hold/build_hold.py`, `commands/build/hold.md`)

**Holder files.** `BUILD_HOLD_DIR` defaults to `~/.local/state/build-hold/`.
Each holder file contains one JSON line with `holder`, `since`, `for`, `release_eta`, and `keep`.
`release_eta` stores the release instant; old `"unknown"` values remain readable.
`keep` holds PID/start-time pairs and defaults to empty for old files.
Status and the Builds page show the saved quote when the file contains `words`.
Installed scripts refuse directory overrides or a changed `HOME`.
Unset the override or use a shell with the user's home.
The shell guard also refuses a read-only `HOME`.
Legacy free text remains readable.
An unreadable or malformed regular file remains a hold.
The types include `HolderIdentity`, `HoldState = NoHolders | ActiveHolders`, and `Holder`.
`ReleaseEta = KnownReleaseEta | UnknownReleaseEta` describes the release time.
`ReleaseRequest = NoReleaseEta | ClockReleaseEta | DatedReleaseEta` describes the request.
`write_hold` and `start_hold` take the resolved identity and the reason.
Agents quote Nate's request in `--for`. The command does not verify the words.
Holder files supply state to status and Rust release checks.
`home_holds(directory) -> HomeHolds(in_force)` reads holder files once and never reads the cycle.
Every present holder file remains in force, including when the cycle has `released_at` or `release_started_at`.
There is no releasing state.
Only removal ends the holder's hold.

Clear and drain require a future end time on natedev, mac and mac-linux.
The limit of 2 hours starts at the command and includes the time for started runs to finish.
The same holder can repeat the command before expiry to renew without a gap.
Each renewal starts a new limit of 2 hours.

**Drain.** `build_hold.py drain --for '<why>' --release-eta HH:MM --zone IANA` keeps the natedev runs that work until they finish.
It captures outermost gates that work, CI `Runner.Worker` processes, and builds that the enforcer could stop.
A gate works when it has a cargo child, an admission reservation, or a Mac or AWS claim.
A live step record also counts as a claim when the call cannot run on natedev, or waits for or runs on the Mac or AWS.
`remote_step_callers` names these gates in `LiveClaims.routed`, and clear and the enforcer never stop them.
A drain does not keep a routed gate. A later natedev step of that call waits for the release, unless its run took natedev.
An unreadable step record of a live writer makes the claims unreadable.
On 2026-11-15 a natedev hold stopped two gates whose builds waited for or ran on the Mac.
The drain also keeps each run that natedev took, also between its steps (`hold_enforcer.taken_runs`).
A kept run is its run controller process. A later step under that process is kept.
A taken run is one of these:
- the owner of a verify run slot, which holds natedev from the first local grant until the queue releases the slot or the outer verify call ends. A run that gave its slot back is not a taken run by this rule;
- the run of a live local reservation;
- the owner of a live local reservation with no run.
The drain keeps the run and the outermost working process of its step, so a step stays kept when its run controller exits.
A run that only waits has no slot and no reservation, so the drain does not keep it.
A gate that only waits, under no taken run, is not kept. It waits for the release like new work, and the drain does not wait for it.
Work under no taken run is kept by its own identity.
Unreadable claims or admission state keep every outermost gate.
With unreadable admission state, the drain reads each run from `BUILDLOG_RUN` (`pid:start`) of the working process or an ancestor, and keeps it when that run is a live ancestor.
The unit in `lanes.exempt_unit` gets no verify run slot, so the drain keeps its run only while a step has a local reservation.
Between its steps the drain does not keep it. A slot for exempt runs is a queue change.
It publishes the hold with the first keep list and records a boot-relative start-tick bound immediately before publication.
A second scan adds only identities that started before that bound.
The command merges those identities under the release lock before starting the enforcer.
If release removes the holder file during discovery, the command ends without restoring the file.
A drain by a holder that already has a hold on the target, also a clear hold, is a renewal. It does no scan.
It keeps only the runs that the hold already keeps and each `--keep`, so a run that started during the hold waits for the release.
Each keep entry has a PID and a start time.
The enforcer and the admission service use this same keep list for descendants.
The lineage reader uses process identity files without reading private environments or command lines.
New natedev runs wait for release or expiry.
The command stops no process and adds no stored state field.
It accepts `--keep` and requires `--release-eta` and `--zone` on each target.
Each 60 seconds, it prints `draining: N runs remain`.
Completion prints `drained; natedev stays held until release` and returns 0.
Ctrl-C returns 130 and retains the hold.
Status derives `draining (N runs left)` or `held` from matching live keep entries.
Status and the enforcer report list only live keep entries.
A reused PID does not count when its start time differs.
Status names each queued or running local CI placement and its state start time from existing admission records.
On natedev, each admission pass applies the same hold and lineage check to every local step waiter (`AdmitRequest`), CI requests included.
App launches (`LaunchRequest`) are not held; the enforcer does not stop them either.
The check uses the waiter's process lineage and the session that owns its run, so the holder's own steps and kept runs still start.
The client sends that owning session (`owning_session()`) in `AdmitRequest.session`; a worker in the holder's run is not held.
A request from an older client has `SessionNotSent` and falls back to the session in its queue row.
The service finds the own hold key once for each session in a pass.
An unreadable staff record gives no own hold key for that pass, so the step waits.
The same pass has no exempt unit, and the configuration read adds a warning.
A waiter that joined before the hold is held too; the check runs at each pass, not only when the waiter joins.
A held waiter keeps its place, gets a `HomeHeld` wait and starts at the release in its order.
A held waiter claims no between-steps slot and gives back a slot it claimed, so that slot can expire during the hold.
View and explain replies between passes show the holds of the last pass.
Only an unreadable hold state gives a legacy CI request `ReadingUnavailable`, which the client refuses after its retry time.
Other local waiters are not held while the hold state is unreadable; the enforcer stays their guard.
The CI client that nixos pins (bbc8803f4) does not know `HomeHeld`.
`snapshot_codec` writes it as `BehindHead` with a `_home_hold` field, and current readers restore it.
Current readers also read records written before List 846: the `_natedev_hold` field and the `NatedevHeld` kind.
GPU slot waits use the same shape with a `_gpu_slot` field.
Repository run limits use `lanes.<target>.<repository>` in `build_targets.conf`.
A missing key or a value of zero closes the lane to new runs.
Each lane is 0 or a positive whole number. There is no unlimited value.
A step that waits on a lane of 0 shows "the <repository> lane on <machine> is 0" on the Builds page.
A natedev lane of 0 is not an available place when the step has another place that is not excluded for good.
Placement then excludes natedev with "the <repository> lane on natedev is 0", and the step does not stand in the natedev line.
A step with no other place keeps its wait on the closed lane.
`lanes.natedev.hana` permits one Hana build run at a time on natedev. `lanes.natedev.cargo-liner` does the same for cargo-liner.
A run limit holds only candidates on that machine.
A wait for the run limit, the GPU test slot, or a busy Cargo folder names each holder as session and step (List 2862).
`RunLimitWait.holders`, `GpuSlotWait.holders` and `CargoFolderWait.holders` carry the names, for example `1 of 1 hana runs on natedev (p45-merge nextest)`.
A run with no recorded session shows as `run <pid>`. The names are not part of the wait's identity, so two waits with the same counts are equal.
A follower can start on the Mac while a natedev-only head waits for a run limit, Cargo folder, build space, or memory.
The head keeps its place for natedev.
A local run limit lets the head check its other candidates while the local token check or reading is pending.
The wait reply shows a known Mac resource wait before the natedev run limit.
It also shows that Mac wait when the capped local candidate needs a reading.
When the Mac is the only machine left for the step, the reply names the Mac also while it is absent or blocked. The episode line is then `waiting mac`.
The run log names each cause of that wait one time, with the words of `placement.machine_wait_text`.
If no other candidate can take the step or has a resource wait, the reply can show the natedev run limit.
Verify asks for placement first and takes no slot before it.
A Verify run takes its natedev repository slot with its first local memory grant, in the same admission decision.
The slot belongs to the outer Verify process.
If the caller returns all local grants before any step starts, the service releases the slot.
The run keeps its slot between local steps.
When the waiting steps of the run can use only another machine, the queue releases the slot and the planned memory hold in its next pass (List 5996).
Only a fixed exclusion of natedev counts: a Mac fact, a pin to another machine, or a closed lane.
A busy Mac, a full or switched-off natedev, or a wait for memory releases neither.
While it waits, a Hana GPU mend or Clippy repair keeps both, because it runs on natedev after its AWS claim.
A speculative copy releases neither, because it repeats a step of the run.
A later natedev step of the run waits in the usual order for its slot and its full need.
When the queue authorizes a remote step, it releases the run's natedev slot if no local step uses it.
If a local grant still uses the slot, the queue checks again when that grant ends.
The slot becomes free when the last local grant ends during the remote step.
This also applies when the remote step starts before the local grant.
At remote authorization, the service saves the resolved slot owner.
If the service cannot select a slot owner, it saves the verified process chain for the later local grant.
The service uses the saved owner or process chain after restart.
Once the service selects an owner, it keeps that owner for the remote step.
A speculative copy keeps the slot with its local step.
A later local step takes a slot through the queue with its memory grant.
After the outer Verify process exits, the service keeps the slot until all local grants that use it end.
A child Verify uses a live ancestor Verify's slot for the same repository.
A `doc` step takes the slot like each other step. In a step list, it uses its list's slot.
The service verifies each process in that chain by PID, start time, and parent PID.
A run that never receives a local grant takes no natedev slot.
The exempt unit takes no natedev slot.
A run that waits for its repository limit holds back no step of another repository.
This also applies when the run does not fit in memory, waits for a GPU test slot or waits for its Cargo folder, and to each step of its repository behind it.
A step that has its run place and waits for a GPU test slot also holds back only the later steps of its repository.
This also applies when the step does not fit in memory.
A step that waits for memory while a GPU test slot is free, or that needs no slot, holds back all later steps.
The service saves the resolved slot owner with each local grant.
The service uses this owner after a child exits and restores the owner watches after restart.
If an older grant has no saved owner, a local Verify grant for the same repository prevents remote release.
Each other local run counts while it holds a memory reservation: `gate`, `test-affected`, `/build:hand_made`, and each Cargo command that builds (List 6096).
`REPOSITORY_RUN_STEPS` lists these steps. The queue knows a Cargo command by its step, so a script, a detached run, and a direct `cargo` call count too.
`cargo run`, `cargo fmt`, and commands that build nothing do not count. A CI job of GitHub does not count.
A Cargo command below a Verify run that holds a slot uses that slot. It does not count a second time and does not wait for its parent.
The queue reads the parents of the command, also above its own run. So the push check of a merge run uses the slot of that merge run.
Cargo inside a step that the queue started makes no queue row, so the step counts one time.
`lanes.natedev.claude_commands` applies the same rule to its repository.

A command that nate starts himself counts and does not wait for the run limit (`named_machines.user_command`).
A limit of 0 closes the lane, and this command does not start either.
nate starts a command in one of these ways:

- At a terminal: the process chain passes the check of a user terminal, and no Claude or Codex process is above the command.
- In the editor Zed: a process above the command runs the program file `ZED_PROGRAM`, with no Claude or Codex process between them.

If the service cannot prove one of these, the command waits as an agent's command.
The check of Zed reads the program file and no variables, because an agent can open the editor for nate.
Three commands of an agent look like commands of nate. bob accepted these gaps (Dec 23):

- `herdr pane run` types a command into a shell that nate opened.
- The agent inside Zed starts commands from the Zed program itself.
- An agent that controls the screen or the keyboard types as nate does.

The admission service uses the Git repository name when a gate profile supplies an absolute path.
The unit in `lanes.exempt_unit` can start above the limit. Each of its counted steps counts toward the limit, also a step of `verify.sh`.
A value that matches no staff row, a name that matches more than one row, or an unreadable staff file gives no exempt unit.
The configuration read then adds one warning that names `build_targets.conf`, the key, the value, the cause and the command that shows the rows.
Builds, gates and gate cleanup continue; the merge unit runs with no exemption until the value is repaired.
The Builds page shows the count, limit, repository, and machine for a run-limit wait, and each machine the run can use.
The snapshot codec writes the gate wait as `BehindHead` with a `_run_limit` field, and current readers restore it.
An existing CI reservation continues when the enforcer cannot stop its account.
No process permission changes support these checks.
Only nate can order a clear, including a renewal.
Agents must give his exact words with `--words`, the tab with `--tab`, and the time with `--time`.
Use `HH:MM` or `YYYY-MM-DDTHH:MM` in the zone of `--zone`.
A time without a date means the most recent occurrence.
The command refuses a future date and time.
A user terminal needs no quote. An unproved caller needs all three values.
The process chain must reach init, and the command must read each process's stat file.
At least one process must have a terminal. No process can have an agent session or run Claude or Codex.
The command must read its own environment. It checks every readable environment for agent markers.
An unreadable parent environment adds no marker. SSH and systemd terminals use the same rule.
The command cannot prove that the words are real.
Each clear starts the enforcer before it notifies the producer of the member with the `BUILD_QUEUE_ALERTS` duty.
A delivery failure leaves the clear in force.

The holder, a producer, or nate at a user terminal can end the hold.
`--holder` selects the hold. The command checks the caller's staff ID separately.
A worker has its own staff ID.
A producer can release a hold in its own production without an answer.
For another production, ask the holder's producer first.
Give the answer with `--words '<answer>'`.
Ask the holder directly if the holder is a producer.
The command also requires an answer when it cannot find the producer.
The command cannot prove that the words are real.
When someone else ends the hold, the command tells the holder and its producer. It skips the caller.

**Clear.** `build_hold.py clear --words QUOTE --tab TAB --time HH:MM --for '<why>' --release-eta HH:MM --zone IANA` stops queued gates and running work outside the hold's allow rules.
The command checks the end against `block_max_hours` in `config/mac_test.conf` before it creates a hold.
It retains explicit keep entries and their children.
The command leaves the target held until release.
`clear` and `drain` accept an optional positional target before their options.
`release [target]` uses the same target form.
The shared `default_target=natedev` key selects the target when the word is absent.
natedev and each configured SSH target (for example `mac` and `mac-linux`) support these commands.
Each target keeps its own holder, release and enforcer records.
An unknown name, AWS, or `all` returns exit 2 with `build_hold: unknown hold target <name>; valid targets: ...` and changes no target.
A clear on an SSH target stops a Mac step that `verify.sh` runs through `offload.py` alone. The run and its steps on natedev and AWS go on.
The run asks the queue for the stopped step again, and the step waits until the release.
On `mac-linux`, the gate process holds the launch, so a clear stops the whole gate. A direct `offload.py` call also stops as a whole. Both get the restart notice.
A runner that ignores TERM gets one KILL after `TERM_GRACE_SECONDS` plus `leftover_timeout_s`.
An SSH drain keeps runs that started a step on that target.
A Mac block covers both the Mac and its Linux guest.
Each block and renewal requires `--hours N` within the same limit.
The queue can use the Mac after expiry or release even if the watcher must retry the CI switch.
Both checks use the saved launch permission and the live run identity, including between steps.
A direct claim keeps its owner's run. A queue assignment without launch permission does not qualify.
The queue checks the submitting process and its ancestors against the saved PID and start time.
Each kept run finishes all its steps. Other work waits unless it belongs to the holder.
The block watcher waits for the kept runs and CI Mac jobs before it sends the free message.
Only on nate’s order, use `/build:hold clear mac` to stop Mac steps that the queue started.
Only on nate’s order, use `/build:hold clear mac-linux` to stop guest gates that the queue started.
The queue never waits for the release lock when it gives a launch permission. A busy lock answers `build hold changing`, and the runner asks again.
Use `/build:mac block <why> hours N` and `/build:mac unblock` for a Mac maintenance block.

### Step state publication

`step_record.py write --report` writes the JSON record once for each verify call.
It prints the clock offset in microseconds, the JSON path, and the sibling state path.
`initialize_step_record` saves those values and the original JSON text.
Bash uses `cmp` to compare the JSON bytes with the saved bytes before each state publication.
A missing, damaged, or changed record refuses the step with exit 2.

`publish_step_state` writes a state word and an optional target to `.step-<call id>.state-$RANDOM` beside the record.
Bash replaces `<call id>.state` with `mv` in the same directory.
It starts no Python process and performs no fsync for this temporary call state.
The cleanup removes the JSON record, the state file, and this call’s `.step-<call id>.state-*` files, in that order.
The `state` and `remove` Python CLI verbs no longer exist.

`step_record.read` opens the state file before it reads the JSON record.
It checks the writer process before it decodes the record, and keeps the state file open until it returns.
The writer is the record's `pid` and `proc_start`.
When the JSON is damaged, the writer is the pid in the call id (`v<UTC stamp>-<pid>-<random>`).
An ended writer, or a pid with another start time, returns `StaleRecord`, even when the record is damaged.
So a damaged record of a killed gate does not make the hold claims unreadable for good.
Without a state file, the reader keeps the original row.
The open state file supplies the UTC update time from its modification time.
An unknown state word returns `UnreadableRecord` through the existing validation path.
`on_mac` selects `mac`, and `on_natedev` selects `natedev`.
`on_ssh` and `waiting_ssh` keep their supplied target.
`verify.sh` supplies a target only with these two words, so other state words have no selected target.
Readers continue to find records through `*.json` only.

A tree-writing step publishes `writes_tree <state>` with an optional target for its whole lifetime.
The reader applies `natedev_only` with the reason `step writes the tree`, then joins the state and target normally.
The state remains visible so the hold enforcer can stop compiling steps in `on_natedev`.
A bare `writes_tree` has no state word and returns `UnreadableRecord`.
After the step, `run()` publishes `local_noncompiling` to restore the call's original decision.
The token boundary and the per-step release remain unchanged.
After a crash, readers ignore the record when its process identity is stale.

**Hold enforcer.** A holder file always means a hold.
Cycle release fields grant no permission.
`hold_enforcer.py run` checks once each second.
It reads the cheap process table once.
It then reads environments for this user's processes.
It reads arguments and working folders for candidates, their ancestors, and processes with call ids.

A process with `BUILDLOG_CALL_ID` uses `step_record.read`.
Live states `on_mac`, `waiting_hold`, `waiting_mac`, and `local_noncompiling` continue.
Children in `on_natedev` stop during another holder's hold.
The live record's controller PID and start time always continue, so verify can route the step again.
A missing, stale, or unreadable record grants no permission.
Only processes without a call id use command-name rules.

The enforcer matches arguments and executable basenames.
This includes absolute Rust toolchain, cargo bin, and Nix paths under direnv, systemd-run, or a Codex sandbox.
Matches include building cargo verbs from the shared set in `hold_applies.py`, nextest, compilers, clippy-driver, cargo-tile-real, and session-owned rust-analyzer.
They also include Python unittest, pytest, `test_*.py`, basedpyright, and shells that run `test_*.sh`.
Mac coordination scripts, version probes, cargo lookup verbs, and basedpyright-langserver continue.
The type check hook (`post-tool-use-basedpyright.py`) does not start basedpyright while a natedev holder file exists.
It says "not checked: build hold", also to the session that owns the hold.

The sole holder's runs continue.
Its `--keep <pid>` list and descendants continue after PID and start-time checks.
User terminal and desktop app runs continue without agent ancestors or session markers.
Shared sccache-server work, the enforcer, and its ancestors continue.
A run from before `since` has no special permission.

Every other run receives the holder and reason on stderr when possible.
The enforcer sends SIGTERM to the root first, then its descendants.
After two seconds, it sends SIGKILL to survivors.
It checks the start time before each signal.
A route state change does not cancel a pending kill for an identity that the enforcer already stopped.
New Mac children stay protected.
A release, sole-holder ownership, or an explicit keep still cancels that kill.

Each stopped root writes a permanent `hold_build` row through the shared audit writer.
Schema 21 adds `action=audit|stopped`; readers treat old rows as audit rows.
The row carries the root's `call_id` from `BUILDLOG_CALL_ID`, or an empty value.
Verify can thus find a stop after the hold ends.
Both stop paths register the owning session before the first signal.
They also register the nearest command agent when its recipient key differs from the owner's session id.
`run_agent(process, ancestors)` returns `RunAgent(session_id)` or `NoRunAgent`.
It checks the command first, then each ancestor in order.
At each process, `CODEX_THREAD_ID` gives the key `codex:<thread>` before `CLAUDE_CODE_SESSION_ID` gives a Claude session key.
The cycle keeps both recipients without adding a field.
The enforcer requires a call ID before it signals `verify.sh` or `gate.py`.
Each waits at its own hold gate.
With a call id, the record decides.
Verify routes eligible steps to the Mac and waits for other steps.
Their running natedev test and type-check children still stop.
They write stopped rows with the PID and start time.
The gate reads those rows and reruns the stopped modules after release.
No run pauses: cargo must release `/dev/steve` slots and locks, and wall-clock limits continue.

`clear` starts the user unit `build-hold-enforcer` with absolute paths, or keeps an active unit.
Without systemd-run or a user bus, it starts a detached process.
`BUILD_HOLD_ENFORCER_DIR` holds the singleton lock.
No paused record or thaw exists.
`run` exits when no holder file remains.
`release_overdue(release, now)` decides whether a known release time has passed.
Status shows `release overdue since HH:MM <zone>` for that hold.
The hold status and holder text add `, overdue` after the ETA.
The enforcer ends a hold at its release time (`end_holds_at_end_time`).
It releases the hold and then sends the holder one message through `send_holder_message`, which also serves `tell_wait_holder`.
The message names the machine, the purpose and the release time, and says that new work can start.
If a release fails and the hold remains, the enforcer tries again after 60 seconds.
If the hold has ended but its release notices have an error, the notices stay pending, and the enforcer sends the holder no message.
A failed message is printed to stderr and is not sent again.
At its start, the enforcer removes the `overdue-notices/` folder of the former overdue message.
On natedev, a pass judges the builds once while the holds do not change.
An old gate from before a `clear` adds one judgment to each pass until the enforcer stops it or it ends.
`scan` reads state without changes and prints allowed, kept, or would stop, with the owner, reason, and pass time.
Status and the hold-start audit print kept runs and `--keep <pid>` for runs that would stop.
A read-only pass after release on 2026-10-28 took 0.585030 seconds over 1,736 processes.
This measurement sets no pass-time limit.
Other users' processes, such as the CI runner, are outside its reach.
Runs shorter than one pass can finish first, so call guards refuse those starts.

**Build call guard.** `settings.json` installs `scripts/hooks/pre-tool-use-build-hold-guard.sh` for Bash PreToolUse. 
The Bash front reads stdin once.
It starts no Python when the hold directory has no entry.
The input must also name `cargo` or `gate.py` before the Bash front starts Python.
 An unreadable hold path also starts the decision reader. Otherwise it passes the same input to `pre-tool-use-build-hold-guard.py` and relays its output and status. The guard refuses raw building `cargo` verbs (including short forms and `+toolchain`) while a non-holder natedev hold applies; removal ends that holder’s hold. All `verify.sh` calls pass, with or without a step record: verify routes eligible steps to the Mac during the hold and waits for other steps. Non-building calls pass. The Python guard checks the command through `tool_call_text.py`, checks for a hold entry, then imports `scripts/build_hold/hold_applies.py` in the same process. The helper uses `target_state(local_target())`, `home_holds` and `caller_holds_only_own()`. The sole in-force holder may build. Other sessions see `natedev builds are held by <holder>. Keep working, writes included. Use verify.sh: eligible steps go to the Mac; other steps wait. Raw cargo and gate jobs must wait for the hold to end.` Only in-force holders are named, with `holder_text`. The helper exits 0 with that refusal on stdout, 1 silently when builds may run, or 2 with a read error on stderr. The guard denies hold read errors and any other exception in its decision path with a one-line reason that names the failed read. Only an explicit allow decision permits a build; no wait is registered.
The cargo verbs include `mend` and `miri`; the guard does not match `verify.sh` step names or options.
The guard applies the same hold decision to all `gate.py` modes.
This applies to direct calls and calls through Python or `lib/py`.
The refusal tells the caller to run after the hold ends.
Quoted mentions and written examples pass.
Codex workers use the same Bash front and guard through `scripts/hooks/codex_hooks.py`.
The staff run pointer identifies the director for workers of the sole holder.
Those workers may build.

**CLI.**

| Command | Behavior |
| --- | --- |
| `clear [target] [--holder N] --words QUOTE --tab TAB --time HH:MM --for TEXT [--keep PID]... --release-eta HH:MM --zone IANA` | The default target is natedev. A missing end or an end over 2 hours away returns exit 2 without changes. Use `HH:MM` for today or `YYYY-MM-DDTHH:MM` for a later date. Clear starts the enforcer, prints the notice and audit, and stops work outside the allow rules. It registers stopped sessions for release. Renewals retain kept processes. |
| `drain [target] [--holder N] --for TEXT [--keep PID]... --release-eta HH:MM --zone IANA` | Drain requires the same end time as clear. It keeps started runs and holds new work until release or expiry. |
| `quiet [--max-wait 600]` | Waits for remaining builds; busy while any user's `cargo`, `rustc` or `cargo-nextest` run; counts each command by user (`your builds still running: 7 cargo, 5 rustc; ci-runner: 2 rustc`). Exit 1 when busy. Load does not delay it. Exit 0 prints `builds are quiet: no build runs. 1-minute load <load> is other work: <five heaviest processes>`, with user, command and current CPU percent over about one second, or `none visible`. Only success takes the CPU window: two reads of `/proc/<pid>/stat` user and system ticks divided by elapsed clock ticks; processes that end or use no CPU in the window are skipped. |
| `wait` | Returns at once through the shared local hold check. Exit 0 permits a build only when no other session’s holder file exists. The sole holder may build. Exit 10 refuses and registers the session for release notice; exit 12 means unreadable state. Cycle release fields never grant permission. Start only on 0; after 10, wait for release and check again. |
| `record-recipient --session-id --name` | Written by `top_level.py`. |
| `release [target] [--holder N] [--words ANSWER]` / `release --resume` | Removes its holder file first, then records released_at and release_started_at; notices follow after the last file is gone. Other holder files keep the hold in force. One notice per recipient; the memory gate orders builds. `--resume` refuses while any holder file exists. Other targets return exit 2 without changes. |
| `status` | One line per holder with since, reason and ETA, its keep list, cycle delivery rows, and the audit with `--keep <pid>` for each run that would stop; or `no build hold`. Then `release pending:` lines name unfinished releases and their unsent recipients, using the release drain's reader, and `/build:hold release` to finish them, even with no holder file. A damaged record or cycle is named with its path, error and the command that sets it aside. Status changes no file. Present files stay held despite cycle release fields. |
| `audit` | Reads running build processes from `/proc`. Prints session-owned builds by class. Records other_session and no_session builds when a hold is in force. |

**Build audit.** `audit_builds(proc_root, holders)` reads `cargo-tile-real`, `cargo`, `cargo-nextest`, `rustc` and `rustdoc`. One top cargo or nextest process is one build. Nested cargo, nextest and compiler processes are its children, including through a shell. A compiler with no cargo ancestor is a separate build. The audit reads each process start time before and after its other files. It checks the process and its ancestors again before classification. A parent with a later start time cannot own an earlier child. An unreadable environment does not remove the build from the audit.

The owner comes from `CLAUDE_CODE_SESSION_ID`, `owning_session(environment)`, or `CODEX_THREAD_ID` on the process or an ancestor.
Otherwise, the nearest `claude` or `codex` ancestor supplies the owner.
An agent without a session id has a command, PID, and start time as its identity.
The `holder` class uses the file key rule from `caller_holds_only_own`.
That session's hold must be the only hold in force.
The `admitted` class requires membership in `builds.slice` or a matching reservation owner from the service's bounded `view` query.
The audit compares both the PID and start time for the process and its ancestors.
An unavailable service causes the same audit error as an unreadable admission folder did before the service.
An inherited verify call id does not prove admission.
The other classes are `other_session` and `no_session`.
These classes describe ownership and admission; the enforcer applies its allow rules separately.
The printed audit omits `no_session` builds.
The audit sends no messages and stops no processes.
The `clear`, `drain`, `status`, and `audit` commands accept `--proc-root` for a fake process tree in tests.

The audit calls `hold_enforcer.record_build(..., action="audit")` for each `other_session` or `no_session` build. The enforcer uses the same writer with `action="stopped"` for each stopped root. Both call `store.append_line` in the current process, after the audit read; no detached audit recorder runs. The kernel boot id, PID and process start time identify the build. The permanent file is `buildlog/<host>/hold-builds-<hold hash>.jsonl`. A separate `.lock` file covers the duplicate check and append, once per build, holder key, `since` and action. A new hold or a reused PID gets a new row. Index schema 21 adds `action` to `hold_builds`; old rows read as `audit`. Rows record hold identity, build identity, class, owner, command as shell text, working directory and observation time. Holder and admitted builds get no audit row.

**Holder key.** A staff holder uses its fixed staff ID as the file key. Without `--holder`, the session of the caller (`staff.lead_identity`) must resolve through `staff.snapshot().by_current_session`. A given holder resolves through its fixed ID, current session, or current staff name. An explicit holder outside staff keeps its given text as the key. Registry names and former names do not select holds or release records. `Holder.name` shows the current staff name when the key resolves. `cycle["holders"]` retains the key from `start_hold`. `holder_path` replaces unsafe file-name characters in that key. A recorded release matches the resulting file name and its `since` instant. The deployment converter handles old keys once; runtime readers accept only the fixed key.

**Hold cycle.** `release_directory()` uses `BUILD_HOLD_RELEASE_DIR` when set.
Otherwise, it uses a sibling of `holder_directory()` named `<hold folder name>-release`.
With neither variable set, the release folder remains `~/.local/state/build-hold-release`.
`current` names `<id>/cycle.json`.
The writer replaces this file atomically under `release.lock`.
`HoldCycle` stores its id, open time, and holders with `{since, released_at}`.
It also stores recipients by session id, release start, and `ReleaseEntry` rows with session id, name, and delivery outcome.
The first hold with no files opens a cycle without reading an old one.
With other holders, it joins the cycle.
Without a readable cycle, it writes its holder file and opens no cycle.
Readers still accept old cycle files with call, generation, and gate fields.
These fields no longer control a build.

**Release** (`release_cycle`). Under `release.lock`, `release_hold` first removes the holder file and queues the `ended` event. Only then does `release_cycle` record the holder's `released_at`. With another holder file present it prints `released; still held by <holder> (for ..., release eta ...)` and sends no notice. After the last file is gone it records `release_started_at` and sends notices. A stopped release leaves either a present file that still holds, or no file and a released hold; cycle fields grant nothing. All `wait-local` calls can then return and enter their memory gates. No waiter acknowledgement or turn can delay release. The memory gate orders the builds and starts each only when memory is available.

After the file is gone, `notify_release` checks each recorded recipient before it sends.
The notice says to start builds and BRP launches now; the memory gate orders them.
No answer is needed.
Claude session keys use `socket_for`, which returns `RecipientLive | RecipientGone | RecipientLookupFailed`.
Lookup exit 1 means the session is gone. Other lookup failures retry up to three times, one second apart.
Release reads one staff snapshot per cycle with notices to send.
Release sends Codex notices through `send.py --skip-closed --to codex:<thread> --text <notice>`.
The sender checks both machines for a route when it has no usable local route.
With `--skip-closed`, a complete search with no match returns `ABSENT` with exit 8.
An unknown Codex thread identity prevents the sender from confirming absence.
After automatic forwarding, the sender accepts a peer's `ABSENT` result only if its local search also proved absence.
When the roster shows only closed or stopped worker panes, send returns `CLOSED` with exit 7.
Release records `WorkerClosed`. The next assignment starts the worker.
Release records a confirmed missing session as `RecipientGone`.
If the staff row is also absent, release removes the recipient from the cycle's recipient list.
Release recovery uses each session's first saved outcome to decide whether to restore a removed recipient.
Both routes use the same notice text.
Send exit 0 gives `Delivered`. Exit 1 gives `QueuedUnconfirmed`. Other failures give `DeliveryFailed`.
A failed Codex send prints the sender's error detail on stderr.
The cycle saves the outcome after the sender returns.
A stopped send stays pending and can repeat the notice on retry.
`Not reached, tell them yourself: <session name> (session gone)` names each gone session once when no later release can reach it.
`Release notices still pending for <name>, ...` names each session with unsent notices once.
It also names a recipient whose staff row remains after its session is gone.
`cycle_status_lines` prints delivery outcomes.
Release waits for no answer, build or memory allocation.

**Stopped run notices.** Each run that a hold stopped has its own entry with a run ID.
Release sends one notice for all unsent runs that go to the same owner, worker and director folder.
The notice gives the run count and each run ID. Runs with the same label share the label.
When the owner is closed or gone, the runs go to the director. Each director gets one notice for the runs of all its closed workers.
One notice names at most `RELEASE_NOTICE_RUN_LIMIT` (500) runs, so it fits in one argument. A longer list goes in more notices.
Every entry of a notice gets that notice's outcome. A session that owns runs gets no separate session notice.
A delivered or queued entry is never sent again. A release that finishes a pending record sends only its unsent entries.
A run of a gone Claude session with no director has no route. It is recorded as `RecipientGone`, is not retried, and is named under `Not reached`.

`release --resume` supports a file left by an old release. It refuses while any hold is in force. With no cycle, the holder broadcasts the release. `open_cycle`, `save_cycle` and `write_hold` write a complete temporary file before `os.replace`; holder temporary files stay outside the holder directory.

**Release intent.** The last holder's release is saved atomically in `BUILD_HOLD_RELEASE_DIR/pending-release.json` before its holder file is removed. A new hold keeps an earlier pending record under `releases/<release-id>/`, so it cannot drop that release's notices. `release` and `release --resume` drain each pending record on its own when no hold is in force: a record whose notice or broadcast fails stays pending, and the drain goes on to the next. Under the release lock, a damaged pending record or referenced cycle is renamed with the same `.damaged-<UTC YYYYMMDDTHHMMSSZ>` suffix used for a damaged current cycle (`-2`, `-3` when taken). One line names its path, error and saved path, and the drain continues. A damaged or missing cycle is rebuilt from its pending intent's holder and recipients before sending; an uncertain delivery can repeat. A stop after the rename leaves the intent available for a rerun. A drained record becomes the completed receipt at `receipts/<holder-key>/completed-release.json`. Each new completion replaces that holder's receipt if it is as recent or more recent. Release lookup reads completed receipts in that directory. A release without a usable cycle keeps its broadcast pending until the broadcast returns. Live holder files take precedence over receipts. A finished release prints `hold is already released.` even after another cycle opens, followed by the details of any record it drained, `Not reached, tell them yourself` lines included.

`status` reads current and retained pending releases without taking the release lock or changing files. Each `release pending:` line gives the holder, release time in the user's zone, each unsent recipient once and `/build:hold release` to finish it. Each recipient shows its staff name when a staff row matches its session. Otherwise it shows the recorded name, which is often the session ID. A recipient with stopped runs shows the count, for example `phases (160 stopped runs), 341b4683-5b89-4a73-a075-887be3211060 (9 stopped runs)`. Queued notices follow as `; queued: <names>`. Status and the drain call `release_notices` to validate the referenced cycle id and select the same first entry for each recorded recipient. A missing cycle entry, `NotAttempted`, `DeliveryFailed` or `WorkerClosed` means unsent. `RecipientGone` means unsent only for a Codex session, because its thread can open again. `QueuedUnconfirmed` is not unsent: the queued notice arrives when the session returns, so a release does not queue a second copy. A broadcast says `every session (broadcast)`. An unreadable record or cycle, including an id mismatch, is named by path with its error and the command that sets it aside. Completed receipts add no pending line.

**Damaged record.** `read_cycle` validates the `HoldCycle` shape, session identities, and delivery outcomes.
Each holder's `since` must have a time offset.
It raises `ReleaseRecordReadError`, a `ValueError`, that names the fault.
An invalid holder time uses the same recovery path as another unreadable record.
Changing commands call `read_cycle_for_change() -> HoldCycle | NoCycle | DamagedRecordSetAside(path)` under the lock.
On damage, it renames `cycle.json`, including a dangling symlink, or `current` when no cycle file exists.
The new name is `<name>.damaged-<UTC YYYYMMDDTHHMMSSZ>`, with `-2`, `-3`, or later suffixes when needed.
It removes `current` and prints `release record could not be read (<error>); set aside as <path>; this hold now releases every session at once`.
Read-only `status` prints `release record could not be read: <error>; /build:hold release sets it aside and ends the hold`.
It changes nothing.

**Recorded hold intervals.** A new holder file queues a `began` event after writing the file; every removal in `release_hold` queues `ended`, using that file's key, name and reason. Repeating a hold writes no event. The event's UTC `at` is taken under the coordination lock and queued there; a detached `record.py hold-event` starts after the lock closes. A stalled event log cannot delay hold or release. Both reports read current coordination state independently. A lost event reads `end not recorded` or `began not recorded`, never a changed hold. The index keeps one row per event with its source file; the `holds` view pairs by host, target and key, ordering equal instants began first. Overlapping holders count once in held duration. A present holder file keeps an interval with no recorded end open, regardless of cycle release fields. Times shown use the user's zone, stored instants UTC.

**Target selection.** `clear`, `drain`, and `release` accept one optional positional target.
The shared target reader supplies configured names and `default_target`.
natedev and each configured SSH target act. `configured_hold_target` reads the name.
An unknown name, AWS, and `all` print one unknown-target line and return 2 without changing state.
The parser rejects `--target` and the trailing `target <name>` form.
`/build:mac block <why> hours N` and `/build:mac unblock` retain the Mac maintenance workflow.

**No-cycle release.** With no cycle, `release` calls `release_hold` under the lock; the last holder's line becomes `released, builds may resume. No hold cycle: broadcast this release to every session.`, and the command doc has the holder broadcast it with `/notify_top_level --here`. A cycle release's final line never carries that clause.

### Broadcasts to sessions (`scripts/message/top_level.py`, `commands/notify_top_level.md`)

`top_level.py` takes no arguments (any argument: `usage: top_level.py`, exit 2) and runs no ssh. `forwarded_sessions()` reads this machine's roster (`roster.roster(os.environ, roster.ThisMachine())`, `docs/as-built/session-roster.md`) and keeps each `roster.is_top_level` row: a Claude session that is neither a worker nor a unit director under a showrunner, so a unit director with no running showrunner is included. It leaves out the sender by `roster.sender_identity` and `roster.is_sender`: `CODEX_THREAD_ID` first, then `CLAUDE_CODE_SESSION_ID`; with neither set nobody is left out. Roster problems print on stderr as `top_level: roster: <problem>` and the rest still prints. Each row's socket comes from the newest running record for its session id (`sessions.running_sessions()`), so a conversation two processes hold (resumed in a terminal while the desktop app still has it open; seen 2026-10-08 as `bevy_brp` listed twice) is listed once, and two sessions that share only a name are both listed. Each row becomes `AddressableSession(name, session_id, address) | UnaddressableSession(name, session_id)`. Only addressable sessions print, one `<name>\tuds:<messagingSocketPath>` line each, sorted by name then address, and are recorded as hold recipients (`build_hold.py record-recipient`; `main` returns 1 when a record fails); each unaddressable one prints `not reachable: <name> [<session id>] has no messaging socket` on stderr. `/notify_top_level` sends to each `uds:` address, adds every ListAgents peer on another machine unless `--here`, asks showrunners to pass the message to their unit directors, names held or refused deliveries by name and address, and reports each `not reachable` line as a session not told.

2026-11-11: Dailies and their build-hold footer were retired.
Use `build_hold.py status` to read holder and release-delivery state.

### Disk floor: what it removes (`scripts/lint/sweep.py`)

While `/` has less free than `sweep_free_floor_gib.<host>` in `config/lint.conf` (300 GiB on natedev), `hold_floor` removes build output from the cargo target directories under `sweep_floor_roots` that no build holds. It removes only the shortfall (`budget = total - (floor - scanned_free)`, with `scanned_free` read after the scan that measures the caches, so space another process frees during the scan is not taken again; at or above the floor after the scan it takes nothing), from idle targets in last-use order, oldest first, across all locations (`/tmp` targets have no special priority; `build-targets.md` → Build output retained by the sweep):

- A target that goes away during a pass counts as done. The pass finishes with status 0. Its bytes do not count as removed.
- **What a target is.** `is_cargo_target(directory)`: a directory holding `.rustc_info.json`, or cargo's `CACHEDIR.TAG` (matched on its line `# This file is a cache directory tag created by cargo.`) beside a build tree (`build_trees`). `target_dirs()` and `disk.py`'s `outside_directory_bytes()` both call it. Either marker alone misses targets: into a folder cargo creates, the tag and `debug/` appear at once and `.rustc_info.json` comes when the first build ends, or never; into a folder that already exists (mend's wrapper makes hana worktrees' first) cargo writes `.rustc_info.json` early and no tag.
- **Targets in use.** A target is busy while a build holds its Cargo locks.
  It is also busy when a live process uses an executable, working directory, or mapped file under it.
  `process_uses()` checks `/proc/<pid>/exe`, `cwd` and `maps`.
  A cargo-nextest or `verify.sh` process also keeps its workspace targets busy, including time between test binaries and time in the build queue.
  The scan recognizes `verify.sh` directly or as the first script argument after options to `bash`, `sh`, `zsh` or `dash`.
  `workspace_targets()` resolves `--target-dir`, `CARGO_TARGET_DIR`, Cargo config, or a target beside an ancestor of the working directory.
  The use text is `runs verify.sh in <cwd>`.
  nextest holds no Cargo lock during tests and executes binaries from `deps/`.
  A floor sweep at test 2105 of 4072 left 1965 hana tests unable to execute their binaries.
  `hold_floor` prints `lint sweep: pid <pid> <how>; <target> left alone` and counts the target as held.
  `sweep_workspace` prints `… skipped` and removes nothing from the busy target.
  A running app also keeps its target busy.
  Executable or mapped paths that end with `(deleted)` do not count as use.
  The sweep cannot remove or damage those files.
  A process with only deleted files under a target leaves it idle when its working directory is outside.
  A hung cargo-berth process held 26 GiB of cargo-liner-berth output for three days before this rule changed on 2026-10-21.
  One scan of `/proc` covers every target and runs only below the floor.
  A measured scan took 0.21 seconds over 110 targets and about 600 readable processes.
  Without `/proc`, as on the Mac, the scan finds no use.
- **Roots.** `sweep_floor_roots` is `~/rust`, `~/.local/state`, `~/.cache` and `/tmp`. `~/.cache` came in on 2026-10-21, after 421 GiB of idle targets under `~/.cache/trace-targets` had stayed unseen; it adds 0.4 s to the walk (21,000 folders). `~/.cache/sccache` holds no `.rustc_info.json` and no cargo tag, so it is never a target.
- **Agent scratch under /tmp.** The nightly job runs `sweep.py --unused-folders --all-machines` once a day.
  After the build folder sweep, it calls `tmp_sweep.run_if_due` on natedev (List 749).
  `sweep.py --floor-only` calls `tmp_sweep.run_if_due` before `hold_floor`.
  The tmp sweep lists eligible entries for vetted manual removal.
  It runs when `tmp-sweep.stamp` in the lint-sweep state folder is at least `RUN_INTERVAL_SECONDS` old (one hour).
  It updates the stamp before each run, so a failed run also waits an hour.
  The published list goes into nate's approval of each kind (List 2858). The sweep sends no notice and asks nobody.
  Only the scratch folder of an ended session that holds no file gets the `scratch` kind.
  Removal requires `scratch-removal-proof.json` and nate's approval of `scratch folders of ended sessions`.
  The sweep only lists `dataclass-code` rows and temporary rows without a removal kind.
  Each run saves its summary as one line in `~/.local/state/lint-sweep/tmp-sweep-summary.jsonl` (`LOG_NAME`, List 5699).
  The old `tmp-sweep.jsonl` beside it holds the only record of the removals until 2026-11-19. No run changes it.
  The line holds the start and end time, the removal list, the rows for each reason, the total size and the kept entries for each reason.
  `failed` holds each error in full; an error gives exit 1. `faults` holds each record or folder that the run could not judge and kept.
  The run writes the line at its start with `ended` as `not ended`, and replaces it at its end. A run that stopped early stays `not ended`.
  A line stays 7 days (`LOG_KEEP_SECONDS`).
  The output holds one count for each reason, the errors and the summary. It names no listed path, because the system journal dropped lines of the long output.
  The removal list holds the paths. A dry run prints each path and saves no summary.
  Run `tmp_sweep.py [--dry-run]` to start an assessment now.
  Run `tmp_sweep.py --plan <new-plan.json>` to save each candidate with `keep` or `remove` and a reason.
  The diagnostic plan requires end evidence from ended workers, an expired scratch task, or a stopped Verify run.
  Review the hourly run's `removal_guard.py` list before manual removal.
  `removal_guard.py remove --list <list.jsonl> --sha256 <hash>` removes only approved build rows.
  On 2026-11-21, nixos 03c7c81 removed the Mac's scheduled `tmp-sweep` job.
  The same change removed the disk-floor jobs on both machines.
  The sweep uses real paths because the Mac links `/tmp` to `/private/tmp`.
  It checks `/tmp/claude`, `/tmp/claude/delegate`, and `/tmp/claude/unit`.
  With the live `/tmp/claude` root, it also checks `/dev/shm` (`MEMORY_ROOT`, List 2673), where agents make hand folders with mktemp.
  There it judges only an entry this user owns that is no link and has no `MEMORY_SYSTEM_PREFIXES` name (`lttng-ust-wait-`, `sem.`).
  Such an entry takes the 4-hour rule and the process-use and git checks. The sweep only lists it; removal is by hand.
  It does not judge `test-runs`, the name of a parent of test run folders.
  It checks legacy `-`-prefixed project folders in each `/tmp/claude-<uid>` folder the user owns.
  It also checks them in each `/session/<name>/unit/tmp/claude-<uid>` folder the user owns, where natedev keeps most session scratch. A session that started before List 5699 keeps its tree in `/session/<name>/claude-<uid>`, which the sweep also reads. A missing or unreadable parent holds none.
  This leaves Claude Code's `bash-edit-diff/` folder in place.
  It checks the direct children of `roots.scratch` from `build_folders.conf` and the former `/tmp/claude/scratch` root.
  The sweep uses `lint.conf` `tmp_sweep.task_idle_seconds` for open scratch tasks. The default is 604,800 seconds.
  `tmp_sweep.log_sample` sets the number of paths per keep reason in the log. The default is 20.
  `tmp_sweep.log_max_mib` sets the log size limit in MiB. The default is 16.
  A change review keeps its folder until the verdict.
  The temporary roots include `/tmp`, `$TMPDIR`, and the Mac's `CS_DARWIN_USER_TEMP_DIR`.
  In a temp folder only a tempfile folder and a `lint/invoke.sh` log file (`INVOKE_TEMP_NAME`: `lint_invoke.*.log`, `buildlog.*.log`, `.peak` and `.peak.cgroup`; `lint/invoke.sh` keeps its logs in the `lint-run` folder of the run, so only an older copy of the script leaves one here) are judged. A tempfile folder (`TEMPFILE_NAME`) is `.tmp` and 6 letters or digits (Rust's tempfile crate), `tmp.` and 8 to 10 letters or digits (mktemp), or `tmp` and 8 lower-case letters, digits or `_` (Python's tempfile), the names test runs leave behind (natedev /tmp held 2,662 Rust ones on 2026-10-26 and the Mac's temp folder 273; a scan that day found 3,917 mktemp and Python ones). In /tmp alone (the wide root; `$TMPDIR` and the Mac's temp folder hold app state, and macOS clears its own) every other empty folder this user owns is judged too, whatever its name, and uses `lint.conf` `folder_remove_after_seconds` with the same process-use check. A folder that holds only folders, however deep, counts as empty (`holds_no_file`; a tree of more than 1,000 folders does not), and its idle time is the newest mtime in the tree (2026-10-27: 155 nix-shell folders of empty `hana-runtime` folders stayed). A `direct/verify.sh` run folder (`VERIFY_TEMP_NAME`: `verify-hold.<pid>.XXXXXX`, with the run's `verify-copy.<pid>.XXXXXX` folders inside it) is judged in every temp folder. Its EXIT trap removes it, but a killed run leaves it (natedev /tmp held 47 hold and 6 copy folders on 2026-10-27). The sweep checks `/proc/<pid>/cmdline` or uses `ps` on the Mac to identify `verify.sh`. The folder stays while the named PID runs `verify.sh` and its process start time is at or before the folder's mtime. Otherwise, the sweep lists it for vetted manual removal at the next run if the other checks pass. An old name with no pid takes the 4-hour rule. A folder there that holds something can hold work, so the sweep does not judge it. A folder a system tool owns stays (`SYSTEM_TEMP_NAMES`: `claude`, `.X11-unix` and the other X folders; `SYSTEM_TEMP_PREFIXES`: `systemd-private-`, `tmux-`, `nix-`, `ssh-`, `claude-`, `com.apple.`, `powerlog`), except an empty `nix-` one (`EMPTY_PREFIXES`: nix-shell and nix develop leave theirs, 1,321 in natedev /tmp on 2026-10-27), as do another root and a folder that holds one. The sweep does not judge or log other entries in a temp folder. An entry is one top-level file, folder or link under a root. If an entry is idle for 4 hours (`IDLE_SECONDS`) and passes the other checks, the sweep lists it for vetted manual removal. The sweep checks for a working directory, an open file, or a mapped file in the entry. It scans `/proc` once per run. Where `/proc` is absent, it runs `lsof -n -P -w -F pfn` once. A change is the newer of mtime and ctime, over everything inside the entry, except a folder's ctime in a temp folder or a session or run temp root (systemd-tmpfiles-clean moves it daily). The entry's own times count only for a file, a link or an empty folder. The roots stay. A staff row's `OpenRun` pointer keeps its run folder under `unit/` or `delegate/`. A staff worker also keeps the run when its pane state does not prove that it ended. A worktree in `progress_history_state.json` keeps the run when it belongs to a live or paused session. The shutdown mover records paused sessions. These runs and their temp entries stay when the director process stops. A running director recorded in `director` or the opening `run_started` history event also keeps the run. A kept run also keeps any folder that contains a `detached_runs/*.json` record's `cwd`, or is that working folder, only while that record has status `running`. Finished records do not keep worker folders. Only these records name worker folders; pending files are not read. An empty detached run file is not a record. Each current staff worker whose pane state does not prove it ended keeps its `/tmp/claude/session/<session_id>` parent; old entries inside that parent still take the 4-hour rule. An unreadable non-empty detached run record keeps scratch entries and top-level `/tmp/claude` entries and prints its path. It does not keep old temp entries in session roots. The sweep and manual cleanup check every folder level of idle entries for Git worktrees. The check does not follow links. Uncommitted changes, untracked files, a stash or commits absent from remote and local clone-source refs keep the entry. Git checks use `GIT_OPTIONAL_LOCKS=0`, a 10-second timeout per command, and never fetch. A failed check keeps the entry. The new reasons `a live worker uses it` and `it holds unsaved git work` include kept paths in the log. Unreadable staff, pane, session, shutdown, or ownership records keep the affected runs. The sweep keeps a running session's folder and checks entries of at least `tmp_sweep.session_entry_min_mib` MiB inside its scratchpad and tasks folders. The default is 1,024 MiB. The sweep also keeps entries when it cannot read their session record or the entries themselves. It keeps all entries when neither `/proc` nor `lsof` can show process use. The sweep does not follow links. `modules/linux/pushover-and-tmp.nix` in nixos excludes `/tmp/claude` and `/tmp/claude-*` from systemd-tmpfiles' age cleanup with `x` rules. Its `q /tmp 10d` rule deletes each file in /tmp older than 10 days, and then each empty folder. On 2026-10-26 that rule had removed an idle unit's run folder and its run marker, one file at a time. The sweep checks whole session scratch folders after `tmp_sweep.task_idle_seconds` without a change.
  A live session, any staff row with that id or that current session, worker use or process use keeps the folder.
  A folder that holds a file gets no row of the kind `scratch` (List 748).
  A path into the folder in an issue, a note or a List record also keeps it: see [build-folders.md](build-folders.md).
  The sweep checks again under the locks and records each removal as `ended session scratch`.
  It only lists idle entries in a live scratchpad. Their rows name the session and show tier B or clone for entries with Git.
  The sweep prints one line per entry and a summary. History: it replaced `remove_session_scratch` (2026-10-21: ended sessions only, 24 h idle) on 2026-10-25. That day /tmp/claude held 122 GiB and /tmp/claude-1000 held 86 GiB, and a one-time cleanup had deleted both `active/` folders. The first dry run used the 1 GiB limit and found 1,891 candidates (20.4 GiB) in about 4 s. The rest stayed because processes used the entries (a 70 GiB target) or because running sessions and unit runs held them.
- **Use stamp.** `sweep_workspace()` sets the mtime of `.lint-sweep-used` (`USE_STAMP`) in every root `cargo_roots()` returns, before `lock_trees`, so a step that compiled nothing, or whose sweep was skipped because a build held a lock, still counts as use. A dry run and `--target-dir` (CI) write none; a write failure is ignored.
- **Target last use.** `target_last_use(root, groups)` is the newest of the stamp's mtime and the target's build units' `last_used`.
- **Order.** `shrink()` and `choose()` take a `RemovalOrder`, a sort key over `Group`; the smallest key goes first. The workspace budget sweep passes `unit_age` (most whole days unused, then oldest compile). For the floor's target order, see [Build output retained by the sweep](build-targets.md#build-output-retained-by-the-sweep). A scratch target a build holds is left like any held target. Orphaned files (`Scan.orphans`, one group per build tree) go first from any idle target, whatever the order.
- **Whole takes and nested targets.** An idle target with no build units is taken whole in the same last-use order (its folder and lock files stay), and a Cargo target nested outside another target's build trees is a target of its own: see [Build output retained by the sweep](build-targets.md#build-output-retained-by-the-sweep).
- **Lines.** After the removal lines, one line per target that lost output, in take order (oldest use first): `lint sweep: the floor took <gib> from <target>, last used <when>` (`would take` on a dry run). Orphan bytes count toward their target, and a group whose removal failed is left out, so each line is GiB actually taken. The removal line's `last used <oldest> to <newest>` spans the oldest and newest unit among those chosen.

On natedev (2026-10-08) the target rule finds 76 targets where `.rustc_info.json` alone found 41: all 35 added are scratch folders under `/tmp`, 31 of them finished builds carrying only the tag, and five under `/tmp/ct-g1l`, outside both Claude temp folders. The walk takes 2.2 s (1.5 s before).

Measured over the 24 h after the target-first order went live (2026-10-06 16:33 PDT, 300 GiB floor): the 2-minute timer took 84.0 GiB in 17 sweeps, 98.3% of it from targets idle over 6 h, and the newest unit a sweep took was last used a median 15.2 h earlier. The 24 h before, under the old order by build unit and almost all at a 500 GiB floor: 870.1 GiB in 155 sweeps, median 3.3 h. The two days differ in floor as well as order, and the memory gate above went live 85 minutes into the second.

### Scratch folders (`scripts/lib/scratch.py`, `scripts/hooks/pre-tool-use-scratch-guard.py`)

`scratch.conf` holds the default lifetime, hold file, repository depth, excluded folders, and random suffix length.
The scratch code reads those values through `scripts/lib/conf.py` when an operation needs them.
`CONF_DIR` selects the configuration folder.

The temporary sweep reads `folder_remove_after_seconds` from `lint.conf`.

Agents made loose repo copies, repros and test trees in /tmp and ~/rust, and nothing removed them.
Sessions run for weeks, so a session end is no cleanup point (user, 2026-10-26/27).
Each scratch folder belongs to a task. The task's end keeps its folders for manual removal.
`scratch.py new [--task <task> | --until <when>] [--name <word>]` makes a folder and prints its path.
`scratch.py new --worker [--name <word>]` makes a folder for the caller's worker task in the temporary folder of the caller's session (`unit/tmp`).
It uses `TMPDIR` when `TMPDIR` is in that session folder or when the caller has no session folder.
The DONE completion hook ends that task before pane closure. Other workers' folders remain.
`scratch.py list` shows each folder's task and last change.
The other commands are `adopt`, `hold`, `release`, `renew` and `end`.

Tasks use these forms:

- `run:<run id>` ends through `end_session.sh`.
- `phase:<unit>/<phase>` ends through `merge_checkpoint.py` after the phase's code checkpoint.
- `gate:<id>` ends through the gate's caller.
- `row:<showrunner>-C<n>` ends through `change_review.py verdict` after either verdict.
- `until:<YYYY-MM-DDTHHMMZ>/<id>` ends at its deadline.

`--until YYYY-MM-DD [HH:MM]` selects a deadline in the user's time zone.
Each call creates a random task id from `scratch.conf` `suffix_length` characters.
Folders with the same deadline have separate tasks.
The folder name includes the deadline stamp but excludes the task id.
With no task, each folder gets a separate deadline task that lasts 24 hours.
The deadline reader also accepts old tasks without an id.
`scratch.py end --task <task>` selects folders by their exact task.

Creation and transfer accept a `phase:<unit>/<phase>` task only when the phase id appears in that unit's recorded plan.
A missing or unreadable plan refuses the new task and names the cause.
Use a recorded phase id, `gate:<id>` or `--until <when>`.
Existing tasks with an invalid phase id can still update and end.
The sweep keeps a task's folder while the task remains open.
After seven idle days, it lists eligible folders for vetted manual removal even when the task remains open.
A plain file directly in the scratch root reads as `NotRegistered`.
The sweep uses the existing idle limit for unregistered entries.
An unreadable folder record still keeps the folder.

`scratch.py hold <path> --reason <why>` keeps a folder at its path until its task ends.
`change_review.py add --hold <path>` also creates a hold.
The hold record stays in `~/.local/state/scratch/holds.json`.
`end` keeps the held folder and marks its hold ended.

A folder made without `--worker` uses `<scratch root>/<kind>-<name>-<word>-<6 chars>`.
The scratch root is `build_folders.conf` `roots.scratch`: `/tmp/claude/scratch` on natedev and on the Mac.
An `until:` task's folder is `<word>-<6 chars>`, or `scratch-<6 chars>` with no word. Its record keeps the time.
Each folder holds `.scratch.json` with its task, maker staff id, and times.
The removal of a Git worktree also removes its Git registration.
A failed removal prints a warning and does not fail the merge or the verdict.

The scratch guard, a `PreToolUse` hook on `Bash` for Claude Code (`settings.json`) and Codex (`codex_hooks.py`), refuses a command that makes a new folder directly in /tmp, `$TMPDIR`, /tmp/claude, ~/rust or ~/rust/scratch (and judges a Write or NotebookEdit file path where its matcher names them): mkdir, mktemp -d, git clone, git worktree add, cp -r/-R/-a, mv of a folder, rsync, cargo new/init, and tar extraction into a root. Allowed there: the legacy scratch roots (`/tmp/claude-<uid>`), `/tmp/claude/unit`, `/tmp/claude/delegate`, `/tmp/claude/session` and both scratch roots; ~/worktrees is no root, and a `make_a_worktree` command is never judged. A heredoc body, a quoted argument and a comment are data. The file of a redirect is no argument of its command. A path the hook cannot follow (a variable other than HOME or TMPDIR, a command substitution, a command inside `bash -c` or ssh) is allowed, and the tmp sweep lists eligible folders for vetted manual removal. A `TMPDIR` inside a session scratchpad, a session temp root or a run folder is no root.

The guard also judges these places:

- **A new folder directly in `/session/<name>`.** The same commands and a file write into a new folder are refused.
  `unit`, `run`, `claude-<uid>` and each folder that exists stay allowed. A session with `TMPDIR` at `/session/<name>` can make folders there.
  The refusal names `progress_history.py work-folder` when that session folder has the state of a unit run, and `$TMPDIR/<name>` for other files.
- **A new file directly in /tmp, /tmp/claude or `/session/<name>`.** The guard judges `>`, `>>`, `>|`, `&>`, `&>>` and `>&`, tee, touch, cp, mv, mktemp, Write and NotebookEdit.
  A file, socket or folder that exists stays allowed. A session with `TMPDIR` at `/session/<name>` can make files there.
  The refusal names `$TMPDIR/<name>`.

For a caller with no private `TMPDIR`, both refusals name `scratch.py new` in place of `$TMPDIR/<name>`.
A folder or file that one of our programs makes does not pass the hook.
Two rare forms of a command can get a wrong refusal:

- A redirect after a group that changes the folder, for example `{ cd /tmp; } > file`. The guard uses the folder after the group for the file.
- A background list with `${x}` or `$( )` in it. The guard loses the start of the list, so a `cd` before the `&` can count for the next command.
Before its checks, the scratch guard uses the session-start path helper to restore only the input session id's missing temp folder with mode `0700`; an existing folder costs one `os.stat`, a missing or invalid id creates nothing, and a repair error allows the tool call to proceed to the checks.

### Claude session folders

The launchers set `TMPDIR` to `/session/<folder>/unit/tmp` on natedev and `~/session/<folder>/unit/tmp` on the Mac.
They set `CLAUDE_SESSION_FOLDER` to the folder name.
Claude Code puts its `claude-<uid>` scratch tree in the `TMPDIR` folder, so a session folder holds only `unit`, work folders and scratch task folders.
A running session keeps the `TMPDIR` of its start. A session that started before List 5699 uses `/session/<folder>` itself.
A `unit` folder that holds only `tmp` is no unit run: `unit_runs.unit_folders` skips it.
The sweep judges the entries of each `unit/tmp` folder, and it keeps an entry that holds a scratch task record until that task ends.

Each launcher takes an exclusive lock on `<session root>/.holds/<folder name>.lock` before it starts Claude.
The lock file stays in place if the session folder is deleted or restored.
`<session root>/.holds/<folder name>.json` keeps the folder owner and session ID.
Removing the session folder leaves its owner in place.
The selector moves legacy `.session.json` records into `.holds` under the root lock.
An existing record in `.holds` keeps precedence.
The selector syncs the replacement record and its parent folders before it removes the legacy record.
An unreadable legacy record keeps its folder reserved and the cutover pending.
Before the cutover ends, the selector reserves the indexed name of each running session whose folder is gone.
Foreground launchers pass the lock descriptor to Claude across exec.
The kernel releases the lock when the last process with that descriptor exits.
A detached child that keeps the descriptor makes the folder look held after Claude exits.
A busy lock makes the launcher select another folder.
A launch also selects another folder when the recorded session runs or its state is unknown.
A background worker runs without the lock, so the session registry decides.
The launch reads the registry once for its whole walk, because the walk holds the session root names.
When that read has an unreadable record, the launch reads the registry again for each candidate session.
The launcher uses a member name or a working folder name as the base name.
A folder without a lock file keeps its recorded session.
That name is free again when the folder is gone and the session has ended.
A folder with a staff owner is available only to a launch for that member.

Launchers give new conversations a UUID with `--session-id`.
A resume with a known ID uses its indexed folder when the record matches and the lock is free.
Claude selects the conversation for `--continue` and the resume picker.
The launcher uses the normal folder name when Claude selects the ID.

Herdr runs `nix_env.py exec-claude` in the pane and passes the member as an argument.
The helper uses the pane's environment and working folder.
The Claude helper resolves `CLAUDE_BIN` with the caller's `PATH` when it receives the name `claude`.
Herdr passes the resolved override to the helper when the caller sets `CLAUDE_BIN`.
If the override fails, Herdr reports the error and closes the new empty pane.
Numbered Codex starts resolve `CODEX_BIN` with the caller's `PATH` before they load the launch shell.
Staff admission allows one live launch for each member.
A direct resume skips staff admission; the registry check keeps a running worker's folder.
A new worker uses its launch ID to reserve the folder until staff publishes the worker's ID.
`herdr.codex_environment` removes the Claude folder marker and its `TMPDIR` before a Codex start.
Herdr launches and first producer starts both use it.
The session mover holds the root lock from its folder choice to its reservation write, not during the copy.
The mover treats an index link to a removed folder as stale and chooses the name again.

`session.lock_wait_seconds` in `build_folders.conf` sets the root lock wait.
The default is two seconds.
The SessionStart hook updates the record and index under the root lock.
A `/clear` records the new ID for the same folder.
A timeout prints one line to stderr and skips the update.
Bash tools inherit `TMPDIR` from Claude.
When Claude starts without `CLAUDE_SESSION_FOLDER`, the hook gives the session a folder in the session root (`session_folder.start_variables`).
It uses the name rules of the launcher and writes the same record.
It exports `TMPDIR` and `CLAUDE_SESSION_FOLDER` for Bash tools.
That session holds no folder lock, so the session registry keeps its folder from other sessions.
If the hook cannot make the folder, it makes no other folder. It tells the cause to the person and to the agent.
No program makes a folder in `/tmp/claude/session`. The sweep still judges the old folders there.
A folder setup error prints one line and Claude starts without a prepared folder.
If another process holds the publication name, that line prints only when the launch fails.
The message relay, the headless message and command checks, and the login probe start short helper sessions.
`session_folder.helper_launch` gives each one a private `TMPDIR` and removes it after the call.
Claude Code on the Mac does not use `TMPDIR` for its own files, so the login probe also sets `CLAUDE_CODE_TMPDIR` to that folder.
A helper session takes no folder name, lock or index link in the session root, so a held name does not affect it.
It has `CLAUDE_HELPER_SESSION=1`, so `accounts.py exec` and the SessionStart hook make no session folder for it.
A new worker keeps its launch ID in the folder record if the name is held when staff publishes the worker's ID.
A run and `verify.sh --session-dir` use the run's own `tmp` folder.
The sweep lists eligible temporary entries after four idle hours.
It uses folder modification time in temporary roots because systemd can change folder ctime.

The manual cleanup list shows the folders in ~/rust that `config/rust_roots.txt` does not name: see [build-folders.md](build-folders.md#cleanup-of-places-outside-the-model).

Phase 44 moved the Mac runner from the standing `~/rust/hana_catalyst_mac` clone to scratch clones.
The old standing clone had no lifetime after that change.
The director removed its 85.8 GiB target on 2026-11-08 with builds' approval.
That removal closes the Phase 44 gap for the old target.
Each folder creator must register its lifetime.
`~/.cache` remains outside the Mac cleanup roots.

### Disk-floor alerts (`scripts/lint/sweep.py`, `scripts/buildlog/disk.py`)

Each machine keeps its crossing state in `${LINT_SWEEP_STATE_DIR:-~/.local/state/lint-sweep}/floor.json`.
After a non-dry pass, natedev and the Mac use the same phone-floor crossing path.
On natedev, `buildlog disk` calls `sweep.check_floor` every 600 s. The check reads free space on the home disk and uses the same crossing record.
The check removes nothing. It sends one notice per episode to the `machine-outage-alerts` duty holder, and no phone push. Its message has no cleanup line.
A reading below `sweep_phone_floor_gib` opens an episode and sends a message to the `disk-floor-alerts` duty holder.
The message names the Mac when its disk is low.
A current `sweep.disk_floor` text approval also permits one phone push per episode.
The push names the machine and recommends one measured folder, or asks for measurements when folder sizes are unavailable.
Each channel keeps its own receipt; a failed channel can retry without repeating the accepted delivery.
Every pass must read above the alert line plus `sweep_phone_rearm_gib` for `sweep_phone_rearm_minutes` before the crossing rearms.
The crossing record keeps the first above-line time under the record lock.
A reading at or below that boundary restarts the interval.
`config/lint.conf` sets the margin to 5 GiB and the interval to 60 minutes.
With the 150 GiB alert line, free space must stay above 155 GiB for 60 minutes.
Recovery rearms the next fall without sending a phone push.
At recovery, `disk_floor` retires the crossing's `phone:<identity>` fall key in the silence queue on natedev.
This includes a crossing with a pending phone receipt.
The Mac uses SSH to retire the key on natedev.
A reported dropped count confirms retirement even when the command exits with an error.
If the command gives no dropped count, the crossing stays in retirement and retries on a subsequent pass above the rearm line.
A later fall starts a new episode if retirement is still pending.
While text approval is stale, the duty notice still goes out and the phone receipt stays pending.
The phone channel can send that pending episode after the showrunner records the new approval.

Natedev also records cache sizes, growth and removal accounting. These reports stay outside the Mac path:

- **Floor out of reach.** The sweep reports this state when it selects every removable unit and free space remains below the floor.
  It uses the `push_history` interval. It never asks the user to free space by hand.
  `floor_holders` identifies each busy target, its size, the process that holds it, and the session.
  `process_uses` finds the process. For a held Cargo lock, `lock_holder` reads `/proc/locks` up to `sweep_proc_locks_reads` times.
  `holder_sessions` uses `process_table.nearest_named` to find the nearest ancestor with a live session record.
  Each session that holds busy targets gets `holder_message_text` through `send_holder_message`.
  The `disk-floor-alerts` duty holder receives `floor_out_of_reach_text`. It lists busy targets and the sessions that received a message.
  This report sends no phone push.
- **Growth and large removal.** The growth alert reports a fall that exceeds build-cache growth by more than `sweep_unexplained_fall_bytes` (10 GiB).
  It compares floor sweeps within `sweep_growth_window_seconds` (30 min).
  The baseline uses free space before its cache scan. The current pass uses free space after its cache scan (`scanned_free`).
  These readings prevent a concurrent target deletion during either scan from appearing as a fall.
  A target held by a build hold counts as zero bytes. The growth check runs only when the saved `held_roots` matches the current set.
  A record without `held_roots` skips the check. The sweep records its last deletion per target in `target-deletes.json` beside `floor.json`.
  A directory mtime at or before that deletion time plus two seconds does not make a target held.
  The large removal alert reports removals above `sweep_large_removal_bytes` (32 GiB).
  The `disk-floor-alerts` duty holder gets these alerts. The sender waits at least `sweep_alert_interval_seconds` (1 h) after the last delivered alert.

`send_floor_alert()` delivers the session message; exit 0 or 1 counts as accepted.
`send_phone_push()` delivers the separate phone push; only exit 0 counts as accepted.
Folder choices come from `disk.json` as `AvailableDiskMeasurement | UnavailableDiskMeasurement`.
The choices use the same held-output rule as the Mac choices described below.
`FloorOutcome.held_targets` carries live-use paths, including protected targets with live use.
The floor pass sets these paths when it sends the notification.
It includes live use found during the deletion checks after the scan and includes paired output roots.
`HeldOnlyFolderChoices` identifies a measurement that contains no folder without held output.
`buildlog disk` records large directories outside Cargo targets, their growth and their largest child.
It also records `outside_build_cache_totals` and `previous_measured_at`.
`send.py`'s `log.jsonl` lines carry `text`.

### Rust release trial

`rust_release.py` keeps a trial ended by a kill (status 128 or more, -9/-15, or signal 9/15 or SIGKILL/SIGTERM in its output) at `waiting` with reason `<step> killed; retry next night`; a genuine failure stays `failed`.

### `verify.sh` example guard

`verify.sh build [<pkg>] [--bin <name> | --example <name>] [--release] [--features <list>]` builds the selected binaries or example.
`BUILD_TARGETS_PY` reads the package's binaries, or every member's binaries when no package is given.
A named example supplies its required features.
`take_build_args` refuses a missing target or a package without a binary with exit 2.
The Cargo build keeps `--workspace` and the workspace's feature set.
A named package owns feature names without a slash; without a package, feature names pass unchanged.
The build uses the build hold, cargo token, memory admission, and a call record with verb `build`.
`print_built_binaries` prints `binary: <target_directory>/<debug|release>/[examples/]<name>` for each target.
The build saves no pass record and does not use Mac offload.
Use this command for smoke and shot helpers.

A gate run uses `test [<pkg>[,<pkg>...]]` without `--filter` or `--test`. It accepts `--features`.
For `test a,b`, Verify selects both packages with `-E '(package(=a) | package(=b))'`.
The queue uses full test history for this selection. The display option `--show-progress none` adds no test name.
A test without a package uses the workspace figure for memory admission and estimates.
Gate runs and `final` read `cargo metadata --no-deps --format-version 1` once into `GATE_METADATA`.
They run `UNTESTED_EXAMPLES_PY` before the cache lookup and any build.
An example is invalid when a source line matches `^\s*#\[(cfg\(test\)|(\w+::)*test)\]` or its manifest sets `test = true`.
The scan reads every `.rs` file inside a directory example (`examples/<dir>/main.rs`).
Each source violation prints a reason and a correction:

- `example <name> holds a test: <file>:<line> has <attribute>, and examples carry no tests.`
- `move it into <package>'s src/ or tests/, or delete it.`

Each manifest violation prints:

- `example <name> sets test = true in <manifest>, and examples carry no tests.`
- `remove test = true from its [[example]] entry.`

After all violations, the call exits 2 with no Cargo call except `metadata`.
`read_metadata` reuses `GATE_METADATA`.
`verify.sh example-test` exits 2 before any work.
It prints `verify.sh: example-test is removed: examples carry no tests (user, 2026-10-04).`.

### Stop a Builds run

The Running table offers **Kill this run** for a verified natedev Cargo run or Verify call with a detached run record.
For Verify, the running `verify.sh` process must lead the recorded command group.
The server checks that the Verify leader and the step holder belong to the record's run slice.
Kill uses that record to stop the whole Verify call, including later steps.
The Verify reference stays the same when a new step starts in the same call.
A test run row with step `gate` or `test-affected` offers Kill through its `copies.py` run (List 1010).
The service saves that run in the row's `owner_run` from the request's run identity; a local row uses its `run`.
Kill needs a live `copies.py` with exactly one child, and that child is `gate.py`.
The caller session must match exactly one staff row.
The server sends one TERM to the checked `gate.py` child through its pidfd.
`gate.py` settles its AWS claim, and `copies.py` returns its copy and ends.
The row shows **Stopping** until the `copies.py` run ends, then **Stopped**, and the server sends the notice.
A `copies.py` run that ends before TERM shows **Run already ended**.
The Kill notice names the job, such as "test all", and never the gate program.
A detached run's `copies.py` keeps the PID of its gate shell, so the supervisor watcher is also its child; the check does not count that watcher.
A Verify call that `copies.py` runs has no detached record of its own, so it stops through its `copies.py` run (List 1010).
The nearest `verify.sh` above the step holder must be the one checked child of a live `copies.py` run.
The server sends one TERM to that `verify.sh`, which stops its step; the row shows **Stopped** when `copies.py` ends.
At confirmation the server checks this route again from the queued rows.
A Cargo step that a session shell started has no detached record, so it stops as one process tree (List 1010).
The cargo wrapper becomes `queue_place.py`, which holds the queue place; Cargo and its compilers run below it.
Kill needs a live `queue_place.py` holder outside a detached scope and with no detached record.
No `verify.sh`, `copies.py`, `gate.py`, `validate_ci.sh` or `ci_cargo_front.py` can be above it; each owns its own stop.
The server stops the holder's tree through pidfds, as for a row outside the queue, and checks the route again at confirmation.
A Verify call that a session shell started has no detached record, so it stops by one TERM to its top `verify.sh` (List 1010).
The top `verify.sh` is the highest `verify.sh` above the step holder, with no `copies.py` or other stop owner above it.
It must be outside a detached scope and have no detached record.
`verify.sh` stops its step on TERM and ends with 143; the row shows **Stopped** when that `verify.sh` ends.
Another command that `copies.py run` starts, such as a shell command, stops by one TERM to its `copies.py` (List 1010).
`copies.py` sends TERM to its whole command group, removes its copy and ends; the row shows **Stopped** when it ends.
The nearest stop owner above the step holder must be that `copies.py`, with no `gate.py` above it.
`kill_action.queued_target` picks the route of a queued row in this order: detached record, Verify call of `copies.py`, other command of `copies.py`, session Cargo tree, session Verify call.
A hold row between steps keeps the Kill of its steps (List 1010).
Its `verify.sh` holds no queue place then, so the route starts from the run's own `verify.sh` with the session of the hold's staff row.
The row then has the same reference as its step rows, so Kill takes the same route.
A live run between steps that holds no memory is not in the Running table and gets no Kill.
A running Verify step on the Mac or Hana GPU uses the local Verify owner in `owner_run` (List 193).
The server checks the owner's existing stop route before it offers Kill.
Verify forwards TERM to the Mac offload or stops the assigned Hana GPU service.
Kill saves the exact provider claim with the action.
After the local run ends, Kill shows **Stop unconfirmed** until it confirms the GPU attempt ended or the Mac claim was released.
For the exact GPU trial, Kill accepts its cleanup receipt or a ledger that records closure for all its bookings.
Kill also accepts an exact closed GPU assignment when the provider has no claim or booking for the attempt.
Kill sends the notice after it confirms the stop.
The confirmation shows the row, process tree, progress, and recorded caller.
The server identifies the caller from the recorded session ID and the current staff record.

1. The feed publishes an opaque reference for each eligible Cargo reservation or Verify call.
2. The console supplies a handle if the detached record has `completion_after_slice_cleanup` and the server verifies the stop route.
3. The server checks the handle and reads the run record when the operator confirms.
4. The server reports **Run already ended** if the record shows completion or is missing on that read.
5. If the record shows an active run, the server saves the accepted request, notice and verified stop route.
6. The server requests the stop through `detached_runs.stop_command` with the record path and reason.
7. The server saves **Stopped** before it sends the keyed notice.

The detached helper stages the reason and the pass cancellation before TERM.
A detached run with a saved slice uses `builds-detached-<id>.slice`.
For a Builds stop, the helper freezes the slice and checks its members before TERM.
It thaws the slice for cleanup, then freezes and checks it again before KILL.
It sends each signal through the pidfds from that check.
If a process joins after the KILL check and stays, the page reports its PID.
The helper thaws the slice and refuses the stop if it finds a gate or a copy that needs cleanup.
The helper refuses a Builds request if another stop owns the record.
The supervisor and reaper use the same checks for recovery.
The helper checks `cgroup.events` for `populated 0` to confirm that the slice is empty.
The supervisor sets `completion_after_slice_cleanup` when it publishes its process identity.
It writes the completion stamp after the run slice is empty.
Without the field, the page shows **Kill is not available for this run yet**.
The supervisor finishes the record after the slice is empty.
If the supervisor exits before it finishes the record, the normal reaper owns the result.
Kill recovery asks the reaper to check the selected record.
The reaper checks the saved supervisor PID and start time and confirms pending hold stops.
It confirms pending hold stops after the slice empties, including after a Builds refusal.
It preserves the saved exit status and checks for a newer run of the same command.
The page shows **Stopping** until the record confirms the stop.
The server confirms the saved slice is empty before it sends the notice.
If the detached record changes identity, the server saves **Stop unconfirmed**.
The detached helper keeps the original run record until the server acknowledges its stop notice.
After the server acknowledges a refusal, a fresh Builds request can check the populated slice again.
If the route changes before the fresh request sends a signal, the earlier refusal keeps the request eligible for retry.
The Running row shows **Last Kill refused** when it has a fresh offer.
If the server saved **Stopped**, it resumes only pending delivery.
The server retains a verified handle for two `page_refresh_seconds` intervals.
If the live row disappears, the retained handle can report an already ended run.
The Tests outside the queue table offers **Kill this run** for local commands with a verified starter and stop path.
A row with no known starter also offers Kill. Kill then sends one TERM to the PID of the row after a check of its start time, and it sends no message.
A row below a test run with a stop route uses the Kill reference of that test run row (List 1010).
Both rows then show one Kill action, and Kill takes the test run route above.
The ancestor must match the `copies.py` run by PID and start time.
Other rows with `gate.py` or `copies.py run` in their stop boundary show **Kill is not available for this run yet**.
The server checks for gate ownership again when the operator confirms.
The confirmation shows the command, PID, age, and starter.
The server checks the handle against the current reading when the operator confirms.
A command with a detached record uses the detached stop path and its slice check.
For other commands, the server opens a pidfd and checks the PID and start time before it sends any signal.
The server scans parent IDs to find descendants.
It saves the boot ID, PID, and start time before it sends SIGSTOP to a running process.
It leaves pre-existing stops paused if a check fails.
It waits for the threads of each process to stop.
It reads the command lines while the processes are stopped.
It sends TERM through the checked pidfds.
It sends SIGCONT only to the processes that received SIGSTOP from this action.
If a check fails, it skips TERM or KILL.
It keeps the identities of descendants that reparent during the stop.
After the grace period, it repeats the stop and the checks before it sends KILL.
The server saves **Stopped** only when the last scan finds no live process in the observed tree.
The scan can miss a child that starts and reparents between readings.
If a process remains, the result names its PID.
After a restart, the server checks the saved boot ID, PID, and start time before it sends SIGCONT.
If a recovery pass fails to resume some processes, it keeps only those processes in the saved record.
It saves **Stop unconfirmed** after it completes that cleanup.
The page shows **Stopping** while the command is still present in the reading.
The row leaves the table when the feed no longer lists the command.
If the stop fails, the row shows **Not stopped** and the reason.
The control returns if the server still verifies the command.
The server sends the keyed notice and the operator's words to the starter after it confirms the stop.
The server retries pending actions during its existing maintenance cycle.
It retries an unclear delivery result with the saved key.
A queued or kept message appears as **Message queued**.
The server supplies the first line of the notice.
The operator can add words in the confirmation.
The row shows **Stopping** while the run record shows an accepted stop is pending.
**Message sent**, **Message queued**, and **Message failed** describe the delivery result.
The page checks results at `page_refresh_seconds` intervals.
The result stays visible outside the table when the row leaves.
The page shows finished results for two refresh intervals.
The Kill cell shows the unavailable tip when the server has no verified stop route.
A Mac row of a placed run offers Kill. A CI row and a merge test row use the shared Kill below.
The server checks the PID, the start time and the owner on the Mac over SSH, then sends one TERM to that process.
The row shows **Stopping** until the process ends. After `program_stop_seconds` with a live process, it shows the reason and offers Kill again.
A Mac row keeps no message, because it has no registered starter.
A merge test and a GitHub CI run each have one Kill that all their rows share (List 1010).
The confirmation then shows `KillOffer.warning` and hides the PID and the progress of the row.
The warning is **This stops the whole merge test.** or **This cancels the whole CI run.**
Each part of a merge test, on natedev, AWS or the Mac, uses the Kill of the merge run above it.
`land_queue.land_can_stop` offers this Kill only when the detached run record holds the live merge run and its push has not started.
A merge run with no group and no claim gets no Kill, because its record cannot show the start of a push.
The server checks this again at confirmation, then stops the detached run through its record.
The row shows **Stopped** when the run slice is empty and no gate controller of the run is unconfirmed.
The merge stays stopped (List 1010). The server saves the Kill hold of its group or urgent claim before the stop.
When the stop does not happen, the server removes the hold.
Then the merge line shows **Killed from the Builds page**, and only `land_queue.py resume-group <id>` lets the merge run again.
The showrunner of the merge unit gets the one Kill message, with that command. With no merge unit, the starter gets it.
A CI row offers Kill when its step has a `GitHubRun`: the repository, the run id and the run attempt.
The runners on natedev use a pinned copy that sends no run, and the Mac reader cannot read the run of the user `hana-ci`.
For such a row, `ci_runs.py` finds the run through the running jobs at GitHub.
It reads the jobs of each run with the status `in_progress` or `queued`.
GitHub gives a run the status `queued` while one of its jobs waits for a runner, also when its other jobs run.
A job owns the row when it runs on the machine and the runner of the row, started at or before the row, and was still running after the row started.
A Mac row records no runner, so exactly one of our Mac jobs must match.
The feed asks GitHub only while such a row with no known job is on the page, and at most once in `memory_feed.mac_activity_refresh_seconds`.
It saves one answer, `ci-runner-jobs.json`, in the feed folder. Each page view and the page server use that answer.
Without an answer, the row has no Kill.
`ci.py` finds `gh` and `github-warm-status` in `PATH` first, then in the profile folders, because the `PATH` of the feed service has neither.
When a read fails, the feed writes one line with the cause to stderr. A missing program and a cold sign-in have different texts.
The feed writes the line again only when the cause changes, or for the first fault after a good read.
At confirmation the server reads that attempt at GitHub.
Exactly one running job must have the runner and the machine of the row, and a start at or before the start of the row.
The server then runs `gh run cancel`, which cancels each job of the run.
The row shows **Stopping** until GitHub reports the attempt as completed, then **Stopped**.
After `cloud_gate.termination_timeout_s` without that report, the row shows the reason and offers Kill again.
A cold `gh` login also gives **Stop unconfirmed**. A CI run has no registered caller, so Kill sends no message.
The targeted gate cleanup reaps module leaders and has no confirmation for all descendants.

## Invariants

- Every compiling step and every BRP launch passes the memory gate before it starts. Sweep, `cargo fmt` and `taplo` steps never wait on it, so the disk floor is never held by memory.
- Admission and hold check errors stop the step. Only an explicit admission answer allows it to start; a wait limit grants nothing.
- The disk floor never removes output from a target whose cargo locks a build holds, removes no more than the shortfall plus the last group's overshoot, and prints no new line containing `removed` (`scripts/buildlog/parse.py` counts those lines as freed bytes).
- Build steps skip the Python hold check when the holder directory is missing or the shell confirms a readable, searchable, empty directory. A memory wait never starts a build without memory.
- `BUILDLOG_MEM_WAIT_S` and the gate outcome are set in the calling shell before any `| tee` pipe; a step's recorded start excludes the wait.
- The sccache server stays in `builds.slice`; moving only the steps would leave every compile outside the limit.
- Raising a step's oom_score_adj never stops or alters it: a failed write is silent, the `|| true` keeps the scope shell running when a caller exports `SHELLOPTS=errexit`, and exit status and output pass through.
- A memory kill is never recorded or cached as the tree's lint or test failure; it re-runs once and stops at the second.
- A cargo token is reclaimed early only through a `holder_pid` that names a gone process; holder and waiter share one pid namespace. The guard file is never removed.
- Holder files supply current hold state. Old cycles distinguish files still in force from completed holds. A release removes its holder file at once. Historical log rows never decide whether a build can start.
- Releases go by session id, never by name. A session that cannot be messaged is never recorded as a recipient.
- Hold changes use `release.lock`. Release delivery uses the ended cycle after the holder file is gone. A damaged record is set aside by a changing command, never by `status`.
- `steps.mem_wait_s` is the memory wait. `steps.wait_s` is the call's lookup and token wait. The file name hashes the schema SQL. Bump `SCHEMA_VERSION` only when the way rows are derived changes.
- Only `ran` CI jobs carry duration and queue time. CI days key on the run attempt's `started_at` everywhere.
- The window report is host-scoped; the daily report aggregates hosts. A run's own peak comes from `ci_anon_bytes` / `builds_anon_bytes` samples, never from `memory.peak`.
- Only a phone-floor crossing with current text approval reaches the phone. Diagnostics go to the `disk-floor-alerts` duty holder.
- Tests never read the real cgroup tree, `/proc/meminfo`, `/proc/pressure/memory`, journal or transcripts, and never write `~/.local/state/buildlog`, `build-hold`, `build-hold-release`, `notify` or the agent notes: they take `BUILDLOG_MEMINFO` and `BUILDLOG_MEMORY_PRESSURE` from `scripts/lint/memory_test_support.py`, set `BUILDLOG_*_CGROUP`, `BUILDLOG_TRANSCRIPTS`, `BUILD_HOLD_DIR`, `BUILD_HOLD_RELEASE_DIR`, `HOME`, and stub `journalctl`, `zramctl`, cargo and git on `PATH`. Tests set the hold variables for a checkout's scripts; installed scripts refuse to run with them set.
- When `BUILDLOG_LIVE_MEMORY_TRIPWIRE` names a record file, the shell gate and Python checker refuse a path that resolves to `/proc/meminfo` or `/proc/pressure/memory` before reading it, append a JSON record, and name the fake readings the test must set. The gate sets this variable for every test module and fails any module with a recorded live reading. The default-path test removes the tripwire but supplies fake pressure text. A failed record write still refuses the reading but leaves no record, so the gate detects only recorded readings.
- A verify.sh routing test follows `scripts/direct/test_verify_untested_examples.py`: cargo passes `metadata` to real cargo and logs every other call, git is stubbed, and the environment drops `UNIT_RUN_DIR`/`UNIT_TEAM_ROLE` and sets `BUILDLOG_OFF=1`, `BUILDLOG_SCOPE=0`, `BUILDLOG_MEMINFO`, `BUILD_HOLD_DIR` and `CARGO_TARGET_DIR`. Tests set `BUILD_HOLD_DIR` for a checkout's scripts; installed scripts refuse to run with it set.
- Times shown are in the user's zone through `user_zone()`; stored instants are UTC. An `HH:MM` release ETA names the zone in which it was supplied.

## Calibration and gotchas

- **Unfaked memory pressure.** On 2026-10-29, `test_brp_launch_gate.py` took 169 s against a 6 s median because its pressure reading was unfaked.

- **Memory gate sizes.** The first need comes from `program_first_peak_gib.cargo` in `config/build_admission.conf`. Build steps use shape tiers. Other steps retain measured, build-log, and pooled tiers. The service reads process memory before host memory during each pass.
- **One admitter after a hold release.** The service reads memory, decides, and persists grants in its loop. Each step retains its accepted need unless an observed test phase selects its frozen test-phase need. Swap-backed use reduces its keep-aside. Simultaneous callers cannot reserve the same room.
- **Release outcomes vanish with the last holder file**; set-aside `*.damaged-*` files are never cleaned up. A holder joining a no-cycle hold learns nothing until the final release line tells it to broadcast.
- **earlyoom never logs "killed";** its line is `sending SIGTERM to process <pid> uid ... "<comm>": ...`.
- **zram is invisible to slice limits.** earlyoom counts zram's virtual size as swap; `MemoryMax` counts RAM only, and compressed pages are charged to no slice.
- **`MemoryHigh` on a slice holding a heartbeat** (the runner's `Runner.Listener`) stalls it until GitHub drops the runner; such a slice gets `MemoryMax` only and its services `OOMPolicy=continue`. `MemoryHigh` on `builds.slice` throttled builds not short of memory, since it counts page cache.
- **At its ceiling CI hits `MemoryMax` thousands of times with no kill;** a large `max` delta is reclaim, and its cost shows as stall seconds. `memory.peak` never falls without a reset; CI's reads above 18G from before the limit existed.
- **CI raise threshold.** Raise CI's `MemoryMax` only for an isolated run (one CI attempt alone in `hana-ci.slice`) with an `oom_kill`, or repeated isolated runs with sustained ceiling hits and at least 60 s of slice stall each, after checking minute coverage and build mix. Both runners share the slice, so an overlapping run is no evidence for a per-run raise. A changed limit needs another measured day after it.
- **CI's jobserver.** Inside a runner unit (`PrivateDevices`, `DevicePolicy=closed`) the pool device exists only with `BindPaths` and `DeviceAllow`; with an ACL alone `CARGO_MAKEFLAGS` yields a jobserver warning that hana's release job treats as failure.
- **sccache.** `sccache --start-server` forks and exits, so a service using it dies at start; with `SCCACHE_START_SERVER` in the environment every other sccache command fails, hence `ExecStart` only.
- **A step's own peak and stall exclude its compiles**, which run in `sccache.service`; the slice samples and snapshots see them.
- **sccache's compiles do not inherit a step's 500.** The server starts them in `sccache.service`, not in the step's scope; the unit's `OOMScoreAdjust=500` is what ranks them with the build steps; without it they sit at 200 with the sessions' processes.
- **Launch coverage.** `launches.py` globs one transcript level and misses launches in subagent transcripts (11 of 37 on the measured day). About a third of real launches lack `parameters.path`; `metadata.workspace` is only a folder name. `binary_path` appears for examples too, so only `metadata.launched_as` names an app. Counts are per pass; a launch count comes from stored `brp-launch` steps. Branch and SHA are collection-time facts. Transcript fixtures copy real lines.
- **CI re-runs.** GitHub copies every finished job into the new attempt under a new `job_id` with `created_at` at the re-run and the earlier stamps, which read raw gives a negative queue time and a duplicate duration.
- **Build-folder waits.** The `calls` table also holds port-lint calls, so every query over the call population, counted calls and token holders alike, filters `tool = 'verify.sh'`. Holders are fetched by `ended_at`, not `started_at`, so a holder that began the previous day is found.
- **Mac commands.** Tailscale SSH runs them under `/usr/bin/login`, which exits 0; judge the printed `rc=`. A sync pause never expires (the report's Mac line shows it), an unreadable pause file reads as paused, and `pause` can wait up to 30 s + 2 x 600 s for a running sync. `polled.json` is in `ci/` so sync carries it to the Mac; `sync_paused.json` stays local.
- **Disk.** send.py exit 1 (queued) counts as delivered. `disk.py`'s first walk is the cost (35 s under load 104). A file hard-linked into a target dir and elsewhere counts outside the caches. `floor.json` and `disk.json` hold only the latest record; past sweeps come from `journalctl --user -u disk-floor.service`. `sweep.py` reads `disk.json` by path and never imports `scripts/buildlog`, since `disk.py` imports `sweep`.
- **Disk floor order.** A no-op cargo build writes nothing under `target/`, and relatime refreshes atimes at most once a day, so only the use stamp records a step that compiled nothing. The stamp lags a lint step by up to 5 minutes (`invoke.sh`'s sweep rate limit), which only reorders targets used within the same 5 minutes. The build log's `sweep_freed_bytes` counts each workspace's budget sweep and the floor sweep after it together, so it is not the floor's cost alone; the journal's per-target lines are.
- **procps cuts user names** over 8 characters unless the format says `user:32`.
- **Codex.** On an idle thread the app-server opens a turn per queued message, so never `thread/queue/add` to a thread no launcher streams. `thread/read` can report active with no turn id; get the id from a steer probe before `turn/interrupt`. `turn/interrupt` errors when the turn ended in between; only a re-read tells that from a live turn.
- **Account reset times.** `resets` records the writing machine's wall time with its offset.
  Notes can move between machines with different zones.
  `note_file.reset_time` reads that value for account checks and alerts.
  For older offset-free values, readers use their own wall time.
  A naive `limit_reset` uses the writing machine's wall time.
- **`verify.sh` guard.** A failing `cargo metadata` exits with cargo's status under `set -e`, not 2.
- **Live scripts.** Units run `~/.claude/scripts/direct/board.sh` and `verify.sh` while they change, and bash reads a script as it runs: replace either by writing a temp file beside it, setting its mode, and `mv`ing it over.
- **A target with neither marker.** A folder made before a build that runs with `CARGO_CACHE_RUSTC_INFO=0` has no `.rustc_info.json` and no `CACHEDIR.TAG`; the floor and the disk measurement do not see it. Nothing on natedev sets that variable.
- **Cargo's tag is not only on targets.** `~/.cargo/registry` and `~/.cargo/git` carry the same `CACHEDIR.TAG` text, and other tools write the file with their own text; the tag counts only with cargo's line and a build tree beside it.
- **basedpyright** exits 0 when clean. Its summary reads `0 errors, 0 warnings, 0 notes`.

## Why

- **Admission by free memory, not by slice limit.** `memory.high` counts page cache and throttled builds that were not short of memory; `MemAvailable` is what earlyoom acts on. 12 GiB matches the floor steve already uses for slots, and a step's expected need replaces it once history exists, so parallel large builds no longer start together into memory only one of them fits in.
- **Target first below the disk floor.** Ordering every idle build unit by compile age spread each shortfall across the targets in active use, which rebuilt the output minutes later. One worktree's target is what a unit owns, so the least recently used target goes first and a target used minutes ago goes last. A forecast mode was ruled out: every build goes ahead, and the journal names whose cache went.
- **Scratch first below the disk floor.** A scratch target belongs to no worktree and is rebuilt only if its session is still working, so it goes before output a unit will need again. On 2026-10-08 a 140 GiB scratch target outlived managed targets idle for hours because it was used more recently, and a scratch target in its first build reached 22 GiB unseen, listed by the alert as growth outside build caches. No floor hook runs inside scratch builds: the 2-minute timer covers them, at about 2 GiB a minute against 300 GiB of headroom. A structural target rule (a child folder holding `.fingerprint` and a cargo lock) was rejected: one listing per walked folder for the no-marker case nothing here produces. Orphaned files still go first from every idle target, because losing one costs nobody a rebuild.
- **One slice for every session build, sccache included.** Every compile reaches the sccache server, so the server's cgroup is where compiles are charged; a limit on the step scopes alone would bound nothing.
- **CI in its own pool, a smaller slice and a lower kill order.** Shared steve slots alone did not stop kills (a CI run lost both Linux jobs after it). Its own 14-slot pool keeps CI from starving sessions and the reverse; `PIPELINE_JOB_OOMSCOREADJ` is the only setting that reaches job processes, because the runner sets every job to 500 itself. At 100 a CI job goes after a build step (500) or a session process (200) of the same size.
- **Build steps at 500, and no `--prefer`.** The level sets the order and size decides within it. A `--prefer` for compiler names (+300) let two hung hana tests (11.4 GB, 15.5 GB) outlive 26 smaller processes, six CI compilers among them; without it, a hung 15 GB test scores about 1100 against a 2 GB CI compiler's 750, and a session's rust-analyzer at 200 stays behind every build step of similar size. The adj is set inside the step's scope, so every process the step starts inherits it.
- **Admission after a hold release.** The 2026-10-04 incident had 21 kills after compilers grew beyond the admission readings. Each admitted step keeps its selected need. Its swap-backed use reduces its keep-aside. Every local build requests memory admission after a hold release.
- **A damaged record releases everyone, not no one.** Setting it aside and falling back to a broadcast cannot strand held sessions; each still passes its own memory gate.
- **Broadcast by id.** Names can belong to two sessions, and `top_level.py` once deduped them, so one of two same-named sessions never heard the hold.
- **A memory kill re-runs once.** The kill says nothing about the tree; a second kill stops the call so a starved machine does not loop.
- **zram over zswap.** A cache in front of a full swapfile adds no capacity; zram adds compressed space that does not depend on the swapfile.
- **Every average gets a p95.** An average hides the long runs that make waits; nearest rank needs no interpolation and matches the old p75 index for every n.
- **Two build-folder rows.** A worker's own verify.sh calls run one at a time, so its wait behind its own call costs nothing; only the wait behind another worker of the same worker session is delay.
- **Ruled out** (do not re-propose without new evidence):
  - systemd-oomd for builds: it kills a whole cgroup, and every session's compiles share one.
  - Admission by each crate's measured peak, or a per-crate gate: no source records the peak, and no isolated run met the threshold.
  - A nextest thread cap or a per-run memory cap in `verify.sh`: no isolated run met the threshold, and the widget drawn-pixel test group already bounds the largest step.
  - A `MemoryHigh` gate or `MemoryHigh` on either slice (see gotchas).
  - A `CARGO_BUILD_JOBS` fallback on the runners: the pool's jobserver reaches CI jobs.
  - A `steve-clients` group: the ACL already grants the runner users, and group membership is fixed at login.
  - Catching `AttributeError` instead of validating the cycle shape: it would hide code defects too. `release --resume` releasing the sole holder of any no-cycle hold: it could end a hold nobody had begun releasing.
  - A 10-minute snapshot search: an edge snapshot more than 2 minutes off misplaces the window. A per-call kill count alone: it cannot tell two single kills from one step killed twice.
  - Keying `ci_section` by job `created_at`: drops post-midnight jobs of a run started before midnight.
  - Counting build-folder wait that no same-session holder covers as the call's own: it would hide waits with no recorded holder.
  - A hook on `brp_launch` to record launches, or recording from inside bevy_brp_mcp: the collector reads transcripts instead. Appending launches to the host's monthly file: the per-launch file makes the record id the dedupe.
  - Keying the example guard on the target's `test` setting or advising `test = true`: examples carry no tests (user, 2026-10-04).
  - Withholding the phone push when a removal failed, or cutting a path's last component to fit 1,024 characters.
  - Queuing a message to an out-of-retries Codex thread (it opens a turn nothing streams); changing the service tier on capacity.

## Not built

`verify.sh ... --target-dir <name>` (a per-helper build folder with its own cargo token, pass records shared across folders, `calls.target_dir`, schema 10) is parked. It returns when the report's `Build-folder turn, behind another worker` row shows real time queueing for a worktree's build slot.

A second promise rule is measured and declined (showrunner, 2026-10-28: simple wins). The rule: a running build whose need is above a limit keeps its full promise; the running builds at or under it are promised the largest gap in full plus `max(0, 0.6 x need - anon)` each. The replay used 4 h of 5 s admission samples (2026-10-28 03:27-07:27Z, 240 waits, 1863 wait minutes), and "short" counts admitting ticks where the running builds' real growth after the tick passes `MemAvailable` minus the reserve. With a 6 GiB limit the rule saves 331 of 1863 minutes against 249 for the current rule, with the short rate at 0.8% against 0% (5 GiB: 326 min, 0.9%; 8 GiB: 501 min, 1.4%). The same rule limited by the waiting step's need never gets below 6.9% short. At about 4% of the wait for a second rule and a nonzero short rate, it is not built; a shortfall is the 2026-09-30 freeze. Do not measure it again unless the mix of steps changes.

A scoped reservation retains its accepted need while its scope contains a process.
Admission and queue views use the same lifetime rule.
The service retains `.max` and `.wave` until the owner and scope both end.

A test-width update persists the reservation in `state.json` through `os.replace`. A stopped write leaves the previous state intact.

A cleanup plan is written to a temporary file and linked into place only when no plan exists; a rerun over an incomplete older plan names the file and asks the caller to inspect and remove it before making a new plan.

Python queue layouts and evidence tables share `scripts/lib/terminal_cells.py::terminal_width`.
Combining marks occupy zero cells.
Wide characters occupy two cells.

**One decision pass.** `admission_pass(inputs, now, limits, policy)` returns decisions, blockers, proposals, the head cause, run keep-asides, and start spacing.
The service commits proposals and stores the pass.
It encodes View and Explain replies on the first request after each pass.
It keeps those bytes until the next pass ends.
Mine keeps the full reading and reuses the View encoding.
The protocol encodes each reply tree once.
A pending configuration still causes a pass before a query reply.
One reader thread collects process, scope, pressure, and memory evidence.
The reader publishes physical memory and sampler observations under a lock and wakes the service loop.
Each reading contains the monotonic time when its read started.
The loop applies the current peak hold and frozen test-phase need at each pass.
The reader applies no reservation policy.
A reading does not find the build run or the account of each process.
The pass finds them for the owners it checks, from the same process table.
One pass reads the build target list once, through `target_config.command_configuration()`.
It resolves each settings path, source folder and AWS gate path once.
It reads the claims of each Mac target at most once, only when a waiting run can start there.
`SampleReader` keeps the progress and memory samples of a run until their file has a new inode, change time or size.
`ProfileHistory` lists the profile folders again only when the change time of their root folder changed.
The loop combines the latest reading with its current reservations and waiters.
A reading can be one pass cadence old.
The reader uses `waiting_pass_seconds` while steps wait and `running_pass_seconds` otherwise.
A change from the running cadence to the waiting cadence wakes the reader.
The service collects the first reading before it starts the serving loop.
The reader starts when an unusable configuration becomes usable.
An unknown owner requests an early reading.
A deferred request uses only a reading that starts at or after the request arrives.
An older reading leaves the request deferred.
The reader sends exceptions to the loop and continues at the configured cadence.
Direct test instances can supply a fixed reader.
A second thread, `admission-memory-traces`, records program memory traces (`scripts/build_queue/memory_trace.py`).
Admission adds a row for each local trace at the grant. It updates the row at the Hana test reserve and at release.
Each write wakes the trace thread. The lock covers only a dict write or a copy, with no file or process reads.
The release keeps the end time and the exit status in the row.
Only the trace thread deletes an ended row, after it reads the row. A scope-loss expiry deletes its row under the lock.
The thread samples each running step every `sample.seconds`. A Mac test counter can start a trace before its first memory sample.
Admission starts a remote trace when the caller consumes launch permission for an eligible Mac step, AWS gate test or Hana GPU step.

After a reload, admission gives the trace thread the local reservations that still run.
The thread matches each live file by reservation ID and compile reserve.
For a scope, it also checks the publication time against the saved start.
It reads the complete records and replaces a partial last line on the next write.
It keeps the original header, sample counts, byte count, test start and first test reserve.
If the trace lacks a test reserve, the next admission pass that reports one supplies it.
At recovery, the thread reads up to the last 65,536 bytes of the Hana log or terminal capture for compile details.
It ignores test markers in that prefix. The test phase record can supply the test start.
The thread reads a log that appears after recovery from the start.
A Hana trace without a new completion marker cannot supply a peak run.
The chart shows a gap when samples span more than twice the original sample interval.
A gap excludes the trace from peak runs. A shorter pause keeps the usual whole-run checks.
The thread saves an incomplete copy with reason `RESTART` for an abandoned trace.

For Mac placements, the thread shares each version of `mac-builds.json` across all attempts.
It matches the placement label and the episode and attempt IDs. It excludes CI builds.
Each sample sums the resident bytes of all matching build roots at `read_at`.
The thread skips missing files, failed readings, repeated timestamps and empty matches.
It reads a malformed file once per version. The next valid reading continues the trace.
If any matching root lacks a memory value, the thread skips the memory sample and keeps the first test counter.
The interval comes from `mac_activity_refresh_seconds`.
The chart groups runs by Mac target, repository, step and command arguments from the placement constraints.
All rows for one attempt share one chart without a reserve.
Mac nextest changes from Compile to Test at the first `test:` counter on a matching root.
Other steps in `MEMORY_CHART_STEPS` have one Compile part.

For AWS gate tests and Hana GPU steps, the sample covers the whole machine.
The trace thread reads `<sidecar>.remote-use.json` and records whole machine use from each new timestamp since permission.
The first sample supplies the vCPU count. The chart groups past runs by target, vCPU count, repository, step or job, and arguments.
The expected interval includes the log or progress interval and the result poll interval from `cloud_gate.conf`.
The gate chart has one Test part. Hana GPU nextest changes from Compile to Test at the first test counter.
Other eligible GPU steps have one Compile part. AWS charts have no memory reserve.

For an active remote part, Now and Elapsed use the time from the part start to the current feed refresh.
The feed uses one time for all remote charts, even when it reuses an admission snapshot.
This rule includes Test before its first sample. Each point keeps its sample time.
The feed uses the attempt ID in `RunningStep.trace_id` to read the same trace store as local charts.
Admission ends the trace when it records the terminal report, even if settlement continues.
The trace thread checks the sample source once more. It ignores samples after the report time.
A trace without an exit status cannot supply a peak run. A Spot retry or a change in vCPU count also excludes the run.
After a restart, the thread saves the old remote segment and starts a new one with the same attempt ID and permission time.
The feed shows the chart again after the first new sample with a timestamp later than the restart.
Neither segment can supply a peak run.
If recovery removes a cached peak within the age limit, the feed reads all eligible files for that shape again.
If the folder scan fails, the feed reports the error and shows no peak for that refresh.
It keeps the cached history and retries the scan on the next refresh.

Persistence reuses each unchanged record's encoding.
The state bytes, atomic writes, and lifecycle commit order stay the same.
`query_timeout_seconds` stays 0.5.
`QueueExplanation.decided_from` keeps the inputs for release calculations. Those calculations admit nothing and write nothing.
The generic codec stores domain records for replies and service state.

Admission callers retain one hash of their loaded admission sources.
`admission_code.py` owns `ADMISSION_CODE_PATHS` and `admission_code_version()` and includes itself in the hash.
The shell runs this module directly with isolated Python; the module imports only standard-library modules.
Requests carry `code_version`; the service records it by process identity in `ServiceState.caller_versions`.
Persistence removes dead caller identities, including reused PIDs, and retains live callers without reservations.
The shell retains its version in `BUILDLOG_ADMISSION_CODE_VERSION` before admission starts.
The drain check requires matching entry content and a matching recorded version; an unknown version prevents a completed drain.

### Queue order and token waits

The service owns the durable admission state and the socket.
`rank_waiter` copies a `Waiter` to a `RankedWaiter` for the queue view.
`waiter_order` uses `order_since` or the step's arrival time, then the step's arrival time and PID.
The snapshot codec supplies `NormalOrder` for pinned clients that read the `order` field.
Token waiters keep their clocks and places but cannot protect room as the head.
`TokenWaitersOnly` distinguishes a token-only queue from an empty queue.

A failed cleanup logs its path and retains its record.
Each later finalization attempt uses the same guard, so other admissions continue.

#### Pre-merge test mark

A pre-merge test is a gate test of a change before the merge tool puts it on main.
For a direct admission request, the service reads the PID from the socket credentials.
For a placement request, it uses the verified coordinator process.
The peer must be the request owner or one of its descendants.
An ancestor of the peer must match a live land record by PID and process start time.
The shared check reads the land process's session and checks its staff chain for the unit in `lanes.exempt_unit`.
A unit trial without a matching land record has the ordinary test mark.
The service checks the land proof on each admission pass.
A waiting gate returns to ordinary status when its land proof ends.

Run `scripts/lib/py -m scripts.production.landing_waits --since <time>` for the memory wait report.
Use Unix seconds or an ISO 8601 time with a UTC offset.
The report counts steps that arrived at or after that time and have a complete memory wait.
It prints count, median, and maximum in seconds for verified pre-merge tests and unit steps.
For an unmarked `gate`, the report uses the staff chain of a matching current session.
Inferred pre-merge tests appear in the row `Pre-merge tests before (by session)`.
The report excludes older sessions because the staff record retains only current sessions.

The pre-merge test mark changes only two records:
1. The queue row has the job `pre-merge-test`. The Builds page shows it as `pre-merge test` (`names.pre_merge_test` and `about.pre_merge_test` in `config/build_steps.conf`).
2. The `admitted`, `left`, `ended` and `token_gap` queue events have `landing_merge: true`.

The mark alone gives no place, reservation, or target. A pre-merge test can use or leave a kept place like other tests.

The check costs time in the service loop. Each new gate request reads its process lineage and the land records.
On each pass, each waiting pre-merge test reads its land process again, and with a live land, the staff record.
Measured on natedev on 2026-12-10: 10 waiting gates cost about 2.9 ms for the process and land reads, and about 1.8 ms more for 10 staff reads with a live land.
A pre-merge test goes through placement like each other gate run.

### Mac disk floor

`sweep.py --floor-only --host mac` uses the existing floor scan and deletion order.
It reads `mac_test.conf` once for `sweep_floor_gib` and `sweep_floor_roots`.
The floor is 150 GiB. A missing floor or a floor below `free_floor_gib` refuses the pass.
The roots are `/tmp`, `~/rust`, and `~/.local/state/mac-test/mirror`.
Only targets with our use stamp, mirror mark, or a registered copy ancestor are eligible.
Resolved paths must stay inside these roots. The scan does not follow directory symlinks.

The sweep reads the local and natedev Mac claims under their existing admission locks.
Each reader releases its admission lock before it returns a claim snapshot.
The sweep holds acquired mirror leases through deletion.
It reads claims again before each removal group outside those leases.
A live or kept claim protects its mirror.
For a marked target without a copy record, the claim check compares each existing claimed mirror path.
A missing unrelated claimed mirror does not protect the target.
Other claim read errors still protect the target.
Remote mirror removal keeps its own lease exemption and still checks sibling leases.
An unreadable claim reply protects every target.
The claim server prints its reply after it releases the admission lock.
The Mac uses `lsof` for other process use. Unreadable process use protects every target.
The sweep checks protection again before each target deletion.
It takes only the shortfall, in the existing least recently used order.
The result line reports removed bytes, free bytes before and after, and skipped busy targets.
`--dry-run` lists proposed takes and removes nothing. It does not run the general tmp sweep.
No job runs this command on a schedule. nixos 03c7c81 removed the nix-darwin `nate.jobs.disk-floor` job on 2026-11-21.
The command uses mirror leases, short claim reads, and the shared floor lock.
It trims only the shortfall below `sweep_floor_gib`, without an offload request.
`ensure_mac_disk_floor()` keeps its 100 GiB on-demand trigger.

nixos 03c7c81 also removed the launchd PATH of the removed jobs.
The Mac floor finalizer uses the shared crossing path above and saves its receipts on the Mac.
Its session message goes to the `disk-floor-alerts` duty holder. The phone title and body name `Mac`.
When a crossing delivery is pending, the Mac measures each root's direct folder children and each cargo target the floor pass found.
The target list contains only targets the Mac floor policy allows.
The Mac crossing alert waits for a pass that searched for targets.
A completed search with no targets still permits the alert.
Failure alerts do not wait for the target search.
The measurement skips targets that no longer exist and does not search the roots again.
Each size estimates the file blocks that deleting that folder alone frees.
An inode counts once only when every hard link is inside that folder.
An inode with a link outside the folder counts zero.
The measurement does not follow directory symlinks.
The alert lists these folders from largest to smallest.
It lists only enough folders to cover the shortfall, up to `sweep_alert_folder_count`, which defaults to three.
Held folder lines count toward this limit, but held bytes do not cover the shortfall.
Zero-byte folders do not appear.
Folder paths stay complete; home-relative paths may use `~`.
When the session text exceeds its limit, the alert lists fewer folders and does not shorten their paths.
If the full recommendation still exceeds the limit, the session text asks for measurements and names no folder.
The floor pass carries held target paths separately from folders with no recorded evidence.
Live process use, Mac claims, mirror leases, build holds, busy judgment locks, and held cargo locks identify held output.
A folder that contains held output, lies inside held output, or equals held output gets the held label.
The comparison uses resolved paths after home expansion and compares path components.
The held label takes priority over the protected label.
The alert recommends the largest folder without held output.
If that folder cannot cover the shortfall, the alert names its size and the partial result.
If every measured folder holds output, the alert says the sweep frees it when the build ends.
The session keeps the choice to delete nothing.
The measurement reads the Mac folders directly and needs no natedev disk snapshot.
The finalizer derives the machine name from its floor policy.
Unreadable folders can make the measured sizes incomplete.


### Free memory, head protection, and step slots

`memory_room` calculates room from one captured admission pass.
For each admitted run, kept bytes equal `max(0, selected need − swap-backed use)` plus held slot bytes.
Signed room equals available RAM minus safety, returning swap reserve, and run keep-asides.
The default safety reserve is 3 GiB in `safety_gib`.
The display calculates the cap with `MemoryRoom.build_cap_bytes`.
It adds queued swap-backed use, CI use, other build tools, covered build reserve, and free room.
The admission record saves no cap and contains no reading of other build tools.
Available RAM covers safety first, then returning swap reserve, then build reserve.
During a system shortfall, the cap consists of queued use, CI use, and other build tools.
The admission walk uses signed room.
The first two minutes use the same formula. Use and kept bytes never count the need twice.

The service selects the first eligible step in the queue order after moves.
The walk reads the steps in that order. Each step that starts reduces the room for the later steps.
A step that waits for memory holds back all later local steps, also a later step that fits in the room.
Three cases differ:

- The step of a process that holds a live Hana GPU claim does not wait in this line (List 1142).
- A step that also waits for a GPU test slot holds back only the later steps of its repository (List 5996).
- A step whose queue client stopped keeps its place but holds back no later step (List 1188).

Pressure or unreadable pressure holds new starts and extra memory only while it lasts.
An unreadable pressure file shows `pressure unreadable: <path>` with a short error or `incomplete` when available.
The client and the queue explanation retain the pressure failure reason.
An unreadable host memory reading retains its recorded reason too.
If an unreadable reading holds queued starts for `reading_alert_seconds`, currently 300 seconds, the service sends one message to the holder of the `build-reading-alerts` staff duty (`duty_alert.py`).
The message names the path and the hold time. The duty holder owns machine recovery and any later phone alert.
The service measures the hold with its clock. A daemon thread sends the message without delaying admission.
The sender reuses `scripts.message.session_send.session_send_argv` with sender `build-admission` and sends the text through stdin.
The `build-admission-reading` claim prevents repeated delivery during the same unreadable stretch.
Failed delivery releases the claim for retry. Restored readings clear the claim.
The first step can start without sufficient room only when both conditions are true:

- Its need is above total memory less the safety reserve, so it can never fit.
- No other step of ours is admitted, and no other run holds a slot.

Each other step waits until it fits.
A step that starts without sufficient room still needs readable host memory, clear pressure, a current estimate, and due spacing.
CI and ownerless scopes do not count as admitted runs for this exception.

Each new start sets the next start time through `start_spacing_after`.
The interval is `recovery_start_seconds`, currently 5 seconds, for launches and build steps alike.
A completed step leaves a slot when the run has more planned steps.
The queue releases a planned hold when its memory lets an earlier local step start.
The queue also returns a planned hold at once when the line holds its successor behind an earlier row.
The successor cannot use the hold while it is held. It then waits as a normal row for its full need (List 2856).
When the successor waits in the queue, the queue uses its current place, including queue moves.
The queue releases the smallest single hold that lets the step start.
If one hold is insufficient, the queue tests holds from largest to smallest until the step can start.
After `EndStepPlanRequest`, the service saves the end of the plan until the caller exits.
Steps that receive a grant after the plan ends leave no hold.
The Stage column shows the next step and the count, such as `step 2 of 4`.
With no plan, the slot lasts for `next_step_gap_seconds`, currently 10 seconds.
A timed hold records its expiry. A planned hold records the end time of the previous step.
The codec keeps the old `expires_at` field and uses the saved plan to identify the lifetime.
The slot keeps the caller name from the reservation, including when a continuation claims the slot.
The snapshot decoder restores a missing caller name from the matching reservation.
If the reservation has no usable name, the decoder looks up the fixed staff ID in the supplied staff snapshot.
If the decoder finds no usable name, it supplies the label `unregistered session`.
The feed uses separate rules for caller names, step labels, and CI labels.
The client and service use the same formatter for wait names.
The formatter selects the unit, caller, or folder name in that order.
It adds the step when the step name is usable.
The client also accepts the head name from older replies.
The service and feed require a usable value for every field in a CI label template.
An incomplete CI template uses the generic CI label.
The feed omits unusable parts from step titles.
The wait subject joins the usable repository and step names. It shows `build` when both names are unusable.
The Builds page uses the names and hover titles from the feed.
A continuation within the slot bypasses spacing and pressure.
A larger continuation holds the slot and requests only its extra memory before new runs.
A closed connection frees its claim. An idle slot expires or ends with its verified run owner.
Repeated release cannot recreate a slot. A standalone request has no reusable slot.
Restart keeps the live planned holds, active reservations, and run order.
It drops legacy holds and continuation claims.

The memory report shows the cap and room from the saved queue pass.
It uses the saved queue and CI readings.
The cap calculation subtracts the covered safety and returning swap reserves.
The Builds page shows zero room during a shortfall and records the shortfall in the cap explanation.
On 2026-11-21, Nate asked to “show the showrunner (in its color)” at 19:13.
At 19:17 he changed the row start to “only show the unit (and the showrunner in small text under)”.
The Builds page uses the same staff colors in the row and its hover.
Rows without a unit show their plain name and leave the small text and `Step` empty.
The small text is empty when the showrunner is the same name as the unit.
`Step` shows the step only when the feed's `title.unit` names a unit. When the step text is the unit, the feed sends an empty `title.unit`, so `Step` stays empty and the unit does not show twice.
`queueRowLabels` gives the row start, the small text, the `Step` cell and the step command from one place.
For running rows, the table shows `Stage`, `Done`, `Dur`, `Step`, `Machine`, `Region`, `Machine`, `Cost`, `vCPU` and `CPU`, then the Kill control at the row end (List 1076).
The table has no `Verify` column (List 1093).
The `Machine` header shows a server icon. Its `title` and `aria-label` are `Machine` (List 1080).
The `Machine` icons of running and waiting rows have the same box: a 7% ink background and a 16% ink ring.
In a running row, the `Stage` value uses the stage color: blue for `building` and orange for `testing`.
The `Done` value goes from 30% of the stage color at 0% done to the full stage color at 100% done.
The `Dur` value is green under 20 minutes, yellow from 20 to 40 minutes and red from 40 minutes. The red is full at 60 minutes or more.
`runningRowLook` sets these colors as `data-stage`, `--done-mix` and `--dur-h`, `--dur-s` and `--dur-l`. Light mode makes `Dur` darker by `--dur-shift`.
The waiting table uses `#` and `Waiting`, and omits `Region`, `Cost`, `vCPU` and `CPU` (List 1060).
The headers and values for `Done`, `Dur`, `Cost`, `vCPU` and `CPU` align to the right.
The waiting rows also align the `#` and `Waiting` headers and values to the right.
The waiting `Machine` cell spans the running `Machine`, `Region`, `Cost`, `vCPU` and `CPU` columns and holds every target icon.
The first running `Machine` cell shows the target icon.
`Region` shows the AWS region of the run, and `—` when no record has it (List 2402).
A natedev row shows the place from `place.natedev`, and a `mac` or `mac-linux` row shows the place from `place.mac`.
Both keys are in `config/build_targets.conf`.
The second `Machine` cell shows the target name, including `mac` and `mac-linux`, or the AWS instance type.
The row tooltip uses `mac` and `mac-linux` in `Runs on`.
`CPU` shows the row's percent of its whole machine's CPU (List 1024, Nate approved 2026-12-01).
A value under 10 shows one decimal; a larger value shows a whole percent.
- A natedev step shows the change in its CPU seconds since the previous feed read, over all natedev CPUs.
  The feed keeps one sample for each step in `StepCpuReadings`, so the first read of a step shows `—`.
- An AWS row shows the box busy percent of the newest timeline sample, and `avg N%` under it.
  The mean covers every timeline sample in the pushed box log. `cloud_gate.log_box_use` reads both into the `cpu` field of the remote use record.
- Mac and Mac Linux rows show `—`. Those machines send no CPU reading yet (List 1043).
The table has no `Unit` or `Slot` column.
The Disks page reads its own drive and session data.
On 2026-11-23, Nate asked again for the Unit column to go because the row start shows the unit.
At 10:00 he asked why the Slot column still showed; natedev has no slots, so each of its rows showed `—`.
On 2026-11-23, Nate said: “where it is running should be what shows in the running column”.
On 2026-11-23, Nate approved the machine icons proposal of bob (List item 260): the `Machine` column shows icons, not names.
`MACHINE_ICONS` in `memory_live.html` gives each known target its default icon.

- `natedev` uses a drawing of the full Tux figure.
- `mac` uses the Apple silhouette.
- `mac-linux` uses the Apple silhouette with a small Tux badge (List 1038).
- `aws` uses a plain cloud.
- `claude-aws` uses the cloud with a small Tux badge.
- Hana AWS runs use the cloud with a 🌸 badge on CPU machines and a ⚡ badge on GPU machines (List 2377).
- If the machine type is unlisted, `hana-gpu` keeps the ⚡ badge.

The feed reads the Hana CPU and GPU type lists from `cloud_gate.conf`.
A waiting or starting step uses the kind that Hana placement selects for its submitted Cargo command.
GPU tests show ⚡. Commands that use Standard Spot show 🌸.
A kept place shows a plain cloud for `hana-gpu` while it has no next step.
When a waiting step takes that place, its Machine icon uses the step's kind.

A hidden `<svg>` defines the Tux, Apple, and cloud symbols.
The Tux and the Apple show in their own colors, not the machine color. The Tux has a white outline on every machine. The cloud uses the machine color.
On 2026-11-24, bob ruled one Tux form for natedev, mac-linux and the AWS badge, because two Tux colors read as two things.
Each SVG icon and SVG badge references its symbol with `<use href>`.
CSS uses the icon's `data-badge` value for emoji badges.
Each icon records its machine in `data-machine` and uses that name in `aria-label`.
A running row shows one bright icon in a faint box for the machine that runs the step.
The feed's `machine` field names the machine target. The `machine_kind` field supplies its CPU or GPU kind when available.
The row hover names the running machine under `Runs on`.
The `Folder` field follows `Runs on` and shows the full working path.
The page shortens the machine's home directory to `~`.
The path preserves spaces and wraps only at slashes.
The feed carries the local, Mac, and confirmed Mac Linux working paths in `run_folder`.
Between steps and on remote runs without a working path, the field shows `not reported yet`.
Mac Linux gates report their numbered copy paths and account homes at start.
The gate continues to read SSH output while the queue accepts the report.
The queue saves the start report with the consumed assignment and restores it after restart.
The folder appears once the queue confirms that attempt.
The page fits and positions the open hover again after a feed refresh.
The AWS progress record has no working path.
The CI summary and hand-made Mac Linux runs have no `Folder` field.
The hover shows the machines that the step named under `Targets`, as the Machine column icons.
A waiting row's `Machine` cell shows one icon at half opacity for each machine that can take the step, in the feed's order.
The feed checks the current switches and the last probe results on each page read.
A machine that is off or does not answer has no queue place for the step. It has no icon while another machine can take the step.
When each machine of the step is off or does not answer, the cell shows each of them in a red circle with a line (nate, 2026-12-23, List 2918).
The same rule applies to a kept place and to an AWS launch that waits for a slot.
The feed sends these machines in `off_targets` of the row. The row has no reason line for them, and its hover gives the reason.
A machine that a fixed reason excludes, such as the repository, is not in `off_targets`.
A busy machine, a full machine, or a machine on hold stays in the list.
A machine that waits for an earlier run stays in the list.
The feed omits a machine during retry backoff after a failed probe. An unreadable backoff record alone does not exclude a machine.
If no machine can take the step for another reason, the cell shows a dash. The reason names the machine and the cause.
A waiting CI step can use only the host where the CI runners run.
Hover a target in the Machine cell to see `Runs on`, `Place`, and `Waiting for`.
Each line shows the target icon, the place in that target's queue, and the current wait.
The feed counts placement waits in admission order for each target.
The AWS slot queue uses its published order and its own count.
An AWS launch with a reserved slot shows a dash for its place. It uses no place in the slot queue.
The feed uses the admission reason for natedev and the placement reason for remote targets when available.
A specific placement reason, such as a disk wait, takes priority.
The Mac line names an applicable build hold when placement reports `blocked` or gives no reason.
The feed matches the hold to the target in the Machine tooltip.
A pinned step uses its named target when placement has no target list.
The hold text names the holder, the end time, and any recorded reason.
A build hold permits work from the session that owns the hold.
The hold owner's row and Machine tooltips show the step's wait.
Without a placement reason, the Mac line can name an active claim for the step's repository.
The feed uses the repository scope that placement records for the Mac.
For older rows without a recorded scope, the feed reads the current Git configuration once per folder in each reading.
A hold or outage for the whole Mac applies to all repositories.
The Machine tooltip shows a dash if the queue has no reason for a target.
A target outside the step's route has no line in the Machine tooltip.
The row tooltip keeps its Because field.
A feed refresh updates the open Machine tooltip. The tooltip closes if the row has no machine entries.
The Machine tooltip shows `Pending` for placement ranks while a queue move waits for confirmation from the feed.
The row hover still shows the overall place and wait.
A machine with no icon shows its name as text in its machine color.
An icon keeps the 20 px text line, so it does not make a row taller, and a row of icons never wraps.
`fitWalkDetails` measures the Step header and the running step names.
The widest measurement sets the minimum `--step` width, including cell padding.
The chart keeps its minimum width before Step uses spare space, up to 10 rem.
The Step width calculation excludes waiting names.
Waiting step names wrap inside that width.
A hyphenated word stays together and ends in an ellipsis if it exceeds the available width.
The row tooltip shows the full name.
A legend under the table shows each target icon with its name.
The legend shows each machine that is off or does not answer in the same red circle. The page draws it again on each reading from `off_targets` of the feed.
That list has the machines from the switches, the last probes and the `off_targets` of each row, so the legend agrees with the rows.
The `aws` icon has the circle when each gate scaler is off.
AWS uses a cloud icon. The `claude-aws` icon adds a Linux badge.
The machine colors apply to SVG symbols and to machine names outside the tooltip.
Emoji use their own colors.
The `.machine` rules in `memory_live.html` are the one machine color map. `config/memory_feed.conf` sets the colors for `natedev`, `mac`, and `aws`.
`mac-linux` is the Linux guest on the Mac, so it uses the `mac` color. `claude-aws` and `hana-gpu` are AWS boxes, so they use the `aws` color.
Every match in the map ignores case, so `AWS` uses the color for `aws`.
The Running title and the Waiting title have the same lighter band. The Waiting band goes across the chart and the table (List 1165).
With one line, the band is 44 px high. The Waiting title, the Free bar, its amount and the column names share one center line.
When the Free bar or its amount would be less than 6 px from the full title, both go to a second line below the title.
The band is then 60 px high. The two lines together are centered in the band, and the column names are on its center line.
The Free bar keeps the chart scale. The table moves right when there is room for more heading text.
When space is limited, the heading text ends in an ellipsis. The count stays visible and the tooltip shows the full heading.
A `Step` cell with a recorded command has the tooltip key `call:<row key>` (List 1093).
The feed sends the command in parts as `command`: `program`, `verb`, `packages`, `options` and `lists`.
`memory_feed.command_parts` makes the parts. `--filter`, `--module` and `--skip` values, and the values of a repeated flag, go to `lists`.
A repeated flag with no value shows once as `<flag> ×<count>`. After `--`, list options still go to `lists`.
`callTooltipHtml` shows the step and its state, then a `Command` section with `Program`, `Verb`, `Package` and `Current step`.
Then it shows each option: a flag with no value is a `Flag` line, and a word with no flag is an `Argument` line.
Each list shows as its own section, such as `Filters 5 tests`. Names with a shared start show under that start, and the other names follow.
The Step cell tooltip is the one place that shows the call; the row tooltip has no `Call` line (List 1086).
A recorded Verify call that `shlex` cannot split splits at spaces, so its Step cell still has the tooltip.
The running row tooltip has no `Uses`, `+ Build reserved` or `= In queue cap` lines. The row memory bar shows the use and the reserve (List 1086).
The stage line of a row tooltip ends with the share done, such as `Building 830 of 843 units · 98.5%`. There is no separate `Done` line.
`Step` shows the feed's `title.step`, which uses the build step names from `config/build_steps.conf`.
The hover shows the starting session under `Caller` and the running row's detail under `Detail`.
An assigned remote step with a repository, a recorded job, and no unit shows the repository and job in its title.
Guest gate, scaler, and Mac placements use their own title rules.
The first line of the name, the progress bar, and the first line of each column share one center line.
The showrunner and memory amounts stay below that line. Memory values use a 13 px font.
The first column shows `building` or `testing` from the recorded progress counter.
A natedev row shows the stage `waiting` while its nextest step waits for test tokens; its `Done` cell shows `—`.
The row tooltip gives the full reason, `Waiting for jobserver tokens`.
`progress_profile.token_wait_line` prints the wait line in `nextest_tokens.py`, and `CounterParser` reads it from the step log as `NoCounter.token_wait`.
The wait ends at the next line, which reports the tokens taken.
`NoCounter.token_wait` is an optional field, so the counter wire union does not change for pinned clients.
The admission reading stores it in the running step's `measured.counter`.
A row without a counter shows `—`.
Local builds, gate runs, and cloud rows use their recorded counters.
Running lists admitted Hana CI Cargo steps.
Running has no Build tools row or CI service row.
The Build tools part of the memory bar includes the CI service memory.
Its tooltip shows one line per running runner service.
The taken total and cap include the CI service memory.
Waiting rows use `#` in the first column for their queue place.
Both sections use the same column widths.
The table is always beside the chart, and each step uses one row at every pane width.
The Running column headings stay below the Builds title when the chart and table fit across the pane and Running exceeds the available height.
The cards above Running scroll out of view before the Running header holds below the Builds title.
The Running card clips the opaque band to its edges during cap changes.
The band is one header row high. The header and band leave the view at the end of the Running rows.
The scroll handler uses cached bounds. It adjusts the header offset during release.
The Chrome proof checks coverage during a cap change and with scroll-state queries disabled.
It also checks release before Waiting, scroll work outside the held range, and a short Running table.
In a narrow pane the table narrows its column gaps.
A pane still too narrow for the chart and the table scrolls the Running and Queued card sideways; the page itself does not scroll.
The card never scrolls down, and its axis labels fit their 16 px row.
The fit measures and places the table half the cap line plus a gap after the cap.
The gap starts at 12 px and can decrease to 4 px before the card needs to scroll.
The label column is as wide as the widest row title or showrunner line, running or waiting, so each memory bar starts right after the unit names.
The `Free <amount>` label sets its smallest width. A waiting note never sets its width: the note uses the free space on its row.
The reorder handle of a waiting row is beside its place number in the table. The Running and Waiting titles share one left edge.
A row title never wraps. In a pane too narrow for it, the title ends in an ellipsis, and the row hover gives more of the text. A title that is too long for the hover text ends in an ellipsis there too.
A small line under a title shows the showrunner, the repository, or a waiting note. The line stays on one line and ends in an ellipsis when space is short.
The layout starts with compact gaps and a label width of up to 9 rem.
It evaluates normal gaps and a label width of up to 12 rem.
Each larger layout must fit the minimum chart width and preserve the Step width.
The Machine column reserves one icon per machine family and space for the last badge.
This fits a gate wait with natedev, mac-linux, and hana-gpu.
The chart, the top bar and the axis start one even gap after the label column.
The Waiting title row shows the free room as a bar with `Free <amount>` in its center (List 1092, List 1165). There is no separate room row.
When the bar is narrower than the label plus 12 px, the label is 6 px left of the bar. When the track has no space at the left, the label is right of the bar. When the cap leaves no space there, the label starts before the track, below the title.
The label follows the drawn bar in each frame of a cap change. A second line stays until the cap change ends.
The tooltip of a gate job shows no text about its work. Its `Changes` line shows the branch that it changes. A job that only tests has no `Changes` line (List 557).
`memory_page_proof.mjs` fails when the table leaves the chart's side, a Stage or Step cell is cut, or the label column is wider than its labels.
It also fails when a `Machine` icon has no machine color, or the `mac-linux` icon does not show the `mac` color.
It checks the queued rows at 1440 px, at 900 px, and in a tight pane at 800 px.
It fails when a running row does not show one bright icon with its machine name, or a waiting row does not show one dim icon for each machine that can take it.
It also fails when a row of icons wraps, the legend does not show the six machines, a row title takes two lines, or a Step cell is cut.
The other checks hide scrollbars. One more load at 1440 px shows them, and the proof fails when the Running and Queued scroll box shows a scrollbar or can scroll.
`--queue-rows` also saves that card's right edge as `after-edge.png`, or `before-edge.png` for a before page.
`checkStandingOrders` in `memory_page_proof.mjs` checks nate's standing orders for the Builds page (`docs/plans/builds-page-standing-orders.md`).
It runs in the gate proof, and alone with `--standing-orders [page]`, which also saves `real-1440.png` and `real-900.png`.
The optional page must be a rendered page, such as the `memory_live.html` that the proof writes in its folder. A source page does not load.
It loads `scripts/build_queue/builds_page_real_rows.json`, a cut of a real queue reading. It has these rows:
1. A hyphenated unit, and a unit with no staff entry (`lfo`).
2. Showrunner runs with no unit, one with a long step.
3. A running and a waiting hana CI row.
4. A Mac build, and an AWS row.
5. A fixed Mac-only waiting row.
6. A waiting hana CI row with a long waiting note, and a job start in its hover.
The queue-move stub gives the page a token, so the reorder handles draw.
At 1440 px and at 900 px, dark, it fails when one of these is false:
1. The table has no Unit and no Slot column.
2. A unit row starts with its unit in its unit color, with the showrunner line under it. A row with no unit starts with its owner, and its title has no `: `.
3. A showrunner's own run starts with the showrunner in the showrunner color, and has no small line.
4. Each row title has one line, and each small line under it has one line. At 1440 px no title ends in an ellipsis. No line of a Step ends in `-`.
5. The table text and the machine icons are in line with the first line of the row title, within 2 px.
6. Each movable waiting row has a reorder handle, and the handle does not cover the place number. A fixed row has no handle. All Running and Waiting row titles start at the same left edge.
7. A running row shows one bright icon for its machine. A waiting row shows one dim icon for each machine that can take it. The hover names each machine.
8. A Mac-only waiting step has no memory box, because the chart shows natedev memory.
`test_memory_feed.PageTextTests.test_the_page_and_its_fixtures_use_only_configured_job_names` fails when `memory_live.html`, the page fixtures or the page tests show the retired job name "merge gate". Job names come from `config/build_steps.conf`.
The red cap line in the Running chart stops at each line of chart text that it would cross, so no text shows on it.
`cutCapLine` draws the line as parts after the bar labels are placed; text clipped by an ellipsis does not count.
`memory_page_proof.mjs` fails when chart text shows on the cap line, a room row shows, or the Waiting title row has no `Free <amount>` label.
The Mac reader reads process data and cargo tile registrations in one SSH call per refresh.
It uses cargo tile's `/tmp/cargo-tile/<uid>/state/pids` records and their named log files.
A v3 registration must match the current boot, process start time, uid, PID, and generation.
The reader reads at most 64 KiB from each registration and log.
It groups descendant cargo calls and compilers under their top-level cargo run.
Native projects and both test mirrors appear as separate runs.
The recorded project directory identifies the run; a compiler's crate directory does not.
The step name uses the command's package, then the repository when the command has no package.
A step name never contains an unknown-value dash.
The reader also reads the repository URL from the workspace manifest when the Git origin is absent.
The feed uses the source checkout and submitting session from the placement to find the owner in the staff records.
After the placement leaves the queue, the feed reads the Verify calls in one SQLite query.
When the index lacks a call, the row shows `unregistered session` until a refresh finds the call.
The Mac reader records the Verify call ID from `BUILDLOG_CALL_ID`.
The reader uses a live agent ID before the session from the copy record.
The decoder also accepts `launcher_session` from older readings when the shared session field is empty or absent.
A Mac unit row shows the unit in its unit color and the showrunner below it.
A showrunner's own row shows the showrunner in the showrunner color.
If the reader and staff lookup find no owner, the row shows the checkout folder name with no small line.
For a direct non-CI Mac build, the reader uses the agent ID from the process environment when available.
A herdr pane with no live agent ID gives the name `terminal`.
The reader uses `HERDR_ENV` to identify the pane.
Without an agent ID or a recorded session, a macOS app ancestor also gives the name `terminal`.
This rule covers terminal apps and editors such as Zed.
If the chain reaches launchd with no app ancestor, the row shows `script · <program>`.
The name comes from the program that launchd started.
A shell in another multiplexer shows as a script when launchd starts its server.
The feed sends the `build-queue-alerts` duty holder one message for each Mac process that compiles with no queue placement.
This includes a cargo tile run with no placement and a build that a program under launchd started.
A build that a terminal app started gives no message. `cargo fmt` and other commands that compile nothing give no message and no page line.
Only a request that the queue refused gives the source refusal alert.
The Step column uses the shared layout.
The Mac reader identifies hana CI by a `Runner.Worker` or `Runner.Listener` process ancestor.
A placed Mac row shows only its step name; the placement id stays in the row's `gate_label`.
The Mac build field in the hover shows gate labels such as `user`, `unplaced`, and `hana-ci`.
The stage uses a test counter or a running test binary as evidence for `testing`.
The reader resolves the target folder from Cargo arguments, the process environment, and Cargo configuration.
It embeds the shared Cargo folder reader in the same Mac reading.
The reader keeps only the selected Cargo, CI, placement, and source fields from the Mac process environment.
Observed compiler output folders also identify test binaries, as they do in cargo tile.
The reader resolves symlinks before it compares directory components.
A test binary under a custom target folder can supply `testing` without a counter.
Build scripts and binaries outside the selected output folders do not supply `testing`.
The stage otherwise shows `building` for an observed cargo run.
The reader uses the same captured Cargo and nextest output that cargo tile reads.
The page shows the recorded done percentage and a progress line.
The command's `--test-threads`, `-j`, or `--jobs` value supplies vCPU.
An absent positive value supplies `—`.
The Unit comes from the submitting session in a matching Mac claim and that session's staff record.
A remote mirror session and repository can identify that claim.
A mirror lease can identify the claim session.
The copy record's fallback owner does not supply a Unit.
The page shows `—` when no claim supplies an owner.
The Mac row uses the local used-memory style and the same GiB scale.
Its memory is the sum of resident memory for the run's process tree.
The Mac row has no reservation or hatching and changes no natedev memory total.
The Mac tooltip states that its memory does not count against natedev.
It aligns Machine, Started, Used, and Reading age in labelled rows.
A readable counter adds a Progress row.
A failed or old reading replaces the Mac run rows with one short `Mac builds` status.
The feed log retains raw errors; the page shows only the status and reading age.
The CI showrunner name appears below the heading for the Running and Waiting steps.
The feed matches each step's recorded runner unit to the CI runner records.
The feed reads runner and Cargo scope membership before it reads the process table.
It reads anonymous RAM only from live runner processes outside admitted Cargo process trees and scopes.
The Build tools bar, page cap, and taken total use the saved CI charge from admission.
The runner lines divide the saved charge in proportion to their live readings.
If the service processes exit during a sample, the feed can reuse the last good reading for two samples.
A persistent failure shows the runner name and the existing `unavailable` value.
If a reading is missing, the known readings stay within the saved charge.
Other build tools includes any part of the saved CI charge that the runner lines do not cover.
The terminal queue view shows a `machine` column after `min` and before `pid`.
The column uses `scripts.buildlog.store.host_name()`, the shared short host name.
A narrow view omits the machine column before it reduces name space.
Waiting rows have no machine value. Services lines do not change.
The admission service admits each running step on its own machine. No per-row protocol field is added.
`keep_aside_text` explains each admitted run's need, swap-backed use, slot bytes, and kept bytes.
`RoomCheck.basis` records `Fits`, `StartsAlone`, `WithinSlot`, or `DoesNotFit` in the admission walk.
When no run of ours is admitted, the first step starts without room (`StartsAlone`) only when its need is above total memory less the safety.
Any other step waits with `DoesNotFit` until it fits the room, so memory that agents hold does not admit a step that earlyoom kills (List 2671).
Free swap is not room: zram swap uses RAM, and on 2026-12-10 swap ran out before the kill.
`admission_pass` records one `HeadCause` on `HeadAdmissionStatus`.
`HeadExplanation` retains that cause for the view and release advice.
The formatters read the captured cause and room without a second room calculation.
The first waiting row on the Builds page shows its reason below its label.
A row that shows its machines in red circles has no reason below its label. Its hover gives the reason.
The caller and the Builds page describe a wait behind a step as “behind {step}, which waits for {reason}”.
The text uses the same reason as the blocking row.
A confirmed move publishes the new order and place numbers at once when the published view matches the queue revision before the move.
The Builds page follows recorded blocker identities when a move changes the row order.
Otherwise, the next admission pass publishes the order and place numbers.
The move makes an admission pass due at once.
The next pass updates the wait reasons.
A follower shows the Cargo folder wait when its blocker receives a grant and both steps share the folder.
If the reply omits the reason for a blocker in place one, the caller uses “memory on natedev”.
No adaptive controller, fixed admission limit, order window, CI growth promise, or test-phase estimate worker remains.

### Progress memory profiles

Gate runs start with a ranked peak from their host's recorded peaks from the last 14 days, as other programs do.
Without history, they use `program_first_peak_gib.gate` from `config/build_admission.conf`.
Matching progress profiles still determine the running need.

GPU input preparation uses a `build` row for its repository.
Hana GPU Verify takes an AWS claim before each compiling step, including local mend and Clippy repair.
For local mend and Clippy repair, the local memory grant ends the previous step's planned hold.
The service checks the current assignment, consumed permission, and saved claim on each pass.
The local step's process must match the claim holder on this host.
The service marks the local request with `gpu_claim: "hana-gpu"` while these checks pass.
The holder skips memory order, pressure, start spacing, and local run and GPU slot limits.
The holder waits if its need would leave less available memory than the safety floor.
The admission reply shows the safety floor from `safety_gib`.
The floor wait has no place in the memory line and cannot become its head.
A natedev hold, disk floor, or occupied Cargo folder can still delay the step.
Local lint sends its resolved Cargo output folder with its admission request.
The service refuses an invalid absolute Cargo folder before the admission pass.
The folder stays with the request if the claim ends while the step waits.
Admission saves the step's memory reserve when it grants the step.
The step's need reduces the room for later steps, including steps in the same pass.
Later passes also subtract the part of each claim holder's need that measured use does not cover.
If AWS turns off while local lint waits, admission refuses the request with the AWS off reason.
If the claim ends or the owner differs, the local request follows ordinary admission order.
Hand runs and size comparisons use ordinary admission for input preparation.
The feed uses the assignment's claim ID to find the GPU trial folder.
While the waiter process in `input-wait.json` runs with the recorded `pid` and `start`, the running row shows the lock holder's trial, action, and start time in the user's zone.
The feed ignores a waiter record whose process ended or whose start differs.
The feed matches the holder's region and key, and accepts the holder only when its `pid` runs with the recorded `start`.
If the feed cannot confirm a live holder, the row shows `waits for an unknown holder`.
Before launch, the row shows the latest capacity round and its recorded outcome until the earlier of `stop_at` and `capacity_retry_at` in `online.json`.
A latest round with the outcome `stop time reached`, `budget stop` or `launched` shows no capacity wait.
The hover shows `Waits for` once, with the wait text, and puts each record path and key on its own `Details` line.
The feed reads the GPU type from the selected attempt in `online.json` or a running booking for the trial.
Before selection, it uses a single type in the trial's `request.json`.
The feed can also show the box type from an older saved command.
After launch, `launch.json` supplies the actual instance type when it has that field.
The feed reads `launched_at` and `spot_price` from the box's `launch.json`.
The Cost cell uses the saved hourly price and increases while the box runs on the live page.
The row box shows `Spot price`, then `Download` with the size of the input files and the price to bring them to the box (List 2208, Nate approved 2026-12-03).
The feed reads both `Download` values from `download` in the box's `request.json`. Only GPU rows have this line.
Inputs in the region of the box cost `$0.00`, but the first booking after a regional copy has the price of that copy. A request with no known size shows no `Download` line.

Before a CPU gate selects a box, the feed shows the only eligible configured type when there is one.
For an older saved gate command, the feed can show its box type.
When the gate records a selection, the feed shows that type from the linked `launch.json`.
For a legacy gate, the feed links the worker to the run by its sidecar and process start time.
For the kept Hana CPU box, the feed reads the type from the setup record for the assigned instance.
The Machine cell shows `—` when these records give no type.

The hand command runs the same `gpu_setup` check before its preparation.
Its folder is the exported trial source under `<build root>/claude/.aws`.
Its need reads only `build` peaks whose folder is under that root, so Cargo build peaks never size it.
Without such a peak, it uses `program_first_peak_gib.test-affected` (4 GiB) as its first need.
The row carries no verify call, so it holds no verify place and no `claude_commands` test place.

Cargo build, check, clippy, mend, nextest, and gate runs record attributed swap-backed use in five-percent phase bins.
Progress bins and program peaks use one ranked selection rule.
For count `n`, the rule selects the Nth-highest value, with `N = min(n, max(floor, n * share // 100 + 1))`.
`peak_history_share_percent=10` sets the share in `config/build_admission.conf`; its whole-percent range is 0 through 50.
Progress bins use `progress_profile_rank=2` as the floor; program peaks and nextest phase peaks use floor 1.
At a 10% share, floor 1 gives the previous p90 result, including counts divisible by ten.
A count below the floor selects the lowest available value.
The service checks the rank and share before each pass.
It rebuilds merged profiles when the rank or share changes.
The service applies each step's recorded headroom rule to the highest selected bin within its look-ahead window.
`progress_lookahead_percent` is read at use; its initial value is 20.
The window crosses Cargo phase boundaries, including repeated build phases.
The gate window stops at the end of `suites:1`, even when history contains rerun phases.
Reruns without a measured window retain the full need. Each step has its own history key.
Missing counters, profiles, or anonymous readings retain the full need.
With a current swap-backed reading, a Hana test step that is not proved fresh retains the full need in each `build:` phase, also with a matching profile.
Each saved record names its peak reading source with `ScopeReading` or `ProcessTreeReading`.
`ScopeReading` stores the scope directory. `ProcessTreeReading` stores the process ids.
At each new run peak, the service records the phase, bin, anonymous bytes, and source processes.
Each `ProfileProcess` stores its pid, command arguments, and `RssAnon` bytes.
Scope evidence includes all recorded scope members, including helpers outside the original process tree.
The service reads process commands and `RssAnon` only for a new highest run value.
Lower samples, equal samples, and lower bin peaks retain the previous process evidence.
Active records retain this evidence across service restarts and completion.
The history merge reads only each record's profile and time; it does not keep the process evidence in memory.
A record file has the time of its record as its modification time.
The sweep removes a file when that time is before the history limit. It reads no record.
A key folder is listed again only when its oldest file can be at its end.
Each sweep stops after `progress_profile_sweep_seconds` (initially 0.05), and always completes at least one key.
A placement reads the records of its own key once in each service life.
After a restart, the service reads the history of each running step's key at once, and the other keys over the next passes.
The sweep also deletes expired records, so an expired record can stay on disk until the sweep reaches its key.
Old records remain readable with `ReadingSourceNotRecorded` and `PeakProcessesNotRecorded`.
Unavailable process commands and anonymous readings have named states with their read errors.
The nextest test phase keeps its frozen baseline and margin as the fallback. Its live test peak remains a floor.
Registered CI steps supply counters and profiles through admission.
`lint/invoke.sh` enables Cargo progress in its capture log. It removes redraw frames from worker output.
Cargo-tile enables progress for its own captures. The cargo wrapper does not enable progress for other pipes.


### CI cargo admission

The pinned client entry is `scripts/build_queue/ci_cargo_front.py`.
The runner package exposes this entry as `bin/cargo` from the pinned source tree.
The package wrapper passes `--front "$0"` before the cargo arguments.
Its PATH entry precedes the cargo-tile shim, which precedes the real cargo.
The front excludes that wrapper and removes its directory from the child's PATH.
An explicit `--cargo <shim> -- <arguments>` entry also selects the next shim.
Building calls hold one reservation through `queue_place.held_reservation` until the child and its descendants end.
A grant without runner timing is released at once, and the call exits 1.
Non-building calls execute the next cargo without admission.
A direct call to a cargo executable outside this front bypasses admission.
Calls inside the admitted child tree retain the same reservation.

`ServiceEstimateRequest` carries the owner, repository, worktree, arguments, runner, job, and job start.
The service reads configuration and history with its own account.
It uses `step_estimator.step_estimate` with a recorded repository location.
The service refreshes the estimate on each acquisition retry.
Build estimates use the current service history generation.
CI uses `NoRun`, so it claims no run place or continuation slot.
The configured `ci_label` expands `RUNNER_NAME` and `GITHUB_JOB`.
The configuration reader validates the template before the service uses it.
An invalid template uses a committed value through the normal configuration reader.
Without a usable committed value, configuration resolution fails as for other invalid values.
The queue records this label as the session name.

`SO_PEERCRED` supplies the connecting account before replay lookup.
Authorization also precedes caller version records and saved state changes.
Runner request ids start with `uid:<account>:`.
The service checks the owner's account and process start time.
It also checks a caller-named run's account and process start time.
Runner accounts cannot admit the head.
Cleanup and width changes require a reservation from the same account.
The account prefix also limits access to replay records.
Saved reservation and ledger records retain their existing shapes.
The service wraps saved grants as `RunnerAdmitted` only when it sends them.

The runner owns its child process tree; it creates no user-manager scope.
The front adopts orphaned descendants before it starts cargo.
The cargo child sets a parent death signal before exec.
SIGKILL of the front also kills that cargo process.
Cargo descendants do not inherit that signal and can survive a SIGKILL of the front.
`QueuePlace` tracks descendants and terminates surviving descendants before release.
The runner samples swap-backed use in its process tree.
The service also samples swap-backed use during each admission pass.
The service reads the runner's peak and wave files beside its sidecar.
It copies the maximum into its own peak files before finalization.
The service writes completed and failed peaks through the normal history path.
The runner creates its sidecar and progress counter in a temporary directory, below `--shared-folder` when that argument is given.
The directory mode is `0755`; the sidecar, counter, peak, and wave modes are `0644`.
The runner account owns these files; the service reads them without group write access.
The service completes release when sample deletion fails with `PermissionError`.
The front removes its temporary directory after release.
A front killed by SIGKILL leaves that directory for the existing sweep, or for the `systemd-tmpfiles` age rule of a `--shared-folder` folder.
The service reads the counter through the sidecar path in the reservation.
The child alone receives `CARGO_TERM_PROGRESS_WHEN=always` and `CARGO_TERM_PROGRESS_WIDTH=80`.
The shared progress reader and profile history apply the existing look-ahead rule.
A missing counter or profile retains the full need.

Acquisition uses named protocol timing without a local configuration read.
The deadline covers closed connections and connections without replies.
A valid reply renews the deadline.
Cleanup uses the separate timing from the grant.

`ci_job_start.job_start` walks up the parent processes of a CI cargo call to the `Runner.Worker` ancestor.
The runner starts one `Runner.Worker` process for each job, so its start in `/proc/<pid>/stat` is the job start.
`process_stat.name_and_fields` reads each process name and stat fields.
A parent cycle in `/proc` ends the walk without a job start.
A parent that started after the process below it has a reused pid, so the walk ends without a job start.
Each building call reads its job start once, in CLOCK_BOOTTIME seconds.
When `GITHUB_ACTIONS=true` and no `Runner.Worker` ancestor is readable, the call prints one `::warning::` line on stderr.

A CI step keeps the queue place of its job start.
GitHub counts its 6-hour limit for each job from the runner pickup, and the `Runner.Worker` start is that pickup.
The job counts, not the workflow run.
The front converts the job start once to the queue clock with `queue_job_start`.
It reads the queue clock and CLOCK_BOOTTIME at the same moment and subtracts the boot age of the job start from the queue clock.
`ServiceEstimateRequest.job_start` carries `JobStart(started_at)` or `NoJobStart`.
An older client sends no field, and the service reads it as `NoJobStart`.
For a request with a runner and `NoJobStart`, the service first uses the job start saved with the place of the same episode.
Without one, it reads the job start itself with `ci_job_start.read_queue_job_start` on the request pid and its start time.
The read needs a readable `Runner.Worker` ancestor, and a request pid with another start time gives no job start.
So a CI step that waited from an older front gets its job start when it reconnects after a service reload.
A later failed read keeps the saved job start.
The service copies a `JobStart` into the waiting row as `ci_job_start` and into the saved `WaiterPlace`.
`ServiceEstimateRequest.github_run` carries `GitHubRun(repository, run_id, attempt)` from `GITHUB_REPOSITORY`, `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`, or `GitHubRunNotRecorded`.
The service keeps it in the waiting row, the saved `WaiterPlace` and the running step.
A repeated request without it uses the saved one. The Mac reading keeps the same identity in `MacBuild.github_run`.
The service sets `order_since` to the earliest of the step arrival, the run place, and the job start.
So each step of one CI job ranks at the job start, ahead of steps that arrived after the job started.
The service uses this time within the run's group.
A step with `NoJobStart` keeps its arrival place.
`state.json` saves the job start with the waiter place, so the place survives a service restart.
The Builds page shows the job start only in the hover of the waiting row, under `Job start`.
The hover shows the time in the user zone and the age.
The page shows no time left to the 6-hour limit; that comes with a config key for the limit.

Registered process trees count through their reservations.
The CI slice reading subtracts their swap-backed use.
Unregistered CI use counts once in the cap and has no memory reservation.
A CI job that admission cannot cover uses the systemd `MemoryMax=34G` limit of 34 GiB.

NixOS activation remains natedev's work.
The socket uses group `build-admission` and mode `0660`.
The group includes natepiano and the hana runner accounts.
Runner sandboxes need `BindPaths=/run/build-admission` when `/run` is hidden.
`ADMISSION_SOCKET` is needed only for a nondefault socket path.
The package must contain the pinned source tree and a Python interpreter.
No client code is copied into `/etc/nixos`.
The service must read runner `/proc` records and runner temporary counter files.
`nix develop` sets `TMPDIR` to a private `0700` folder, so `TMPDIR` cannot name these files.
The front takes `--shared-folder <folder>` for them and leaves `TMPDIR` to the job.
The folder is `/run/hana-ci-admission/<runner>`, with mode `0755` and the runner's ownership.
It stays outside the socket's runtime folder.
The socket sets `RuntimeDirectoryPreserve=yes`, so a socket restart keeps the folder that running runners bind.
The wrapper runs the front with `python3 -I` and the script path, and exports no `PYTHONPATH`.
The fixed slice limits remain `MemoryMax=34G` and `MemorySwapMax=2G`.
The service authorization and protocol must be live before runner socket access starts.

## Test selection and fresh-build evidence

`scripts/build_queue/step_estimator.py` owns the test-history selection and freshness checks.
`verify_test_selection` returns `PackageTestSelection(package, filters)` only for the whole positive expression that verify emits.
It accepts a package with one `test()` predicate or a union of those predicates.
A bare package expression selects a full package run.
Every other expression gives `BroadTestSelection`.
Negation cannot supply an exact filter key.
`test_selection` parses package, scope, and canonical sorted filters together.
A package-less filtered run keeps broad filtered history.
Waiter estimates reuse a selection only when package and filters match.

`filtered_history_peak` uses the larger exact-filter and package-filtered anonymous p90.
It then tries indexed exact-filter peaks, indexed package peaks, and package check/build compile peaks.
Indexed peaks use `ANON_SHARE`.
If no package estimate applies, filtered nextest uses the highest of the workspace's check, build, and nextest estimates.
The fallback uses samples without a package selection or with a recorded `--workspace` argument.
For filtered nextest, a compile sample with a known `--workspace` argument supplies only workspace history.
For a compile sample without a stored package, the estimator uses the package from the indexed arguments.
If neither source names a package, the compile sample supplies only workspace history for filtered nextest.
The index matches the exact repository key across checkout names.
An index row without a key must match the legacy checkout name.
The repository fallback ranks each step separately and uses indexed peaks when that step has no anonymous peaks.
The workspace fallback uses `FILTERED_FLOOR` when its estimate is below 1 GiB or it has no estimate.
A full-suite estimate does not cap this compile estimate.

### Full-run need of a Hana test step

A filtered Hana test run can compile the full test build. Its own history does not show this when earlier runs compiled little.
`can_compile_hana_tests` in `admission_records.py` selects the `nextest`, `test` and `t` steps of the Hana repository that are not proved fresh.
It reads the repository name of the step through `is_hana`. The memory traces of Hana tests use the same function. No key selects the repository.
`expected_peak` then gives the larger of two needs: the own estimate and the estimate of a full nextest run.
A full nextest run compiles all tests, so its estimate is also the limit for `cargo test`, with or without a filter.
The full-run estimate uses the `nextest` rows with scope `full`, with or without a package. Without history, it is `program_first_peak_gib.cargo`.
It is a lower limit, not a cap: a larger own estimate stays.
A release run compares two release needs, and each need gets `release_headroom` at most one time.
A step proved fresh keeps its own estimate, also when it has no fresh history.
Other steps and other repositories do not change.

### History of a test step

The recorded package, filters, and scope take priority over values recovered from argv.

A test row in `anon_peaks.jsonl` stores the Cargo build profile of its command in `cargo_profile`.
The row has no such field when the command does not prove a profile.
`test_cargo_profile` reads the profile from the arguments before `--`.
For nextest, `--cargo-profile`, `--release`, and `-r` select it. The nextest `--profile` and `-P` do not.
For `cargo test`, `--profile`, `--release`, and `-r` select it.
A command without these flags, or with the `test` profile, has the profile `dev`.
A row without the field takes its profile from the indexed arguments. A row without that proof stays in the normal history.
A release test run reads only the rows of finished release runs. All other test runs read only the rows without the release profile.
A finished run has status 0 or 100. Status 100 means that nextest ran the tests and a test failed.
A release run with another status, or without a status, counts in no history: `in_test_history`.
This includes status 101 of `cargo test`, which can be a compile error.
This applies to exact-filter, package, full-scope, fresh, indexed, workspace, and test-phase history.
Without a finished release row, a release test run uses the normal need times `release_headroom`.
A finished release row of the workspace can raise that first need for a filtered nextest run, but it cannot lower it.
Release rows of other repositories do not supply or cap the need of a release run.
Compile rows do not change.

`is_fresh_test` reads the last completed nextest step for the same worktree, package, and scope.
That step must have the same `test_build_key` and either status 0 or a positive test count.
It must end less than 24 hours before the estimate.
Both Cargo output roots must still exist.
No matching deletion record or later sweep with unknown or positive freed bytes may invalidate them.
A read error, malformed JSONL tail, missing key, or unknown output roots rejects freshness.
`current_worktree_steps` uses an index prefix only after validating its file marks and then reads the JSONL tail.
The index cannot hide a newer step.

`fresh_test_peak` uses completed zero-compile measurements from the same package and scope.
It tries exact-filter anonymous and indexed history before package history.
It joins anonymous rows by call id and keeps the 1 GiB floor.
`NoFreshHistory` returns the estimate to its compile-history path.
Fresh waiters receive another estimate at each check.

`TreeInputs.keys` writes the build key and both output roots through `VERIFY_TEST_BUILD_INPUTS_FILE`.
The key excludes run-only filters and result-environment values.
It retains Cargo inputs and `NEXTEST_CARGO_PROFILE`.
`record.py` stores `test_build_key` only when source stays unchanged during nextest.
Rows without a key cannot prove a fresh build.
The broader `BUILDLOG_TREE` field cannot replace this key.

The gate and style lint own private folders through `build_folders.temporary_build_folder`.
The contexts remove these folders after success or an exception.
Style review keeps its input folder for the review worker and finish command.
Session TMPDIRs and unit session folders remain for later session commands.


## Synchronous verify helpers

`verify.sh` shares one Python process across synchronous helper calls.
See [Synchronous verify helpers](build-targets.md#synchronous-verify-helpers) for the protocol, process exceptions, recovery, and trace format.

### Move a waiting step

The service uses the same claim rules after a drag.

Use the three-line handle on the Builds page to move a wait to any place in the list.
A wait of a natedev caller can move, whichever host it waits for, the Mac included (List 836).
To use the keyboard, press Space on the handle, press an arrow key, then press Enter.
Press Escape to cancel.
The numbers show queue positions.
The policy still checks eligibility before each start.
Direct cloud waits have no move handle or queue number.

The admission service gives each wait an ID when it enters the queue.
The saved place binds the ID to the owner PID, process start time, original arrival time, and episode.
A refresh keeps the ID.
The service saves pins in `state.json` when a move completes.
A pin records the wait ID and an anchor.
The anchor identifies the row directly ahead or the head of the queue.
The service orders all saved waits by run group, first run arrival, step arrival, and PID.
It then places each pinned wait directly after its anchor.
A move gives the moved row a new anchor and keeps its former successor in place.
Absent and unnamed waits stay in the full order.
The page omits waits with no name source.
Placement, memory admission, and continuation claims use the eligible rows in this order.
The head-stall check uses the first waiter that can run on natedev.
When no step of ours runs, the head-stall notice reads `app-agents.slice` and says "natedev memory is held outside the build queue: <GiB> in agent sessions." (List 2671).
The check also finds a head that cannot start with zero build use: its need is above available plus build use, less the reserve and the agents' swap share.
Then no queue event ends the wait, and the notice gives the room with zero build use and the amount short (List 2856).
It also gives the agent sessions' memory and the 3 largest agent scopes, each by the program of its largest process and that pid.
The notice then tells the build-queue-alerts duty holder to act at once: read the live queue, find the holds and the largest memory users, and send a stop request to the owner of each (bob, List 2856).
The notice still goes once per stall.
The grant pass shows a newly granted row in Waiting without a move handle.
The first pass that counts its reservation shows the row in Running and includes the memory charge.
When run times tie, the earlier step arrival comes first. PID breaks a tie in step arrival.
A confirmed move or Undo changes queue order only.
A drag can return a waiting row's slot claim before the step starts.
A departing row loses its pin.
A row anchored to the departing row inherits its anchor or its predecessor in the full order.
A local reservation keeps its saved place until the service sees processes in its scope.
The first reading clears the saved place for a direct reservation without a scope file.
A placement retry before launch keeps its place.
Both hosts use the visible order for normal steps.
When placement preparation sees a remote start, it ends the startup hold and removes the local waiter.
The table includes remote-only waits in queue order.
The table identifies waits that a build hold blocks.
Speculative Mac copy rows show the newest-first rule.
A speculative Mac copy waits for placement outside the table while its parent holds local memory.
A refusal before launch keeps the pin. Closing the attempt removes the local waiter and drops its slot claim.

A move applies in each queue state (List 944). The service checks no order revision and no unit.
The service refuses a move only when the moved row left the queue: `That step left the queue.`
A drop beside a row that left goes after the nearest remaining row above that row.
The service finds that place in the line of the page's revision, from the last 32 lines it saved in memory.
For an older revision, the moved row keeps its place.
The replay ledger records the reply and the anchor from before the move.
Undo restores the step to that anchor in the full order.
The anchor is the head or the row that directly preceded the step.
If that row left the full order, the service refuses Undo.
Undo saves pins as a new move.
A conflict supplies the current order and its reason.
A move sends the drop target.
A drop above the first shown row uses the head anchor, ahead of unnamed and absent waits.
Other drops use their neighbor in the full order.
An Undo request identifies the move to restore. The service reads the saved anchor from the replay ledger.
The page shows and sends a move of a wait or a kept place at once.
Each move on this page has its own fading message with the old and new places.
The message offers **Undo** for the console Undo time. Zero seconds hides the message.
**Undo** shows the row at its old place at once.
The page sends the Undo request only after the service confirms the move.
If the service refuses Undo, the page removes the preview and shows “Undo not available”.
If the move fails, the page closes its message and cancels any pending Undo for that move.
It sends moves to the service in the order the person made them.
A drag can start while an earlier move is still sending.
The move answer carries `answered_at`, the time the page server got the answer.
The page applies each sent move to every new reading until a reading has `read_at` after its `answered_at`.
A reading without the moved row ends that move. A refusal or a failed send ends it and shows the reason.
The confirmation uses the table numbers, including the places of waits without handles.

### Scheduled runs

The Builds page shows one timeline row for each natedev user timer except `producer-batch-*` and `director-group-*`.
It shows the last 24 hours by default. The second window shows the last seven days.
Each green mark shows a passed invocation. Each red mark shows a failed invocation.
The report combines overlapping marks at the display resolution and keeps exact run counts.
Each row counts all invocations of the timer's service, including those from other triggers.
An active invocation shows as running in the timer row and the open log panel.
For `Type=oneshot`, the successful start job records completion. Other service types need a deactivation or failure record.
The tooltip shows the job description, the systemd schedule, and the next run in the user’s time zone.
The schedule also describes active path units that can start the same service.
`scheduled_run_texts.py` holds the names and descriptions for the timers that the page shows.
If a timer has no description, the page names that timer and shows the other jobs.

The existing report refresh publishes the timeline in `report.json`.
It uses three systemctl calls for timer inventory, timer and service properties, and active path units.
The feed streams invocation boundaries from the journal and keeps seven days of results.
It reads seven days of journal records for each new service. It reads retained services from 60 seconds before the previous refresh time, but not from before the seven days.
A record can become visible after a refresh that is later than its time. The 60 seconds include such a record. A second read of a record changes nothing.
It reads seven days again for all services when a retained service changes to or from `Type=oneshot`, or when the previous refresh time is later than now or older than seven days.

The feed saves this history in `.review-link-timer-history.json` in its output folder. A restart then reads only the journal records from 60 seconds before the saved time.

- The feed writes the file after a refresh that read seven days for a service, and when it exits for new code. It does not write the file at the exit while a refresh is pending.
- The file has mode 0600. The page server refuses each name that starts with `.review-link-`.
- The first refresh after a start reads the file and then the journal records from 60 seconds before the saved time. An older file only makes this read longer.
- The feed uses no part of a file that is damaged, has another version, has another history length or has a bad value. It then reads seven days for all services.
- A failed write prints one line. `memory_feed.py --once` does not read or write the file.

The read for retained services opens only the user's journal files that can hold a newer entry.
`scripts/lib/journal_files.py` finds these files. The steve token read uses the same rules for the files of all owners. The rules are:

- An open file always counts, because journald can move the file times after it writes an entry.
- An archived file or a `*.journal~` file counts when its inode change time is not older than the read start, less 60 seconds. A rotation renames the file after its last entry, and the rename sets this time.
- journalctl finds the files itself when no file is found, a named file fails, or a rotation occurs during the read.

`report_refresh_seconds` sets the refresh interval and the timeout for each systemctl and journalctl call.
Its default is 300 seconds. A timed-out refresh shows an error in the card.
If the next refresh is due, it starts when the feed receives the previous result.
The background task updates the marks for both time windows. The live memory refresh does not wait for it.
Run times and the time to fix show no seconds from one minute up: 30s, 16m, 1h 10m, 2d 3h (List 882).
The AWS costs card uses the same form.

A row selection requests the two newest excerpts from `/console/builds/scheduled-runs`.
The route accepts same-origin GET requests on the Tailscale address.
It rejects unknown timers and cursors outside the report's seven-day window.
Each Load 10 more click requests up to ten older excerpts.
When the timeline refreshes, the browser requests only the newest log for the selected timer.
The browser keeps older excerpts it has already loaded.
The log reader reads service output for each selected invocation.
For a nightly invocation, the reader shows the test failure and result lines when available.
It joins a failed nightly invocation to the main red result that finished during it.
The reader gets the fixed time from a List item that records the exact nightly result ID.
Time to fix starts at the failed invocation’s end. Missing assignment or closure data shows as `not recorded`.

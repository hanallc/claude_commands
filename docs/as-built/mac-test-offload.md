# Mac step offload

## What it is

`verify.sh test` tries the Mac first. A Mac pass or failure ends the call. The call waits when every eligible target is held or full. The Mac permits one claim per repository. A Mac hold admits its holder's claims and the claims of runs that already started. It blocks new claims of other work. It disables hana's Mac CI and reports skipped runs when the hold ends. The queue can use the Mac even if CI stays off after release. The Mac releases an inactive claim after 15 minutes and tells its holder. After an offloaded run, the Mac trims the mirror target to its budget. `/build:page` prints the shared build page link. The `buildlog` CLI retains coordination state, hold intervals, and Mac step records.

Converted verify steps execute only at the destination assigned by the queue.
The queue preserves configured target order.
`step_routing_rule` supplies fixed pins, platform constraints, tree-write rules, local artifact rules, and final-step rules.
Tree-writing steps remain local.
Unpinned build and final steps retain their local rules.
A pinned final keeps its clean-tree check and saves no local pass.
A remote build prints its target and binary path.
`linux_only.<repo>` keeps tests, builds, examples and finals off the Mac.
`check`, `lint` and `doc` steps ignore it for every selection: the default and a producer's Mac pin.
These steps only compile, and only the Mac compiles macOS code, such as the macOS files of `hana_video`.
`eligibility.COMPILE_ONLY_STEP_KINDS` and `eligibility.linux_only_applies` hold this rule.
A step with a named package checks only that package against `linux_only.<repo>`.
A package that depends on a `linux_only` package still runs on the Mac.
A step with no package refuses Mac offload when any workspace member is `linux_only`.

`fixed_placement_constraints` retains every configured candidate that a fixed rule permits.
Disk, busy, spending, reachability, and hold results remain refreshed evidence.
A saved disk exclusion cannot remove a candidate permanently.
The same episode can receive a Mac assignment after disk evidence recovers.
The live step record keeps diagnostic disk evidence.
Standalone fixed local callers retain their existing local admission path.

The queue checks waiters in order for each remote place.
For Mac places only, a lower step's newer free reading clears a higher step's busy result for the same destination.
The higher step can take the place in that pass.
The queue keeps each step's other eligibility results.
A step that needs evidence can hold the place for one waiting pass interval plus the probe time limit.
A waiting Mac route or Mac pin also holds the Mac place for one probe after a blocked, backoff or unreachable result.
A step with the `macos` fact holds the Mac place in the same way while the Mac must answer after a lost run.
For a blocked, backoff or unreachable result, such a step keeps its refusal and holds no place.
A blocked reading that is older than the end of the block gives no refusal: the queue asks for a new reading.
On the Mac, the oldest waiter decides: its probe answer ends the hold, and a younger waiter cannot start a new hold.
A free probe that finishes during the pass gives the older step the place in that pass.
The remote claim checks the place again before the step starts.

## Mac Linux gate type checks

A gate that runs in the Mac Linux guest uses the fixed repository checkout for type checks and tests.
The guest puts the type-check environment in the checkout's gate tool folder.
For a run with type checks, natedev puts its own basedpyright version in the request (`type_checker`, from `gate.type_checker_requirement`).
The guest image has no basedpyright.
Before the gate starts, `gate.install_type_checker` installs that version with `uv` and writes a launcher for the guest's `node`.
The launcher gives `node` the `type_checker_heap_mib` heap limit from `gate.conf`.
A set `GATE_BASEDPYRIGHT` names the tool, and then the guest installs nothing.
If `uv` is missing, the request has no version, or the install fails, the guest stops the run before a test starts.
The guest returns the type-check result with the test results.
The guest runner writes the `mac-linux run start` line to standard error before the gate starts its suites.
The caller reads guest standard error while the run is active and keeps all its bytes for the result.
The start line for the current guest attempt triggers one execution report for its queue assignment.
The caller limits the configuration wait to the SSH connection timeout.
The report uses the queue query timeout from the time the caller reads the start line.
The caller waits for the report only until its deadline.
After a stream failure, the caller stops SSH before it collects the report.
A report failure or timeout prints one warning and leaves the guest run active.
If the placement caller supplies `BUILDLOG_PLACEMENT_SIDECAR`, it names the placement request's progress sidecar.
The caller removes the sidecar variable from the guest SSH environment.
The guest sends runner records on the reply descriptor.
The route publishes each change to the module count.
The count excludes type checks.
Older guest gate code can return its result without sending progress records.
If a guest attempt fails without a confirmed start, the gate exits with status 79 and reports the exact assignment.
If the gate consumed permission and sent no arm command, it saves proof that the guest did not start.
If the permission reply is lost, the gate checks for saved consumption with the exact launch claim.
The queue checks that the holder ended and that the attempt has no recorded start.
For a placed gate, `copies.py run` keeps the copy lease and submits the original placement request again.
The queue keeps the original rank and assigns the next available candidate other than the guest.
The queue saves the retry decision and restores it after a restart.
The old guest attempt holds its slot until the queue reads exact end proof and checks that no start remains pending.
If the claim failure is missing or invalid, `copies.py run` reports `Gate placement blocked` and returns status 79.
If a confirmed guest start has no result, the gate exits with status 80 and requests settlement.
If the gate loses the permission reply and cannot confirm consumption, it exits with status 80.
After consumption, a failure to release the launch holder or save the refusal also returns status 80.
A Mac Linux gate with status 80 requests settlement without retrying.
The queue keeps the guest slot until settlement and ends the attempt without a retry.
A stream failure reports its status and up to 1200 characters from standard error.
A stream timeout reports the diagnostics it received before the deadline.
A reply that the route cannot read also names its first 200 characters.
The caller must submit a new run to retry a gate that failed after a test started.

The probe, arm, gate stream, and cleanup retry an inner SSH connect reset or refusal.
The Mac gives the inner SSH client a private log and deletes it when the shell exits.
When SSH exits 255 and the log contains only the connect error, the shell reports the error with a reserved status.
The route checks the reserved status, the Mac marker, and empty standard output before it retries.
The gate stream also retries status 0 with the exact connect diagnostic and no reply data.
The `ssh.connect_attempts` key in `config/mac_linux.conf` sets the attempt limit.
It ships with a value of 3.
The probe, arm, and gate stream apply the limit within the unreachable wait.
They wait one second between attempts.
The arm covers the gate stream's connect window and allows time for the arm reply and guest lock setup.
The gate stream sends the remaining connect time to the Mac after the outer SSH hop starts the Mac shell.
The Mac applies that time to the inner SSH hop. The sender declines the inner hop when less than one second remains.
The local stream enforces the deadline until the guest accepts the command.
The guest acceptance line starts the transfer timeout and the bundle upload.
If the deadline expires before acceptance, the queue uses the retry rule for an unconfirmed start.
Cleanup continues until it gets end proof or the proof deadline expires.
Cleanup applies the same attempt limit to each group.
It waits one second between attempts in a group.
It uses the normal proof interval before the next group.
An interrupt preserves the proof deadline and the count of attempts in the current group.
The hand-made command stream combines output and diagnostics and uses one stream attempt.

## Mac queue runs

`mac_queue_run.py` checks the Mac block for each kind (`shot`, `install`, `probe` and `run`) before placement, before remote preparation, and before the remote command.
Each kind uses the holding unit's session for the block check, so workers of that unit can start a run during its block.
A `run` also uses that session for the placement request; a `shot`, `install` or `probe` uses its own session (`CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`).
A run that waits for another session's block prints `waiting for mac: the Mac is blocked` one time.
It checks each `waiting_pass_seconds` with shell builtins only, and reads the block again when the block record changes or the block expires.
A run whose block record cannot be read waits, and prints one line with the record path.
A call keeps one queue episode from its start to its end.
The run returns any granted place with `claim-failed` before it waits for the block to clear, so its request stays in the queue.
This failed claim also ends a producer's machine permission that is past its end time.
While the queue answers busy, the run prints each changed answer one time.
It asks again when its episode line changes, or after half of `estimate_refresh_seconds`.
The wait can lift an expired block through the Mac block expiry procedure.
The watcher retries a failed CI restore without blocking queue work.
`--no-wait` reports the block or the unreadable record and exits with status 78.
`mac_run.sh` exits with status 9 for a foreign block or unreadable coordination state.
It also exits with status 9 when the queue reports that the Mac is busy or blocked.
It retries other placement waits, including waits for host evidence, queue position, or memory.
It prints the claim refusal or queue diagnostic and returns any placement before exit.
Other queue runs retry a busy reply unless they use `--no-wait`.

Doc uses a snapshot of the staged tree.
After success, verify writes a doc pass record if the staged tree still matches the snapshot.
The Mac runner uses the original repository identity and copies the snapshot from `--source-root`.
A `source_changed` decline of a doc step refreshes and asks again, like every other step.
A doc step whose staged tree changed stops with exit 77 before its copy.
Default routing excludes the Mac for `doc` from the `.claude` repository through `offload_exclude..claude=doc`.
An explicit Mac pin permits doc for that repository.

Lint judgments, check, and doc use the same availability checks and target reservations as tests.
A free eligible target permits immediate routing, including during a natedev Cargo token wait.
An idle alert marker does not control admission.
Blocks, live repository claims, and retry delays still apply.
Tree repair steps remain local.

Lint during a hold keeps local `cargo fmt` and `taplo fmt`. It then runs `mend-check` (`mend --fail-on-warn`) and clippy judgment (`--workspace --all-targets --all-features -- -D warnings`) on the Mac. A lint can use this sequence when its first `mend --fix` waits for memory and a Mac becomes free. A clean judgment ends the call without local repairs. A busy Mac keeps the lint on natedev. When the Mac or the queue refuses a held judgment, `verify.sh` prints the reason in one line, and the usual lint then waits for natedev. Local formatting uses the protected `local_noncompiling` record state, including when a hold starts during formatting.

A `mend-check` finding starts the Mac fix pass in the same Mac run. The `mend-fix` verb runs `mend --fix --fail-on-warn` on the Mac copy. Clippy then checks the fixed copy with `--all-targets --all-features`. On success, `return_fix` compares the mirror and worktree files under the run's claim. It skips the mirror mark, `/.git`, `/target` and files that Git ignores. `fix_return.py` reads the reservation board and excludes withheld paths. It reads the content digest of each remaining destination or notes its absence. It then checks the worktree key against the key sent to the Mac, even if no destination remains. Under `mac-fix.lock`, it refuses a new write if the worktree Git folder already contains `mac-fix.json`. It saves the digests in that file and writes temporary siblings under a `staging` record. It checks the remaining destinations again after staging. If any destination changed, it removes the siblings and the staging record without changing the worktree files. It then saves and syncs a `commit` record before it renames or removes files. It deletes the record after completion. If the write stops after a change, the report gives the count, total, paths and cause. It marks removals with `(removed)`. Only the local report says the next `verify.sh` run completes the write.

At startup and before local repair after a failed Mac return, `verify.sh` checks for a pending record. Lint does this check after it records its start commit. In a list that starts at a commit and has lint, each other command leaves the record for lint. A request for admission also leaves it. `verify.sh` removes temporary siblings for a `staging` record. For a `commit` record, it completes pending renames and removals only when the original digest or absence still matches. It keeps newer files and lists them in the report. It also keeps files without a recorded digest without reading their contents. It removes the temporary siblings of these files only after all renames and removals finish. The counts include earlier completed operations and exclude files it kept. If recovery fails, `verify.sh` exits with status 2 before local repair. After a successful return, natedev runs `cargo fmt` and sets the verdict key for the fixed tree. If there was no change in a tracked file at the start, a fix to a tracked file fails lint, and lint saves no result. The result file adds `fix=applied|none|withheld|refused|failed|not_run`. A fixed path that the worktree's reservations do not hold is not written, so its findings stay in the worktree. `withheld` names each such path with its holder and its fix diff, and the lint fails. The local fix pass on a private copy (`return-copy`) applies the same rule. After recovery, natedev can retry `mend --fix` for a failed pass, a refused or failed return, or a decline other than busy or blocked. Other writing steps always run on natedev, and their leave hooks remain disabled while the commands run. A Linux-only lint error can appear later at the gate. A local step stopped for a new hold is routed again after the stop, rather than counted as a completed failure.

## Mac Linux guest folders

The Mac Linux route uses `mac_run.held` to claim a repository on the Mac.
A Mac block or an active claim for the repository can refuse the claim.
The route returns `GuestNotStarted` with the refusal reason before any upload or retry backoff.
The route releases the claim when the guest proves the run ended.
The route shares one outage deadline across the stream and end checks.
`unreachable_wait_seconds` (600 s in `config/build_targets.conf`) sets the outage budget from the first missed answer.
A valid guest verdict supplies the result even when the stream byte count is unavailable.
An expired outage with no verdict can produce `GuestOutage`.
On an outage, the route stages the exact fence, syncs the guest journal, publishes the fence, and then reports `GuestOutage`.
If the journal write fails on that path, the staged fence keeps the claim.
On the ordinary `GuestEndSaveFailed` path, the route keeps the claim and stages no fence.
A claim writer can retire that claim after the owner exits and the journal has durable proof for the exact attempt and claim.
The guest run lock still refuses another guest run until the first run ends.
The default root is `~/.local/state/build-targets`. The `BUILD_TARGETS_STATE_DIR` setting can supply a different root.
The admission service creates each missing directory at startup and on reload.
It syncs each directory entry from the state root up to the home directory, or to the filesystem root for paths outside home.
The service logs the result before it accepts placement requests.
If setup fails, the service retries on the next guest placement request.
Until setup succeeds, the service refuses guest placement and launch permission. Other targets remain available.
The gate refuses the launch before it consumes permission if the state root is missing or is a file.
Run `./scripts/lib/py scripts/build_targets/build_targets.py setup-mac-linux` on natedev to perform the same setup manually.
The route records the guest address, machine ID, checkout path, and gate process identity before it requests permission.
The checkout probe accepts one identity line with an LF or CRLF ending.
A malformed reply with exit code zero gets one immediate retry.
For rejected replies, the probe reports the natedev checkout, each exit code, and bounded representations of stdout and stderr.
The arm checks the saved guest identity before it writes any guest records.
It appends records to `mac-linux/end-proofs.jsonl` under the build-targets state directory.
It records `proven` when cleanup confirms the end of a run.
It records `not started` if the gate consumed permission and sent no arm request.
It records `unproven` and saves the armed guest identity when the proof wait expires.
The route sends a completion report when it receives a start marker and a valid result.
When the stream loses the result, end proof leaves the result unknown.
For a proven no-run, it sends a refusal for the consumed claim and releases the holder in the journal.
If the consume or arm reply is lost, the route releases the holder in the journal.
The gate exits 80 if the guest can have run and the gate lacks a result.
The gate also exits 80 if the journal cannot record the holder's release.
The placement loop requests settlement for the exact attempt.
The loop retries an exit 80 in the same episode only if the gate records a refusal for that attempt.
The checkpoint stops when the placement loop returns exit 80.
The queue can acknowledge the end report while it waits to read the proof.
Each record contains the queue attempt key, the result, the detail, and the wall time.
Each record includes the Mac claim ID.
The writer locks the file during the append. It syncs the journal file, the journal directory, and the state root.
A failed report send leaves the proof available on disk.
`mac_linux.settlement()` reads the file without a lock and skips damaged rows.
The reader uses `execution_identity.attempt_key()` with the episode and the attempt as 32 lowercase hexadecimal digits.
A matching `proven` or `not started` row settles the attempt after the holder exits or gives up the attempt.
The queue can call `reconcile_unproven()` while it holds the slot.
If a launch remains unproven, recovery waits for the gate process to exit or give up the attempt.
The adapter reads the journal again before it submits the service.
When the route saved an armed guest identity, the service uses it to confirm the run ended.
For a launch with an unknown arm result, the service requires the saved guest identity.
A guest with a held run lock leaves the attempt pending.
For a known launch, the guest checks both arm names and records refusal under the run lock.
The refusal prevents later arms and runs for that queue attempt.
The service records `proven` if the guest found an arm and `not started` if it found none.
An unrecorded legacy attempt settles after the launch holder and the submitting owner both exit.
The queue uses this rule even if it received a start report.
The recovery path records at most one warning per attempt under `mac-linux/end-proof-warnings`.

natedev holds the SSH input open for the whole run.
When the natedev process ends by any signal, the guest sees its input end and kills the run group, which frees the run lock.

The Mac Linux route records the HEAD commit of the natedev runner's Git tree.
It checks the index and worktree under `scripts/` against that commit.
It refuses the run for changes, untracked files, or entries with the assume-unchanged or skip-worktree flag.
The full and delta bundles include the runner commit.
The bootstrap tar carries `request.json` with the runner commit.
The guest extracts the runner's scripts and default configuration from that commit.
Both guest entry points use the extracted Python shim and scripts.
The guest main still resets to the candidate's `origin/main`.
The gate runs the selected modules in the fixed checkout for the repository.
The guest removes the bootstrap folder when the shell exits.
After a forced stop, cleanup removes the folder under the run lock before it reports the end of the run.
The reply descriptor is a copy of the stream standard output.
The runner starts the sandbox, and `dbus-run-session` if the guest has it, for the gate run with standard output on standard error.
The reply descriptor carries progress, report lines, and the JSON result.
It makes a tool folder for each run under the checkout's `target` directory.
Bubblewrap binds the tool folder's `tmp` directory to `/tmp` and mounts a private tmpfs at `/dev/shm`.
The guest gate puts suite folders in `<guest gate root>/test-runs/<repo>/mac-linux`.
When the guest gate root is `/dev/shm`, the suite sees the private tmpfs at the root.
The runner passes the identity of the host gate root, and the suite uses it for publication locks under that root.
The record of a tmpfs publication root names the boot. After a guest restart, the next hold records the new root.
The guest reads its account build root before it changes `HOME` for the tests.
It resolves the build root from the guest account's home.
Each module runner uses the guest account's home, gate root and removal root for its own folders.
Test code and the gates that a test starts run without them and use their own fixture state.
The guest removes the tool folder when the suite returns.
A forced stop can leave the tool folder in the fixed checkout.
On a later allocation, the shared build folder allocator removes the folder if its lease owner has ended and the locks permit removal.
The suite uses a private PID namespace and mounts its own `/proc`.
At the guest deadline, the namespace ends all suite processes, including processes that change groups.
If `bwrap` is missing, the route declines before it sends the source.

## How it works

### State, lock and block — `scripts/mac_test/mac_test.py`

- An `argparse` CLI (`claim`, `release`, `free-now`, `block`, `unblock`, `status`, `watch`, `watch-claim`, `off-on-purpose`) over a state directory, `MAC_TEST_STATE_DIR` (default `~/.local/state/mac-test/`). Installed scripts refuse to run with `MAC_TEST_STATE_DIR` set; tests set it for a checkout's scripts. Records are written to a temp name, then `os.replace`. `state_paths()` names the files; `read_block(path) -> NoMacBlock | PendingMacBlock | ActiveMacBlock` decodes `block.json` and raises `ValueError` on a file it cannot decode. Both are importable with no side effects.
- Both watchers forward a state root only when the caller sets its override.
  Guest recovery and assigned GPU services use the same rule.
  `target_config` supplies the absolute root. The launchers pass it through `systemd-run --setenv`.
- Four locks: `state.lock` covers `claim`, `release` and each claim watcher read and write, and never waits on `gh`, ssh or a message; `control.lock` covers `block`, `unblock`, `status` and each block watcher pass; `watch.lock` keeps one block watcher (a `systemd-run --user --collect` unit named `mac-test-watch-<pid>`) at a time; `claim_watch.lock` keeps one claim watcher (`mac-test-claim-watch-<pid>`) at a time.
- **Claim files and scopes.** `claims/<repo>.json` holds one repository's claim; `run.json` holds a claim whose worktree is in no repository. `claim_scope(worktree)` names the repository through `offload.repository_identity` (`sweep.repo_name`, the folder holding the shared repository directory), else `WHOLE_MAC`: `ClaimScope = RepositoryScope(name) | WholeMacScope`, and `claim_path(paths, scope)` maps it to its file. `scopes_overlap` is true when either side is the whole Mac or both name the same repository. `read_claims(paths) -> tuple[HeldClaim(scope, path, record), ...]` reads every file, oldest `since` first; a `claims/<repo>.json` scope comes from its file name, a `run.json` scope from its worktree, so a machine-wide `run.json` from an older install covers the repository its worktree is in, or every repository when that worktree is in none. A file it cannot read raises `ClaimStateUnreadable(path)`, a `StateReadError`. `live_claims` removes each claim whose owner ended and returns the rest. A cleanup releases a claim only through `claim_state.cleanup_scope_matches`: a `run.json` claim with a relative worktree and no `repo_name` keeps its whole-Mac scope for admission but matches no cleanup. When the owner of such a kept claim ends, the claim watcher of a macOS target releases it after `claim_idle_minutes` with no run on the Mac (`test_idle_release_frees_a_kept_legacy_claim_with_a_relative_worktree`). On another target, a person releases it with `mac_test.py release --pid <pid> --claim-id <id> --episode <episode> --attempt <attempt>`, with the values from `run.json`.
Each claim records `claim_id`, `episode`, `attempt`, `submitting_session`, `pid`, `proc_start`, job details, worktree, and queue time.
A mac-linux guest claim id starts with `MAC_LINUX_CLAIM_ID_PREFIX` (`mac-linux-`). `mac_test.claim_kind` reads the kind from this prefix, and the record has no other kind marker.
A native Mac claim and a Mac Linux claim can use separate files for the same repository.
An old claim with unknown scope still holds both lanes until it settles.
A remote-bound claim also records `remote_host` and its applicable host generation.
A process-bound claim ends when its checked owner ends.
A remote-bound claim remains held until provider cleanup confirms departure.
Adoption preserves exact claim identity under the target lock.
It can transfer the holder from verify to its offload child.
A cleanup takeover updates the current holder and session but preserves original job evidence.
It grants no new execution permission.
Release compares the exact claim identity.
A PID alone cannot release another attempt.
Lost claim retirement also checks the saved owner's start time and the mirror fence identity.
A claim writer can finish a saved retirement under `state.lock` after the saved owner exits.
The native Mac fence keeps the mirror protected after retirement.
The watcher clears it after it confirms the exact run ended on the saved Mac.
While it stays, the watcher prints `Lost Mac claim stays:` with the reason, once for each change of the reason.
It also saves the unit and the reason in plain words in `lost-claim-reasons.json`.
While the lost claim holds the Mac, a waiting run shows `Mac held by a lost run of <unit> since <HH:MM>: <reason>` in place of the busy text.
A run without a unit shows its step. A live claim keeps the busy text.

- `free-now --settings FILE [--repo-root DIR]` reads local records without a lock or remote command.
  It answers `off`, `backoff`, `blocked`, `state`, `busy`, `bad` or `free`, in that order.
  It exits 0 only for `free`.
  A live claim blocks only its repository.
  A kept claim whose holder ended can answer `free` for cleanup.
  At placement, the queue also checks the submitting owner and the Mac process reading.
  The next eligible step takes the claim with its original fence and checks for leftovers before it can launch.
  A live mirror refusal time also answers `busy` for that repository.
  A failed target probe blocks every repository.
  A version decline blocks only its repository.
  `verify.sh` passes its repository root with `--repo-root`.
Only nate can order a clear of running work on the Mac or its guest.
Give `--words '<quote>' --tab '<tab>' --time HH:MM` with each clear. Use the zone of `--zone`.

The holder, a producer, or nate at a user terminal can end the block.
`--holder` selects the block. The command checks the caller's staff ID separately.
A worker has its own staff ID.
A producer can release a hold in its own production without an answer.
For another production, ask the holder's producer first.
Give the answer with `--words '<answer>'`.
Ask the holder directly if the holder is a producer.
The command also requires an answer when it cannot find the producer.
The command cannot prove that the words are real.
When someone else ends the hold, the command tells the holder and its producer. It skips the caller.

- `block --holder KEY --for TEXT --hours N [--showrunner NAME]` stores the holder key and the native session from `owning_session.owning_session()`.
  The build hold command supplies the fixed staff ID.
  A block admits its session and runs that already started on the Mac or its Linux guest.
  Give a positive duration of at most 2 hours, including the time for started runs to finish.
  Repeat the command before expiry to renew without a gap.
  A renewal keeps `since` and the kept runs and sets a new end from the renewal time.
  The watcher warns the holder `block_warn_minutes` before expiry.
  `unblock --holder KEY` matches the stored key. Status shows the current staff name when available.
- **CI switch.** The block disables `ci_variable` with `gh`.
  The record stores `off_by_this_block`, `off_before`, `not_configured`, `still_on` or `off_unconfirmed`.
  Unblock and expiry restore only `off_by_this_block` and `off_unconfirmed`.
  The report groups skipped runs by branch and gives the `gh workflow run` command for each.
  It uses a paged REST list and one GraphQL request for the newest 200 runs.
  Missing or partial job data causes a report error.
  A failed restore writes `block-lift-failure.json` before the block ends.
  The Mac accepts queue work while Hana CI stays off. Status shows the error and suggests `github-warmup`.
  The watcher retries every 60 minutes and notifies the holder and the named showrunner after each failure.
  On success it removes the record and sends one recovery message.
  A new block takes responsibility for the switch until that block ends.
- **Pending until idle.** The block waits for each kept run, including the time between steps.
  It also waits for live claims from other sessions and for CI.
  A queued or active run of `ci_workflow` can use the Mac until `ci_job` has status `completed`.
  The block records `ci_job` in `waiting_on` while a CI run may still use the Mac.
  Only on nate’s order, use `/build:hold clear mac` to stop Mac steps that the queue started.
  Only on nate’s order, use `/build:hold clear mac-linux` to stop guest gates that the queue started.
  Neither command stops a direct claim without a queue assignment.
- **The message.** The block sends one free message with key `mac-free-<since>`. A staff holder receives it through the fixed staff ID. A holder outside staff uses the recorded session socket or given key. The message states which work ended and that the block remains active. A send.py exit status of 0 or 1 counts as delivery.
- Every `gh` call is bounded by `gh_timeout_s`; the send and the session lookup by 30 s (`MAC_TEST_MESSAGE_TIMEOUT_S`). An empty `ci_repo` turns every `gh` call off.
- `/build:mac` accepts `block <why> hours N`, `unblock`, `status`, and `audit`.
  `/build:status [--probe]` reads coordination state and, on natedev, the live build queue, and checks reach only when requested.
  `mac_test.py status` calls `full_settle`, which can lift expiry, restore CI, and send pending messages.

### The claim watcher (`mac_test.py watch-claim`)

`claim` exit 0 and takeover exit 13 call `start_claim_watcher`.
It starts the `systemd-run --user --collect` unit `mac-test-claim-watch-<pid>` if no watcher holds the lock.
If the start fails, it prints `warning: the Mac claim watcher could not be started`.
The watcher uses `claim_watch.lock` and runs `claim_watch_pass` every `claim_poll_seconds` (60).
It releases the lock when no live claim remains.

- The watcher reads the claims under `state.lock` and releases the lock before SSH.
  It checks activity once per host, using the recorded `remote_host` or the configured host for a process-bound claim.
  It updates or releases only the exact claim it read.
- The startup probe saves the mirror root, the Mac's `IOPlatformUUID`, and the boot session UUID with the exact claim.
  The holder records the fixed checkout separately.
- For early release, the watcher confirms that the owner ended and takes the lease for the saved mirror root.
  The remote check reads the Mac identity before it opens the fence.
  The watcher requires that identity to match the saved identity.
  The release path opens the exact start fence and takes its lock without waiting.
  Under that lock, the read-only check counts processes by mirror command, working directory, and descriptor 8 on the fence.
  When the count is zero, the release path removes the fence and releases the claim.
  Work in another repository does not delay this release.
  The SSH call, the read-only check, and the held-fence diagnostic use `leftover_timeout_s`.
- A verified new boot of the same Mac permits release of the exact kept claim before the idle deadline.
  The watcher checks the boot again before it scans the saved mirror for live work.
  It requires that scan even if the saved folder has no keep file.
  Cleanup keeps any saved verdict. The boot probe leaves the queue backoff in place.
  A held fence, live work in the mirror, or unconfirmed cleanup keeps the claim.
  The original boot and unavailable boot evidence use the existing release rules.
- A claim without a saved root or identity uses the Mac idle rule.
  An identity mismatch also uses the idle rule.
  A complete zero count with a missing fence releases the claim at once, also while other runs use the Mac.
  The owner ended and a start without its fence exits, so no build of the claim can come.
  The rule is the same for each Mac.
  A held fence, a nonzero count, or a failed or partial check keeps the claim.
- `MacActive` clears `idle_since`. The first `MacIdle` records `idle_since`.
  The idle rule permits release after `claim_idle_minutes` (15) minutes with no Mac activity.
  A failed activity check keeps the claim.
- On release, the watcher prints the reason and tells the holder session if the claim names one.
  It uses the message key `mac-claim-idle-<pid>-<since>`.
  The notification includes a claim command with the saved worktree and, for a remote claim, the saved host.
  The release path starts the block watcher when a block exists.
- `mac_activity_script()` runs over SSH with `BatchMode=yes`, `ConnectTimeout=connect_timeout_s`, and a 10 s limit.
  It reports `active=<n>`, `work=<n>`, and `rc=0`.
  It counts mirror processes, `cargo`, `rustc`, `cargo-nextest`, and executables with `/target/` in the path.
  The watcher sends no signals to those processes.

### The idle Mac watch — `scripts/buildlog/mac_idle.py`

The existing `buildlog-sample.timer` runs the idle check on natedev.
Its default interval is 60 seconds.
The check writes `~/.local/state/mac-idle/alert.json` on each pass.
The hub `scripts/buildlog/mac_idle_alert.py` owns the path, record validation, and alert text.
The views read the saved file and local configuration.
Before a view shows a `MAC BLOCKED`, `MAC IDLE` or `MAC UNREACHABLE` line, it reads the live Mac state with `mac_idle.mac_work` (`mac_idle.view_alert_line`).
That read uses the local block, claim, `unreachable_until` and `failed_probe` files.
It uses `/proc` to check the claim holder's process.
It does not look for a CI job on the Mac, so a saved `free` line can show for one sample beside a CI job that just started.
It compares the cause, not the holder, so a block or idle claim that replaces another one of the same cause shows the old holder until the next sample.
The view shows the saved line only when the live state and cause agree with the saved reading.
A saved line that disagrees is stale, and the view shows no Mac condition until the next sample.
The watch message formats the reading that the watch just wrote, so it does not read the live state again.
The views make no SSH or recipient lookup calls.

The check counts live steps that can use a Mac.
It accepts `AnyTarget` records with Mac targets.
The step must have state `waiting_hold` or `waiting_mac`.
The check validates the owner PID and process start time.
It reads admission waiters and excludes permanent local declines.
Saved disk evidence remains diagnostic.
The queue refreshes disk eligibility without changing the submitted candidate set.
It displays `Mac disk exclusion` and names sufficient Mac disk space as the clearing condition.
Other `natedev_only` reasons do not count.

The `[mac_idle]` section of `config/mac_test.conf` supplies these defaults:

| Key | Default | Purpose |
|---|---:|---|
| `alert_seconds` | 180 | Delay before the view alert and showrunner message |
| `stale_seconds` | 300 | Maximum age of a saved reading |
| `repeat_minutes` | 1440 | Minimum repeat window for an outage |
| `send_timeout_s` | 180 | Timeout for a phone send |

The shared configuration reader supplies these values at use.
The idle watch reads the `[mac_idle]` section directly.
`mac_test.read_config` validates idle settings only for macOS targets.
Linux target configuration reads omit that validation.
`CONF_DIR` selects the configuration folder.
`MAC_TEST_CONFIG` can select the idle watch's configuration file.
Missing or invalid override values use the shipped configuration.
A typed configuration error names a key that has no usable value.
Views show that error as `MAC IDLE WATCH`.

`calls_past_wait_limit` tracks each call by call id and process start in `wait_starts.json`.
It keeps the first observed wait start until that call leaves the waiting set.
Only calls past `alert_seconds` contribute to counts, disk details, notifications, and per-call causes.
An unreadable `updated` timestamp counts as past the limit.
A retry can rewrite the step state every 180 seconds, so its mtime cannot measure total wait age.

`admission_waiters` returns `AdmissionWaiters` or `AdmissionQueryFailed`.
A query failure appears in `SavedAlert.admission_error` and stderr while independent checks continue.
A later successful sample removes that error.
Malformed numeric protocol values become `AdmissionUnavailable` at the admission boundary.

The watch sends the `build-queue-alerts` duty holder one message after `alert_seconds` while eligible steps wait.
The message names the block, idle claim, free Mac, disk exclusion, or unreachable Mac.
It lists the waiting steps and their wait evidence.
The views place the same `MAC IDLE` alert first.
`MAC UNREACHABLE` shows the deadline of the current retry backoff or failed probe.
The failed probe stops contributing to this alert at its deadline.
Running Mac CI makes the reading busy after the connection backoff when eligible steps wait.
A GitHub job does not end an idle outage.
While a step waits, the idle watch keeps the outage in `continuing_outage` during a GitHub job.
It also keeps the outage there if the Mac does not answer or the watch cannot read its state.
The outage and the block keep their start times.
If the watch already sent the idle message, it sends no second message for that outage.
Otherwise, the watch records the first good reading after the failure in `idle_recovered_at`.
It keeps this time even if a GitHub job or a mirror backoff makes the Mac busy.
The message and the views count idle minutes from the later of the idle start and this reading.
The watch waits at least `alert_seconds` from that time before it sends the idle message.
The machine watch starts a new outage when a step has waited for `alert_seconds` during the loss, because the notice kind changes.
It can thus send a second message for the same idle Mac.
While the job runs, the watches send no message about an idle Mac.
After the job, the outage continues with its start time and its message mark.
An idle outage ends when a queue step works on the Mac, when no step waits, or when the Mac switch is off.
`all_waiting` counts each step that waits, also a step that has not waited for `alert_seconds`.
An active mirror busy backoff also ends the outage.
The next idle outage sends a new message.
While an install hold with a sent alert stays on the Mac, the watches send no message about an idle Mac.
This includes the outage message, the message for each waiting call, and the idle block message.
The install alert of the queue is the one alert for that cause.
`mac_install_hold.alerted_install_holds_mac` reads the hold from the queue file `admission/mac-berth-pending`.
The silence continues through a lost connection, a new install attempt and a service restart, until the hold ends.
A hold with no sent alert does not stop the usual idle messages.
During the silence, the watch also writes no `missing_leave_hook` row and does not query the admission service.
If the queue service stops, the hold file stays and alert 15 (Queue service down) reports the stop.
`alert.json` keeps the last silent pass in `silent_at`.
A pass with a lost connection and no waiting step also sets `silent_at`, so the next idle outage has its own message.
After the silence, each watch counts its full wait again.
The views still show the `MAC IDLE` line during the hold.
`MAC IDLE WATCH` identifies unreadable or stale state.
The unreachable state sends the message after `alert_seconds` while eligible steps wait.
The outage clock starts when the watch first reads an unreachable or unreadable state.
The first failed reading after an upgrade resets an outage clock from an older version.
The watch keeps this time across failed readings until a good reading ends the outage.
The unreadable state sends no message or phone push.

The machine watch, `scripts/buildlog/machine_watch.py`, sends the phone push. See [build-targets.md](build-targets.md).
It reads the saved alert of the same pass.
The unreachable state uses `mac_idle.unreachable` with `need=blocked` after `excluded_notice_seconds.mac` (600 s) while eligible steps wait.
An expired Mac probe stops contributing to the outage.
The Mac Linux guest keeps its outage notice until a probe answers.
A free Mac, an idle claim or a disk exclusion with waiting steps sends no phone push.
`mac_idle` counts a waiting step only after `alert_seconds`.
The machine watch sends one message to the `machine-outage-alerts` duty holder 600 seconds after it first sees the waiting steps.
A GitHub job on the Mac does not restart that time.
If the Mac state is unreadable, the watch starts the 600 seconds again for an unsent message.
The same rule applies if the Mac does not answer and no step has waited for `alert_seconds`.
The count starts at the first good reading that shows an idle Mac with steps past that limit.
The watch keeps the start time and delivery mark of a sent message.
A block sends no phone push. The Mac idle watch still sends its message to the `build-queue-alerts` duty holder.
The machine watch counts the block notice time from the later of the block start and the idle start.
While a step waits, each GitHub job reading, missed answer or unreadable Mac state restarts the count for this block.
The watch sends the block message only to receivers who did not get it before.
The machine switch `enabled.<machine>` in `build_targets.conf` is the one switch for machine messages (List 2531).
With `enabled.mac=off`, only alert 76 can send a message about the Mac.
Alert 76 sends a session message to the `machine-outage-alerts` duty holder.
The holder asks nate if the Mac switch goes on.
The alert sends no phone push.
`mac_test.machine_switched_off` holds this one rule for every machine message and takes any target name.
A block or a `/build:hold` hold stops work, not messages. A machine that does not answer while its switch is on is reported.
Only an explicit `off` counts. A missing `enabled.<machine>` key, an unusable value or an unreadable record counts as on.
If the live target settings file is missing, the reader uses the committed file.
If both the live and committed settings lack the switch, the settings check counts the target as on without a warning.
For a Mac with its switch off, `send.py` prints `SKIPPED: the Mac is off on purpose (enabled.mac=off)` and exits 0.
A sent `mac.locked` push also stops when the Mac switch goes off.
For a Mac with its switch on at send time, `send.py` stores the clear check as `mac_test.py off-on-purpose || /bin/sh -c '<caller check>'`.
`mac_test.py off-on-purpose` exits 0 when `enabled.mac` is off, and 1 otherwise. It accepts and ignores `--asking SESSION`, which clear checks stored before List 2531 pass.
A `--machine natedev` forward does not change the check: the sending host keeps the caller's check without the off-check.
Only the host that delivers the push asks; a `--machine natedev` forward asks on natedev and reads that skip as confirmed.
The saved alert, the `MAC UNREACHABLE` line, and the `build-queue-alerts` duty notice stay.
When the switch is on again and the Mac is still unreachable, the push goes on the next pass.
`mac_idle.push_retired` is the clear-check rule: the Mac switch is off, the saved state is not unreachable, or no step waits.
`mac_idle.py cleared` exits 0 on this rule, and the push stops its repeats.
The machine watch removes its saved `sent` mark only for a machine whose switch is off, an outage that ended, or a change of notice kind.
Otherwise one outage sends one phone push, also across a pass with no waiting steps.
A free-Mac reading with waiting steps is a message outage, so a later unreachable reading starts a new push outage.
The machine watch reads the machine switch once per pass.
The clear check retires the key, so the same `mac-idle-<since>` key pushes again when the Mac switch is on again.
The title is "Mac tests stopped".
The action is "Wake the Mac or check its network."
The body gives the elapsed minutes and the number of waiting tests.
It states that builds cannot reach the Mac.
The unreachable state runs no repairs.

Both sends use outage keys and `--repeat-minutes`.
The repeat window covers at least `repeat_minutes` and the current outage age.
Both sends use `--recipient-key` for confirmed delivery tracking.
The showrunner identity is `showrunner:builds`; the phone identity is `user`.
A socket change does not change the showrunner identity.
Existing callers without this option retain builds' pending-claim behavior.

For these logical recipients, `send.py` holds a separate advisory lock across acceptance checks, transport, and confirmation.
It records confirmation only after delivery or a recoverable queue accepts the message.
It never holds the global state lock during transport.
Contention returns `RETRY` with exit 6.
The watch does not mark a retry as delivered.
A process stop before acceptance permits the next pass to retry.
A stop after confirmation causes no second delivery.
A stop between acceptance and confirmation can cause one duplicate.
Delivery takes precedence over loss in that gap.
This policy covers process stops, including SIGTERM, SIGKILL, and session stops.
It does not cover power loss or promise filesystem synchronization.

The Mac idle watch saves `messaged`, and the machine watch saves `sent`, only after accepted delivery.
The unreachable push uses `mac_idle.py cleared --since <since>`.
That check reads only the saved result.
It clears when the saved state is no longer unreachable, the outage changes, or no steps wait.
Missing and stale readings never clear a push.
A later outage gets new marks and keys.

The claim watcher records `work_idle_since` from its existing activity check.
The watcher records each claim's observed work with the host and the probe start time.
The idle watch reads fresh work observations for the configured Mac before it checks claim holders.
The observations use the same stale limit as idle readings.
Fresh work makes the Mac busy even when the claim holder has ended.
The same observations can take precedence over a failed probe or active backoff.
A newer outage marker applies even when a claim holder lives.
A live working holder for the configured Mac still counts as busy when no fresh work observation exists.
An ended holder with no fresh work observation still counts as a kept claim.
Cargo, rustc, cargo-nextest, and test binaries under `deps/` count as work.
Other executables under `target/` count as apps.
An app can retain a claim while no work runs.
Any activity still clears `idle_since`.
The existing default 15-minute claim release rule remains unchanged.
A failed activity check changes neither idle key.

The full process scan runs only after `alert_seconds` while work waits.
Repeated stale-record diagnostics print once until their evidence changes.
Repairs run only when no block or live claim reserves the Mac.
The watch reads each waiting call from its step record; `verify.sh` registers no call.
A wait with no leave hook gets one `missing_leave_hook` row with action `recorded` and no message.
The watch writes no marker file and repairs no temporary folder.
The watch starts no build step.
Other repair notices go to the `build-queue-alerts` duty holder.

Buildlog schema 21 keeps one `mac_idle` row per cause per call.
The `.cases` record prevents duplicate rows.
Failed repair messages remain pending.
An `idle_with_waiter` row records the action `message_showrunner`.
`MAC_IDLE_STATE_DIR` selects a private test root.

2026-11-11: Dailies and their Mac block footer were retired.
Use `/build:mac status` to read the Mac block state.

### Step eligibility — `scripts/mac_test/eligibility.py`

This module holds the settings readers, `mac_step_eligibility`, and the readers for backoff, mirror-busy and failed-probe state.
`build_targets.py` asks it first.
It imports `offload.py` only for an eligible step: the probe, the disk floor and the reachability check.
A refused step never imports the runner.
`offload.py` calls these functions through the module, so one test patch covers both modules.

### The offload runner — `scripts/mac_test/offload.py`

Nextest accepts repeated `--env NAME` arguments and one `--fetch FOLDER` argument.
A nextest copy accepts `--env` for its test environment. It refuses `--fetch`.
Other verbs refuse these arguments.
The runner forwards only named variables. Quoted assignments precede the fixed runner assignments, so the fixed assignments take priority.
A fetch folder must have a plain relative path. The runner removes that folder in the mirror before the test starts.
After a reported test result, the runner measures the folder and copies it before releasing the claim.
This also applies after test failure or when no tests match. A lost or declined run copies nothing.
The runner uses `rsync -rlp --safe-links` and publishes the completed copy through an atomic rename.
Files return to `~/.local/state/mac-test/fetched/<call id>/<folder>`. Existing destinations are refused. A failure or signal removes the partial copy.
A fetch result adds `fetch=fetched|missing|too_large|failed|not_run` to the result file.

A forwarded variable can name a folder or a file outside the work folder. The Mac has no such path.
`named_paths.py` gives the Mac run its own copy, except in a `--copy` run:

1. A value counts when it is an absolute path that exists, or that the caller can create. A value with `:` and a path in `/dev`, `/proc` or `/sys` do not count. `/dev/shm` counts.
2. The source copy also sends the content to `.mac-named-paths` at the top of the mirror. The variable gets that path on the Mac.
3. The content of all paths together has the limit `fetch_limit_mib`. The runner stops the count at the limit. It then sends no content of that path and prints this before the test. The same applies to file names that the Mac disk cannot store or keep apart. The new content that comes back has the same limit.
4. After the test, the fetch code brings `.mac-named-paths` back. Each new or changed file goes to its own name in the named folder.
5. A file that the test did not change is not touched. No file is deleted on the calling machine. Links to folders are not followed. An absolute link that the test makes does not come back.
6. When the files do not come back, the run prints the reason. The test result and the result file stay the same.
7. The cleanup after the fetch removes `.mac-named-paths` on the Mac. After a failed fetch, the next source copy removes it.

Linux cleanup reads the real UID from `/proc/<pid>/status` before it reads process ownership evidence.
It excludes processes from other users.
Cleanup excludes ancestors of the checking process.
It also excludes direct children of another user, except children of PID 1.
Checkout processes keep their user, but an orphan can acquire PID 1 as its parent.
The scan skips and counts a process that it has no permission to read.
Other processes with an incomplete file inventory keep the checkout busy.

A missing completion marker reports the runner exit status when available.
It does not prove a link failure.
The attempt record keeps the reason.
An interruption marker reports the instance generation.

The runner command has this form:

```sh
offload.py run --repo-root DIR [--package PKG] \
  [--verb nextest|check|clippy|mend-check|mend-fix|doc|build] --call-id ID \
  [--settings FILE] [--last-decline busy|blocked] [--filter-run] \
  [--result FILE] -- <verb arguments>
```

A remote pass exits 0. A permitted local fallback exits 75.
A remote failure returns the step's own status.
The default verb is `nextest`.
Claims use the verb and the package name, or `workspace`.
Remote doc sets `LINT_CONFIG_FORCE=1`.
Workspace verbs use the same manifest-based Linux-only check as eligibility.
The queue's assignment names the target; a direct call with no assignment runs on the Mac.
The target record gives the settings for both the platform choice and the copy host.
A `--settings` path that resolves to another file is refused before any copy. A Mac run keeps its own `--settings` file.
`offload.py` accepts `--target`, does not read it, and prints one stderr line that says so. A verify copy made before L2602 part a still sends it. Remove the option when no such copy runs.
`--last-decline` suppresses an unchanged retry notice.

`write_result` writes `mac`, `reason`, and `seconds` from the typed run outcome.
A busy result adds `holder`: its known job, `leftovers`, or `unreadable`.
Verify checks the exact launch permission when a routed Mac command gives no usable result.
The check uses the admission query timeout.
Verify exits with status 2 if the queue consumed launch permission or cannot confirm it.
One exception applies: the runner reported a settled refusal before any command started.
Then Verify treats the result as a runner decline. The Mac claim can stay until a check proves that the Mac is clear.
The same exit applies when the runner loses the verdict and cannot confirm Mac cleanup.
The local Verify place becomes free when Verify exits.
The remote claim stays available for recovery until the runner confirms cleanup.

- Declines print `mac_test: not running on the Mac (<reason>)`: `off`, `repo`, `linux_only`, `backoff`; claim `blocked`, `busy`, `state`; probe `unreachable` (with backoff), `disk`; then `copy`. The claim gates work; the probe has no process-count, load or power check: a Mac on battery runs tests. An app open on the Mac does not exclude a test.
- The probe reads the hostname and free GiB against `free_floor_gib`, with no power or process check. Coordination records decide whether the Mac is held or busy.
- The Mac holder leases `~/build/<repo>/mac` before source transfer.
  `copies.remote_rsync` refreshes that checkout.
  It excludes `/.git`, `/target/`, ignored paths, and the metadata that copies.py owns.
  The checkout retains its build output.
- The run uses one ssh call through `lint <verb>`.
  `mac_skip.<repo>` applies only to nextest's `-E` filter.
  `LINT_SWEEP_BUDGET_GIB` comes from `mac_budget_gib[.<repo>]`.
  `remote_test_command` sets `MACOSX_DEPLOYMENT_TARGET=14.0` so dependencies build for the supported macOS version.
  Changing that target causes one rebuild.
  It also sets `LINT_SKIP_SWEEP=1`, so `scripts/lint/invoke.sh` `sweep_after_step` returns at once.
  The Mac's steps start no detached sweep that could outlive the run.
  Normal runs on natedev keep their sweep unless the caller sets `LINT_SKIP_SWEEP=1`.
  The runner prints `mac_test: running on the Mac (macOS, host <host>); tree copied in <N> s`.
  Nextest exit 4 becomes `NoTestMatchedOnMac` and runner exit 75.
  The runner prints `mac_test: no test matched on the Mac; running on natedev instead`.
- **Deletion switch.** `delete_build_output=off` in the settings file of a Mac target stops the next two deletions and the floor sweep there.
  A run then reports `mac_cleanup=kept`. Below `free_floor_gib`, the Mac gets no run.
  A file with no key keeps the deletions on. A value other than `on` stops them.
- **Abandoned compiler sessions.** Before a build on the Mac, the step removes old abandoned compiler sessions and their locks.
  It removes them only from its own mirror's default build folder.
  `abandoned_session_minutes` sets the minimum age.
  The bounded walk skips `deps`, `build`, `.fingerprint`, and `examples`.
  It preserves recent sessions and finished sessions.
  A Mac step skips this removal when it has an explicit `--target-dir`.
  A missing target or a failed removal does not stop the build.
  The Mac writes one `sweep_trim` row for the target when the removal frees measured space.
  The row records the bytes freed, the `abandoned session` cause, and the `partial` extent.
  The recorder runs in the background. The build continues if the recorder waits for the build-log lock or fails.
- **Cleanup.** The remote command trims the mirror target after it reports the verdict.
  A custom `--target-dir` produces `mac_cleanup=skipped`. A request that fetches output keeps the mirror target.
  The trim uses `mac_budget_gib.<repo>` or the default `mac_budget_gib`.
  It holds the exclusive mirror lease and uses the shared removal guard.
  It removes Cargo groups and loose files in `deps`, `build`, `.fingerprint`, and `incremental` by access time.
  It checks for open files before each removal. It removes the oldest output first and keeps the target directory.
  The trim stops before the next Cargo group when `floor_sweep_timeout_s` has passed since its start. Natedev waits the same time.
  A stopped trim above its budget prints `trim time limit reached` and has status 1.
  Each output that frees space gets one `sweep_trim` row with the `budget take` cause and the `partial` extent.
  The `mac_trim` marker gives the status, elapsed seconds, budget result, remaining size in KiB, and budget in GiB.
  The reader treats the marker as diagnostic text.
  Its final `detail` field contains up to 240 printable ASCII bytes from the last nonblank trim output line.
  The command removes a trailing carriage return before it selects that line.
  The command replaces each run of nonprintable bytes with a space.
  If the line exceeds 240 bytes, the command keeps the first 119 bytes and the last 118 bytes with `...` between them.
  Refusals put the cause before the path and format both on one line.
  A `recent_minutes` error starts with the setting and the cause, followed by the configuration path.
  If the trim succeeds and the size exceeds the budget, the command sets status 1.
  If the trim gave no detail, the new status has the detail `output above budget after trim`.
- **Nextest output.** The Mac saves both output streams in a private file under `~/.local/state/mac-test/logs`.
  After success, the runner sends the full output and deletes the file.
  After failure, it reports the saved path and sends the failure details.
  If no test supplies details, it sends the last `nextest_failure_tail_bytes` bytes (65,536 by default).
  If the tail lacks the last summary, the Mac sends the summary and complete final rows separately.
  The summary and these rows share the `nextest_failure_summary_bytes` limit (1,024 bytes by default).
  `tmp_sweep.py`, run by hand on the Mac, lists closed, owned logs for vetted manual removal after `nextest_failure_log_days` days (seven by default).
  It measures age from the failure time or, for an interrupted run, the last write time.
  On the Mac, read a saved log with `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/nextest_log.py read PATH`.
  The reader holds a shared lock until the copy ends.
  The sweep checks for open files with `lsof`.
  It takes an exclusive lock before it lists a log.
  If the log writer cannot start nextest, the runner reports a setup failure with a keyed and a legacy `mac_nextest_setup=failed` marker.
- **Cargo gate without an answer.** The runner gives the Mac cargo gate a file name in `MAC_GATE_REPORT`, one name for each attempt.
  The gate removes the name before it starts the real program, so a program of the run cannot write the file.
  `invoke.sh` takes the name out of its environment and writes `ready`. Only `with_gate_report` gives the name back, to a Cargo command of the step.
  The build log calls of the step do not get the name, so they cannot change the answer.
  The gate writes `started` before it starts the program. When the program ends, `with_gate_report` changes this word to `passed` or `failed`.
  The gate writes `refused` when it refuses because of the placement. The words `failed` and `refused` stay for the rest of the step.
  A failed link is one of three results of the placement check: no answer in the time limit, status 255 of ssh, or status 2 with the record `unreachable`.
  The status client prints this record only when the admission service gives no answer: no socket, a refused connection, or the time limit.
  Each other result of the check is a refusal. An invalid status answer and an unusable memory configuration are refusals.
  After a failed link, the gate writes `link_failed` when no command of the step started.
  It writes `link_failed_after_start` when each earlier command ended with success.
  In every other case it writes `refused`: a command failed, its end is not known, or the file is missing.
  The reporter reads the file only after a nonzero status, and adds `mac_gate=<answer>` to the keyed verdict for the two lost link answers.
  The runner then returns `MacGateLinkFailed` with the reason `unreachable`, and no files come back from the Mac.
  It reports that nothing of the step runs. The queue closes the attempt at once and places the step again from its start.
  A kept claim holds only the Mac, so a step that permits another machine moves there. A Mac-only step waits for `remote_decline_wait_seconds` and for a new Mac reading. Then the queue places it on the Mac, and it takes over the claim and cleans it.
  Text or an exit status of a program cannot make this result.
  An `invalid placement answer`, a missing placement and a closed or unknown placement stay a failure of the step.
- **Refusal before a command starts.** The attempt keeps its own refusal reason, also when the runner cannot prove that the build folder is clear.
  When the holder gives no reply to the clear order because the link failed, the reasons `state` and `copy` become `unreachable`.
  A link that fails before the folder confirmation, or a time limit there, also gives `unreachable`, because the runner sends a command only after it.
  Each other missing or wrong confirmation is a lost run.
  When the claim stays, or when the link of the gate failed before a command started, the run prints one of two sentences.
  The claim watcher releases a kept claim. After `unreachable`, the next step for the Mac can also take it over. The queue can place the step before the claim goes.
  - The clear order got no reply, or the gate link failed and the claim is released: `mac_test: the link to the Mac failed before a command started. The Mac frees its build folder by itself.`
  - Another cause, or a process on the Mac holds the folder: `mac_test: no command started on the Mac. The claim stays until a check proves that the Mac is clear.`
  When the link of the gate failed after an earlier Cargo command ended with success, the run prints this sentence in place of the two: `mac_test: the link to the Mac failed before the next Cargo command of the step started. The step runs again from its start.`
  After a restart of the Mac during the cleanup, the run prints none of the three sentences.
- If the Mac gives no answer for `unreachable_wait_seconds`, the runner prints `mac_test: The link to the Mac failed for <time>.`
  It uses whole minutes when possible. Otherwise it uses seconds. It uses the singular for one minute or one second.
  The rest of the line tells what happens next.
  - If the runner cannot save the fence, it prints `The run ends, because the state of the Mac could not be saved: <detail>. Start it again. The claim stays until a check proves that the Mac is clear.`
    In this case, `verify.sh` exits with status 2.
  - A direct call prints `The run ends here. Start it again.`
  - A copy that `copy_watch.py` starts prints `The copy can try again while the local step compiles.`
  - If the runner cannot save the result of a `verify.sh` step, it prints `The run ends, because its result could not be saved. Start it again.`
    This includes `mend-fix`. In this case, `verify.sh` exits with status 2.
  - If the runner saves the `mend-fix` result, it prints `The fix step asks the queue again.` A later refusal can end the Mac fix pass.
  - For other steps of `verify.sh` with a saved result, the runner checks the reply to the report.
    This includes runs that a producer pins to the Mac.
    If the queue closes this attempt as lost, the runner prints `The run waits in the queue again and keeps its place.`
    Otherwise it prints `The queue did not confirm the place of the run. The run asks the queue again.`
- Each other lost run with unconfirmed cleanup prints `mac_test: the Mac did not confirm the end of the run: <detail>. The claim stays until a check proves that the Mac is clear.`
- The native Mac runner reports an attempt-keyed verdict and a legacy `mac_exit=<n>` line.
  `stream_mac_run` requires the matching key for a native verdict.
  The reader gives a valid verdict priority, followed by a malformed verdict, a local SSH error, and transport loss.
  Legacy readers still use the unkeyed marker and clear it on later ordinary output.
  `parse_cleanup` records a missing, malformed, or out-of-range cleanup marker as `CleanupUnconfirmed`.
  `ReportedMacStatus` holds the verdict and the cleanup state.
- A cleanup timeout preserves the verdict and records unconfirmed cleanup.
  This applies to each routed Mac command and to the cleanup stream after a fetch.
  A timeout retains the claim for recovery.
  A release of the claim without proof also keeps a passed or failed verdict (List 6146).
  The run prints the reason once, and the claim watcher releases the claim after it proves that the Mac is clear.
  If a stream ends without a usable cleanup marker, `claimed_run` checks for leftovers.
  In that case, it releases the claim only after `LeftoversEnded`.
- When launch authorization has no confirmed reply, one deadline covers the exact release.
  The release helper gives SSH the remaining time.
  At the deadline, the runner stops the release helper and its local SSH process as a group.
- SIGINT, SIGTERM, and SIGHUP stop the SSH child.
  The runner checks remote leftovers and releases its claim only after it confirms their end.
  The exit status is 128 plus the signal number.
  A signal during the claim lets that call answer before cleanup.
  A busy refusal becomes `BusyMacDecline` and writes the repository's mirror refusal time.
  `mirror-use` forwards the start fence descriptor with its mirror lease descriptors.
  A build child can keep the fence locked after the run wrapper exits.
  Other missing completions report the runner's exit status and exit 75 after cleanup.
  `check_leftovers` uses the two selectors from `mirror_selector_script(scope)`.
  The claim watcher uses `ALL_MIRRORS` for the host activity check and the saved mirror for the read-only release check.
  The command selector uses `pgrep` for mirror command paths.
  The working-directory selector uses `lsof` and `awk`.

  Mac control scripts quote each mirror path component separately.
  The copy command quotes each relative path component on all targets.
  Leased child processes receive plain paths so the selector can count them.
  The probe child receives a hex path because it can run outside a claim while the watcher checks the same mirror.
  Rsync requires its own claim, and a kept claim blocks new claims for that repository during observation.

  The stopped-work check includes processes with the exact start fence file open on descriptor 8 in the leftover count.
  The fence check supplies PIDs only to the count.
  The mirror command and working-directory selectors supply PIDs only to the count.
  Release and the watcher keep the claim while the fence is held.
  They report each holder's PID and command.
  If the holder check gives no answer, they report that result.
  A `KnownRepository` scope stops both patterns at the repository boundary.
  `extended_regex_literal` escapes the repository name.
  Thus a lost hana run does not stop a cargo-liner run or a run under `mirror/hana_other`.
  Cleanup sends TERM, then KILL, then counts again.

  On the Mac, only the run token selects a process for a signal (`run_token.py`).
  Each Mac run with a claim exports `MAC_RUN_TOKEN=<episode>/<attempt>` before its lint and test commands.
  So each process that the run starts after the export carries the token, pipe peers included.
  The top SSH shell starts before the export, so it carries no token and gets no signal.
  The runner refuses a request that forwards `MAC_RUN_TOKEN`, and a token part that holds `/`, `=`, NUL or white space.
  The run PATH puts `scripts/mac_test/run_token_bin` after the cargo gate.
  Its `sccache` runs the next `sccache` on PATH after its own folder, and fails with exit 127 when none exists.
  It first starts the shared server with the token removed, so the server belongs to no run.
  The client keeps the token, and the server gives each compile the client's environment.
  So a hung compiler of the run carries the token and gets the signal.
  The cleanup reads the start environment of each process of the user with `KERN_PROCARGS2`.
  It signals a process only when that environment holds the claim's exact token.
  A process whose record cannot be read, is cut, or has an empty `argv[0]` gets no signal.
  The kernel reader refuses a reply that fills its buffer.
  The signal uses the kernel PID version, so a reused PID gets no signal.
  A command of the user that names a mirror path or runs in a mirror gets no signal.
  It stays in the count, so the claim stays until that command ends.
  A cleanup with no claim identity sends no signal.
  The cleanup prints `leftover_killed pid=<pid> command=<first 200 characters>` for each process that ended after a signal.
  It prints `leftover_unended pid=<pid> command=<first 200 characters>` for each counted process that did not end: a process with no run token, which gets no signal, or a token process that outlived TERM and KILL.
  The runner copies each such line to its error output with the `mac_test:` prefix.
  For `leftover_unended` lines, `scripts/mac_test/leftover_alert.py` sends one alert to the `unrouted-alerts` duty holder, so a person ends those processes.
  It sends one alert for each set of PIDs on a host; a repeated check of the same set sends no second alert.
  The alert is row 71, "Mac leftovers", on the Alerts page. A failed send prints a line and tries again at the next check.
  The send uses the time limit of its check. A claim release gives the time left before its deadline, and with no time left it sends nothing.
  The cleanup SSH call uses `leftover_timeout_s` from `OffloadConfig`.
  The runner closes descriptor 8 and settles the fence in the command's SSH session.
  Each routed Mac command uses that limit from the time it receives the verdict.
  A separate cleanup stream starts the limit before it starts SSH.
  It returns `LeftoversEnded`, `LeftoversRemain`, or `LeftoverCheckFailed`.
  A failed check or a remaining process keeps the remote claim.

- `eligibility.ssh_options(config)` sets `BatchMode=yes`, `ConnectTimeout`, and `ServerAliveInterval=15`.
  It sets `ServerAliveCountMax` from `unreachable_wait_seconds` divided by 15, rounded up.
  `offload.ssh_options` is the same function. `eligibility.mac_ssh_options()` reads the Mac settings for it.
  The SSH and scp calls to the Mac in `mac_queue_run.py`, `mac_transport.py` and `mac_run.sh` use these options.
  A long call (a clone, a removal, a copy) has no time limit; the keepalive ends it when the Mac stops answering.
  A short call (a probe, a folder create, a commit check, a stop) also has the probe time limit.
- Each offload `rsync` call gets `--timeout=<stall_timeout_seconds>` from `config/build_targets.conf` (120 s).
  A copy that moves no data for that time fails. A slow copy that still moves data goes on.
  The native route uses one outage budget, `unreachable_wait_seconds` (600 s in `config/build_targets.conf`), from the first missed answer.
  Time spent on unanswered keepalives counts toward that budget.
  Reconnect checks use the same deadline and read the verdict for the original attempt.
  A missed deadline with no verdict yields `MacRunOutage` only after the route saves the exact claim fence.

### `verify.sh test` — `scripts/direct/verify.sh`

`test [<package>[,<package>...]] --run-ignored only` runs only ignored tests on the selected target.
It accepts repeated `--filter <name>` flags and `--features <list>`, but refuses `--test <name>`.
Use `--gpu-tests only` for ignored tests in the Hana GPU groups.
Use `--gpu-tests none` for ignored tests outside those groups.
Separate package names with commas. Omit the package list to select the workspace.
The call must match a test. Its filtered result never supplies a full package pass.
Its saved-result key includes `--run-ignored only`.

A producer's Mac permission makes `test [<package>[,<package>...]]` run only on the Mac. The permission's words appear only in the first routing line.
A busy Mac waits in `waiting_mac`. The wait uses a Bash sleep and the current target reservation checks.
Each poll reads the runner result again. A Mac that does not answer also waits. All other declines refuse the call with exit 2 and name the cause.
Before the grant, the queue keeps the step while the Mac is absent or blocked. The log says `waiting for mac: the Mac does not answer` or `waiting for mac: the Mac is blocked`, one time for each cause.
In that wait the episode line is `waiting mac`, so the run asks the queue again only when the line changes or after half of `estimate_refresh_seconds`.
A retry backoff does not refuse at once. `build_targets.py probe-backoff --target mac` probes the Mac one time.
A successful probe clears failures that predate the probe.
After a failed probe, the call waits and asks again.
For queued steps, the queue uses the normal Mac probe to check recovery during an active backoff.
Each target gets at most one recovery probe per waiting pass interval.
A Mac-only call never runs on natedev, takes a local build token, enters memory admission, or starts a copy watcher.
TERM, INT and HUP end the wait and record the caller's signal.

`--env NAME` and `--fetch <folder>` need a run that a producer pinned to the Mac. These flags can appear anywhere after the verb.
Verify removes these flags before constructing Cargo arguments and call records.
Test verdict keys include each `--env` value. Build keys exclude these values.
Variable names must be valid and exported by the caller. Empty values are allowed.
Verify saves the caller's values before assigning its own variables. A pipe transfers the values to Python without placing them on argv.
The runner refuses `PATH`, `HOME`, `MACOSX_DEPLOYMENT_TARGET`, `RUSTFLAGS` and `RUSTDOCFLAGS` at the verify interface.
It also refuses prefixes `BUILDLOG_`, `LINT_`, `CARGO_`, `RUSTC`, `NEXTEST_`, `DYLD_`, `MAC_TEST_` and `VERIFY_` there.
The fetch folder must be git-ignored and relative to the mirror root. Empty, `.` and `..` path parts are refused.
A worktree can have `target` as a symbolic link to its build output. For a folder below a link, Git must ignore the outermost link.
An ignore line with an end slash, such as `target/`, matches no link. Hana and cargo-liner use `/target`.
The fetch does not read or change the link: the source copy never sends it, and the files return to the runner's state folder.
One trailing slash is removed. Tests must write to that root-relative folder, even when nextest runs them inside a package folder.
Each test uses the terminal values from `verify_test_fixed_env` in `config/direct.conf`.
The defaults are `TERM=xterm-256color`, `COLORTERM=truecolor`, `TERM_PROGRAM=verify`, `COLUMNS=80`, and `LINES=24`.
The rule includes local tests and the test step of `final`.
Test keys hold configured fixed values, instead of the caller's terminal values.

`result_environment.py` reads `verify_result_env_names`, `verify_result_env_prefixes`, and `verify_test_fixed_env` from `config/direct.conf` at use.
The selected name defaults include `NO_COLOR`, `CLICOLOR`, `CLICOLOR_FORCE`, `FORCE_COLOR`, `CI`, `TZ`, `LANG`, and the configured `LC_` categories.
`LC_TERMINAL` and `LC_TERMINAL_VERSION` are excluded.
The prefix defaults are `HANA_`, `WGPU_`, `BEVY_`, `INSTA_`, and `TRACE_`.
These values enter test verdict and tree-content keys.
Unset and empty values differ. These new inputs leave build keys and other command keys unchanged.
A remote nextest run clears each selected name the call did not set, then applies the call's values.
Mac and SSH nextest runs receive these values and `RUST_LOG`, `RUST_BACKTRACE`, and `RUST_LIB_BACKTRACE`.
The same rule applies to unpinned runs, `--mac`, `--target`, and copy runs.
Other remote verbs receive no new values.

A Mac-only call reuses only a Mac pass. Forwarding or fetch disables cache reads and writes.
If tests pass but fetch fails, the call exits 2 and retains the Mac pass evidence.
A test failure retains the runner's status. No forwarded name, value or folder is added to the build log.

A new admission wait clears an inherited queue identity. A rejoining step restores its own identity after sourcing the gate.
An interrupted run stops and reaps both log readers after recording its result. This also handles a blocked output pipe.

- A producer's natedev pin runs the call on natedev and records `declined` / `local_flag` with `BUILDLOG_LOCAL_REASON`.
  The queue checks the reason when the producer gives the permission (`admission_client.py allow-machine`).
  At its start, each verify call asks the queue for its permission. It waits for the answer up to `size.fast.seconds` of `waits.conf`.
  It asks again when the connection closes. With no answer, the call prints "no answer from the build queue" and continues without saved results.
  The queue applies a permission when it places a step. A call with `--env`, `--fetch` or `--outside-daily-limit` needs the answer, so it stops with exit 2.
  A natedev permission whose words name a reservation is refused there.
  The words are reserve, reserved, reservation, hold, holds, held, blocked, claim, claims, busy, showrunner, and ruling.
  The refusal points to `/build:mac block <why> hours N` for a reservation.
  The reason does not enter the tree key or Cargo arguments.
  `compose_nextest_args` constructs nextest arguments for `try_mac_test`.
  `VERIFY_MAC_RUNNER` supplies a runner stand-in in tests.

- `declined` and `lost` allow a local run. No usable result is recorded as `declined` / `runner`. While natedev waits for memory or a hold, each temporary result keeps the Mac leave hook. Routing and local waits share `remember_mac_retry` and `mac_retry_hook`: `busy` and `blocked` use the normal poll; other temporary results, including `lost` and `runner`, set a monotonic deadline 180 s after the attempt ends. Each repeated result sets a new deadline. One stderr line explains the delay per call. A local step that can start proceeds at once. Permanent exclusions (`no_tests`, `off`, `repo`, `linux_only`, `local_flag`) stop Mac retries. A target excluded by configuration is never tried. A `passed` ends the call (`verify.sh: PASS on the Mac (macOS), so nothing ran on natedev.`), exit 0, recorded as `passed_full`, or `passed_filter` on a `--filter` run. Its output is captured and kept as the call's pass record, marked `host=mac` and judged on the tree read just before the Mac run; an edit made meanwhile leaves nothing recorded. A pass on another remote target has that target's name in the same line, for example `host=hana-gpu`. A lint pass has the name of the remote target where its clippy judgment passed. A natedev-pinned call reuses no remote pass; its natedev pass replaces the record. A Mac test call reuses only a `host=mac` record; a Mac lint call reuses no record. `failed` records the call and exits with the runner's status.
- `verify.sh` and `invoke.sh` create a missing `$TMPDIR` before temp files are made. The lint CLI gets the same setup when it sources `invoke.sh`.
- A signal is forwarded to the runner by `forward_mac_runner_signal()` and waited for; the exit is 128 plus the signal, and the interrupted call writes its last Mac result to the call record. INT goes to the runner as TERM. The handler and `cancel_tree_run` find the runner through `find_mac_runner_pid`, which also sees a runner started before `MAC_RUNNER_PID` is set.
  `find_mac_runner_pid` runs in the calling shell.
  During launch, it uses `$!` only when `MAC_RUNNER_LAUNCHING=1` and that job differs from `MAC_RUNNER_PRIOR_JOB`.
  The handlers therefore cover both sides of `MAC_RUNNER_PID=$!`.
  A subshell would lose this job state.
  Job control around the runner fork would permit SIGTTIN during a terminal read.

  Each remote runner opens its log on descriptor 9 before either tee starts.
  Both tees append through `/dev/fd/9`.
  Removal closes descriptor 9 before unlinking the log, so a late tee cannot recreate the name.
  `record_remote_pass` closes the descriptor before reading, moving, or removing the log.

- Routing reads configured targets through `targets.py`. `verify.sh` waits on held natedev, or tries the Mac while natedev is held; it never falls back to a held target. While both are unavailable it prints `verify.sh: natedev is held by <holder> for <reason>.` and `verify.sh: waiting for the Mac (<reason>) or natedev's release.`, once and again only on change. A local run prints `verify.sh: running on natedev`. Calls carry `mac`, `mac_reason`, `local_reason`, `mac_s`, `mac_holder`, `target` and `hold_wait_s`; `BUILDLOG_MAC_HOLDER` carries the busy holder, is never exported, and is cleared when a later answer is no longer busy. An interrupted retry keeps the earlier decline and holder.

### Ended run callbacks

When a later queue run finds an ended run, it calls the installed natedev lifecycle script.
The saved script name identifies the callback.
Custom callbacks use their saved path.
The queue removes its run record and receipt after the callback confirms cleanup.
It compares the folder identity before the removal, so a folder that replaced the run stays.
A removal error prints `mac queue: kept <folder>` and does not stop the queue.

### The showrunner's Mac build — `scripts/production/mac_run.sh`

After its reach probe, `mac_run.sh` requests a Mac placement for the repository.
It sends a bundle if the Mac source lacks the requested commit.
`copies.py run` holds a numbered copy for the smoke test.
If SSH input closes during the test, the Mac helper stops the smoke process group and checks the copy.

### Which packages belong on the Mac — `scripts/mac_test/audit.py`

`audit.py <repo dir> [--check]` reads workspace manifests with `tomllib` (no cargo) and prints `Package | Gated sites (src) | Gated sites (tests) | Target dependencies | Listed | Suggestion`. It classifies `cfg`, `cfg!` and `cfg_attr` predicates. Linux-only target dependencies mean `keep on natedev`; unclassified predicates mean `needs review`; otherwise `can go to the Mac`. It lists disagreements, review sites and lines not built on the Mac. `--check` exits 1 when an excluded package is missing from `linux_only.<repo>`, 2 for an unknown repository or unreadable manifest. `commands/build/mac.md` also describes process-bound and remote claims for a job of one's own.

### The Mac copy — `scripts/mac_test/copy_watch.py`

A speculative copy remains separate from its local parent attempt.
The parent retains its actual local memory reservation while it compiles.
The watcher submits source facts, parent identity, call start time, and candidate lifetime to the queue.
The queue selects the newest eligible copy by call start time, then call identity.
The watcher requests placement instead of selecting free capacity.
It starts only the assigned attempt.
The offload adapter claims, adopts, and consumes that attempt through the normal provider path.

The watcher preserves first-result handling, loser stopping, logs, fetch behavior, and source locks.
An uncertain loser retains its exact provider claim until departure is confirmed.
A retained cleanup claim cannot yield overlapping capacity.
Changed source content receives receiver write time through `copies.remote_rsync` and `RSYNC_RECEIVER_WRITE_TIME_FLAGS`.
Unchanged content retains its earlier time.

### Build log and report — `scripts/buildlog/`

Call records carry `mac`, `mac_reason`, `local_reason`, `mac_s`, `mac_holder`, `target`, and `hold_wait_s`.
`mac` is `passed_full`, `passed_filter`, `failed`, `lost`, or `declined`.
Readers retain legacy result words for existing records.

| Copy field | Meaning |
| --- | --- |
| `copy` | Last outcome: won, natedev_won, gave_way, declined, or lost. Empty means no copy started. |
| `copy_s` | Sum of seconds that copies held the Mac. |
| `copy_count` | Number of copies started. |
| `copy_natedev_s` | Local nextest seconds from its first Cargo line until the copy decision. |

Verify passes these values through the matching `BUILDLOG_MAC_COPY*` variables to `record.py call`.
Older rows without these fields read as NULL.
Remote steps carry caller `verify-mac` and the controller's `BUILDLOG_CALL_ID`.
`buildlog sync` brings their rows to natedev.
A NULL holder reads `holder not recorded`.
Reports separate known jobs, leftovers, and unreadable holders without changing usable-share calculations.

- `COUNTED_FAILURE` (`status != 0 AND NOT (caller IS 'verify-mac' AND step IS 'nextest' AND status = 4) AND NOT (host IS 'natedev' AND step IS 'nextest' AND call_id IN (SELECT id FROM calls WHERE copy = 'won'))`) drives `step_days.failed`, the `failures` view, the Mac table's Failed, each step table's Failed and the lead block's `Failed steps`. A Mac "no tests to run" keeps raw status 4 without counting as a failure, and a natedev nextest step stopped because its call's Mac copy finished first keeps its raw status (usually 143) without counting either: the stop is the copy's win, not a test result, and the Mac's own step carries the call's real result. The Summary's successes and failures split stays on raw status.
- `report.py`'s step tables, Rebuilds, Memory pressure, Power profile, lead counts and Summary count `host = 'natedev'` through `mac_outcome.natedev_step_predicate(step)`, so callers there carry no host suffix. `mac_section(connection, day)` follows `Tests by target` as `### Mac`: `Caller | Kind | Runs | Failed | Avg | p95 | Range | Build | Tests | Tests failed`, one row per caller and kind over every step with `host <> 'natedev'`, offloaded or started on the Mac directly, busiest first. `verify-mac` reads `verify.sh offload`; other callers keep their `caller_label` text. Failed uses `COUNTED_FAILURE`; Build is the mean `finished_s`; a missing test fact shows `—`. A `Mac total: <n> steps, <time>; <n> failed.` line and a Source line close it; a day with no Mac steps prints `No steps recorded on the Mac.` `report.py` excludes Mac-only calls through `natedev_call_predicate`, and shares the result rules in `mac_outcome.offload_record` with `mac_report.py`. Its lead block gives the Mac usable share and current holds. `tests_by_target_lines` prints `Tests by target`: `Package | Mac ran | Mac passed | Mac failed | Mac p50 | natedev ran | natedev p50 | Did not reach the Mac`. The Waiting table has `Held target`, apart from memory admission. `/build:mac_report` gives windows, decline causes and busy holders, local reasons, usable share and the same-tree failure count.
- `### Mac copies` follows `### Mac`: `Package | Copies | Mac won | natedev won | Gave way | Other | Est. saved | Mac time on copies that did not win`, over the day's test calls with a `copy` word. Copies sums `copy_count`; the outcome columns count calls by their last copy's outcome; Other is `declined`, `lost` and the older `passed_full`; the last column sums `copy_s` of calls whose copy did not win. The lead block ends with `Mac copies: <won> of <started> finished first, about <time> saved (estimated).` A day with no copy prints `Mac copies: none started.` in the section's place and no lead line. A copy-won call counts as Mac ran in `Tests by target` but not as a natedev run (its natedev step was stopped, so its wall time is no natedev run's) and not in `natedev runs avoided`, so a win is counted once, in Mac copies.
- The saving estimate is the conditional remaining time. For a win with `copy_natedev_s` = t, take that day's natedev nextest steps of verify.sh test calls that ran to their end (status below 128, call copy not `won`), of the same command when at least 3 exist, else of the same package; keep those that lasted longer than t; the estimate is the nearest-rank median of duration minus t, or 0 when none lasted longer or t is unknown. A step that lasted longer than t is the only kind that tells how much natedev still had to do once it had already run t; a plain package p50 minus t would count steps that would already have finished. The section's Source lines state the rule and label it an estimate.

### Hold events and tree evidence

A new block writes one `hold_event` `began`; record removal in `expire_block` or `command_unblock` writes `ended`. Repeating a block keeps its `since` and writes no new event. That `since`, including microseconds, is the hold key. The skipped-run query floors its `created` filter to the second so CI entries from the same second are included. Each event is queued under the coordination lock with its UTC `at`; a detached `record.py hold-event` starts after the lock closes. A stalled log cannot delay block or release. Lost events affect report evidence, never the hold itself.

`holds.py` reads current coordination records separately from the `holds` view. Both reports show `Now: Mac blocked by ...`, `Now: natedev held by ...`, a natedev `releasing` line, or state unreadable. The Mac report unions recorded intervals into `Blocked` and `natedev held` for each user's-zone day. `open` requires this machine's matching coordination key and no later row; a releasing holder file still counts until removed. Missing ends read `end not recorded`, bounded by the key's next event when present; missing beginnings read `began not recorded`, affecting every possible day since the key's prior event or target's first event. Unrecorded time adds nothing, and affected days say `at least`. Earlier Mac days use decline lower bounds; earlier natedev days say `not recorded`. Each target closes with its recording start and interval counts, or `holds: no event recorded yet`.

`offload.py` reads the tree key immediately before and after a successful copy. `treekey.read_source_key` reads it a second time when the first read fails, for example when `git status` passes its time limit on a busy disk. The build queue uses the same function. In `config/waits.conf`, `size.standard.seconds` sets the shared Git deadline for each tree key read. `offload.py` sends `BUILDLOG_SENT_TREE_KEY` only when both keys are known and equal. A `source_changed` decline names the assignment key and the copy key, or why the copy key is unavailable: a read failure before or after the copy, or a key change during the copy. `record.step` uses it for a `verify-mac` step whose own keys are unavailable, preserves an own verified key, and never fills a changed tree. A file read raising `OSError` gives no key and leaves the run able to proceed. `Mac failures with a natedev pass of the same tree` counts failed Mac calls with a keyed nextest step and a passing natedev nextest step of the same package, command and key; filtered commands match only the same filter. Steps from before the install still count as `without a tree key`. All windows share one step read, with a 24-hour lookback.

## Config — `config/mac_test.conf`

`fetch_limit_mib` limits one returned folder (default 512 MiB).
`fetch_retention_days` sets the retention period for completed and partial fetch folders (default 14 days).
Both values use the existing configuration reader.

`enabled.mac=on` in `build_targets.conf` enables the Mac. The probe requires `free_floor_gib=100`. The floor sweep targets `sweep_floor_gib=150`. The default output budget is `mac_budget_gib=24`, and `mac_budget_gib.hana=56` is the hana budget. The floor sweep requires a `cull_idle_hours` value of at least 48.

Each repository needs a `linux_only.<repo>` key to use the Mac. An empty value sends all supported packages to the Mac. `linux_only.hana=hana_video,hana_clerestory` names two Linux-only packages. `mac_skip.hana=test(world_panel_words_match_drawn_pixels)` skips one test on the Mac.

The CI settings are `ci_repo=hanallc/hana`, `ci_variable=MACOS_CI`, `ci_workflow=ci.yml`, and `ci_job=macOS: Compile and Test`. The hold settings include `gh_timeout_s`, `block_max_hours=2`, and `block_warn_minutes`. The claim watcher uses `claim_idle_minutes=15` and `claim_poll_seconds=60`. The leftover check uses 10 seconds when `leftover_timeout_s` is absent. `MAC_TEST_CONFIG` selects another file.

## Invariants

- Mac trouble other than the tests' own result permits local fallback only when natedev is eligible and not held; otherwise routing waits. The reach and resource probes are bounded by their timeout.
- Before CI either machine answers a test. A Mac pass writes a pass record marked `host=mac`, which a test call with no pin and a Mac call reuse, unless they have `--no-cache`.
- A confirmed verdict survives an SSH failure. Reach and control checks require their own `rc=<n>` answer.
- Tests run nothing on the Mac: stand-in `ssh`, `rsync`, `gh` on `PATH`, state under `MAC_TEST_STATE_DIR`, config under `MAC_TEST_CONFIG`. Tests set these variables for a checkout's scripts; installed scripts refuse to run with either set. A test reaching the footer sets `MAC_TEST_STATE_DIR` too.
- The Mac stores offload source in the fixed checkout under `~/build`.
  The floor sweep lists the `target` folder of the checkout and removes nothing of its repository.
  A checkout with no `target` folder also keeps its repository.
  The list line ends `waits for nate's approval`. The trim after a run can remove Cargo groups from that folder.
  The Mac writes step records. Natedev writes call records.
- Each Mac floor removal that frees space writes one `sweep_trim` row with the `floor take` cause. A whole output removal has the `whole` extent, or `partial` when an entry failed; a trim of a recent repository has `partial`.
- The claim files live on natedev. Process-bound claims expire when their owner ends. Remote claims require release.
  The watcher releases a kept claim when its saved mirror is empty and its exact fence settles, or when the Mac idle rule permits release.
- One live claim can hold a repository. A whole-Mac claim in `run.json` excludes all other claims.
  A block admits claims from kept runs and the recorded session only.
- A copy never replaces a copy, and a Mac-only (non-copy) run never gives way; only a live copy claim gives way, and only to a non-copy claim.
- A copy win stops natedev only through a live group leader whose start time matches; a step that already ended keeps its result.

## Calibration and gotchas

- The mirror copy and the tracked script copy use `copies.RSYNC_RECEIVER_WRITE_TIME_FLAGS` (`rsync -rlpc`).
  Checksums skip files with equal content and keep their destination modification times.
  Changed files get the receiver write time, so Cargo detects changed source even when its source modification time is old.
  A change to the source modification time alone causes no transfer.
- GitHub lists hana's macOS job only after `macOS: Runner Availability` completes, and lists it at once as completed/skipped while the switch is off. A pending block therefore also waits on queued runs that have not reached that job.
- A lost run whose cleanup cannot confirm the end keeps its claim. A remote claimant takes it over with exit 13 and checks the stored host. Remaining work declines `busy`; an unreadable host or failed check declines `unreachable` and starts the unreachable backoff. Both keep the claim. Stderr says `mac_test: <N> leftover processes of a lost run are still on the Mac; it stays busy until they end`, or `mac_test: could not confirm that a lost run's leftovers ended: <reason>; the Mac stays busy`.
- A non-interactive bash starts an `&` child with `SIGINT` ignored, so a forwarded INT is lost until `offload.py run` installs its own handlers. `verify.sh` therefore forwards INT as TERM. A terminal interrupt reaches the runner twice: INT from the process group and TERM from the forward.
- The message and session lookup run outside `state.lock`; send.py can take 40 s.
- The activity check counts any of the user's processes whose executable path contains `/target/`, so an app the user runs from a build folder on the Mac keeps a claim alive. The user's shells under the Mac's clones do not count.
- Offloaded Mac nextest rows in the build log have an empty `repo`; filter them with `coalesce(repo,'')=''` and `host <> 'natedev'`. The log carries two Mac host names (`Mac` and `Nates-MacBook-Pro-2023`), so Mac selection is `host <> 'natedev'`, never one name.
- A `gh` set that times out after GitHub applied it reads `still_on`, then `off_before` at the next settle. Turning the switch back on after `off_unconfirmed` can undo a hand-made switch-off in between.
- `world_panel_words_match_drawn_pixels` fails only on the Mac, cause not found; it is excluded there, so only natedev runs and CI cover it.
- `basedpyright scripts/mac_test` exits 0 when clean. Its summary reads `0 errors, 0 warnings, 0 notes`.

## Why

A remote result ends the step without a local confirmation run.
CI checks platform differences.
`--local` selects tests that require Linux.

A repository claim protects the checkout and build output from concurrent runs of that repository.
Different repositories can share the Mac because they use separate checkouts and output.
The leftover check uses the same repository scope because it stops matching processes.

The CI block prevents local offload from competing with CI on the Mac.
An idle claim watcher releases unused claims and tells the holder.
An unreachable Mac keeps a remote claim until cleanup can confirm that its work ended.

The disk floor preserves useful build output while enough free space remains.
Before item 372, the floor sweep and `sweep.reclaim` only listed Mac build folders. The only Mac removal was an `rm -rf` of the whole target at run end when free space was below 40 GiB. Item 372 added the guarded removal that the floor sweep does now.
A Mac copy can finish a local compiling test earlier.
A new non-copy job can preempt that copy to preserve normal routing priority.

All block writers hold their coordination lock.
The footer reads the block file directly, without a lock, GitHub request, or message.

## Fixed Mac checkouts and historical mirrors

`OffloadRequest` requires the copy owner and holder session.
It also carries the repository scope.
`request_from_arguments` selects the holder through `owning_session.owning_session()` before the shell session fallback.
`request_mirror` uses this supplied session without another lookup.
Busy refusals can name the unit director's session.

Offload, probe recovery, and hand-made runs use the `hold-offload-folder` action before they copy source.
The coordinator sends one byte at each SSH keepalive interval when the holder confirms `caller_wait`.
The holder releases the fixed lease on a clear order, closed input or `unreachable_wait_seconds` without a byte.

The native Mac coordinator requests a private temporary folder with `MAC_HOLD_RUN_TEMP`.
The holder removes any previous folder under the new dispatch fence and the fixed lease.
It creates the folder and adds `temp=<path>` to its confirmation.
If either end lacks this protocol, the command uses the inherited environment.
The command sets `TMPDIR`, `TMP` and `TEMP` to the same folder after the caller's assignments.
Hand-made Mac runs include these variables in the clean program environment.
If preparation fails, the runner reports the cause before any test or hand-made program starts.

Clearance removes the temporary folder after a pass, a failure or a stop from Builds.
If a child still holds the fence, the holder refuses the clear order.
Recovery or the next run then removes the folder.
After a lost connection, the holder waits for the last program to close descriptor 8.
It then removes the temporary folder and leaves the dispatch fence and saved result for recovery.
If the holder dies or the Mac loses power, the next run checks the fence and checkout for live work.
It removes the previous temporary folder only after both checks pass.
If removal fails, the holder logs one `mac_trim=` line and keeps the verdict. The next run retries removal.

The coordinator keeps the preclaim lease that excludes historical claim cleanup.
`scripts/mac_test/offload_folder_record.py` holds the checkout and record paths, checks clearance, clears the record, and retires the dispatch fence.
The holder imports `offload.py` only to recover a busy checkout.
The Mac selector in `offload_folder_record.py` checks commands and open files.
The Linux selector uses `scripts/mac_test/checkout_processes.py` to check working folders and open files.

No run copies source to the historical mirrors below `mirror_root`.
Three of them still have a registration on natedev: `cargo-liner`, `hana`, and `.claude`.
Remove them once from natedev with these steps.

1. Select the exact `RemoteMirror` registrations from `copies.remote_mirrors()`.
   Match the Mac host and the three paths below `mirror_root`.
2. Enter `copies.remote_lease(mirror)` for each selected registration.
3. Read `copies.read_remote_registration(copies.remote_record_path(mirror))` again while you hold the lease.
4. Skip the mirror if the registration is missing or changed.
5. Call `copies.remove_remote_mirror(mirror)` while you hold the lease.

A busy or unreachable mirror keeps its registration for a second run.

Each SSH target permits one claim per repository.
Native Mac and mac-linux work share this limit.
The reader keeps the saved file and fence for each old numbered claim.
An old live claim holds the repository.
When a local owner ends, the reader releases its local claim.
For each remote claim, the runner checks the saved mirror before release.

The Terminal launcher enters the numbered copy before it checks its per-run token.
Cleanup removes the token before `stop-checkout` scans the copy.
The copy stays kept if `stop-checkout` cannot confirm it is clear.
The Mac wrapper removes any old `status` file before it starts `copies.py run`.
The file path is `<scratch root>/mac-smoke-<episode>/status` on the Mac.
If SSH leaves the folder behind, `tmp_sweep.py` on the Mac lists it for vetted manual removal after its default lifetime.
The test and cleanup read stdin from `/dev/null`.
After remote cleanup, the worker reports readiness and holds the copy until it receives a newline after local cleanup.
SSH EOF before the newline stops active work and prevents a zero exit code.
The worker uses the run's `mac_run_status_grace_seconds` limit from the Mac's `production.conf` for the release wait.
If this limit expires, the worker returns a failure and lets the copy lease close.
After `copies.py run` returns, the wrapper writes its exit code to a temporary file and renames it to `status`.
The exit code includes any copy lease close failure.
After the first SSH call ends, the queue reads the status and removes its scratch folder through a separate SSH call.
The queue reads the file only after readiness and requires the first SSH call to finish without a connection error.
The second SSH call uses `probe_timeout_s` from `config/mac_test.conf`.
The queue returns 255 and keeps the run record if the connection fails or the read cannot return a valid status.
For an old scratch run, the callback confirms checkout clearance before it ends the task and removes both registry rows.
The queue removes the old run record and receipt after successful cleanup.

[Gate checkouts](gate-checkouts.md#remote-mirrors) defines the mirror metadata, lock order, recovery, process scans, registry commands, and probe behavior.
Candidate leases precede the shared scan, so a process that starts before lease acquisition protects its mirror.
The scan accepts lsof output only with exit status 0 or 1.

## Documentation copies

For a remote machine, `verify.sh doc` calls `copies.py hold --scratch` with the staged tree.
`hold` uses the `HEAD` commit when its tree is the staged tree. Otherwise it makes a private commit of the staged tree.
A step that already runs in a numbered copy and goes to a Linux SSH machine uses `copies.remote_step_source`, which always makes the private commit.
Each route prints the checkout path, and `verify.sh` reads that line.
The private index folder uses the configured `prefixes.copies-index` name through `build_folders.temporary_build_folder`.
The copy owner holds the lease until the verify shell closes its input descriptor.
Both routes use the staged snapshot.
Local rustdoc uses the Cargo target of its numbered copy. Remote rustdoc uses its mirror's build output.
The source index remains unchanged.
A pass record still requires the original staged tree identity after the step.
The token boundary, local repair rule, and step records remain in verify.sh.

### Failed probes and recovery

A failed Mac probe writes `failed_probe` in the target state folder.
The record contains an absolute deadline based on `unreachable_backoff_s`.
Old `failed` records expire at their `unreachable_until` deadline.
A missing or unreadable deadline leaves an old mark inactive.
A successful probe removes the mark and retry backoff if both records predate the probe.

While the switch of a macOS target is off, admission on natedev runs the shared host probe of that Mac every `unreachable_backoff_s` seconds.
Each completed probe sets the next probe time.
The alert probe uses no claim and writes no queue backoff or failed-probe record.
The admission state keeps the last off-switch result of each Mac.
A change from no answer to answer sends alert 76 once for that Mac. The message names the switch.
The guest has no separate return alert.
An on switch clears this alert state.
An unresolved startup or an interrupted target keeps the record unchanged.

A tool version mismatch writes `version-decline-<repository>` in the same folder.
This record stops only that repository.
Only a matching run removes it, on Linux or macOS.
A mismatch writes no target backoff.

`free-now` answers `bad` when either record stops an otherwise free target.
The answers `off`, `backoff`, `blocked`, `state` and `busy` keep their order.
A waiting step cannot reserve a bad target.
The first routing pass can use `reserve --new-step`.
A pinned step starts no recovery probe and takes no reservation during eligibility.
Its normal run probes the target and clears a successful target mark.

Each step's first eligibility read can start one detached recovery probe per target.
The probe takes the normal claim, copies tracked scripts, copies the repository tree, and probes the target.
It releases the claim after the probe or a stop signal.
It keeps repository version records unchanged.
A busy claim skips recovery.
A second step does not duplicate a running recovery probe.
The step routes without waiting for recovery.
Repeated reads from a waiting step start no recovery probe.

Target status and the Builds page show the Mac as off while its machine switch is off.
With the switch on, target status reports a current failed probe as unreachable.
The reach error shows only the last nonempty stderr line.
An idle Mac with an expired mark and no active backoff shows as free.
The next step probes the Mac.

### Disk floor recovery

`ensure_mac_disk_floor` returns `MacDiskReady`, `SweepShort`, or `SweepFailed`.
Below the required floor, it runs one shared floor sweep.
The disk probe reads free space without creating a mirror.
The offload reads free space again after the sweep ends. It logs sweep errors and uses the new reading for admission.
The per-host `floor-sweep-<host>.lock` serializes sweeps.
A direct caller that finds a running sweep waits for its result.
The sweep uses a dedicated SSH terminal. The terminal sends `SIGHUP` when the SSH connection closes.
Natedev uses the full `floor_sweep_timeout_s` for SSH.
Natedev reserves the smaller of half that timeout and the sum of its `connect_timeout_s` and `probe_timeout_s`.
It sends the resulting deadline as a Unix time when it starts SSH.
The Mac supervisor uses the time that remains at startup. It skips the sweep if the deadline has passed.
This deadline relies on the two clocks agreeing. The reserve estimates time for SSH setup and the reply.
Slow setup, clock differences, or a transport failure can prevent natedev from receiving the result in time.
On disconnect or timeout, the supervisor stops the sweep process group and waits for the sweep process to exit.
The supervisor sends a cleanup record after the worker exits. It also sends one if the deadline passed before startup.
If `SIGKILL` ends the worker, the supervisor exits with status 137 and sends no record.
Natedev reports an unsuccessful sweep without that record as unconfirmed cleanup.
Natedev also reports unconfirmed cleanup if SSH times out, loses the connection, or leaves no result.
An SSH retry waits for `floor.lock` within its deadline before it reads claims.
A standalone sweep skips an occupied floor lock and returns status 0.
The sweep publishes a complete review file with an atomic rename.
A later publication removes temporary files from writers that have exited.
Both scans report a temporary file removal error and continue with publication, including when the list path stays the same.
If the rename succeeds and the directory sync fails, a later publication by the same list keeps that path. A new SSH attempt starts a new list with a new path.
Floor rows require manual review. The removal command refuses those rows.
If another process holds the floor lock, the service skips the sweep.
Each key stays excluded until a new probe reads enough space for its disk floor.
The evidence worker reads disk space and saved mirror processes in one SSH command per Mac probe cycle.
The worker validates `mirror_root` once per cycle when an eligible step needs it for claim cleanup.
The worker reads local claims before and after SSH.
If another process holds the claim lock, the worker skips the reading and retries on the next cycle.
It attaches process evidence only to claims that match the records from before SSH.
The keys that share the reading have the same observation time.
The worker checks repository policy, session, and claim scope for each key.
The worker reports pending disk recovery while a separate thread runs the sweep.
The Mac stays excluded during recovery even when a probe reports enough free space.
When the sweep ends, the worker probes all subscribed Mac keys again.
The sweep holds no admission or claim lock while it lists output.

The sweep orders repositories by the latest file modification time or saved mirror run time.
File access times set the order of groups within a trim.
Build output in a numbered copy contributes to its repository's age.
It visits the oldest repository first.
A repository with any output used in the last `cull_idle_hours` keeps all of its target directories.
The sweep trims its Cargo groups to the repository budget while free space remains below `sweep_floor_gib`.
A repository idle for longer than `cull_idle_hours` can lose its whole mirror target and Cargo output folders under `~/build`.
The guard checks each selected entry and its parents. It refuses mount crossings, symbolic links in the path, and source trees.
It unlinks nested symbolic links without following them.
The sweep checks free space after each group or whole folder and succeeds when it reaches the floor.
After the sweep, the offload checks free space against its admission minimum.
The SSH attempt record confirms cleanup only after a successful receiver check.
`--dry-run` lists the candidates. The Natedev floor still publishes a manual review list.

Before reload, the service stops its active probe and sweep SSH groups.
This includes the Mac Linux guest probe and the SSH probe for a saved provider claim.
The service closes the shared launch gate before it stops any process group.
The gate prevents new SSH and rsync launches during shutdown.
Short local reads, including Git, can finish under their own time limits.
Short `systemd-run` launchers can submit recovery units that systemd owns.
The detached `recover-probe` helper keeps its own time limits.
Ordinary SSH and Hana evidence can wait for the claim lock.
The claim lock protects a small local record update.
The service stops the evidence controller without joining a thread that can wait on an outside lock.
The stopped controller refuses new remote commands after the lock releases.
The service joins the Mac, guest, local evidence, recovery, and priority roster threads.
The service waits for active alert senders under the sender time limit.
It can leave the later ledger update for the next service start to recover.
The replacement process ends the old threads at `os.execv`.
An interrupted sweep releases the natedev floor lock and leaves the interruption message.

`floor_claims.serve()` reads claims and mirror leases under `state.lock`.
It holds the lock of one target at a time and prints after the last lock closes.
It exits without reading stdin.
`--host` names the reading machine. A Mac gets the claims of its own target (`sync.hosts.<target>`), so a run on one Mac stops no cleanup on the other Mac.
Each other reader gets the claims of `mac` and of every target with `platform.<target>=macos`, also when `targets` does not name it.
The host name `Mac` identifies no Mac, because macOS gives it to each Mac with no name of its own. Such a reader gets the claims of every Mac.
The reply leaves out the mirror leases of the other Mac.
`read_claims()` closes both reader processes before it returns a `ClaimSnapshot`.
A lost SSH session cannot retain the state lock while the sweep runs.
An unavailable or unreadable claim reply protects all output.

The sweep takes a repository's mirror leases for one removal group at a time.
It skips a repository with a busy lease.
It reads local and natedev claims again under the lease before each removal.
The source copy, remote steps, artifact reads, fix reads, and post-fetch cleanup take the shared repository lease.
The per-run trim accepts a registered legacy mirror or the configured fixed checkout for the local Mac.
It converts the lease for that checkout to exclusive before removing output.
Both forms use the same repository budget.
The trim keeps the output if another process holds the shared lease.
The trim restores the shared lease before the caller measures the remaining output.
Mirror removal and recovery of an interrupted removal also require the exclusive lease.
Hand-made Mac commands keep the fixed checkout holder through execution and confirm the stop before clearance.
The Mac queue uses the resolved working directory on the Mac to select the lease.
The numbered copy takes the lease before allocation and holds it through release.
Copy readers also pass the lease descriptor to child processes.
A shared holder waits only for an exclusive sweep and reports the bounded wait.
Before whole-folder removal, the sweep discovers numbered copies and mirrors again under the lease. It checks their latest build times.
When that check changes a repository's age, the sweep puts the repository in its new place in the order.
After each whole-folder removal, the sweep reads the remaining repository ages again if free space is below the floor.
The sweep also holds folder and Cargo locks during removal.
It checks for open files immediately before each group or whole folder removal.
An unreadable claim or process check keeps the output.
The alert still measures folders under the configured alert roots.

| Path class | Protection during removal |
| --- | --- |
| Mac mirror targets | The per-run trim and the floor sweep hold the mirror lease exclusive during removal. |
| Cargo output under `~/build` | The floor sweep checks claims and holds existing folder and Cargo locks. |
| `mirror-remove` payload, metadata, and removal authority | `local_mirror_lease` covers the operation; the record lock serializes metadata changes. |
| A registered task clone's parent folder | An outside mirror lease survives parent removal and blocks concurrent `mirror-use`. No parent busy lock applies. |
| `mirror-receive` cleanup of interrupted removal | The mirror lease and record lock cover the old payload and metadata. |
| Natedev floor output | Existing build holds, mirror leases, process checks, scratch locks, and Cargo locks apply. |
`mirror_root.py` reads the one `mirror_root` setting for offload and sweep.
`free_now` reads local records only and starts no sweep or SSH request.

`local_mirror_lease` first takes an outside lease, then the existing sibling lease.
The outside file uses the mirror path hash and sits beside the task parent.
After acquisition, the lease compares the open file inode with the path inode.
A missing path or a changed inode causes the existing busy refusal.
When task removal deletes the parent, lease cleanup deletes the outside file before it closes either lease.
Both lease descriptors pass to remote commands.
Task removal can delete the sibling lease and record lock while the outside lease remains locked.
The sibling lease path stays unchanged, so a live lease from the old code still blocks removal.

A disk decline remains retryable through the local queue leave hook.
The step record retains disk diagnostics for idle-alert evidence.
Permanent exclusions stop remote retries.
Every claim and command still checks AWS spending rules.

### Queue claim handoff

Converted callers request placement before they claim a provider scope.
`admission_client.py place-step` takes the checkout move lock in shared mode.
It restarts Python with the lock held before it imports the placement code.
It releases the lock before it requests placement from the service.
`place-step --once` writes an `Assignment` or `LocalPlacementGranted` file.
A wait retains the episode, original queue time, run place, and priority.
Token readiness reports remain separate from fixed placement constraints.
No placement wait holds the cargo token; a local grant takes it.
A remote selection releases the unused continuation claim.

The adapter claims the assignment's target and scope under the provider lock.
Distinct known Mac repository scopes can coexist.
A whole-Mac scope overlaps every repository scope.
A definite refusal reports `ClaimFailure` before the queue decides another attempt.
An uncertain response requires inspection of the same exact identity.
It cannot start another claim or choose another destination.

`wait_claim_identity` identifies the current claim owner.
Adoption preserves the claim identity and updates the local holder under the target lock.
`submitting_session` identifies that current holder's session.
`holder_session` preserves the original job evidence.
Strict session equality prevents an unrelated session from adopting the claim.
`ClaimHolderIdentity` names the offload child.
`SubmittingOwner` remains the verify coordinator.
The service checks both lifetimes and their process-tree relationship.

The adapter consumes permission after adoption and before remote execution.
Only `FirstAuthorization` permits one execution.
Repeated consumption returns status across request IDs and service restarts.
A lost first response authorizes zero executions for that attempt.
A status response cannot recover authorization.

The adapter resolves pending claim and start children before it reports a settled dispatch path.
Provider cleanup retains the exact claim until departure is confirmed.
Owner death, SSH exit, timeout, and an empty scan cannot bypass that barrier.
Cleanup takeover grants no launch authority.
The service reconstructs uncertain execution rows from provider records and background observations.
It invokes no destructive cleanup.
The provider remains the physical release authority.

A completed command remains terminal under the caller policy.
A settled prelaunch refusal can produce a new attempt with the original queue position.
Verify can retry a busy refusal in the same episode.
A direct Mac offload reports a final busy refusal before it writes the attempt log.
It also reports the final refusal if the result write fails.
The queue ends the episode when it receives the refusal.
The provider keeps its claim and protects any pending start.
The next grant can take over a claim kept for cleanup when the provider marks it available.
After a busy refusal, the queue requests a fresh reading of the assigned Mac at once.
The queue uses the refusal time while settlement is pending and after it ends.
This rule applies before and after launch authorization.
The queue marks an older free reading as busy for every waiter on that Mac.
A newer free reading permits placement. A busy reading keeps the wait.
Blocked and disk outcomes use normal polling.
Other temporary Mac outcomes delay that target for `remote_decline_wait_seconds` (180 seconds).
Permanent declines remove only that target from further retries.

The views show each execution's host.
Unavailable process identity remains uncertain.
Unknown remote memory remains unknown and creates no local memory charge.

## Mirror refusal times

One `mirror_busy_backoff_s` key in `mac_test.conf` serves both Mac and AWS targets.
Each target stores `mirror-busy-<repository>.until` beside its unreachable backoff record.
A mirror busy refusal during copy writes this time.
The Mac idle watch suppresses idle alerts during an active mirror busy backoff.
It shows `MAC IDLE WATCH: busy for <repository> until <HH:MM>.` with the latest end time.
The watch also shows the backoff with fresh work or an outage.
If the mirror lease is busy, the caller also writes this time.
A `mirror-use` busy refusal after copy becomes `BusyMacDecline`, without a lost run.
A successful copy removes the repository's refusal time.
`free-now` reads this local record without SSH or a lock.
A live time answers `busy` only for its target and repository.
The claim and mirror lease still make the final decision under their locks.
Read access alone does not make a mirror busy.
A working directory, a mapped file, or a file open for writing still makes it busy.
Unavailable scans and unreadable lease groups keep their protection.

### Mac restart proof

Run this command from a showrunner session on natedev.
Use local checkouts and choose tests that will still run when you restart the Mac.

```bash
~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/restart_proof.py \
  --mac-repo ~/rust/cargo-liner --mac-package cargo-berth \
  --guest-repo ~/.claude --guest-module production/test_gate_checkout.py \
  --start-seconds 1800 --restart-seconds 600 --recovery-seconds 1800 --poll-seconds 5
```

Start with both machines answering and with no kept claim or machine alarm.
Restart the Mac once when the command prints `restart the Mac now`.
Unlock FileVault if startup requires it.

The proof matches the native queue row by its unique Verify command.
Before the prompt, the proof checks the saved claim for the exact native attempt.
The claim and queue authorization show that the attempt can start.
Direct evidence of native process launch is unavailable.

`PASS` requires a new boot from the same Mac and settlement of the original guest attempt.
Each original command must report a lost run or pass after the proof sees its replacement attempt on the new boot.
Both machines must pass a fresh test. No kept claim or machine alarm can remain, including an unsent outage notice.
A failure names the check and includes its last evidence.

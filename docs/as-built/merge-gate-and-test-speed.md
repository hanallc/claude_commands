# Gate and test speed

Code reviews now use the unit's persistent `review` and `review2` workers
through `assign.sh --role review`. Any pool maintenance paths described below
remain only for the pending archive cleanup; they do not dispatch new reviews.

## Failed module output

Each gate record keeps a gzip log for each failed module attempt.
The first failure keeps its log when the retry passes.
Passing attempts and attempts stopped for a hold have an empty `log` field.
The gate removes each temporary job folder after reading its output.

`gate_modules.log` gives the saved path relative to `BUILDLOG_DIR`.
The default build log root is `~/.local/state/buildlog`.
Find the path with this command:

```sh
buildlog query "SELECT run_id, suite, module, attempt, log FROM gate_modules WHERE log IS NOT NULL AND log != '' ORDER BY started_at DESC LIMIT 20"
```

Set `log` to a path from that result, then read the output:

```sh
log='natedev/logs/YYYY-MM/<record-id>.log.gz'
zcat "${BUILDLOG_DIR:-$HOME/.local/state/buildlog}/$log"
```

`gate_failure_log_kib` in `config/test_times.conf` limits the saved tail to 64 KiB by default.
The writer reads this setting for each record that has failed attempts.
The first line states how many bytes the writer cut from the start.
That line is outside the limit.
A failed log write reports an error and preserves the gate verdict.
These logs have no pruning job.
They remain until someone removes them.
Older records without a `log` field have SQL NULL in that column.

## Module start and end times

Each executed module attempt records its wall-clock start and end in UTC ISO format.
`gate_modules.module_started_at` and `gate_modules.module_ended_at` hold those times.
`gate_modules.started_at` remains the gate run's start for existing keys and window queries.
`gate_modules.folder_scans_set` and `gate_modules.content_reads_set` name rows of `gate_read_sets`.
That table keeps each distinct sorted JSON list once. The `gate_module_reads` view gives the JSON per module attempt.
The gate run row in the JSON lines also keeps each list once. Each module names its lists in
`folder_scans_set`, `content_reads_set` and `used_reads_set`: the sha256 of the JSON text.
The file `<host>/read-sets/<first two digest characters>/<digest>.json` holds that text.
A list whose file cannot be written stays in the row. An older row keeps its lists, and the index reads both forms.
A missing or changed set file is no record, so that module runs on each change.
Older records have NULL module times because they did not record them.
Results from older cloud boxes can omit these times.
A cloud row with only one of the two times records neither.
Jobs that never start also omit them.
A new index schema rebuilds from the JSON lines without changing them.

Order the latest run's module attempts with this query:

```sh
buildlog query "SELECT module, module_started_at, module_ended_at FROM gate_modules WHERE run_id = (SELECT id FROM gate_runs ORDER BY started_at DESC LIMIT 1) ORDER BY module_started_at"
```

## Module rankings

`show.py top` ranks live gate modules by median CPU time.
It keeps passed, unrestarted attempts from the selected host, checkout and time window.
It reads the checkout from the showrunner that `slowest.claude_commands.showrunner` selects by staff ID or by name.
For `--host aws`, it uses the checkout in `slowest.claude_commands.aws_checkout`.
The age limit comes from `slowest.nextest.max_age_days`.
Each module uses one attempt per run, up to `slowest.claude_commands.runs`.
The commit time of the merge base with `origin/main` orders the runs.
The newest start time breaks ties.
Runs with unknown commit times fill any remaining places.
`last s` uses the latest start among the counted runs.
`code date` shows that run's merge-base date as MM-DD in the user zone.
If the commit time is unavailable, the column shows `unknown`.
`unmeasured` lists modules without eligible records.

The report caches merge-base times by the main commit and run commit.
It checks commit availability in one Git batch, so a later fetch can change a run's order.

## Whole gate route

The gate reads the target from the bounded assignment file at `BUILDLOG_PLACEMENT_FILE`.
The assignment must match the gate's placement episode and submitting process.
The queue must confirm that the saved attempt is current.
The gate checks a supplied assignment at startup.
The assignment source key must match the checkout for `--tests-only`, `--affected`, and `--types-only`.
A failed read of the checkout key is not a changed source, so the gate reads the key a second time.
When both reads fail, the refusal gives the two reasons.
Hand tests and type checks submit their commit through the prepared copy wrapper.
If a prepared gate lacks an assignment, it requests placement and confirms the grant before it runs.
A checkpoint gate requests placement after it creates the merge tree.
An unprepared checkpoint sends the `no-handoff` fact.
The queue reads the registry to keep only the local target and Mac Linux guests.
The gate checks the grant against that request before it accepts the handoff.
The daily service requests placement for the fetched commit through `copies.py basedpyright`.
The queue checks each configured gate target's switch and lane on each pass.
An automatic gate that can use AWS waits for AWS while it is on.
A request with caller-chosen targets skips the AWS-first hold after the queue confirms producer authority.
An automatic gate can use a ready target while another target needs a reading.
The gate keeps merge writes, validation, push, promotion and nightly publication on natedev.
The local runner keeps the queue grant until the suites end.
The suites publish progress to the sidecar from the granted request.
Standalone named module tests use the same default targets as full gates.
A nested gate runs one job at a time under its parent placement.
On natedev, the queue must confirm the parent reservation and its current placement.
In an AWS or Mac Linux guest, `GATE_GUEST_PARENT_PID` names the parent gate.
The nested gate requires the existing module launch proof for that exact parent process.
An independent gate in a copy requests its own placement.
A `gate.run_named_modules` call with no queue place and no parent reservation runs `copies.py gate-step` (List 2754).
The queue then picks the machine, so a natedev lane of 0 does not hold the run.
A gate that puts its named modules on natedev itself runs them there and does not ask again.
`--promote-only` runs on natedev.
Named module results supply no pass certificate.
If the gate cannot verify a supplied assignment, it reports the reason and starts no runner.
An assignment to `natedev` runs the gate on natedev.
A gate that receives a verified AWS assignment runs the tests on AWS.
`copies.py run` passes the assignment to the copy's gate script or an installed production gate script.
The AWS route reports the result or refusal to the queue.
An assignment to `mac-linux` runs the whole test selection in the Mac Linux guest when `enabled.mac-linux=on`.
The guest streams the suite report while the gate runs.
The guest prints a failure tail when a module fails.
The final suite report can include that output again.
natedev prints each line as it arrives and keeps SSH stderr for diagnostics.
After the stream ends, natedev prints the report from the structured result when it receives one.
On failure, the report includes the failure line and each red job.
The report includes the time-limit details when the gate reaches its time limit.
On success, the report includes the pass summary.
The structured result determines the verdict, and its report can repeat streamed lines.
The nightly gate uses the guest for type checks when it finds `basedpyright` and `uv` there.
If the guest lacks either tool, the nightly gate queues a type check for the same checkout.
For a targeted run, natedev selects the affected modules once, prints the `affected:` line, and sends that module list to the guest.
The guest runs only the listed modules and does no selection. natedev refuses a guest result with a different module list.
If natedev cannot select the modules (`GraphError`), it refuses the gate and the guest does not start.
A full selection sends every module name. `--full` asks the guest for all modules.
The gate reads the guest switch after it confirms the `mac-linux` assignment.
If `enabled.mac-linux=off`, the assigned gate fails and reports the switch.
The guest test timer uses `run.time_limit_seconds`.
The guest and SSH deadlines allow extra time for setup, cleanup, and result transfer.
When the test timer expires, the gate returns the guest's time-limit report.
If the first guest probe fails, the route records a retry backoff for `mac-linux`.
The route reads and writes this record independently of the placement registry.
If the write fails, the route adds the write error to the probe failure.
`mac_test.free_now` reads this backoff now.
Queue placement will read the backoff when item 191 B3 registers `mac-linux` for placement.
After the SSH transfer ends, `unreachable_wait_seconds` in `build_targets.conf` limits the wait for the guest to prove the run ended.
This one setting is for every machine. The `mac-linux` and AWS routes read it.
The setting accepts whole numbers from 1 to 86400 seconds.
The route takes the Mac repository claim before the first SSH request.
Then the gate consumes the launch permission of its assignment (`ConsumePermission`) before the first SSH request.
The gate process is the claim holder, and the Mac claim id is the claim reference.
The queue keeps a consumed guest assignment current while the gate process lives.
So the queue places no other run on the busy guest, and the Builds page shows a guest row with machine `mac-linux`.
Until the queue confirms the guest attempt, the row shows `mac-linux (not confirmed)`.
A refused consume, or a queue that does not answer, starts nothing on the guest.
The guest run holds a separate lock. Before it can prove the run ended, the guest checks its machine ID and the checkout path from the arm step. The route also refuses the proof when the guest account in the settings differs from the armed account.
If the wait expires, the route prints `guest unreachable` with the guest alias from `ssh.hops`.
The gate returns status 80 to the caller for that episode.
The route saves the end result in the Mac Linux proof journal before any settlement report.
The route stops its own cleanup requests.
The queue can request another proof check for the saved guest attempt while the slot stays held.
The queue currently releases the Mac claim at this deadline. The guest run keeps its lock until it ends.
The queue's guestkeep change will retain the Mac claim until a later proof.
If the guest starts no test run, the route returns `GuestNotStarted`.
This covers a Mac block or busy Mac claim, a refused or unavailable launch permission, an active retry backoff, a failed guest probe and a failed arm step.
The runner writes `mac-linux run start` before it starts the suites.
A failure before that line can leave the start unconfirmed.
The gate writes a claim failure to `<assignment>.claim-failure` when it can report that no tests started.
It prints `Mac Linux guest took no run: <cause>`.
In merge mode, it undoes the merge and reports the rollback.
Status 79 identifies a refusal before tests started.
Status 80 identifies a run with no verdict or a launch that still needs settlement.
A completed AWS run with open settlement keeps its verdict and prints one warning on standard error.
A direct gate uses the same placement retry as `copies.py run`.
When the queue permits a retry, it keeps the original queue request and can assign another target.
`copies.py gate-step` uses one placement.
`copies.py run` and `copies.py gate-step` preserve status 79 or 80 if cleanup fails.
They report the cleanup error on standard error.
Checkpoint and after-merge gates treat these statuses as blocked.
The daily check records no red result for a placement refusal.
The daily check uses the same queue retry as `copies.py run`.
The wrapper tells the production owner if the queue ends the run without a result.
When `copies.py run` owns placement, it reports the claim failure to the queue on status 79.
The queue checks that the gate process ended before accepting a no-run report after launch permission was used.
An attempt can still require guest proof before the queue releases it.
On status 80, `copies.py run` requests settlement.
For Mac Linux, the wrapper needs a no-run report before it requests a replacement.
The wrapper writes the replacement assignment to the same file and runs the gate on the assigned machine.
After a prelaunch refusal, another attempt on the same guest requires a fresh availability reading.
When the queue needs a guest reading, it waits before it considers later targets in the request.
The first eligible target in registry order takes the run.
If the guest is busy, blocked, off, or unreachable, the queue considers the next target in the request immediately.
An eligible named machine can take the run while the guest is in backoff.
The queue waits at most 30 seconds for the reading.
The next queue pass uses the result or treats the guest as unreachable.
If placement fails, the wrapper reports `Gate placement blocked.` and the reason.
A confirmed test failure gives status 1.
A gate command in Merge tests uses `copies.py run --commit <sha>` with the prepared merge commit.
The command uses `{tree}` for its checkout or repository argument.
A base check uses the prepared base commit.
A copy setup failure blocks the checkpoint and reports the test log path.
The checkpoint skips the rerun and the base check after a copy setup failure.
After-merge gates use `copies.py gate-step` when they have placement targets.
The checkpoint lets `gate-step` use the default placement rule.
If the guest cannot return a result after a test started, the gate reports status 80 and gives the reason.
Each failure with a stream status names that status and the last 1200 characters of the stream standard error (`stream_report`).
If the guest returns a failure, the gate reports the guest and the failed jobs.
A targeted gate can reuse a certified test pass. The guest runs any requested type checks on the Mac.
The AWS route requires a current queue assignment and the prepared gate handoff.

When a program exits with status 0, `hand_made.py` checks each nextest stress summary in the log.
If any summary reports a failed round, a cancelled run or zero passed rounds, `hand_made.py` records and returns status 100.
Limit: only `hand_made.py` does this check. A nextest stress run that starts directly through `copies.py run` or `detached_runs.py start` keeps the status of nextest, and nextest 0.9.143 can return 0 after a failed round.

On natedev and on the Mac Linux guest, a hand made run starts its program under `bwrap` with a read limit.
The rule set is in `scripts/build_targets/mac_linux.py` (`limit_words`), because the guest runner can read only that module; `scripts/production/hand_made_limit.py` adds the natedev paths.
The program reads only the system folders, the toolchains, the cargo config and its `PATH` folders, and it writes only the checkout, the cargo registry and git folders, the cargo lock files `CARGO_HOME/.package-cache`, `CARGO_HOME/.package-cache-mutate` and `CARGO_HOME/.global-cache`, the one cargo build output folder and the attempt temp folder, which it sees as `/tmp`.
The read limit sets `RUSTC_WRAPPER` and `CARGO_BUILD_RUSTC_WRAPPER` to empty strings on both routes. It removes `SCCACHE_DIR`, `SCCACHE_CACHE_SIZE` and `SCCACHE_SERVER_UDS`. It adds no sccache cache bind. Hand made Cargo builds compile cold without sccache.
The read limit hides `~/.ssh`, the SSH agent and `~/.config/git`.
The system folders are `/nix/store`, `/usr`, `/bin`, `/sbin`, `/run/current-system` and `/etc`; a missing one is not bound.
The root of the limit is read only, and each entry under `/etc`, `/bin`, `/usr` and `/sbin` that root does not own is hidden.
The limit binds no path that holds the home folder or has a symbolic link in it, except a read only link into `/nix/store`. A checkout `target` link is bound only when it names the build folder that `cargo_folder.assigned_output` gives for the checkout. Any other output folder with a link refuses the run.
For a `cargo` run, `hand_made_limit.start_refusal` (the natedev check at the attempt start) and `NatedevRun.run` (before the program starts) call `hand_made_limit.held_output` before the limit checks the output folder, so the limit binds the target link that the steps repair. The lock of the start check ends with that check. `held_output` runs `cargo_folder.checked_step` with the program environment, the code of the wrapper `--exec-checked` route. That code makes or checks the `target` link to the assigned build folder, holds the build folder lock until the program ends, and writes the use stamp. The lock is exclusive only while the step makes the folder and the link; then it is shared, so a parallel cargo step in the checkout runs. The program also gets the lock descriptor, as the wrapper gives it to cargo.
`held_output` does the steps only when `cargo_folder.folder_step_due` gives true, the rule of the wrapper: a build subcommand other than `install`, no help or version word, no `CARGO_FOLDER_CHECKED=1` in the environment of `hand_made.py`, and no `BUILDLOG_STEP_SCOPE` equal to the cgroup folder of `hand_made.py`. A value from another scope is stale and does not skip the steps. The value option and build subcommand lists are one line each in the wrapper, and `cargo_folder.wrapper_words` reads them, so the wrapper starts no python for a word that is not a build subcommand.
With `folders.check=report`, the live value, a path outside the build folders gives one stderr note at the run start, not at the attempt start check, and the run goes on; an unassigned checkout holds no lock. With `enforce`, it is a refusal. Each other check error, and each refusal under `enforce`, ends the attempt with no run (`FOLDER_STEP_REFUSAL`).
The program has no network and no display. `CARGO_NET_OFFLINE` is `true`. When cargo exits with a status other than 0 and the last 64 KiB of its output has a cargo offline text, the attempt ends as the no network refusal. The output passes at once and unchanged.
natedev refuses a run when a path that it writes (the checkout, the cargo folders or the output folder) holds, or is in, a tool folder.
The tool folders are the repository of the checker code, the config folder, and the python path cache folder that `scripts/lib/py --cache-folder` gives.
When the first `cargo` on `PATH` is the build-hold cargo wrapper, the wrapper folder and its `lib` folder are tool folders too.
When the first word is `cargo` and its first match on `PATH` is the build-hold cargo wrapper of the checker repository, outside the checkout (`hand_made.installed_wrapper`), the check and the run take the next match that is not the wrapper (`hand_made.exec_path`), as the wrapper does in the `builds.slice` scope of the run. `run_attempt` finds this start file once and gives it to the check and to the run. The run starts that file by its path, so the wrapper does not run. The wrapper stays the start file and a program file, which the model reads, when there is no next match and for the wrapper of a unit worktree. It also stays the start file for a later word `clean`, because the real `cargo clean` can remove the assigned build folder; `checked_files` then refuses the run before the model call (`CLEAN_REFUSAL`), because the wrapper clean rule needs files that the read limit hides. For a checkout that is the checker repository, the wrapper is in the checkout, so the write path refusal below ends the attempt before the model call. A later word `cargo` reads the wrapper and each later match that is a program file. The run-start check finds the start file again with `exec_path` and refuses a different one, and names the old and the new start file. A `PATH` folder, a start file from `PATH`, a start file named with a slash that is not a checkout file, or a `PATH` match of a later word, whose real path is in a path that the run writes (the checkout, the cargo registry and git folders, or the output folder), is refused (`write_refusal`; `checked_files` finds these paths once with `written_paths`). The limit does not bind the wrapper folder or its `lib` folder.
When `bwrap` is missing or cannot set up the limit, the attempt ends as a refusal and the program does not start.

The guest route has a second request form, `GuestCommandRequest`, for a hand made run (`scripts/production/hand_made_guest.py`).
It holds one argv, the work name and the owner unit, in place of the test selection.
A hand made run comes to the guest through the `mac-linux` queue line: `fixed_mac_linux_candidate` allows the hand made command kind `HAND_MADE_KIND` as it allows a gate step.
A hand made guest run that proves no start gives the assignment back with the reason `mac_linux_no_answer`.
After natedev sends the command, only `GuestNotLocked` and `GuestRefusedCommand` prove no start; each other start failure is a start unknown, which ends the attempt and gives nothing back.
`GuestRefusedCommand` ends the attempt as a refusal and gives nothing back, as a refused word on the Mac does.
`GuestCommand` uses the same commit snapshot, Git bundle, arm, run lock and end proof as the gate.
Before the arm, natedev compares each checked file with its blob in the snapshot tree, and refuses a missing or different blob.
The request also holds the checkout path of each file that natedev read for an argv word.
`command_refusal` checks each argv word after it prepares the fixed checkout.
A failed word ends the run before the start.
The guest then prints a refused line with the attempt, and `wait_for_start` raises `GuestRefusedCommand`.
A later word that names a `main_folder` fails: python runs a `__main__` file of that folder, such as `__main__.py` or `__main__.pyc`. Natedev uses the same `main_folder`.
A word with a checked file passes. For another word with a slash, the path from the copy must have no `..` and no symbolic link in a part, and its last part must not exist.
Another later word with no slash must name no entry of the copy other than a plain folder, for example the `.lint-sweep-used` stamp.
The check uses `lstat` on each part and follows no link outside the limit. An `lstat` error other than a missing part fails the word.
For a word with no slash, each guest PATH match must be in `TOOL_FOLDERS` or be a compiled file outside the copy.
For a later word, each readable PATH match counts, because bash finds a script name on PATH with no execute bit.
The check reads PATH outside the limit; the limit `/tmp` and `/dev/shm` start empty, so the program finds no file there that the check does not see.
The guest prints a lock line with the attempt to stderr when it has taken the run lock.
A failed lock step exits with `GUEST_NOT_LOCKED_STATUS`.
The guest runs the argv under the read limit (`run_limited`), not in the gate sandbox.
The limit binds the system folders, the guest PATH folders, the fixed checkout, and the Cargo folders.
It binds the run temp folder as `/tmp`.
The program environment puts the run home, `CARGO_HOME`, `RUSTUP_HOME` and `CARGO_TARGET_DIR` in the copy, so the rest of the guest home, the other numbered copies and the main checkout are hidden.
The limit binds no path that holds the guest home (`Path.home()` of the runner).
When `bwrap` is missing or does not set up the limit (`setup_failed`), the guest prints the cause and the refused line, so `wait_for_start` raises `GuestRefusedCommand` and the attempt ends as a refusal that names `bwrap`.
Natedev keeps the end of the guest output, and a cargo failure from offline mode ends the attempt as the natedev no network refusal.
`/bin/sh` in the limit prints the start line with the attempt, then runs the argv (`START_SHELL`), so a limit that `bwrap` does not set up prints no start line.
`GuestCommand.start` returns at that line, and a stream that ends before it is a start failure with the guest output.
A stream that ends before the lock line with `GUEST_NOT_LOCKED_STATUS` raises `GuestNotLocked`, and `finish` proves no end.
The gate route still proves the end after a failed lock step.
The guest runs the argv in its fixed checkout and streams the output to the caller.
The stream sends no byte count and no full bundle after a refused delta bundle.
A current assignment to an unsupported target fails and reports the target.

## Cloud gate route

The cloud route uses one fresh Spot instance for each attempt after the user deploys the gate resources.
The route returns the existing `GateRun` and exit behavior.
The build queue enforces nine cloud slots and shows remote progress.

The route selects targeted modules on natedev.
When the gate deployment record has `source_tool_paths`, the route uploads a source pack of the tested commit and `origin/main`.
Each gate checkout uses the origin URL of the tested repository.
The worker removes the pack after the run settles.
When the record has no `source_tool_paths`, the box clones the public HTTPS URL from `clone_url` in `cloud_gate.conf`.
The route then bundles only commits outside natedev's `origin/main`.
It bundles HEAD and the current branch ref with `--not refs/remotes/origin/main`.
It uploads no bundle when HEAD is already on `origin/main`.
The request records the exact tested commit, tree, and natedev `origin/main` hash.
The box fetches the optional bundle and sets `origin/main` to the recorded hash.
The guest verifies the tree and runs only the supplied paths from that checkout.
The trial and route share `scripts/aws_target/gate_box.py`.
The boot script downloads the guest program before Python starts.
Production also downloads the request that contains the module list.
User data contains the download links instead of the program or module paths.
Production and trial use curl with signed HTTPS links for every box transfer.
The box installs basedpyright for a types-only request that names `type_dirs`.
If a remote result lacks the nightly type check, the gate queues a types-only run under the default placement rule.
The gate uses the saved placement request when the type check resumes.
A cloud result that reports a time limit ends the gate before it queues a type check.

The AWS controller wait uses `wait.sh` under the original gate PID.
`wait.sh --pid` treats Linux process states `Z` and `X` as ended.
If it cannot read `/proc/<pid>/stat`, it uses the result of `kill -0`.
The gate records its operation and checkout lock descriptors so they stay open during the wait.
When a gate owns an AWS placement, it saves the original queue request beside the assignment.
After resume, an AWS decline can use that request to obtain a replacement assignment.
Fast Track keeps its import list in the gate environment across the wait.

The route tries all public zones at `m7a.8xlarge`, then all zones at `m7a.4xlarge`.
Both sizes use one-time Spot with termination on interruption and shutdown.
Termination deletes the root volume.
A guest deadline and an independent expiry Lambda bound normal attempt lifetimes.
The route confirms termination before it releases unused cost reservation.
A launch timeout keeps the cost reservation until reconciliation confirms the outcome.

The route reports cloud setup and infrastructure failures to the queue.
The queue can reassign after settlement.
Capacity refusals first exhaust the configured sizes and zones.
A connect failure at launch means AWS did not receive the request, so no box exists.
The route then skips that region and tries the next region; it prints `Cloud gate skips <region>: <reason>`.
A running box survives a short AWS outage: the result poll skips failed reads for up to `observe_outage_s`.
Termination repeats an outage error until `termination_timeout_s` ends.
The route reports pending settlement while a launch or termination is uncertain.
A dead instance without a final result fails the AWS attempt.
The route validates source identity, attempt, modules, host, verdict, and final log delivery.
It imports the explicit `gate_run` record once into the one AWS place, `aws`.
The record keeps the box host name in `host`.
The history counts an older file of cloud gate runs under a box name as `aws` too.
See `builds-aws-target.md` for the files that the caller keeps in `cloud-gates/<attempt>` after import.
The AWS state folder retains `cloud-gate-launches.jsonl`.
Each launch call records its time, attempt, instance type, vCPUs, zone, result, error code, and reason.
The `cost_ledger_locks` field records each measured lock acquisition with `step`, `wait_s`, and `hold_s`.
`prepare_gate_booking` uses one hold for saved charges, reservation, worker ownership, and the initial cap check when these steps apply.
`prepare_gate_launch` reads the ledger once and saves the launch region and any cap check updates in one write.
The cap check applies to assigned runs.
The launch row records the elapsed time of `prepare_gate_launch` in `local_steps`.
The worker checks whether the booking can launch before it calls `run-instances`.
The worker releases the cost ledger lock before each AWS call in the launch path.
The fallback row includes pending lock samples from the worker.
Run `scripts/lib/py scripts/aws_target/aws_target.py gate-lock-timings --hours 24` to see median and p90 seconds per step.
Launch, refusal, fallback, and finish rows record the queue's tagged job record in `gate_job`.
The field contains `{"kind":"GateJobNotRecorded"}` when the job is unknown.
Older rows can omit the field.
A refusal prints `Cloud gate refused: <type> in <zone>: <code>`.
A final AWS refusal prints `AWS gate failed: <reason>`.
These lines contain no account, instance, or subnet identifier.

The shared cost ledger includes Rust charges and all gate reservations.
It checks the existing $20 daily cap, $400 monthly cap, and safety reserve under one cost lock.
It splits reservations across accounting days and months.
The defaults reserve `$0.8 × 20/60 + $0.02` for each attempt.
The scaler refreshes combined Cost Explorer charges even when Rust offload is disabled.

Sessions make no AWS calls.
A user systemd service uses the scaler profile and removes inherited AWS key, profile, and config overrides.
The user alone runs the administrator deployment command:

```sh
python3 scripts/aws_target/deploy.py up --workload gates --approve-resources
```

The existing Rust foundation stack must exist first.
The command adds the gate bucket, role, profile, security group, launch template, scaler policy, expiry Lambda, schedule, and log group.
It preserves Rust parameters and refuses a change set that changes a Rust resource.
It records a priced shared resource entry before creation.
It saves the image, template version, public subnets, and nixpkgs revision locally.
Gates boot the official NixOS image and prepare tools at boot.
A prepared gate image was built and then taken out of use, because it did not make gates faster.

| Scaler grant | Scope |
| --- | --- |
| `ec2:RunInstances` | Deployed image, template, security group, public subnets, gate profile, configured types, and Spot market. |
| `ec2:CreateTags` | Gate instances and volumes during launch only. |
| `iam:PassRole` | Gate role, passed to EC2 only. |
| `ec2:TerminateInstances` | This deployment's gate ownership and workload tags. |
| `ec2:DescribeInstances` | Regional describe scope. |
| `ce:GetCostAndUsage` | Combined cost query; AWS requires wildcard resource scope. |
| `s3:PutObject` | Gate source, request, and artifact prefixes. |
| `s3:GetObject` | Gate artifact, source, and request prefixes. |

The guest reads source and request objects.
The scaler signs box uploads under `artifacts/<attempt>/`; the guest role has no S3 grants.
The expiry role terminates only gate-tagged instances and writes only its function logs.
The gate bucket blocks public access, requires HTTPS, encrypts objects, and removes old artifacts.

`config/cloud_gate.conf` supplies these values through `conf.py` at use:

| Key | Default | Purpose |
| --- | --- | --- |
| `machines` | Four CPU types | Read each type's kind and vCPUs. Use list order to break a price tie. |
| `test_machines` | Two enabled GPU types and one off | List the trial types and their vCPUs. Add `off` as the fourth word to disable a type. |
| `cap.trial` | `1.00` | Limit each test machine trial's Spot price in USD per hour. |
| `trial_module_limit` | `9` | Limit the module count of one paired trial. |
| `lifetime_minutes` | `20` | Bound preparation, tests, and result delivery. |
| `root_gib` | `40` | Hold the disposable system and checkout. |
| `cap.claude-aws.claude_commands` (`build_targets.conf`) | `0.80` | Limit the Spot price and cost reservation. |
| `attempt_allowance_usd` | `0.02` | Reserve storage, IPv4, and transfer charges. |
| `log_push_s` | `5` | Send progress logs. |
| `result_poll_s` | `2` | Check remote results. |
| `unreachable_wait_seconds` (`build_targets.conf`) | `600` | Mark an assigned run as `unreachable` and stop its box after this many seconds without a new log. Paired trials check the EC2 state. |
| `observe_outage_s` | `180` | Keep polling a running box through a short AWS outage. |
| `launch_reply_tries` | `2` | Recover an uncertain launch reply. |
| `api_timeout_s` | `30` | Bound each scaler API command. |
| `termination_timeout_s` | `120` | Bound termination confirmation. |
| `module_time_limit_s` | `1800` | Bound each test module. |
| `artifact_days` | `7` | Remove old S3 artifacts. |
| `log_days` | `7` | Remove old Lambda logs. |
| `expiry_schedule_minutes` | `1` | Check expired instances. |
| `expiry_timeout_s` | `30` | Bound each expiry invocation. |
| `expiry_memory_mib` | `128` | Size the expiry function. |
| `shared_usd_per_month` | `1` | Price shared gate resources before creation. |
| `credential_file` | `~/.config/aws-build/credentials` | Select the service's private scaler file. |
| `packages` | List in `config/cloud_gate.conf`. | Prepare tools for cloud gates and paired trials. |

The list includes bubblewrap for tests that need a sandbox.
The existing `aws_target.conf` supplies the profile, region, placement, accounting settings, and shared limits.

Fake AWS tests cover launch order, lost replies, restart recovery, expiry, termination, result validation, fallback, and concurrent cap reservations.
They also cover exact bundle delivery, local targeted selection, service isolation, record import, deployment parameters, and IAM resource scopes.
No test needs live AWS.

## Private account fixtures

`staff_test_support.py` redirects fixture sessions away from real account folders.
A real account folder is a direct child of the login home with a name that starts with `.claude` or `.codex`.
The login home comes from `pwd`, independent of `HOME`.
`fixture_account_home` compares the absolute lexical path and the resolved path.
This covers relative paths, `..` paths, symlinks, and real account folders that are themselves symlinks.

At import, the helper redirects real `CLAUDE_CONFIG_DIR` and `CODEX_HOME` values into one private temporary folder.
It keeps other folder values unchanged.
Child processes inherit the selected folders.
The private folder keeps each matched account folder's name.
The import makes no folder: the first fixture that writes makes it.
A gate, `module_run.py` and `-m unittest` start the run before the import, so the private folder is below the run folder.
The helper removes it at exit. After a stop, the cleanup of the run folder removes it.
A test file that starts as a script imports the helper first, so its private folder is in the temporary folder of the caller.
A stop after a write leaves that folder.

`_fixture_session_path` applies the same rule at call time, including an explicit Codex home.
It only computes a path.
Both `fixture_session` and `transcript_fixture` prepare the private file location.
A Claude write changes `CLAUDE_CONFIG_DIR` only when the folder moves.
`fixture_session` sets `CODEX_HOME` to the same selected Codex folder.
Readers use those variables to find the fixture transcripts and backend evidence.

Tests that write through another route supply their own private account folders.
The rule redirects fixture paths; it does not refuse a test operation.

`test_review_launcher.py` copies the real agent wrapper and its relative dependencies into the fixture.
These dependencies are `claude_account.sh`, `claude_result.py`, and `lib/nix_env.py`.
The wrapper therefore runs the fixture's assignment gate.

An external audit hook observes writes into real account folders.
Its `sitecustomize.py` shadows `pathlib` and disrupts `test_fn_length` and `test_repeat_guard`.
A run under that hook measures writes only; it does not establish a complete test pass.

## Model registry regression tests

The [model registry](agent-registry.md#configuration-lifetimes) defines the configuration lifetimes.
The regression tests observe complete operations and child processes.

| Test | Observation |
|---|---|
| `test_resolve_reuses_the_stored_role_and_live_model_identity` | Worker reuse reads the registry zero times with both operation snapshots cleared. |
| `test_inherited_editor_writes_without_catalog_sync` | An inherited editor saves its row with one registry read under the lock. |
| `test_sync_codex_catalog.sh` | Lock contention produces no registry reads; an acquired lock permits reads before an invalid cache fails. |
| `test_failed_catalog_sync_warns_and_returns_the_current_configuration` | Both fresh factories warn after sync failure and return the current path and text. |

The fixtures give catalog sources fixed times and private paths.
Shell fixtures use `touch -t` to control those times.
Scratch reverts establish that each test detects its corresponding defect.

## Unit configuration fixtures

The [unit configuration writer](showrunner-automation.md#unit-configuration-formatting) owns formatting and publication.
Its `run_taplo` alias keeps the formatter independent of a fixture's replacement for `subprocess.run`.
The launcher fixture replaces non-Git commands; the formatter still runs real taplo.

## What it is

`scripts/production/gate.py` merges a checkpoint into the production's merge branch.
It tests all modules before it pushes the merge.
It discovers every `scripts/**/test_*.py` module outside `__pycache__`.
In a Claude session, start a unit's affected gate as a [detached run](#targeted-tests).
Start `--tests-only`, `--module`, `--types-only` or `--affected` from a clean worktree.
The gate submits the worktree's `HEAD` through `copies.run_copy` and returns the run's exit status.
The gate asks you to commit first if the worktree has uncommitted changes.
The submitted command uses `--repo '{tree}'` for the prepared checkout.
`copies.py run` uses the prepared checkout's gate when the command names an installed gate script.
`./scripts/lib/py -m scripts.production.gate` accepts the same options.
`build_steps.command_job` reads these command forms for the memory feed and copy lease names.
It names integration, promotion, type checks, all tests, affected tests, or selected modules from the arguments.
Targeted tests select modules by direct imports, file tokens, stated modules, changed test modules, and folders of changed Python source files.
File tokens can occur in a test or its imported test-support modules.
A changed shell script (a non-Python file under `scripts/` that ends in `.sh` or has an execute bit) also selects the tests that name any script that calls it, directly or through other scripts.
A script calls another when it names its path by the test rule, by a token that ends in `/` and the full path, or by a token that ends in `/` and the name in the same folder (`"$SCRIPT_DIR/board.sh"`).
Python files are not callers in this rule.
The integrate and test all jobs use all modules.
Merge and tests-only runs skip basedpyright.
The daily `--types-only` run checks all of `scripts`, including hooks.
The queue reservation and the runner governor use separate configuration keys.
Gate startup checks recovery records for dead gate processes across checkouts.
Checkpoint runs use the default SIGTERM disposition so the next gate can recover their rollback records.
During an assigned AWS run, the gate reports settlement for the exact claim before SIGTERM or SIGINT ends the gate.
The AWS route keeps the checkpoint rollback record available for recovery.
Other gate modes run cleanup before SIGTERM exits when the default handler is active.
The cleanup scope covers suite setup and any CPU pool that the caller opens separately.
The gate preserves an existing SIGTERM handler.
The gate defers SIGTERM until suite folder cleanup and the recovery record update finish.
After cleanup, the gate exits with SIGTERM.
Successful recovery removes a record if it names no retained folders.
Recovery reports retained folders for manual removal and keeps their finished record.
The scanner skips finished records on later runs.
If recovery refuses a record from another checkout, the gate reports its path and reason on stderr.
Each gate process reports a refused record once.
The gate keeps that record and checks the remaining records.

Run `./scripts/lib/py -m scripts.test_times.gate_record ROOT` from the checkout to read the suite folder report.
The command reads direct suite folders with leases under ROOT.
It prints one JSON line per folder and leaves the files unchanged.
The join uses the path, PID, process start, and boot identity.
The report checks the lease owners before it reads the log.
It reads only complete lines.
If a log shrinks or changes identity during the scan, the command reports the change and exits with status 1.
A change to an unfinished tail also stops the report.
A matching start without an end shows `running` if the current process matches the lease owner.
Otherwise, a matching start without an end shows `killed`.
A missing start, incomplete owner identity, or changed directory identity shows `no record`.
Use kernel or earlyoom logs to identify the cause of a `killed` outcome.
A recovery refusal in the gate's own checkout stops the gate.
A clean tree with a recorded full pass on this host reuses its test modules.
Test modules use `builds.slice` scopes when available.
A descriptor variable name ends in `_FD` or `_FDS`, or contains `_FD_`.
Gate jobs keep only the descriptor numbers that the gate passes to the child.
Gate jobs drop the systemd socket count `LISTEN_FDS`.
On Linux, the gate passes its source descriptor to test modules for interpreter startup.
After the parallel pass, up to eight failed modules run once more, alone.
A rerun runs only the failed tests of its module when each failure is inside a named test.
The final test results decide the gate.
On Linux, `module_run.py` adopts orphaned test processes in a separate parent before it imports test code.
The parent reaps adopted processes while the test child runs.
After the test child ends, the parent kills and reaps every remaining descendant, including processes in separate sessions.
SIGTERM, SIGINT and SIGHUP also start this cleanup.
The runner preserves the test child's exit status or the signal that stopped the runner.
Timing records retain test execution and interpreter startup costs; they exclude the parent's final process cleanup.
Other platforms retain the single-process runner.
A SIGKILL of the parent prevents this cleanup.
The module time limit sends SIGTERM first, so the cleanup runs.
On success, the gate pushes the merge branch.
With `--promote`, it also advances main in `~/.claude`.
On failure, it undoes the merge and prints the failed suites' output.

**Managed test processes.** `scripts/lib/process_supervisor.py` gives each managed test process a guardian. It starts cleanup when the owner's pipe closes, including after SIGKILL.
Linux guardians adopt orphaned descendants, including descendants in new sessions.
The guardian waits up to 10 ms on the owner pipe between checks for exited children.
It reaps exited children while the owner pipe stays open, even after the workload exits.
When the owner pipe closes, the guardian kills and reaps its remaining children until none remain.
macOS guardians rescan their session for a bounded time. A detached session needs a registered guardian to take part in cleanup.
Each registered macOS guardian reports its result through a private pipe. A launch that fails before the guardian starts reports cancellation.
One deadline covers all cleanup steps. The guardian reports failure if it reaches the deadline.
`launch` takes `pass_fds` and `bufsize` as `subprocess.Popen` does. `run` starts a managed process, waits up to its timeout, and returns a `CompletedProcess` with text output.
`ManagedProcess.wait` is safe in two threads, as `subprocess.Popen.wait` is: one thread reads the status, and the other gets the saved status.
`ManagedProcess.stop(grace)` sends SIGTERM to the workload group, waits up to `grace` seconds, then closes the guardian.
`ManagedProcess.exit_watch()` opens an exit watch on the running workload. A workload that the guardian reaps first gives a watch that returns at once.
`process_group.watch_process_exit(pid, command)` gives the pidfd or kqueue watch for any PID; `watch_group_leader_exit` uses it for a `Popen`.
The AST test checks isolated launches in test files and their support files. Each exception names one call and gives its cleanup reason.

**Build-hold guard tests.** `scripts/hooks/test_build_hold_guard.py` calls the real Python hook entry point in-process for command parsing and hold decisions, restoring stdin, environment and import paths for each call. `build_hold_guard_test_support.py` copies the existing hold fixture's class seed into a private case directory at the same path for each test. Real subprocess tests retain the shell front's no-Python fast paths, byte-for-byte stdin/output/status relay, lazy imports, malformed input, and shell-to-reader integration. No production hook or hold decision is replaced, and no clock or wait budget is shortened.

**Build-hold tests.** `scripts/build_hold/test_build_hold.py` uses a class fixture seed copied into the same private path for each test. `build_hold_test_support.py` invokes the real argument parser and command handlers in-process for holder-state checks, while shell wait status, detached recording, lock ownership and child reaping retain real processes. Record assertions wait for recorder threads and the child-lifetime FIFO to finish instead of polling log files. Real recorder output and every original assertion remain covered.

**Mac memory retry tests.** The four cases formerly grouped in `test_verify_mac_memory_retry.py` run by outcome: a second busy decline (`memory_retry`), a successful Mac handoff (`memory_handoff`), an excluded Mac (`memory_excluded`) and a permanent decline (`memory_decline`). They reuse the committed Mac fixture's class seed, interpreter cache and event waits through `verify_mac_memory_retry_test_support.py`; each class restores its private seed at the same path. The real Bash retry, admission and process boundaries and every original assertion remain exercised.

**Dev-feature verification tests.** `test_verify_dev_features.py` covers feature merging and malformed values, `test_verify_dev_features_defaults.py` covers absent and empty settings, and `test_verify_dev_features_execution.py` covers nextest and final. Each module restores a class-level private workspace and tool seed through `verify_dev_features_test_support.py` and the existing example-workspace fixture. The seed declares its supplied toolchain and 64 GiB build budget, keeping host Nix discovery and memory admission budgets outside feature composition. Tests still run the real Bash check, nextest and final routes and assert exact Cargo arguments; malformed-value variants retain the real embedded parser. Existing consumers of the support functions keep their original behavior.

**Production lifecycle tests.** `test_production_lifecycle.py` restores a private Git origin, checkout and tool seed at the same paths for each test. `production_lifecycle_test_support.py` invokes the real lifecycle CLI in-process with its environment, working directory and import-time state restored for each call. Git pushes, rejection hooks, linked worktrees and external commands still run as real processes; a CLI parity case compares subprocess status and output. No production behavior, timing bound or original assertion is replaced.

**Offload cleanup tests.** `test_offload_cleanup.py` keeps the real sh/zsh cleanup and selector protocols; the results, leftovers and takeover modules cover the command outcomes. `offload_cleanup_test_support.py` copies a private Git and tool seed at the original paths for each case and creates fresh FIFO descriptors. Ordinary calls reuse the existing in-process CLI helper; claim-owner exit, streaming and timeout cases retain real subprocesses and the two-second timeout assertion.

**Gate suite tests.** `test_gate_suites.py` checks discovery, isolation, deadlines and reporting.
`test_gate_suites_cloud.py` checks cloud selection and pass publication.
`test_gate_suites_jobs.py` checks whole-machine, named and nested jobs.
`merge_gate_suites_test_support.py` gives these three modules a shared tool runtime per class.
The resources, tripwires, reruns, types, signals and admission modules each run independently.
`gate_suites_test_support.py` reuses the committed class seed and gives each test a private copy.
It starts Python directly for module jobs and uses directory events and process descriptors for synchronization and cleanup.
Admission calculations need no Git fixture.
Signal, process group, memory growth and timeout tests use real children.
The tests control the timeout clock and the rate of memory growth.

`discover_test_modules` finds every `scripts/**/test_*.py` file outside `__pycache__`, in path order. The first folder under `scripts/` is its suite; a test file directly under `scripts/` is refused. `test_module_name` keeps the path within the suite in timing keys, results and log lines. Retries keep the original job path, so a nested failure reruns the same file. Job kind is independent of suite name: a test suite named `types` still runs unittests, and the type check has its own job kind. Discovery tests check real regression paths and nested retries.

**Claude launcher tests.** `test_assign_claude*.py` run the real `assign.sh` path with a private Claude binary.
The fixtures restore private run, claim, staff, transcript, and configuration files.
`test_claude_worker.py` covers the coordinator's launch, delivery, completion, and cancellation behavior.
The cancellation case permits a closed gate socket after SIGTERM.
The completion case retains its strict socket send.

**One test hang guard.** Tests import `TEST_HANG_GUARD_SECS` and `LauncherHangGuard` directly from `scripts.lib.test_hang_guard`. The shared limit is 600 seconds. At a hang, the guard prints the process tree of the test. Each row gives the state, CPU seconds, wait channel, signal masks (pending, blocked, ignored, caught) and write calls. `scripts/lib/test_one_hang_guard.py` parses every Python file under `scripts/` and refuses local assignments or imports through other modules. Each refusal gives its path and line. Fixture script text is data and can receive the shared value through a placeholder. Expected events use the shared guard; negative observation windows, product timeout settings and elapsed-time assertions keep their behavior.

## How it works

### Targeted tests

During an account move, Claude's shell cleanup sends SIGTERM to the background process group.
A detached gate runs in a separate process session and continues after the move.
The supervisor uses the caller's staff ID to send the result message to the current session.
The log is beside the run record in `<run folder>/detached_runs/`.
When a detached run ends, cleanup restores missing owner permissions on the user’s folders in its private `TMPDIR` before removal.
Cleanup stops before removal if it finds another mount inside that folder.
The record and the log of a finished run stay for `finished_director_run_keep_seconds` (24 hours) after the run ends, also for a run of a worker.
After that time, pass close or the next start in that folder deletes each delivered run's record and log.
The gate result stays in buildlog `gate_runs`: the commit, tree, status, selection and module count.

A Claude session uses this form: a unit director, a showrunner or a worker.
Set `RUN_FOLDER` to the unit director's `SESSION_DIR` or the showrunner's `STATE_DIR`.
A worker's run always uses its own run folder, so `--session-dir` has no effect for it.
A terminal caller can run `./scripts/lib/py scripts/production/gate.py --affected` directly.
Run this command from the `claude_commands` worktree root.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/agents/detached_runs.py start \
  --session-dir "${RUN_FOLDER}" --kind python-tests --label "Affected gate" -- \
  ./scripts/lib/py scripts/production/gate.py --affected
```

`SuiteMode.TARGETED` enables selection and takes the `test-affected` admission step.
`SuiteMode.GATE` runs all modules and takes the `gate` step.
Both modes accept `--full` because existing repository callers use it.
AWS and Mac Linux requests send the mode value, `gate` or `test-affected`.
The live AWS worker checks the mode before any AWS call, including for named modules.
The worker refuses any value that `SuiteMode` does not accept and tells the caller to merge main first.
Before a launch, `cloud_gate_run.accepts_suite_mode` reads the candidate's `SuiteMode` source.
A candidate without the value gets a final refusal from `cloud_gate_run.old_candidate_reason`, which ends "Merge main first."
The queue treats both AWS refusals as final and gives the caller no replacement assignment.
The caller receives the refusal while the queue retains the AWS claim for any pending cleanup.
The worker prints the refusal to the caller's log before the controller stops.
If the queue cannot read a worker result or parse it as JSON, it ends the run with the error.

The queue model reads `config/build_steps.conf` once through `read_step_names()`.
Its `StepNames` value supplies names without file reads during rendering.
Queue tables and cards use `[names]`; `test-affected` has the shown name `test affected`.
Other step IDs keep their display text.
Sentences use `[prose]`, then the shown name as a fallback.
The step column fits `test affected`.
Build holds apply to both entries, with the configured exemption for named module runs.
Temporary folders use each step's prefix from `config/build_folders.conf`.

Each `gate_run` record carries `step`. Old records retain an empty step in the index.
A dirty checkout writes up to 50 `dirty_paths` and the total `dirty_path_count`.
The runner prints the path count.
This record changes no selection and refuses no run.

### Gate time limits from history

The targeted time limit reads all selected module keys in one SQLite statement.
For each key, it takes up to `slowest.claude_commands.runs` positive wall times from passing attempts without a hold restart.
The parent run must pass on the same vCPU count, without an abort or a reused selection.
The module index orders samples by run start, run ID, and attempt, newest first.
The indexer copies the run start into each module row.
SQLite reads these samples from the module index and checks run eligibility in `gate_runs`.
The limit still uses the greater of the largest module median and the sum of module medians divided by the job count.
The first module without a sample ends the history read and disables the limit.

The full gate limit uses passing full gates at the same vCPU count and job count.
Its partial index requires a positive module count and a positive wall time.
The limit excludes runs that contain only the `types` suite.
The trend report lists these runs under `type check alone runs` for each place.
It counts runs with both tests and type checks under `full suite runs`.

The trend report calculates AWS costs from run IDs when it prints each table.
If the first booking is absent or missing, the report reads the part bookings from `boxes` in the saved result.
For a split run, it adds each box’s applied hourly rate times its lifetime in hours and its gate allowance.
If any part lacks a price or confirmed termination, the report counts the entire run as missing a cost record.

Both limits multiply the calculation by `gate_time_limit_factor`.
The gate writes one line to the shared limit record when this deadline stops work.
A CPU-slot wait that reaches the deadline uses the same stop.
For AWS, the controller on natedev records the stop when it accepts the box result or creates a deadline result.
A request that expires before launch uses the cloud request lifetime limit.
The build queue client writes one line when its configured `unreachable_limit_seconds` stops or refuses work.

### Indexes outside the schema hash

`UNHASHED_INDEXES` in `scripts/buildlog/index.py` lists the indexes that are not in the schema hash.
The next index update adds a missing one to the current file, so the file is not built again.
That update holds the update lock until the index is complete. Other updates wait for the lock.
A reader gives the same rows without these indexes, but it reads more data.

- `gate_modules_passing_history` and `gate_runs_passing_history` serve the gate time limits.
- `steps_cost_window` holds each field in `COST_STEP_COLUMNS`. The cost query selects the same list, so the search does not read the large step rows.
- `tests_failed` holds only the failed and timed out tests.
- `gate_runs_cloud_files` names the log files that hold cloud gate runs.
- `steps_first_event` and `calls_first_event` give the first event of each monthly log.

### The gate script

**Invocation.** `gate.py --merge-branch B --unit-branch U --checkpoint C --previous-checkpoint P --unit NAME --phase LABEL [--production <showrunner name>] [--change-review LIST] [--repo/--checkout DIR] [--body TEXT] [--promote] [--promote-only] [--main-repo ~/.claude] [--full]`.
The six merge flags are required for a checkpoint merge.
Use `--tests-only` for a merge-line test run and `--affected` for a unit test run.
Use one `--module <suite>/<module>` for each module with `--tests-only` or `--affected`.
Give each path relative to `scripts/`, for example `lib/test_x.py`.
`copies.py run` refuses a named gate without a test mode before placement.
The check before placement reads `scripts/production/gate.py`.
The check accepts `.` path segments and an optional `{tree}/` prefix.
These forms use the gate parser from the prepared source.
Absolute launchers at these paths use the gate parser from the launcher's checkout.
Revisions without the validation entry point check arguments when the gate starts.
Omit the inner `--repo` option or use `--repo .` or `--repo '{tree}'` to select the numbered copy.
`gate-step` replaces `{tree}` with the prepared checkout path before validation and launch.
The early check resolves only the named module paths in the snapshot.
A standalone named run on natedev waits for the build hold to clear and takes one local admission reservation.
The queue names a verified pre-merge test `pre-merge test`.
The direct checkpoint command can still merge and push its branch.
A named run on natedev uses the build hold exemption for the unit in `lanes.exempt_unit`.
A named run on natedev uses a live ancestor's reservation when they share the admission queue or CPU pool.
It reads the reservation from the state folder in the grant and checks that release has not started.
The child runs one module at a time and takes no additional CPU slot.
The Builds page shows the run while it holds the reservation.
The reservation counts as one run under `lanes.natedev.claude_commands`.
Modules share the CPU slots and use the memory governor.
A failed module can run once more alone.
A named run on natedev has no time limit.
On `mac-linux`, `run.time_limit_seconds` limits each module and the full run.
Named runs on natedev or `mac-linux` create no gate record.
For a full or `--affected` run on `mac-linux`, the controller records both passing and failing guest results.
The gate passes the record selection, `full` or `affected`, to the guest route (List 1006).
It saves module times and Mac load readings in `${BUILDLOG_DIR:-~/.local/state/buildlog}/mac-linux/YYYY-MM.jsonl`.
It saves failing module output in `mac-linux/logs/YYYY-MM/` under the same Buildlog root.
The guest record omits the vCPU count, so the shared time-limit history skips it.
The controller imports a `gate_run` record for a completed prepared named gate on AWS.
Named runs create no pass certificate or passed-tree entry.
The merge checkpoint uses this form to verify a failed module on its base. See [showrunner automation](showrunner-automation.md).
`--promote-only --merge-branch B` promotes the pushed branch to main without merging or testing.
`--production` defaults to the calling showrunner's production, read from its update timer.
The gate refuses a merge when it cannot find a production.
After the last promotion step, it adds rows only for merges on `origin/main`.
It prints `Change review: N row(s) added to <list>: C25–C27`, then each row.
A line with `after <step>` waits for the completed `live` step.
The session runs `change_review.py live --merged <hash> --step <step> --repo <checkout> --production <showrunner>`.
A refusal prints `REFUSED: <reason>` to stderr and exits 1.
`GateArguments(argparse.Namespace)` defines the arguments; each refusal raises `GateRefused`.

**Refusals before merging** (`gate.py`):

- The checkout has tracked changes. The status check ignores untracked files.
- The checkout is on the wrong branch.
- The pre-merge tip has changes beyond `origin/<merge branch>` other than local production doc commits.
  `check_local_doc_commits` accepts single-parent commits whose subject starts with `production(`.
  `add_unit.commit_paths` records unit briefs, changes from briefs to plans, and completed demotions.
  On a separate merge branch, the gate prints each local commit and pushes it with the merge.
  The gate keeps these commits if it reverses the merge.
  On `main`, the command builds the commit on `origin/main` and pushes it under the main push lock.
  The live checkout advances to the published commit after the push.
  Fetches use explicit `+refs/heads/X:refs/remotes/origin/X` refspecs.
- The checkpoint is outside the history of `origin/<unit branch>`.
- The previous checkpoint is outside the history of the checkpoint.

**Merge.** The gate runs `git merge --no-ff --no-overwrite-ignore`.
The message uses the subject `Merge <unit> <phase> (<checkpoint>) into <merge branch>` and the text from `--body`.
If a conflict occurs, the gate names the conflicting files and rolls back the merge.
A merge fails if it would overwrite an untracked file.

**Run, then check before push.** `run_gate_suites` runs the tests.
The gate checks that HEAD still names the tested merge and that `origin/main` is an ancestor.
It checks for conflicts with live files before it pushes and prints `Pushed <branch>: <short hash>`.
A checkpoint rerun accepts the same checkpoint, exact merge commit and original parents.
The remote branch must still be an ancestor of the original base.
The rerun tests the merge again and uses a push recovery record separate from the test pass ledger.

**Red, errors and signals.** A red suite or an error after the merge calls `rollback_merge(repo, baseline)`.
It checks the recorded merge and uses `git read-tree` to restore the index and worktree to the baseline.
A prepared `git update-ref` transaction guards HEAD until the tree update finishes.
If tracked changes block the tree update, it restores the affected files to the merge tree and tries again.
If rollback still fails, it reports `merge NOT undone; merge commit <hash>; blocking files: ...`.
After SIGTERM or `KeyboardInterrupt`, the gate keeps the pending rollback in the recovery record.

**Showrunner checkpoint checkout.** `merge_checkpoint.py` keeps one private gate worktree per repository and serving merge unit.
The gate path is `<worktree root>/<repo word>/<merge unit>/gate`.
Productions served by the same merge unit reuse the gate when their checkouts share a Git repository.
The gate records the Git common directory and merge unit name as its owner.
A production without a serving merge unit keeps its own gate under the production name.
Each production keeps its own green records in a shared gate.
When the gate opens its checkout and finds no [worktree record](worktrees.md), it writes one with the build folder of the gate. The branch field is empty.
A readable record with other values stays, and the gate prints one line. The gate writes an unreadable record again. A problem with the record does not stop the open step.
Each cleanup keeps the checkout, because its Git directory has the owner file.
The gate starts from the showrunner's committed merge branch tip and fast-forwards if origin is ahead.
The command fetches the merge branch, then resolves checkpoint revisions in the invocation checkout.
The command saves a creation intent before the shared checkout service registers the detached gate with a Git worktree lock.
If creation stops before it saves the owner record, the intent and the matching Git worktree lock prove ownership.
The command refuses an unowned worktree and preserves its files.
The gate checks checkpoint ancestry and runs merges and tests in the private worktree.
Validation can test a formatter commit in a private copy and fast-forward the gate to that commit.
`MERGE_CHECKPOINT_GATE_ROOT` sets the gate path to `<root>/<owner name>`.
A failed or stopped run before publication leaves the showrunner checkout and origin unchanged.
A rerun starts from the showrunner tip unless the retained gate has a matching exact green record.
The push names the tested commit, with the approved exception for a settings-only main move.
After a push, the showrunner checkout fast-forwards only if it is clean and its tip is an ancestor of the pushed commit.
The update checks HEAD and the old branch tip before it updates the named branch.
If the checkout cannot fast-forward, it stays in place and the gate reports the reason.
After it releases the main push lock, the gate sends the showrunner one message for each reason per merge run.

**Build holds.** SharedMachine waits before jobs, merging, and promotion while another session's natedev hold applies.
The gate uses `build_targets.caller_holds_only_own`, so the sole holder runs at once.
The gate checks the hold before each new job.
A job stopped by a signal during an applicable hold returns to the front of the queue.
It runs after release without using a failure rerun.
A signal without a hold fails the job; the module time limit still applies.
An empty hold directory starts no subprocess.
One line names the holder when a wait starts; another reports the wait when it ends.
`Gate tests:` excludes hold wait; a separate line reports that wait when it exceeds zero.

**Passed trees.** `${GATE_PASSED_DIR:-~/.local/state/gate}/passed-trees.jsonl` has one JSON line per passing run, with `kind: full` or `kind: affected` (a legacy record without `kind` is full). Fields are `tree` (`HEAD^{tree}`), `commit`, `at` (UTC), `host`, `checkout`, sorted `suites`, and `source` (`tests-only` or `checkpoint`). Full passes also record `reason`; older records without it remain valid. The checkout must have an empty `git status --porcelain`, including untracked files; ignored files do not count. It must still be clean with the same tree after the run. Failed runs and reused results add no record. Each append uses one write. A read or write error prints one reason and leaves the gate result unchanged; a ledger unavailable at lookup makes all modules run.

Before modules start, a clean checkout can reuse the most recent full record for the same tree, host, and sorted suite names.
Affected records certify neither reuse nor a selection base.
Commits and checkout paths may differ.
The runner prints `tests reused from <short tree> (<user-zone time>, <source>, <checkout>)` and marks each suite `OK reused`.
Explicit type checks, settings, ancestry, production doc checks, and change-review checks still run.
A dirty tree records no reusable pass.
Without exact reuse, a targeted test selects affected modules as described below.
`--full` bypasses reuse.

An added or removed test folder changes the ledger suite set and prevents reuse of a pass with another suite set.

**Affected modules for targeted tests** (`scripts/production/affected_modules.py`).
The certified base is the newest full record on this host with the complete suite set and an ancestor of `HEAD`.
Other candidates are the merge bases of `HEAD` and the origin refs in `landing_branches` in `config/gate.conf`.
These branches hold commits that passed the integrate job.
The selector uses the candidate with the fewest changed paths to `HEAD`.
A tie keeps the certified base first, then the branch order in the config.
The selector ignores missing refs and refs without a common ancestor.
A landing candidate can replace a missing certified base.
The changed set includes changes from the base to `HEAD`, plus dirty paths.
A static Python graph selects a test module under five rules:

1. The test module changed.
2. The test module directly imports a changed Python file.
3. The test or an imported `*_test_support.py` module names a changed file through tokens.
4. The test module shares a folder with a changed non-test Python file and names its stem as a whole word.
5. The test or its test-support module uses `module_budget.loaded_modules`, and a script that it directly imports names a changed Python module by its dotted name.
   A changed package file counts when the script names a module of the package.

A change to a file in `TEST_RUNNER_FILES` (`scripts/lib/python_startup/sitecustomize.py`) selects each test module.
The test runner or the Python startup loads these files in the test processes.
`affected_report.py` shows this reason as `test runner file`.

The third rule follows imports only through `*_test_support.py` modules.
A whole path token matches any changed file, including a repository-root file.
A base name token also matches when the source shares the file's folder or contains that folder's name as a token.
Repository-root files require a whole path token.
The rule uses cached tokens and imports for Python and non-Python changed paths.
Configuration selection keeps its existing rule.

The fourth rule counts names in imports, strings, and comments.
Removed source files also count.
The selector reads that text only when no earlier rule selects the module.

Only test modules have graph rows. All Python paths can resolve imports.
A removed Python file uses import facts from the base.
A syntax error in a test module requires a full run. Non-test syntax errors do not block selection.
The selector reads source without importing or evaluating it.
The cache holds imports and complete path tokens for each test-module blob.
The gate state folder stores each version pair in `affected-module-facts-<format>-<extractor>.sqlite` with a matching `.lock` file.
The selector checks both versions inside the database before it uses the facts.
Older files stay in the folder for manual removal.
The selector keeps cached facts for the current tree and its base tree.
The current and base graphs share one cache read and one cache update.
The selector extracts missing base facts only when it builds the base graph for a removed Python file.
The parent reads the missing source text and sorts it by length, longest first.
The parent assigns each path to the slice with the lowest total text length.
`affected_tests.extract.processes` sets the worker count. `config/gate.conf` sets this value to eight.
The parent starts all workers before it sends any source text.
Each worker receives its slice and sends one list of indexed results through its own pipe.
The worker code and the fact extractor are in `scripts/production/source_facts.py`, so a spawn worker imports only that module.
The selector runs serially with one configured process, too few misses, or an OS error during pool startup.
The pool needs at least twice the configured process count in misses.
If a worker exits before it sends its complete list, the parent extracts that slice from the saved source text.
A source read failure ends selection when the graph reaches that path. The parent reports the saved error.
Spawn keeps the parent’s cache lock and database state out of the workers.
If the parent exits extraction with an exception, it stops and reaps the workers before it releases the cache lock.
The parent uses each result or raises its exception in path order.
The parent builds the graph and publishes the cache.
Dirty sources never enter the cache or cause cache writes.
A targeted test runs all modules only for `--full`, no base candidate, or a graph error.
A targeted test leaves the marker in place, including after `--full`.
`--full` bypasses reuse in both modes. The marker bypasses reuse only for full gate runs.
A passing full gate run removes the marker. An unreadable marker also requires the full suite for full gate runs.

The selection reads three record kinds from the caller's build log: config reads, folder scans and content reads.
Each kind comes from the newest full, non-aborted gate that recorded it.
The selection skips records from `mac-linux`.
A changed config file selects each module that reads it in its source or in its config read record. A module with no record is selected.
A folder scan that the source facts cannot resolve, such as an `os.walk` over a computed folder, matches every changed file.
A module with both a folder scan record and a content read record uses those records in place of its unresolved scans.
The newest full run with records must be inside `affected_tests.record_max_age_hours` (`config/gate.conf`, 48 hours).
With older records or no such full run, a tree with an unresolved scan runs the full suite.
The reason is `read records are <h> h old; limit 48 h` or `no full run has read records`.
A replay supplies its own records and always uses them.
The targeted gate keeps the caller's build log, and it writes its own gate record there. Each test module has its own private build log.
Only a direct test run (`start_test_run`) moves an unset `BUILDLOG_DIR` into its run folder.

An affected gate selects its test modules before it asks the queue for a place, so it holds no machine during the selection.
`first_step.admitted_run` runs `scripts/production/early_selection.py` from the source snapshot. The process ends before the request.
It saves the modules and the name of its inputs in `assignment.json.early-selection`.
The inputs are the tree, the base, the changed paths, the module list, the declared scan roots and the read records.
After the grant, the gate reads the inputs again, which takes a few seconds. With equal inputs it uses the saved modules.
If main, the test records or the checkout changed during the wait, the gate selects again.
A failed early selection, a dirty checkout or an old source without the program also makes the gate select after the grant.
A retry on another machine still uses the modules of the first attempt.

Selection prints `affected: N of M modules (base <commit>, <user-zone time>), K changed files, selected in S s`.
The same line gives cache hits, cache misses, part times, and the cache lock result.
A hit uses cached facts. A miss requires a source read.
The extraction count includes paths that reach extraction after a successful read.
The counts include current and base graph lookups when selection builds both graphs.
The times show cache read, extraction, graph build, and other work in seconds to one decimal place.
Extraction time includes serial reads and extraction in both graphs.
In pool mode, it includes the wall time of the pool phase once, from startup through worker exit.
It also includes the wall time of serial reads before the pool and serial extraction for slices that need a retry.
The lock result shows when selection publishes facts or reads the old snapshot with the lock busy.
A live selection that read the record age prints `read records: newest full run <user-zone time>, <h> h old; limit 48 h`.
It prints module names when ten or fewer modules are selected.
A full run prints `full suite: <reason>` and repeats the reason in the final `Gate tests:` summary.
An untouched suite prints `skipped (not affected)`.
A certified selection of zero modules exits with status 0 and shows `NO TESTS`.
The gate records `no-tests` and writes no pass for the tree.
Affected passes record `kind: affected` and never replace the full base.
Types, admission, isolated reruns, and later checks on the merge keep their existing behavior.

**Daily notices.** The daily service sweeps unused build folders on both machines before it checks types.
When a run ends without a result, the gate tells the production owner.
For `main`, the gate can also send `nightly.not_run`.
This covers a failed fetch, a refused copy, a guest that took no run, and an interrupt.
`nightly.not_run` shows `Nightly check did not run`, the reason, and the next run time in the user's time zone.
The gate reads the schedule from `claude-nightly.timer`.
The gate limits the reason so the next run time and footer fit in the push.
`nightly.not_run` uses need `note` and the key `nightly-result`.
Silence keeps the newest push on that key and delivers it when silence ends.
The gate omits the action line. The timer sends its own push with the `github-warmup` action when GitHub credentials are cold.
The gate reads `nightly_result_push` from `config/gate.conf` before it sends `nightly.not_run` or `nightly.unassigned`.
The default is `on`. Use `off` to disable both pushes.
A failed push leaves the gate result and owner notice unchanged.
The timer script handles failures before `gate.py` starts.
The checkout retains its ignored build files and holds the copies busy lock during the run.
The caller's local branches, HEAD and edits stay unchanged.
Git disables terminal credential prompts and uses SSH batch mode.
Promotion stays separate and runs no tests.
The gate sends the production owner a notice when the nightly run fails.
`nightly_owner` selects the owner for the notice.
The gate sends each author unit its own type diagnostics.
The gate maps absolute AWS checkout paths to the local test checkout before it runs Git blame.
Git blame identifies the commit for each diagnostic on the tested tree.
The gate checks for a `fast-track(<unit>)` subject first.
For other commits, it uses the earliest checkpoint receipt whose merge added the commit.
The gate skips main integration receipts and commits already present in the merge's first parent.
The gate reads the receipt file without a lock and skips incomplete rows.
The gate uses the producer ID saved for the merge.
When the merge has no producer record, the gate matches the receipt's plan to a unit under the production owner.
Each unit notice shows up to 20 diagnostic lines and counts any omitted lines.
The gate caps each diagnostic line at 512 bytes.

**Daily type check.** `copies.py basedpyright --repo DIR --production <showrunner> [--branch B]` type checks `origin/B` through the queue. The default branch is `main`.
The `claude-nightly.service` job runs this command on `main` at 03:00.
It fetches `origin/B` with no credential prompt.
It runs `gate.py --types-only --nightly-report --merge-branch B --production <showrunner>` in a copy of that commit.
The copy's gate script requests placement under the default placement rule.
The copy owner is the configured `owner.nightly`.
`gate.py --types-only` checks `NIGHTLY_TYPE_DIRS` in folder groups and starts no test module.
Only `--nightly-report` enables nightly reporting for a types-only run.
The job name is the test nightly job.
The Mac Linux guest runs the type check itself when it has `basedpyright` and `uv`.
An AWS type check request names `type_dirs` and `type_checker`.
The checker requirement comes from natedev's `basedpyright --version`.
The box installs that version with `uv pip install --no-deps` into `type-checker` under the gate state folder and logs the install seconds.
The wheel's own `node` cannot start on the NixOS box, so a launcher in that folder runs basedpyright with the box `node`.
The launcher gives `node` the `type_checker_heap_mib` heap limit from `gate.conf`.
A box with no `node` or `sh` installs nothing.
The AWS result check accepts one type check job only when the request names `type_dirs`.
If a remote runner returns no nightly type check, the gate queues a types-only run for the same checkout.
The type check uses the default placement rule.
The gate reports no verdict if no target returns a type check.
The Mac Linux guest refuses the run when it cannot install the type checker, for example when `type_checker_heap_mib` is not usable.
A successful type check sends no result push.
With `--nightly-report`, the gate sends type diagnostics to the author units and a failure notice to the production owner.
A run with `--nightly-report` that gives no result follows the `nightly.not_run` rules above.
The owner notice names the job, the error line and the log place.
The log place is `journalctl [--user] -u <service>` from `/proc/self/cgroup`, or the process id outside a service.
`copies.py basedpyright` uses `git ls-remote` to read one full commit ID for the requested branch.
It fetches that commit without writing refs or `FETCH_HEAD` in the source repository.
The type check uses that commit if a concurrent fetch changes the remote-tracking ref.
An invalid branch reply or a failed fetch gives no result.
A refused or failed copy also gives no result.
A refused placement, a placement exit, or a gate failure before the check ends gives no result.
The gate checks the types-only placement inside the type check, so a refused placement sends the notice once.
The queue reads the gate job of the `copies.py basedpyright` owner as its gate command, `gate.py --types-only`.
The notice names the files and gives a `basedpyright` command.
When the file list exceeds 512 bytes, the notice shows part of the list and gives the queued command for the local commit.
The notice to the production owner also shows up to 20 lines from the list of author units and their diagnostics.
The gate saves a nightly red row for a failed type check on `main` with `--nightly-report` in `claude-nightly.service`.
It saves the row in `${GATE_STATE_DIR:-~/.local/state/gate}/nightly-red/<id>.json`.
The record stores the branch, tree, finish time, failure lines, assignment and notice status.
The gate assigns the fix to the unit with the most diagnostics before it sends notices.
If no diagnostic has a known author, the gate uses the verify unit from `config/copies.conf`.
This rule also covers time limits and runner failures.
The assigned unit receives the result ID, its diagnostics and the diagnostics without an author.
Other author units receive their own diagnostics.
The production owner receives the name of the assigned unit.
The gate saves the assignment notice until the unit accepts it. It then records the receipt time.
The gate saves the deadline for assignment before it reads staff data.
The deadline is `nightly_assign_minutes` after the check ends.

Herdr upkeep runs `gate.py nightly-check` every 120 seconds, even if a Herdr step fails.
If staff data or the verify unit is unavailable, the gate saves the result without an assignment.
The next check assigns the verify unit to scheduled results without an assignment.
It retries pending notices for scheduled checks.
If the assigned unit left staff before delivery, the check assigns the fix to the verify unit.
If assignment or delivery fails, the check reports the error and returns 1.
The next check tries again.
At or after the deadline, the check sends `nightly.unassigned` only if the assignment attempt leaves the result without a unit.
It retries a failed push with the same result ID until the sender accepts it or a unit takes the fix.
A pending notice to an assigned unit never triggers a push.
The check skips other branches, manual type checks and old full runs.
Only the merge programs start test gates that count for `main-red`.
These include merge groups, after-merge gates, reruns and probes of pinned main.
The nightly run checks types only.
A unit or worker run cannot open or close a result or save a candidate.
A finished test gate counts on a clean commit in the first-parent history of `origin/main`.
If only the first parent is on main, the gate saves the candidate until main receives that commit.
The gate sends the team one notice when a module fails. A later pass on a newer main commit closes the result.
Each `nightly-check` retries an undelivered notice with the same key and text until delivery, assignment or closure.
The sender accepts a notice when it sends it or saves it for a batch.
Only after delivery can the check send an alert for an unassigned fix.
These alerts use the `nightly_assign_minutes` interval.

Use `gate.py nightly-assigned --result ID --unit UNIT` to move a fix to another unit.
The command accepts a staff ID, a `<production>/<unit>` path or a unit name in the caller's production.
The command and the check use the same lock.
The type-failure notice includes the first 20 diagnostic lines, the count of omitted lines, and the checker summary.
Without a calling session, the gate finds the registered production for the merge branch to select its standing checkout.
`--production <showrunner name>` can name the production explicitly.
A failed delivery prints its cause. A test failure keeps its marker after a failed delivery.

**Suite runner** (`run_suites(repo, type_dirs, module_time_limit_s, max_running_jobs, *, source="tests-only", full=False, mode=SuiteMode.GATE, machine=SharedMachine()) -> GateRun`):

`SharedMachine` is the default and keeps the existing shared scheduling behavior.
`HoldExemptNamedModuleMachine` uses shared scheduling and skips the build hold.
`WholeMachine` multiplies the CPU count by `whole_machine_jobs_per_cpu` in `config/gate.conf`.
The gate rounds the result down to a minimum of one job.
The default factor of 1.0 permits one job per CPU.
The full run uses every discovered module without reruns.
It uses no admission service, hold check, queue reservation, CPU pool, systemd scope, or test ledger.
At 1.0, the gate uses no aggregate memory limit.
Above 1.0, the gate reads `MemAvailable` before each additional job.
It subtracts the part of each reservation that the latest memory sample does not cover.
A job that started after the sample keeps its full reservation.
It adds 20% to the recorded peak or to the 640 MiB estimate when no module has history.
If the next job cannot fit, it waits until enough memory is available or it can run alone.
AWS records the job limit separately from the CPU count. Mac Linux records only the job limit.
All three modes use the same launch loop, commands, test environments, module timeouts, tripwires, and process cleanup.
`WholeMachine` prints each completed job's name, exit status, and seconds.
`WholeMachine.module_seconds` supplies recorded times to `module_order`, which places unknown modules first, then measured modules from slowest to fastest.
Without recorded times, `WholeMachine` keeps the discovery order. It writes no module times file.
The AWS trial sends the host's module times as a separate S3 object.
The trial host reads its root `nixpkgs` input revision from `/etc/nixos/flake.lock` before creating resources.
The guest uses that revision for Python, SQLite, Chromium, and the other Nix packages.
The guest links `google-chrome` to Chromium before the system profile bind mount for headless chart tests.
The paired AWS trial runs tests only.
It sends no `type_dirs` and installs no basedpyright package.
Root prepares the shell links and a temporary system profile bind mount with Python at `/run/current-system/sw/bin/python3`.
Before the bind mount, `cp -a` copies the system profile links and preserves their targets in `/nix/store`.
The guest runs as the unprivileged `gate-trial` user with its own home and runtime directory.
Its shell reads `/etc/profile` before tests, then restores the tool PATH.
The NixOS environment marker prevents child zsh shells from replacing fixture paths.
The guest timeline records CPU busy percent between samples from the aggregate `/proc/stat` counters, excluding idle and iowait.
The guest result records busy CPU seconds, gate seconds, vCPU count, and CPU use percent during the gate.
CPU use percent equals 100 times busy CPU seconds divided by vCPU count times gate seconds.
The trial text table shows CPU use percent for each size and run.
The admission, scheduling caches, and rerun rules below apply to `SharedMachine` and `HoldExemptNamedModuleMachine`.

- `test_modules(repo)` finds every `scripts/**/test_*.py` file outside `__pycache__`, sorted by path. A module belongs to its first folder under `scripts/`, including modules in nested `tests/` folders. A folder without test modules is no suite. New test folders need no registration.
- The gate refuses an empty test list or an unwritable suite parent before it starts a job.
  The merge rolls back on refusal.
  The nightly runner also requires the `scripts` folder.
- Each module is one job: `python -c SUITE_BOOTSTRAP -m unittest discover -s <its folder> -p <its file>`, with the checkout as cwd, started in its own session and process group, stdin `/dev/null`. `SUITE_BOOTSTRAP` resets every signal disposition except KILL and STOP to `SIG_DFL`, then `execv`s, so a suite started from a background shell does not inherit SIGINT ignored.
- **Shared admission.** `gate_reservation` obtains one `gate` reservation through `queue_place`.
  `SharedMachine` waits for the build hold to end before it requests admission.
  Targeted tests use step `test-affected` through the same reservation path.
  It reads `program_first_peak_gib.gate` from `config/build_admission.conf` at use; the initial value is 4 GiB.
  The gate uses the first peak as its full need.
  A matching anonymous profile uses the first pass's progress window after admission.
  Reruns publish no progress counter and keep the full need.
  A missing or legacy profile keeps the full need.
  A wait keeps its gate identity and queue place.
  An admission error refuses the gate with its last reason line.
  Each new sampled peak updates the reservation's `.max` and `.wave` files through atomic writes.
  The gate releases the reservation on every exit while its private empty-scope sidecar still exists.
  Release writes the run's `gate` or `test-affected` history row for reports.
  Admission does not use that history to size the gate.
- **Shared CPU slots.** Each module and the `types` job takes one byte from `/dev/steve` before launch.
  The gate returns the byte after the process group ends, including after failure, kill, or interruption.
  The pool accepts a FIFO or a character device, including steve's CUSE device.
  A gate with running jobs uses the existing non-blocking read.
  It continues to sample memory, collect results, and check holds.
  An idle gate with a pending job waits in a blocking read, in line with cargo.
  The gate keeps a separate blocking descriptor open for the pool lifetime.
  It prints `waits for a CPU slot` once, then prints the elapsed wait when the wait ends.
  Stop signals interrupt the wait without a masked blocking read.
  Cleanup returns all registered slots.
  Steve recovers a byte at process exit if a signal interrupts its registration after the read.
  `SharedMachine` checks holds again after the blocking read.
  If a hold prevents admission, the gate returns the slot before it waits for the hold.
  An absent pool keeps the existing behavior. `BUILDLOG_JOBSERVER_FIFO` selects a private FIFO in tests.
  Launch and cleanup registration defer cancellation together. The child restores its signal mask before exec.
  The per-gate job limit still applies. Admission and token waits retain the checkout's shared busy lock.
  Memory waits print when the need or hold reason changes, with a reminder at most once a minute otherwise.
- **CPU scope.** Each natedev container module and rerun starts in its own systemd scope.
  The container scope applies with `BUILDLOG_SCOPE=0` and inside `builds.slice`.
  For other shared runs, the gate probes `systemd-run --user --scope --quiet --collect --expand-environment=no --slice=builds.slice -- true` once.
  If the probe passes within 10 seconds, the gate uses the prefix for each module and rerun.
  The `types` job has no prefix.
  The scope replaces itself with the command and keeps the process group.
  The gate includes the container's descendants in memory sampling.
  `builds.slice` has CPUWeight=20. The gate adds no nice value.
  The gate skips the optional prefix when `BUILDLOG_SCOPE=0`, the cgroup is in `builds.slice`, or the probe fails.
  The gate reports the scope or the reason it skipped the prefix.
- Each attempt has its own `TMPDIR` in a numbered folder such as `m0001`.
  On natedev, the queue gate starts each test module in Bubblewrap.
  Bubblewrap mounts the host root read-only.
  It mounts a private home with private XDG cache, config and data folders.
  It hides the host account, credential, checkout and session folders in the home.
  It mounts the run checkout read-only at its original path and at `~/.claude`.
  It mounts the attempt's empty state folder at `~/.local/state`.
  It accepts linked worktrees and mounts their shared Git directory read-only.
  Bubblewrap mounts borrowed repository object folders read-only.
  It requires each mounted alternate to name a repository's `objects` folder.
  The Cargo cache is private. Cargo binaries, Rust toolchains and the Nix profile are read-only.
  Bubblewrap hides the contents of `/build` and restores the run checkout and the writable attempt folder.
  It hides `/session`, `/run/fcp-server` and `/run/nvidia-xdriver` when present.
  It provides private `/tmp`, `/var/tmp`, `/dev/shm`, `/dev/mqueue` and an IPC namespace.
  It creates a private `/run/user/<uid>` and clears the inherited user bus address.
  It mounts the live `systemd/private` and `bus` sockets read-only when present.
  It hides all other entries in the live runtime folder.
  The gate starts and stops the module scope outside Bubblewrap.
  The gate removes these folders with the existing test run cleanup.
  The parent holds the gate lease and uses a `g-*` name for a gate or a `t-*` name for affected tests.
  The gate reads the owner identity before it masks signals for allocation.
  The gate checks the new directory identity before it records the owner and directory in the lease.
  The lease records the owner PID, directory device, and inode.
  It includes the process start and, on Linux, the boot identity when the gate can read them.
  Lease readers continue to accept older records.
  After it writes the lease, the gate appends a `gate_folder_start` line to the local host log.
  The line contains the folder path, lease owner identity, commit SHA, branch, and step.
  The `gate_run` line adds the same owner identity, `suite_folders`, and `end`.
  Checkpoint runs keep the default SIGTERM disposition so recovery keeps the rollback record.
  If SIGTERM starts cleanup, the gate records a `sigterm` end.
  The gate defers SIGTERM, SIGINT, and SIGHUP until it marks the end write complete.
  If a stop signal interrupts end setup, the gate writes the same end as the abort path.
  SIGTERM records `sigterm`. SIGINT and SIGHUP record `red`.
  The gate uses a `gate_folder_end` line if it cannot append a complete `gate_run` line.
  A sync error after a complete append leaves the `gate_run` line as the only end.
  The end is `normal`, `red`, or `sigterm`.
  Log errors report to stderr and preserve the gate verdict.
  If the fallback end write also fails, the gate reports the original error once.
  The timing index continues to accept older run lines and skips the folder event lines.
  Both gate modes use `<build root>/test-runs/<repo>/<unit>/<copy>` for numbered copies.
  Worktrees use their output name in place of the copy number.
  The main checkout uses `<build root>/test-runs/<repo>/main`.
  The Mac Linux guest gate uses `<guest gate root>/test-runs/<repo>/mac-linux`.
  The guest runner reads `roots.gate.mac-linux` by its exact key. Bubblewrap binds the parent at the same path.
  A gate without a modeled checkout uses `$TMPDIR/gate-test-runs`. Direct tests use `$TMPDIR/test-runs`.
  Both routes reuse the temporary root when `DEVTOOLS_TEST_RUN_FOLDER` matches a `TMPDIR` run directly under either parent.
  The gate refuses a parent inside a Git checkout.
  The AWS gate box runs its suites under `roots.gate` (`/dev/shm`), because its root disk makes the suites wait (bob, List 542 choice c).
  The gate keeps the folders and recovery records of earlier runs.

  Tests bind Unix sockets in a short folder under `roots.system` (`scripts/lib/socket_test_support.py`), not below `TMPDIR`, so the depth of the module folder does not change the socket length.
  The runner reads the output and removes the temporary folder when the job ends.
  At the first unittest load or run, the bootstrap disables bytecode writes for the test.
  Python child processes inherit `PYTHONDONTWRITEBYTECODE=1`.
  The bootstrap then checks whether the process already runs under a test limit.
  On Linux, the bootstrap first checks for a verified gate parent.
  It then reads at most 32 ancestor records and up to 64 KiB of environment data per session leader.
  If neither check proves a gate launch, it reads the cgroup name once.
  For a matching direct test scope, one systemd query checks for a finite runtime limit and SIGKILL.
  A process with an existing limit keeps its current folder and reads no test limit configuration.
  A Linux process with a user systemd manager moves into a `claude-direct-test-*` scope under its nearest slice, with the runtime limit and SIGKILL.
  The scope name carries the session id of the agent that started the test. After the test, the observer stops the scope, reads its result and clears a failed scope.
  The test and its browser share the memory limit in `config/test_times.conf` (`direct_test.memory_limit_mib`, default 2048 MiB).
  The scope uses a lower `memory.max` if any cgroup between the process and that slice sets one.
  It also takes the lowest `memory.high` and `memory.swap.max` from those cgroups.

  The direct test limit covers loading and running tests. Unittest checks each direct selection before it runs.
  If a direct selection contains more than one case from gate discovery, it exits before the first case.
  A direct test holds the one lock of its session, so a session runs one direct test at a time.
  The lock is `direct-test/lock` in the session folder. The cleanup of ended sessions removes it with that folder.
  An agent without a session folder has its own `direct-test-<agent address>` folder in its `TMPDIR`.
  A direct run gives its folder to children after the selection passes the case limit.
  A child skips the case-count check while the inherited folder lease is held.
  A Linux child that has no enforced deadline starts its own runtime limit.
  Use the gate for larger selections.
  On Linux, `coverage_overlap.py` and `module_cost.py` request gate admission before they start the selected modules.
  On macOS, `coverage_overlap.py` runs without a local reservation, as the Mac gate guest does.
  `module_cost.py` requires Linux to count processes and execs.
  They pass the gate parent proof to each measured child. A queue refusal reports `BLOCKED`.

  A Linux process without a user systemd manager uses a private folder and a watchdog process for the same deadline.
  Only a proven absence selects the watchdog: no user bus, a bus socket path that does not exist, or a bus where no process owns the systemd name.
  Any other failed manager check stops the test with status 1. The test starts only after the watchdog reports that it is ready; a watchdog that does not start also stops the test with status 1.
  Before it reports that it is ready, the watchdog closes each descriptor above standard error that it inherits from the test.
  Thus the watchdog holds no build folder lock of the test.
  At the deadline the watchdog stops the test first and then prints the limit line. The watchdog stops only the test process, not its children.
  Herdr adds the startup path to every agent pane because the server can launch it outside the client's test limit.
  The bootstrap gives a new direct test run a maker folder.
  A later `package_root.py` run inside an import selects the checkout only and starts no folder.
  `gate.py --affected` uses the gate parent for its outer run.
  A direct test in a modeled checkout keeps each `r*` run folder in `test-runs` in its build output.
  The checkout is the one that holds the test script, also in another repository. Without such a script, the working folder selects it.
  Worktree and main checkouts use their `target` link to the build output.
  On natedev, a modeled `~/.claude` uses `/build/claude/main/test-runs`.
  When a cleanup removed the output of a main checkout, the run makes the folder again.
  Numbered copies use their own `target` folder.
  A checkout without a model output uses `$TMPDIR/test-runs`. The run stops when that folder is in a session, unit or shared test root.
  A nested legacy run uses the parent of the current run folder.
  A gate job without `MERGE_GATE_MODULE_DIR` keeps the timed runner folders in its `TMPDIR`.
  A direct timed runner selects the output from the checkout that contains `start_dir`.
  It gives `config-reads-*` and `test-run-roots-*` unique names in that checkout's `test-runs` folder.
  A new direct test run in that runner also puts its `TMPDIR` there.
  Child processes inherit TMPDIR, and each run holds its folder lock.
  Normal exit removes the folder, its lease, and its lock.
  Before allocation, a direct run sweeps the free folders in its parent, including older `test-run-*` folders.
  `test_run_folder()` uses the checkout output even when TMPDIR names a gate module folder.
  The sweep does not wait for held folders.
  The sweep also removes free lease records, lock records, and unfinished temporary lease files.
  Held locks prevent removal.
  SIGTERM and SIGKILL leave recorded residue until the next sweep observes a free lock.
  No signal handler runs cleanup.
- Each test module gets a fresh `BUILDLOG_DIR` inside its temp root, so its log rows cannot reach the real build log.
- Each test module reads the settings of the tested checkout: the gate sets `CONF_DIR` to its `config` folder. A `CONF_DIR` from the caller stays in force.
- Each test module starts with tripwires for `cargo`, `rustc`, `rustdoc`, `rustup` and `cargo-nextest` first on PATH: any call, including lookup commands, exits 99 and fails the module with the tool and arguments; a module can put its own stubs first. Each module also gets a private `BUILDLOG_LIVE_MEMORY_TRIPWIRE` record path: a recorded read of `/proc/meminfo` or `/proc/pressure/memory` fails the module with `a test read live memory`, the path and the arguments, even if its tests pass. Neither kind of tripwire failure runs again, including after a signal during a natedev hold. An incomplete or invalid memory record also fails the module and prints `a test read live memory (unreadable record):` with the raw line. The types job gets no live memory tripwire.
- Exit 5 with `Ran 0 tests` and `NO TESTS RAN` counts as a pass: Python 3.13's exit for a helper module with no tests.
- The daily run starts the basedpyright jobs (`types`).
  Each top-level folder under `scripts` with Python files has one job.
  Requested paths in the same top-level folder share one job.
  `--pythonpath` selects `typecheck-venv` in the state directory.
  The venv uses the pinned `fake-bpy-module==20260822` to resolve `bpy`.
  The gate builds the venv with uv under a lock when it is absent or its pins change.
  A failed build makes the types job red and prints the cause and build command.
  Basedpyright then does not run.
  Each job passes on exit 0 with the line `0 errors, 0 warnings, 0 notes`.
  The type check fails if one group fails. The result prints each exact diagnostic line once.
  The gate creates no `.venv` in the repository.
- `GATE_PYTHON` and `GATE_BASEDPYRIGHT` override the interpreter and the type checker; tests use these.
- **Ordering cache.** `${GATE_STATE_DIR:-~/.local/state/gate}/module_seconds.json` maps `suite/path/to/module.py` to the first pass's seconds. Nested paths also remain in retry and report identities, so same-named modules in one suite stay separate. Modules with no recorded time start first, then the rest longest first. The cache is rewritten atomically after every run, red ones included. `module_history.json` also records only the first pass; reruns do not change either file's module times.
- **CPU records.** `module_cpu_seconds.json` maps each module path to the last completed attempt's CPU seconds.
  Type-check group records use `types/basedpyright/<folder>` keys.
  The runner reads user and system CPU time with `os.wait4` when it reaps each leader.
  Signal deferral protects the reap and its stored status and CPU value.
  This includes children that the leader waited for.
  Children killed during cleanup after their leader exits do not contribute to this reading.
  At run end, the runner writes the records atomically and retains entries for jobs that did not run.
  A job stopped at its time or memory limit does not replace or add a CPU record.
  `GateJobResult.cpu_seconds` retains the reaped CPU time for that job.
- **Rerun alone.** After all parallel jobs end, each failed test module runs once more, alone.
  Jobs killed at the module time limit and `types` do not run again.
  The gate also excludes jobs that trigger a tripwire, including the live config guard.
  The gate reads `rerun.max_failed_modules` from `config/gate.conf` at start. The shipped value is 8.
  If more failures qualify, the gate reports the count and skips ordinary reruns.
  Memory stops use their separate retry count even when ordinary failures exceed this limit.
  Each rerun uses the same launch, cleanup, environment, scope prefix, memory sampling, and time limit.
  An ordinary rerun runs only the module's failed tests when each failed row in the first run's module times is `Class.test`.
  `rerun_scope` gives `FailedTests`, and `module_run.py` takes the names after its pattern.
  An import failure (`_FailedTest`), a class or module setup failure, or missing module times reruns the whole module.
  A memory stop reruns the job that stopped: the whole module after the first pass, or the same failed tests after a partial rerun.
  A rerun of failed tests only does not replace or add the module's CPU or peak record.
  The record keeps each attempt, so the reads of a partial rerun join the reads of the first run.
  A pass replaces the first failure and prints `Rerun alone: <suite>/<module> passed (first run exit N, X s)`.
  The report retains the first output under `--- <suite>/<module> passed on rerun alone; first run exit=N ---`.
  A second failure prints both outputs in attempt order.
  Suite verdicts and `GateRun` use the final status.
  Suite wall times and total time include reruns.
- **Fail fast** (`--fail-fast`, List 2714). A merge group run passes this flag to each gate step.
  When a test module fails in the parallel pass, the gate starts no new module.
  When the running jobs end, the failed modules run again alone.
  A module that fails again alone stops the run. The gate prints `Fail fast: <modules> failed; N modules did not start`.
  A stopped run is a complete red verdict. The modules that did not start have no result.
  When every rerun passes, the held modules start and the run continues.
  The local and cloud routes pass the flag. The cloud request carries `fail_fast`.
  natedev accepts a cloud result without the modules that did not start only when a module failed in a fail-fast run.
- **Runner governor** (`RecordedJobPeaks`, `SampledRSSAdmission`).
  `run_suites` reads `gate_memory_limit_gib` when the gate starts; the initial value is 4 GiB.
  The governor samples resident and swapped memory from `/proc` at intervals of at least 0.25 seconds.
  It measures the full job tree and each job's tree separately.
  Each job reserves its last recorded peak multiplied by `MEMORY_PEAK_MARGIN` (1.2), using records loaded before this run.
  `module_peak_mib.json` stores module peaks. `types_peak_mib.json` stores each group's peak under its directory list.
  An unrecorded module reserves the largest recorded module peak multiplied by 1.2, or 640 MiB without module records.
  Each type group reserves the larger of the configured heap plus overhead and its recorded peak times 1.2.
  Concurrent type groups fit within the reservation for the original directory list. One type group can always run on its own.
  The gate admission still uses the original directory list and its recorded peak.
  Each running job retains `max(0, reservation − sampled memory)` as its remaining reservation.
  A new job starts when a CPU slot is free and `latest aggregate + remaining reservations + expected memory ≤ governor_mib`.
  With no job running, the governor always permits one job.
  Completed jobs update their peak records; jobs stopped at the time or memory limit do not.
  Samples do not change reservation sizes during the run.
  Admission, peak records and reports use the resident and swapped memory samples.
  When a module and its descendants exceed the limit in one sample, the runner reads their proportional set size (PSS).
  It adds `Pss` and `SwapPss` from each process's `/proc/<pid>/smaps_rollup`.
  Each process counts only its share of shared pages.
  The runner counts resident and swapped memory for a process it cannot read. An exited process counts zero.
  The runner stops the module only when this fresh PSS total exceeds the limit.
  The AWS box uses the same check with `gate_box_module_memory_gib`.
  The type-check job has no memory stop.
  `memory_stop_reruns` in `config/gate.conf` sets the reruns alone after a memory stop; the default is one.
  The gate reads this count at use. Memory stops do not count toward the eight ordinary failures that prevent reruns.
  Another memory stop after the last allowed rerun fails the gate and retains the reason.
  The shared runner sends the `gate-alerts` duty holder the gate, module, PSS at the stop, limit and next action.
  A failed send prints one line and does not change the gate result.
  The gate record retains the key `cap_mib` for the governor value in MiB.
- **Running job limit.** A module starts only when memory admits it and fewer than `max(1, (os.cpu_count() or 2) // 2)` jobs run: half the cores, with a minimum of one. The basedpyright job counts as one. `run_suites` accepts `max_running_jobs` for tests; there is no environment variable or command-line flag. The `Gate tests:` line names the limit once. On 2026-10-28, starting nearly all modules at once raised one-minute load from 71.6 to 339.7 and made every module 3–5 times slower.
- **Cleanup.** When a job's leader exits, the runner kills its process group to stop remaining children.
  The gate uses one deadline to reap the leader and check for live group members after SIGKILL.
  On Linux, the gate checks each member's pidfd. The pidfd becomes readable when all threads in the process exit.
  The gate removes a group from the recovery record after it confirms that no live members remain.
  If the gate cannot confirm that the group stopped, it keeps the group in the recovery record.
  Every exit stops running groups before it removes the temporary root.
  `build_folders.temporary_build_folder` removes the private root after success, failure, TERM, HUP, or INT. It never kills a process outside its own groups.
- **Report.** Each suite shows `OK` or `RED` and its wall time.
  Failed modules show their exit codes and full output; basedpyright shows its verdict and output.
  A module reports `Slow module:` when it exceeds its recent median by both `SLOW_MODULE_FACTOR` (3) and `SLOW_MODULE_FLOOR_S` (60 seconds).
  `module_history.json` retains the last `MODULE_HISTORY_RUNS` (5) times; `module_seconds.json` supplies the fallback.
  A slow-module report does not fail the gate.
  The summary shows total time, sampled peak GiB, the largest module's peak and name, and start, maximum, and final load.
  The peak line has no governor comparison.
  After `Largest module peak:`, `Most CPU:` lists up to three jobs and total CPU seconds.
  CPU totals include all attempts, retries, hold restarts, and timeout kills.
  An empty run shows `(none)` and zero.
  `GateRun.passed` requires successful job exits and real, reused, or certified work.
  An affected run with a certified empty selection records `no-tests` and writes no pass for the tree.

**`--tests-only`** runs all modules through `run_suites` on `--repo`, with pass recording and reuse.
It changes no Git refs or files.
It exits 0 when all requested jobs pass, and 1 when any job fails.
Checkpoint runs record their source as `checkpoint`.
Workers check their changed Python files and caller modules.

**Measured type cost.** On 2026-11-05, 214 gate runs each included a full type check.
The median type check took 164 seconds and reached 4.07 GiB.
Type checks used 3.4% of gate CPU time.
The daily rule removes these jobs from default gates.

**`--promote`** runs after the merge-branch push.

1. Wait for `build-hold-release/release.lock` within the configured release wait.
2. Verify that the promotion checkout uses main and has an eligible recorded tip.
3. Verify that `origin/main` is an ancestor of `origin/<merge branch>`.
4. Check edited paths against the target through `promotion_edit_conflict(repo, target)`.
5. Check live stored state with the target code through `check_promotion(repo, target)`.
6. Record the exact source commit and base for push recovery.
7. Fast-forward local main and push it.

The Dec 11 rule requires merges and promotions to do nothing for the Mac.
The Mac runs its own `claude-sync` job every 15 minutes to pull main from GitHub.
Only `/tune` outside a merge and `zone` can request a pull on the Mac.
`new-account` sets up natedev only.

`promotion_edit_conflict` refuses only edited paths that the promotion also changes.
A private index exposes edits hidden by `assume-unchanged` or `skip-worktree`.
The live index and edits stay unchanged; untracked files do not count.
Local and checkpoint promotion use this function.

`check_promotion` exports the target tree with `export_tree`.
An export failure raises `PromotionExportFailed`. The checkpoint then stops with "check that the tip exists in the source repository, then rerun this checkpoint".
`live_state_refusal(tree, target)` reads `live_state_checks` from that tree's `config/gate.conf`.
It runs each listed module from that tree as `python3 -m <module> state-check`, within `live_state_check_seconds`.
A listed module that the tree does not have refuses the promotion, so a rename or deletion cannot stop a check without notice. A tree without `config/gate.conf` or without the `live_state_checks` key has no checks.
A nonzero exit refuses the promotion before main moves, and names the module and its last error line.
Local and checkpoint promotion run these checks. The checks only read live state.

A retry can push its recorded local commit when origin/main remains its ancestor and the source still contains it.
Tree equality alone does not authorize that push.

- **Main synchronization.** `scripts/lib/main_sync.py` fetches main and fast-forwards an eligible checkout.
  The `claude-sync` job runs every 15 minutes on both machines.
  It refuses another branch, an active Git operation, divergence, or tracked edits before an advance.
  A `config/*.conf` edit that changes only setting values is a waiting row, not a tracked edit; the advance keeps it live.
  An interrupted update is not a tracked edit. When each changed tracked file, and each untracked file new at origin/main, equals origin/main, the job finishes the update.
  It removes those untracked files, restores those tracked files to HEAD, then advances with `waiting_rows.move_to`.
  A tracked candidate's index entry must also equal HEAD or origin/main. Any other change blocks as `dirty`, and no file changes.
  An untracked path that collides with a path origin/main adds also blocks as `dirty`: `dir` blocks an incoming `dir/file`, and `dir/file` blocks an incoming file `dir`.
  The `dirty` detail names each path that blocks the update, or the last line of each git output stream when git cannot list them.
  It never resets, stashes, or creates a merge commit.
  Each run appends `MAIN_SYNC_STATE_DIR/sync.jsonl`, default `~/.local/state/main-sync/`.
  No blocked-state marker exists.
  Each blocked run with `--notify` calls `send.py`.
  The key is `main-sync-<host>-<state>`.
  `send.conf` supplies `main_sync_repeat_minutes` for delivery suppression.
  A failed fetch advises `github-warmup` only when the credential check fails, is absent, or exceeds five seconds.
  Warm credentials instead produce a likely GitHub incident message.

Tests use independent scratch repositories.
The modules in `scripts/production/` cover these subjects:

1. `test_gate.py` checks folders, module ownership, processes, bytecode and placement.
   The `_checkout`, `_modules`, `_push` and `_recovery` parts check checkpoints, change review and recovery.
2. `test_gate_ledger.py`: certified passes.
3. `test_gate_targeted.py`: affected selection.
4. `test_gate_suites.py` and its parts check discovery, cloud selection, jobs, resources, reruns and types.
5. `test_gate_promotion.py` checks main publication and retries after a failed push.
6. `test_gate_holds.py`: holds and interruptions.
 `gate_test_support.py` caches one repository seed per class and fixture folder set, then restores a private copy at its original path for each test. Cases declare the folders needed for their contract. The fixture writes test modules in those folders; it does not replace discovery or copy the checkout's suite names. CLI calls run in-process except where signals, child ownership or the executable entry point are under test. The gate discovers all parts through `test_*.py`; the affected-module graph follows their shared-helper imports.

Checkpoint integration modules separate inputs, receipts, validation, promotion, history, child handoffs, and handoff ledger recovery.
`merge_checkpoint_test_support.py` restores a private Git seed at the same paths for each case.
Ordinary CLI cases use the real parser and handlers in-process.
Git, executable stand-ins, and selected unit and child-handoff cases retain real subprocesses.

### Land line

The land line claims, tests and merges a row with no producer go.
`add --approved-by` and `approve --by` still record a go for an exact commit; a group member keeps it only for that commit.
`add` and `migrate` refuse an invalid review trial line before they save the request.
`claim-group` returns an eligible saved request with an invalid review trial line. It prints the `send` notice to stderr and continues with the other requests.
`list` shows why a row cannot enter a group. It shows no `waits for approve` reason.
`migrate` converts a free old row into one request per commit under the queue lock.
Each request gets a stable ID when it enters the line.
Migration gives each resulting request a new ID.
The showrunner supplies the target and any missing invocation.
`next` is an alias for `claim-group`. It prints the group ID, or prints nothing when no rows qualify.
A group ID holds the claim second and the first row's commit. When that ID exists, the group takes the next free second.
Use `land_queue.py merge-first <label> --words "<words>" --tab "<tab>" --at "<time>"` for Merge first.
Use `land_queue.py bypass <label> --words "<words>" --tab "<tab>" --at "<time>"` for Bypass.
Each order replaces the previous order on that row.
With `add --replace`, a Merge first order stays with the new commit of the row.
A bypass is for one exact commit. It stays only when the commit is the same.
When the new commit differs, the bypass ends, and the command says that nate must say it again.
`add --replace`, `withdraw` and a new order also work on a claim that does not run. They refuse a claim that runs.
The row records nate's exact words, the tab, the time and the session.
Merge first respects the holds and tests before the push.
Each queued test step of a Merge first change goes to place 1 of the build line.
The queue saves nate's words from the order with that move.
Bypass ignores the holds and starts the full tests after the push.
A change of documents only runs no merge tests, also with an order.
The merge unit runs the command in the order notice, even during a group run.
`take-bypass` takes a fix for main before a bypass.
`take-merge-first` takes a Merge first row only when neither has priority.
The command stops the verified detached run of the same merge unit before it gives the single checkpoint arguments.
A bypass also stops the verified run of a Merge first change for the same destination branch.
The Merge first change then goes back to the line with its order. Its owners get one notice, and it runs after the bypass.
A Merge first run checks for a ready bypass immediately before its push. It then saves the start of the push in its run record.
A run that pushes does not stop. The bypass waits, and the command prints the reason.
A fix for main without an order stops no run. It waits for the end of the Merge first run, and the command prints the reason.
A push delays the order. The group returns the selected member and retains the other members.
The next `recover-group` continues the group on the current main after success or failure.
The queue saves each claim by ID before it removes the row.
Repeat the same claim command to recover the arguments after an interruption.
Each merge unit recovers only claims for productions it serves or productions without a merge unit.
A pending claim for another unit does not block a new claim.
Claim recovery checks running commits only for the same destination.
One worker holds the production's urgent execution lock from input validation through completion.
Workers also share a compatibility lock during claims and execution.
An older worker holds this lock exclusively, which prevents duplicate execution.
A refusal releases that worker's claim and returns the same request ID without approval.
A held stop for the row's own input, such as an item mismatch at the merge, is a refusal while the commit is not on origin.
When the change itself is the cause of a stop before the push, the queue returns the row without the order.
Such causes are its own red tests, its own input, and a conflict or a validation failure that names one of its files.
The unit, its showrunner and the producer of the item then each get one notice with the reason.
Each other stop before the push keeps the claim and its order for a retry.
Examples are a machine fault, a stop signal, no place for the tests, and a test that is red on main without the change.
A fault of the production document, such as a `Promote` folder that does not exist, also keeps the claim.
A claimed row that goes back to the line takes the place before the next row that was behind it.
A ready order or open order claim stops groups of the same merge unit and destination branch.
The group checks the line under its lock before publication. A held Merge first order lets the group continue.
A failed run whose merge is on its destination branch completes the claim, so the unit can take the next order.
The next promotion carries that merge to main.
The queue refuses approval or migration for a checkpoint with a live urgent claim.
A group skips checkpoints with live urgent claims, ordered rows, and fixes for open `merge blocking` items.
Only `take-bypass` takes these fixes.
A merge unit uses `claim-group`, `take-merge-first` and `take-bypass` only for productions it serves or productions without a merge unit.
The same rule applies to recovery. Other callers can claim any production.
An absent staff record permits all productions. A failed staff read stops the claim and reports the error once.
If a production lookup fails, the merge unit skips that production and reports the error once per command.
`claim-group` selects compatible approved rows in line order by destination, branch, and policy.
A merge run for one destination claims the first eligible rows of its own destination and branch.
A row of another destination ahead of them holds none of them.
A claim waits only for an unfinished group of its own destination and branch.
A claim with no destination skips each destination with an unfinished group and takes the next one.
When every destination has an unfinished group, the claim refuses with the group to run first.
`add` sends an urgent "merge line" notice to the line owner and the merge unit that serves the destination.
When a group ends, the line owner and each unit with free rows get one notice each.
The unit of the ended group gets none.
When a group publishes to the merge branch of a production, the merge unit of that production gets an urgent notice to run the CI and land of that branch.
This notice has its own key, so it does not replace an unread notice about waiting rows.
The calling merge unit gets no notice. A failed notice prints one line and does not stop the change.
Before it takes the queue lock, the queue fetches each unit branch whose commit the merge checkout lacks.
Each fetch has the configured git step deadline. A failed fetch refuses only that row.
`add` resolves the List items of a checkpoint row once, the way the merge does, and saves them on the row as `items`.
The sources are `--item`, the `--list-item` of the invocation, the phase item, the trailers and the subjects.
`add` refuses a row whose items are not clear or conflict, and a shrink or as-built row outside its scope.
A queue `--item` that differs from `--list-item`, or that the commit items do not contain, refuses the row.
The claim, the group record and the row publication read only the saved items.
A row saved before this rule gets its items at its next claim, from the same resolution, and keeps them.
A row whose items are not clear stays out of every group, and `list` shows its reason. The other rows still claim.
A direct batch that requests such a row claims its other requested rows. The batch reports the reason of the refused row.
The group record saves the items of each member.
Under the queue lock, it writes the batch file and group record before it marks each row as claimed.
The group record saves the request ID for each member.
Each group record saves a claim sequence number. Recovery takes active groups in claim order, not in group ID order.
`recover-group` finds interrupted work, failed filings, and requested search resumes before the next claim.
`recover-group` also finds groups held by a merge record refusal that identifies one checkpoint.
A merge unit that runs `recover-group` gets only groups of the productions that it serves.
In `list`, a row waits only for the recovery of a group of its own destination and branch.
The runner returns that checkpoint with the refusal and plans the remaining rows again.
If published main contains a checkpoint, the group records it as merged and continues with the remaining checkpoints.
A saved refusal does not return a row whose batch line changed; the group gates the new line.
A List that reads as empty is a read fault: the group stays held and returns no row.
Recovery restores each claim by request ID.
`recover-group` and `run-group` rebuild a missing batch from the saved members, including for Phase 5 groups.
`run-group` uses the saved batch and releases the rows when the group ends.
A Git command that fails because ssh opens no connection to the remote sent nothing (List 2831).
Its group stays open with no hold, records no failed result and sends the units no notice.
The run saves a rerun request, so the next `claim-group` returns that group with no hand step. The next run clears the request.
A refused key or a rejected push still stops as before.
The queue saves final failure receipts before it closes a held group.
The group keeps its record if the line lacks the original request for a pending or held checkpoint.
The queue removes merged and returned requests by the member's saved request ID.
The queue keeps rows when the old group record lacks their request IDs.
A change that a group returns for a red test or a conflict keeps its place one time (List 408).
The kept place is a row with no commit. It holds back no other row.
When a new row has the label of a kept place that it cannot take, that kept place ends.
The place ends `replace_after_fail.time_limit_minutes` after the return, as a kept place of the build line does. `list` shows this time.
The next `add` of the same unit and List item takes the place with no option. The label can be different.
After that time, or after `replace_after_fail.max_times` returns in sequence, the next row goes to the end of the line.
Only nate's words move a row. An agent has no option to put a row in front.
`land_queue.py move <label> --place <n> --words "<words>" --tab "<tab>" --at "<time>"` puts a free row at that place of `list`.
Without `--place` the row goes to place 1. A place past the end puts it last. A kept place has no number.
The row saves the words, the tab, the time, the session and both place numbers. `list` shows all but the session.
A move does not change the holds, and it does not stop a group. A new commit in the place keeps the move.
Three rows take a place with no words: a fix for an open `merge blocking` item goes to the front, a free row with a new commit keeps its place, and the next change takes its kept place.
`withdraw` ends a kept place. A return that `return-member` asked for keeps no place.
A fix for an open blocking item still goes to the front. Its kept place ends.
Withdraw, replacement, migration, and cleanup save the disposition of each row before they change the line.
Builds reads a preview of the group claims and queue.
`resume-group` schedules the same group for rows that reach a search limit.
A Kill of a merge test on the Builds page saves a hold in `groups/killed/` of the gate state folder (List 1010).
Each run and recovery of that group or urgent claim refuses or skips it, and `list` shows **Killed from the Builds page**.
The hold keeps the rows of the group. It holds back no other row.
A killed urgent claim refuses `withdraw` and a replacement until `resume-group`.
`resume-group <id>` ends the hold and wakes the merge unit. A line pass removes the hold of a group or claim that ended.
The units of the group get no stop notice for a Kill.
The units board reads the line to show `<Nth> in line` for a waiting checkpoint.

### Queued checkpoint batches

`merge_checkpoint.py --production <name> --batch <file>` lands a group of checkpoints.
Each nonempty line contains the arguments for one checkpoint.
Batch lines refuse `--tests-after-merge`, `--from-child` and `--checkpoint`.
A batch can contain one checkpoint.

A merge uses the phase item first, then the commit trailers and subjects.
An item-named phase refuses a delivered commit whose own trailer names another item, also when that commit is a merge.
The trailers of carried ancestors do not count for that check.
A merge of a group row uses the saved items of the row, and keeps only the items that the own work of the row names.
A joined commit that main has, or that has its own row in the line, gives its items to its own delivery.
The `--list-item` of the row always stays, and so does each saved item that the merge message names, for example in a `--trailer`.
The `--item` of a row that has no `--list-item` does not have this protection.
All saved items stay only when the row has no `--list-item`, and neither its own work nor its merge message names a saved item.
A group start resolves only a member that has no saved items, against the real base.
A member whose items are not clear stays pending. Its merge refuses it, and the group returns that row alone.
The other rows continue.
A row with a commit that has no Change-Review line, or a closing row outside its scope, also returns alone.
A row with review lines on a merge commit also returns alone.
Each held stop for one row, `ancestry()` included, returns that row alone.
A failed stop, or a held stop of the merge checkout or the record store, holds the group.
A machine or tool failure holds the group.
It writes one `Change-Review-Item:` trailer for each item, also for an item-named phase.
The gate jobs of a row use its request item, else the first item that the queue row saved.
The delivery writer records these items and does not resolve again.
The record of an item holds all commits of the merge.
Its No visible change reason comes from the commits that its row names.
A row that a record writes names the commits of that item, else the commits that name no item, else all commits.
A commit of another item that comes in through a row gets its change from the merge run scan, in the same run.
A `checkpoint(...)` commit replaces only the review lines of ancestors on its own items.
A carried ancestor that names another item, in a trailer or an item cell, keeps its line, and the line goes on the entry of that item.
A checkpoint line with the same change title replaces the ancestor line.
The scan checks each (commit, item) pair of a merge. Trailers, item cells and saved row items name the items.
A merge commit counts only when it joined work of this merge. A merge commit of main gives no entry.
A pair with no ready entry gets a text entry in the same run. A line that waits for a step does not count.
The text entry uses the line of the commit, or "No visible change: <why>", or the delivery record words.
The scan reads the merges of its own run first, then the older merges.
The scan starts no new older merge after half the publication deadline.
It reports the number of older merges that it left for the next merge run.
After the merges of its own run, the scan commits the lists and saves its record, then tells the merge run so.
A deadline after that point is a warning, not a failure: the merge run finishes, and the next merge run reads the older merges.
A review list that was not written, a failed fetch of main or an item link that was not saved fails the publication. The merge run does not finish.
Before the push, the group stops when an item of the merge has no delivery record.
The merge message names the items of the merge. If it names none, the own work of the row does.
A row that main got through another delivery completes only after each item of its own work has a delivery record and an entry.
A row that main got through a direct push keeps all its saved items.
The completion writes the missing records and entries.
A started group refuses a resend that changes the List item or the merge message of a row.
The check compares each resent row that the group holds, in any order and in a part of the group.
The refusal names the group. Send the change again after the row returns.
If the row merges first, the merge run scan adds the change of each of its commits.
A group that has not started takes the change and resolves the items of that row again.
Use `--list-item` when the merge metadata names no item.
The merge refuses a flag that conflicts with its metadata.
A resume reads the saved merge trailer and refuses a conflicting flag.
A child hand-off with `--list-item` saves delivery records before the push.

1. Take the production merge lock. Record all running checkpoint commits in `land_runs`.
2. Fetch the merge branch, main and the unit branches. Resolve each checkpoint to its exact commit.
3. Open the private gate checkout. Load the saved group or create a `CLAIMED` record with the resolved commits.
4. Record the run before preparing the checkout. Select the full merge gate on its exact tree with the saved group scope.
5. Save the gate result and file any retry failures before the next action.

A green initial run goes directly to publication.
A gate whose red modules all passed when they ran again alone counts as green, and the group merges whole.
Each such module goes to a blocking List item at once, with its log.
A module that fails again alone makes the run red.
A red initial run starts the bisect planner.
The planner checks pinned main with the same scope before it selects a part.
It tests each part on the latest published tip.
A test that needs confirmation uses the same tree.
When main moves, the group first runs `git merge-tree` for each pending row on the new base.
A row that does not merge by itself goes back at once, before any gate.
A main check has no rows, so it cannot find such a conflict.
When no run was red and all pending rows were green together, they run whole once on the new main. They split only after a red run.
That whole run has no test when main moved only by documents, only by settings commits, or with no file change.
A document that a test names is test input, so its move needs the test.
Otherwise the planner checks the new main.
The split parts of the pending rows stay, so the bisect does not start again.
The planner uses the saved ledger when it already has the necessary test evidence.

The planner finds a red row one level at a time (List 2714):

1. After the red group run, main and both halves run at the same time.
2. Each part of a level runs on the same tip. The level ends when its last part ends.
3. One green part of a level ran on the present tip, so it publishes at once. The next level starts on the new tip.
4. A red part splits. Its halves make the next level, on the new tip.
5. Two or more green parts are carried. Their joint run runs beside the next level, and each run of the next level holds them.
6. A green joint run publishes the carried parts at the end of that level. A red joint run ends the level search: the pending rows publish one part at a time, each on the tip before it.
7. A red row alone goes back at once when its gate ran the failed module again alone and it failed again (way B). Its failure is stable.
8. Another red row alone (a Rust failure, or a module with no rerun alone) runs again on the same tree beside the next level. Two failures send it back with its stable failures.

A group run stops at its first red command (fail fast). Its result holds only the commands that ran.
Inside one command, a gate step stops at its first module that fails again alone. A Rust command runs all its tests (`--no-fail-fast`).

The search has no limit of its own. Each run is a merge test at the top of the build queue, and the machine places decide how many run at one time.
A run merges its rows and selects its commands in one shared checkout (`<gate checkout>-search0`, or the first free number when that path exists), one run at a time.
When its first command is a verify command, the run then waits in the build queue for that first step.
Only after the queue admits the step does the run take a numbered checkout (`<gate checkout>-search<N>`, the lowest free number) in the merge unit's folder on /build.
So memory admission and the /build free space floor bound the numbered checkouts. The first verify process takes the held grant and runs its step under it. A local grant stays held until the verify step adopts it: verify reads the shell grant, uses the sidecar of the held request and sends no new request. If no verify step adopts the grant, the run ends it at close. When the first command returns and its attempt is still current (the verify process died before its finish), the run ends the grant with status 1. When the queue service does not answer for the whole run, the reservation stays until the search process ends. So no other run takes the memory in the gap, and the numbered checkouts are not more than the steps that run at one time.
A run whose first command is not a verify command takes its numbered checkout at once.

A search uses and removes only checkouts that it made (`search_checkouts.py`). A number whose path exists before the search is not free.

- Each search has its own random mark, also when two searches belong to one group. The mark is the Git lock reason of its checkouts: `checkpoint-gate-level:<random hex>`.
- At its end, also after a fault, a search removes the exact paths that it made, with their build output. So each search builds all again.
- A checkout of a killed search stays. No later search uses or removes it.
- An absent path gives no line, because nothing stays there. A link stays, and so does the checkout that it names.
- A checkout stays when its Git record does not show the mark, a process works in it, or a lock of it or of its build output is held. It also stays when it has an untracked file, an ignored file that no build or tool makes again, or a commit of HEAD that no ref holds. A `validation` ref does not count, because a later run deletes it.
- Before the removal, `git reset --hard` discards the changes of tracked files in the checkout.
- A temporary merge needs no ref: its second parent is a row of the group, and the mark names the search. The form of a merge does not prove its content. This is acceptable because only the search commits there.
- One line on stderr names each checkout that stays. It does not change the result of the group.
- Only the end after a normal search waits for a worktree move, at most `disk_cleanup.lock_wait_seconds`. A stop ends the wait.
- A stop during the end gives no line for the checkouts that remain.

A stop makes each run that still waits in the queue leave it. A publication waits until the live runs end.
At a publication, only second runs of red rows can be live. The longest wait is one gate run.

Publish each green part before continuing the bisect:

1. Hold the main push lock. Fetch main and the merge branch again.
2. If an upstream tip moved past the tested base, save the new base and check main again.
3. Validate the exact tip when the production uses `validate_and_push`.
4. If validation changes the tree, run the full gate on the validated commit before publishing it.
5. Use `change_review.add_changes` to add each change to its List item before the push.
   The Change-Review line of the unit fills the entry in this step. A line that waits for a step or for its image fills it after the push.
6. Record and push the accepted tip. Fast-forward the showrunner checkout when it is safe.
7. Promote the part. Complete each checkpoint and save its receipts, including any ancestor carried by the part.

A stable failure in a checkpoint returns that checkpoint with its failed tests and log.
A checkpoint that passes on main but fails with published changes goes back for a rebase.
The group checks that published history does not contain a checkpoint before it returns it.
A checkpoint with a returned ancestor stays held on that ancestor.
A red main, a missing verdict or a search limit holds the undecided checkpoints.
`land_queue.py return-member "<label>"` asks the claiming group to return one claimed checkpoint.
The group returns it after its current step and tests the other rows again.
A group with no plan returns it before any test run. During the first test run, the group checks the line
every `return_poll_seconds` (merge_groups config, default 15), stops that run and returns the row (List 5821).
That run tests every row, so its result cannot serve the other rows. A later run finishes first.
The search reads the line before it starts more runs. After a request it starts none, and the group returns the
checkpoint when the live runs end.
The push validation of a part stops in the same way when the request names a row of that part.
The group reads the line one more time before it saves the pushing step. After that step the command refuses the return.
A group stopped at `adding_entries` also returns it; the run removes the unpublished entries first.
When the push validation fails and every file it names is an own file of one row, the group returns that row.
The other rows are tested again. Any other push validation failure stops the group (group 52, Dec 13).
A filing failure holds the undecided checkpoints before publication.
The group records a return separately from a delivery.

Resend the same batch to resume its saved group.
After each group gate or publication attempt, the runner loads the installed code and resumes the saved group.
The runner reuses the saved gate result unless the base or gate policy changed.
It retains the merge lock across this reload.
A resumed publication checks origin before it retries a push.
An accepted push resumes at promotion or completion.
After successful promotion, the queue sends one urgent notice to each owner showrunner for a group part or an urgent merge.
The notice says `On main at <tip>.` and lists each unit, phase, row label, and merge hash.
Without a configured promotion, the notice says `Published to <branch> at <tip>.`
A failed or held promotion sends no notice.
The queue reserves each notice before delivery so a resumed run skips it. A send failure prints a warning and the run continues.
A direct push to main reports `merged and pushed as <hash>` and tells the unit to continue.
When main lacks an integration merge, the notice gives the branch and merge hash.
The notice tells the unit to wait for the on-main notice.
Promotion prints one `on main <hash>` line for each saved row that origin main contains.
If origin main already contains the merge at completion, the command prints the on-main line alone.
These rules apply to groups and single checkpoints.
A change review scan failure leaves completed checkpoints done and lets the next group claim proceed.
The next scan adds the remaining review rows for the production.
A root production scans `origin/main` when its first-parent chain contains the tip of `origin/<merge branch>`.
Otherwise the scan reads `origin/<merge branch>`. A child production always scans its own branch.
The scan keeps its record under the merge branch name.
`promote-main` releases the main push lock before it scans for review rows.
The scan reads the new first-parent merges of the push first.
If the scan fails, the command reports the failure and exits with a nonzero status.
Repeat the same command to scan again when main already has the tip.
A search limit resumes from the saved position when main and the base are the same.
The group files its remaining intermittent and unexplained failures before it archives the completed record.
The gate logs stay with the group evidence.
Exit 0 reports a fully merged group. Exit 1 reports a hold, a return or a failure. Exit 77 reports a tree change.

Shrink and as-built items use the plan slug from the commit subject in the configured plan folder.
For a plan outside the repository, the merge gate uses `docs/plans` for these items.
Subjects without the closing-item format retain the configured plan.
Ancestry uses each pending commit's first parent as the test merge base.
It skips the commit if a clean test merge leaves the fetched `origin/main` tree unchanged.
Ancestry holds on a root commit, a tree change, a conflict, or a configured custom merge driver.
The hold names the first such commit by its short hash and subject.
A row that repeats a checkpoint in the batch receives instructions to resume it alone.

`test_merge_checkpoint_batch.py` checks shared publication and scans the production files.
The `_resume`, `_interrupt`, `_publish` and `_stop` parts check batch recovery.
The `_claims`, `_validation`, `_conflicts` and `_carried` parts check groups.
`test_merge_checkpoint_rerun.py` checks publisher records and review recovery.
The `_interrupt`, `_handoff`, `_groups`, `_publication` and `_return` parts check recovery after interruption.
`checkpoint_run_test_support.py` supplies shared fixtures for these tests and the fast-track tests.
The fast-track `check-gate` process imports the queue and recovery fixtures from `fast_track_check_test_support.py`.

Findings-ledger tests remain in `scripts/direct/test_findings.py`, with `findings_test_support.py` restoring one private fixture seed at the same path for each case. Commands execute the real CLI in-process with a fresh module namespace, so every invocation rereads configuration and all ledger, event, parser and locking code stays active. Stable-ID persistence across invocations and unusable-configuration cases retain real Python subprocesses. All original test bodies and assertions are retained.

Conversation-pause hook behavior tests live in `scripts/hooks/test_conversation_pause.py`; `test_conversation_pause_processes.py` covers alarm budgets, executable exits and concurrent lock/delivery. Both use `conversation_pause_test_support.py` restoring a private fixture seed at the same path for each case. Synchronous behavior cases execute the real hook and CLI entry points and their current Python stand-ins in-process, with isolated input, output, environment, import-time fixture paths and signal handlers. Alarm-budget, concurrent lock/delivery and executable-error cases retain real processes; detached activity calls remain detached. Fixture release and activity waits use file events and a 600-second hang guard in `scripts/lib/test_hang_guard.py`. All original assertions are retained.

Style-planner tests use `style_plan_test_support.py`. Test files cover these subjects:

- `test_style_plan.py` (rank, scope and concurrency).
- `test_style_plan_phases.py` (written instructions).
- `test_style_plan_gate.py` (gate and formatting contracts).
- `test_style_plan_selection.py` (held judgments).
- `test_style_plan_ancestry.py` (judgment tips and synchronization).
- `test_style_plan_structure.py` (structure priority).
- `test_style_plan_refill.py` (unsynced product changes).
- `test_style_plan_recovery.py` (waits and interrupted phases).
- `test_style_plan_decisions.py` (decision tickets).
- `test_style_plan_batches.py` (large restructure batches).
- `test_style_plan_type_batches.py` (type read limits).
- `test_style_plan_declarations.py` (declaration following).
- `test_style_plan_decision_completion.py` (decision completion and recovery).
- `test_style_plan_sites.py` (moved sites).
- `test_style_plan_split.py` (split accounting and command orchestration).
- `test_style_plan_ownership.py` (busy rename references).
- `test_style_plan_module_owners.py` (busy module declarations).
- `test_style_plan_renames.py` (item reference edits).
- `test_style_plan_file_renames.py` (file moves and declarations).
- `test_style_plan_borrowing.py` (approval and footprint checks across owned families).
- `test_style_plan_checkpoint_refill.py` (disjoint work and two waiting checkpoints).
- `test_style_plan_pipeline_growth.py` (atomic footprint growth and rechecks).

Each class builds a complete Git/worktree fixture once and restores a private copy at the same paths for each test.
Synchronous CLI and formatter fixtures run their actual code in-process; a gate case retains the executable boundary.
Concurrent refill tests release on observed lock contention and check committed tickets and disjoint files.

The gate's main promotion takes the [shared main push lock](repair-rounds.md#shared-main-push-lock) after its hold and release waits.
The gate releases the lock after the local push to main.

#### Blocking List items

`file_blocking` files a Bug for an intermittent failure or a red test on main.
It records the failed test, the group, and the gate log.
It reuses an open Bug for the same test and cause and adds the new log.
It assigns the Bug to the unit that last changed the module file when the merge record identifies an active unit.
The merge showrunner owns the Bug when the module has no known owner.
The title uses `under load` when the test passes its only internal retry and the measured load exceeds the runner's CPU count.
The `merge blocking` List tag identifies these Bugs.

The merge group rules require a Bug for every intermittent failure, even when the rerun passes and the change can merge.
Keep the test in the gate.
A failure that does not reproduce by itself leaves other merges eligible.
A test that fails on main holds every pending row in the group.
Release a held row only after every blocking item closes, or after a green after-merge gate of the red fix for that item.
A fix for an open blocking item goes ahead of ordinary rows, after fixes already in the line.
`take-bypass` takes a red fix before orders. It stops no group and runs tests after the push.
`land_queue.py list` shows it as `red fix: next for take-bypass`.
`take-bypass` saves the List item of a red fix under its destination and commit in `red-fix-gates.json`.
The after-merge gate records the merge destination separately from the staff parent.
A green gate uses the destination and commit to remove the matching item from the holds of every row.
For older gate records without a destination, the gate uses the staff parent's name.
The gate also reads older entries that use only the commit as the key.
The item stays open for its producer. A red or blocked gate keeps the holds (linus, Dec 13).
If filing fails, hold the row and notify the merge unit.
Retry filing on the next claim.

### Small fixes on main

`commands/unit/fast_track.md` defines the fast-track exception for small fixes.
`fast_track.py --unit <unit> --production <showrunner name> --why "<one line>" <paths>...` selects changes against HEAD.
New files can be selected.
`copies.standing` supplies an isolated checkout of `origin/main`.
The command applies the patch with `git apply --3way`.
It sends the selected test modules and changed Python imports to the queue in one `gate.py --tests-only` call.
The gate runs the tests and imports from the candidate commit.
Each attempt uses `check_time_limit_seconds` for the gate run only. The limit starts when the gate starts, so the wait in the build line does not count.
At the limit, Fast Track sends SIGTERM to the gate and waits up to `GATE_CLEANUP_SECONDS`.
If the gate stays active, Fast Track sends SIGKILL to its process group.
The copy stays reserved until gate recovery finishes.
The gate uses the assigned target's limits and checks the tripwire markers.
An empty test helper can pass discovery.
A failed package import fails the gate.
`config/fast_track.conf` supplies the patch size, file count, push attempt, fetch retry, and refused path limits.
Fast-track refuses matches against `refused_paths` in the paths named on the command line or changed by the patch.

`GitRunner` is the only place in `fast_track.py` that starts Git.
It keeps successful reads of objects addressed by full hash for one `reconcile` pass.
Reads of refs and ancestry stay fresh, because another process can move them.
Snapshot ref writes and recovery ref deletes use one `update-ref --stdin` batch.
`copies.refresh_remotes` fetches both mappings in one fetch.
Before the split, the change reduced Git processes from 7,158 to 6,433 in `test_fast_track.py`.
It reduced fetches from 497 to 319 in the copies tests.
Fast-track tests now also use the `_restore`, `_recovery`, `_checks`, `_queue`, `_stall`, `_limits` and `_push` parts.

A successful check creates a `fast-track(<unit>): <why>` commit with `Fast-Track: <unit>`.
The shared `scripts.lib.main_push_lock` helper protects the final fetch and fast-forward push.
It also protects local promotion when fast-track calls that step.
The fast check runs before these holds.
A moved main causes another application and check within `max_push_attempts`.
The command then promotes through the production's configured targets and restores the selected source changes.
A refusal before publication exits 2.
A failure after publication exits 1 and retains the published commit.
A completed retry prints `already on main at <commit>` and creates no new commit.

Each attempt keeps a `PushAttempt` JSON record and recovery refs under `refs/fast-track/{selections,attempts}/`.
The refs protect the original trees from garbage collection.
Automatic restore requires overlapping requested paths.
It validates every original path before restoring any path and preserves later index and worktree edits.
An unrelated pending attempt produces a warning.
`--close-restore <attempt>` permanently closes automatic restore, retains the JSON record, and removes the recovery refs.
HEAD ancestry containing the pushed commit also closes restore.
`records.jsonl` under `FAST_TRACK_STATE_DIR`, default `~/.local/state/fast-track/`, records publication and pending review.
`--pending --unit <unit>` prints pending review diffs.
Broad reviews include these diffs and record their review pass.
Later integration jobs test published fixes.

`fetch_main` retries only Git failures containing `cannot lock ref`.
It uses `fetch_lock_attempts` and `fetch_lock_wait_seconds` from the command's configuration read.
Temporary checkouts use their own fetches and refs.

### Test-speed infrastructure

**`scripts/production/cli_fixture.py`**
- `invoke_cli(module, main, arguments, environment, cwd, *, combined_output=False, production_state=False) -> subprocess.CompletedProcess[str]` runs a script's real `main()`, with its parser, handlers and child commands, in the test process.
  - Inside the call it swaps `os.environ` (cleared, then set to `environment`), `sys.argv`, `sys.path` and cwd, and captures stdout and stderr.
  - Afterwards it restores those, the SIGINT/SIGTERM/SIGHUP/SIGQUIT handlers, and the module's global bindings (`vars(module)`).
  - `SystemExit` becomes the return code; a string code is printed to stderr.
  - With `production_state=True`, it first imports `scripts.production.showrunners` in the caller's environment.
    It then binds production registry paths and `note_file.AGENTS_DIR` to the fixture environment.
    The registry paths are `CONFIG`, `NOTIFIER_STATE_DIR`, `SHOWRUNNER_STATE_DIR`, `SESSIONS`, and `SEND`.
- `ImmutableGitSeed.create(root, branch, author, email, files)` builds one checkout plus a bare origin per test class, with `GIT_CONFIG_GLOBAL=/dev/null`. `copy_to(checkout, origin)` copies both trees and repoints the remote, so each case has private refs, config, index and origin without re-running git setup.
- Converted modules retain a `subprocess_cli=True` case for parsing, exit status, and executable behavior.
  `scripts.mac_test.test_offload_claims` and `scripts.mac_test.test_offload_commands` import `scripts.production.cli_fixture` by package name.

**Session host fakes.** Production, message, and shutdown tests use `scripts/herdr/fake_herdr.py` through `HERDR_BIN`.
They also use `scripts/production/fake_unit_host.py`.
It supplies session labels, pane reads, and a fake `/proc`.
See [herdr-adoption.md](herdr-adoption.md), Test doubles.
Production suites such as `test_waiting.py` use these fixtures.
The `ci_points` fake `gh` uses the `GH_STUB` shell and jq fixture in `test_ci_points.py`.

**`scripts/production/test_add_showrunner.py`** keeps its launch, account, trust and registry cases in one module, sharing `add_showrunner_test_support.py`. Each class builds an account/tool seed once and restores private files and symlinks at the same paths before each case. Synchronous commands run the real parser and handlers through `invoke_cli`; the fixture's herdr/systemd, registry and message scripts run in process with their recorded arguments and file effects intact. Git and the fake herdr agent-start command remain subprocesses. One complete launch case and the unset poll-default check retain their Python subprocess boundaries. Registry retries use a controlled clock, recording the requested interval; dummy session processes block on a pipe until cleanup, instead of expiring after 60 seconds.

Doc verification runs in `test_verify_doc.py` (workspace flags and judged trees), `test_verify_doc_checkout.py` (checkout and target reuse), `test_verify_doc_recovery.py` (missing or damaged indexes), `test_verify_doc_records.py` (edit detection and durable records), and `test_verify_doc_mac.py` (held-Mac routing). `verify_doc_test_support.py` builds one Git/tool seed per class and restores private copies at the same paths; standalone dev-feature consumers keep their own temporary fixture. The seed copies only the programs in `verify_doc_helper_files.txt` and the files that they import. A test that reads or runs another helper file fails with the name of the file. The list also names a file that these tests open by path and that another program imports, so the copy keeps the file when the import goes away. `test_left_out_files.py` checks this for the programs that the copied shell programs open and for the files of the admission code version. The real Python shim uses a seeded interpreter cache, and trivial rustc/refusal tools use shell stubs. The real Bash verification and Cargo-recording processes remain because these cases prove their environment, exit status and file effects across process boundaries. There are no fixture sleeps or admission-budget waits; explicit mtimes prove checkout reuse, and the named 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs. All original test bodies and assertions are retained.

Final gate records run in `test_verify_final_pass.py` and its compiler, script, unstaged, staged, untracked, failure, edit, commit, and record subject modules. `verify_final_pass_test_support.py` builds one real Git fixture per class and restores each case at the same path, with the real Python shim's interpreter cache seeded. The tests retain Bash verification, Git, Cargo stand-ins, and read-only queries across their process boundaries. They cover clean proofs, changed compilers/scripts, dirty trees, tool failures, concurrent edits, and record pruning; all original assertions remain. Fixture memory admits immediately, there are no fixed sleeps, and command completion uses a named 600-second hang guard in `scripts/lib/test_hang_guard.py`.

Quota reminders run in `scripts/whoami/test_quota_alert.py` and nine subject modules for Claude selection/reminders, delivery/legacy state, refusals, routing, repeat routing, recovery, recovery failures, cancellation, and restoration/notices. `quota_alert_test_support.py` supplies an optional class seed of private account, configuration, and registry files; each case restores the same paths, while existing fixture consumers keep their per-test construction. Alert logic and CLI handlers already run in process. The real Bash registry editor remains for validation, routing, restoration, and process-group cancellation. Storage contention and editor cancellation use events and pipes with a named 600-second hang guard in `scripts/lib/test_hang_guard.py`; reminder clocks advance explicitly, and the fresh catalog stamp prevents unrelated catalog synchronization. All original test bodies and assertions remain.

**`scripts/direct/recorder_fixture.py`**
- `invoke_recorder(arguments, environment, cwd, *, check=False) -> CompletedProcess[str]` runs the real `progress_history.main()` through `invoke_cli`, with the recorder lock and real child integrations.
  - It sets `CONF_DIR` and patches `models_registry.DEFAULT_PATH`, `pass_recorder.DEFAULT_MODELS_CONFIG_PATH` and `user_zone.CONF` from the fixture HOME.
  - `config_digest` has no cache, so each call reads the fixture files.
  - `check=True` raises `CalledProcessError`.
  - The module imports `progress_history` and `user_zone` at load time, before any HOME swap.
- `communicate_launcher(process, timeout=TEST_HANG_GUARD_SECS) -> tuple[str, str]`: on timeout it SIGKILLs and reaps the launcher's process group, then re-raises.
- In `test_progress_history.py`, `run_command`, `run_failing_command` and `run_unowned_command` go through `invoke_recorder`.

**`scripts/lib/release_waiter.py`**
- `local_release_waiter(holders, release) -> LocalReleaseEvents | IntervalReleasePolling`. `LocalReleaseEvents` watches the directories and their existing parents through inotify via ctypes, re-arms replaced directories, and treats queue overflow as a change. `IntervalReleasePolling` sleeps the caller's interval; it is used where libc has no inotify (macOS) or the call returns ENOSYS/ENOTSUP.
- `gate.py`, `wait_for_test_state.py`, `copy_watch.py`, `build_targets.py`, `scripts/build_queue/memory_feed.py` and `scripts/build_queue/memory_files.py` import it.

**`scripts/direct/local_release_wait.py`**
- `check_local_release(call_id, episode)` makes one check and does not wait. It returns None when the run must ask the queue again.
  If not, it prints the paths to watch (the holder directory and its files, and queue files where the wait needs them), their stamps, and `refresh <seconds>`: half of `estimate_refresh_seconds`. The shell loop of `verify.sh` waits.
  `verify.sh` calls its script; `VERIFY_LOCAL_RELEASE_WAIT_SCRIPT` overrides the path.

**`scripts/direct/wait_for_test_state.py`**
- `wait_until(ready, directory, timeout=TEST_HANG_GUARD_SECS, *, processes=())` arms directory events, checks `ready()`, then blocks in `select` on the inotify fd plus a pidfd per child process. An exited child's pidfd stays readable, so each one is observed once and closed. Without inotify or pidfd it polls every 0.01 s. It raises `TimeoutError` at the hang guard.
- `wait_for_file(path)` is a wrapper, also callable from the command line.

### Private runtime fixtures

`staff_test_support.isolated_staff_file` supplies private staff, notifier, showrunner, session, and pane paths.
It patches loaded modules and passes the same paths to fixture children.
Checkpoint tests use this shared helper instead of live registries.
`fixture_unit_location` publishes the staff location required by a test.
Configuration fixtures supply `CONF_DIR` and the real key limit comments.
Git-recovery tests use their own committed repositories.
`test_end_session` removes inherited `CODEX_THREAD_ID` and every `PLAN_DELEGATE_*` value before it supplies its test identity.
The shared hang guard protects expected events without shortening production waits.

### Python package imports

Repository imports use `scripts.<folder>` package names, including mock patch targets.
`scripts/lib/package_root.py` places the checkout root directly after the entry script folder without a duplicate.
Entry scripts load that helper after their docstring and future imports.
Bare `python3 <path>` therefore imports the entry's own checkout from any caller folder.
A copied entry without the helper can use an existing `PYTHONPATH`.

The gate starts test modules through the checked tree's `scripts/lib/py`.
It removes the caller's `PYTHONPATH` before the shim sets the checked tree's package root.
The gate refuses a tree without that shim.
`GATE_PYTHON` selects the test interpreter.
For script paths, the shim selects the script's checkout.
For stdin, `-c`, and `-m`, it selects its own checkout and passes `-P` before other Python arguments.
Outside the gate, it retains inherited Python paths after that root.
It preserves the caller's working directory, interpreter cache, version floor, and `CLAUDE_PYTHON` override.
`module_run.py` loads gate tests by package name.
The cloud guest bootstrap supplies its own root after a fresh clone.
Blender uses its own interpreter and sets `PYTHONPATH` explicitly.

`update_registration.state_block` imports `merged_checkpoints` in its body.
Each `scripts.statusline.counts_row` start saves 0.1 to 0.2 CPU seconds by deferring imports of `merge_checkpoint` and `gate`.

**Interpreter-cache seeding.** `scripts/lib/py` caches the resolved interpreter path in `$XDG_CACHE_HOME/claude/python3-<major>.<minor>`. The key uses the version floor from `lib/py`, currently `python3-3.12`. Worker fixtures set `XDG_CACHE_HOME` for each temporary HOME. They write `sys.executable` into that cache file. They unset `CLAUDE_PYTHON`, which bypasses the cache. This avoids Python resolution for roughly 19 helper launches per `verify.sh`, `review.sh`, or `assign.sh` run.

**Stub app-server shutdown** (`scripts/agents/codex_test_support.py`). The accept loop blocks in `select` on the listener and on a socketpair that `close()` writes to, so closing the server wakes it at once.

### Wait and sync overrides

| Override | File | Production default | How tests use it |
|---|---|---|---|
| `UNIT_EARLY_POLL_SECS` | `scripts/direct/review.sh` | `5` (s) | `0.01`; unset-default test sees one `sleep 5` |
| `UNIT_WORKER_POLL_SECS` | `scripts/direct/claude_worker.py` (worker polls) | `claude_worker_poll_secs=15` (s), from `config/direct.conf` | `0.01` |
| `UNIT_TOKEN_CLOCK_FILE` | `scripts/direct/verify.sh` | unset → `$SECONDS` | a file the test advances; unset-default test measures from `$SECONDS` |
| `UNIT_SYNC_WRITES` | `progress_history.py`, `findings.py` | `1` (fsync) | `0`; each has a test with it unset |
| `--durability {full,off}` (`LedgerDurability.DURABLE`/`DISPOSABLE`) | `scripts/usage/collect.py` | `full` → `PRAGMA synchronous=FULL` | `off`; default pinned by an SQL trace |
| `ADD_SHOWRUNNER_POLL_S` | `scripts/production/add_showrunner.py` (`POLL_S`, read at import) | `2.0` | `0.01`; default test imports with it unset |
| `leftover_timeout_s` (`OffloadConfig`, settings file) | `scripts/mac_test/eligibility.py` | `10` s | small or large per case; invalid values fall back to 10 |
| `UNIT_RUN_ROOT` | `end_session.sh` (passed to `unit_runs.py held --root`) | every run root: each `/session/<name>/run`, then `/tmp/claude/unit` and `/tmp/claude/delegate` | a temp dir |
| `GATE_STATE_DIR`, `GATE_PYTHON`, `GATE_BASEDPYRIGHT`, `GATE_UV` | `gate.py` | `~/.local/state/gate`, `sys.executable`, `basedpyright`, `uv` | scratch dir and stubs |

The build hold reader finds the run owner through `StaffRow.run`.
Tests use a private `STAFF_FILE` and private run folders.
The build hold guard checks the state overrides listed in `override_guard.py` and `.sh`.
An installed script exits 2 when a listed override is set or `HOME` differs from the account home.
Tests use the checkout's scripts.

Before the rename, each listed `UNIT_*` name had the prefix `PLAN_DELEGATE_*`.
`UNIT_RUN_DIR` had the name `PLAN_DELEGATE_BOARD_DIR`.
Runs that started before the rename still export the former names.
Readers retain those names while such runs can remain open.
The Bash scripts `review.sh`, `verify.sh`, `board.sh`, `end_session.sh`, and `memory_gate.sh` source `scripts/lib/unit_env.sh`.
That file exports each unset `UNIT_*` name from its former name.
Python readers use `unit_runs.environ(<name>)` or read the former name after the new name.
`unit_status.sh` reads the former name inline.
The status line reads assignments from staff rows instead of these environment names (`showrunner-automation.md`).

## Invariants

- **No test reaches live state:** `~/.codex*`, `~/.local/state/`, live run folders, a real herdr server, the real `codex app-server`, and phone sends. Test discovery never starts a real session host or builds a missing host binary.
  - Production quota tests supply `CodexAlertPassReadings` (`scripts/whoami/quota_alert.py`), and a patched `observe_workers_home` raises on any fallback to a live Codex home.
  - Sockets use private temp dirs or ephemeral ports. No test depends on a fixed port: the refused-start test binds an ephemeral port and closes it.
  - No test writes into the repo.

- **No wall-clock thresholds.** A timing claim is a work count (launches in flight, subshells traced with a DEBUG trap, barrier arrivals), a controlled clock (token clock file, injected durations), or a comparison calibrated in the same run (buildlog report: CLI CPU at full and quarter log size, three runs each). Fixture deadlines use the one 600-second hang guard in `scripts/lib/test_hang_guard.py`; they are not pass/fail limits.

- **Selection requires certification.** Unaffected modules may be omitted only by the dependency selector against a full certified ancestor. Full runs still cover every module; no test is disabled, no assertion weakened and no tier removed from the full gate. A red under load is fixed at its source: an event-driven wait, a drained pipe, an injected `TimeoutExpired`, a hang guard.

- **The gate finds test modules recursively.** Every `scripts/**/test_*.py` file outside `__pycache__` is part of discovery. Checks that require an installed system use a different file name. `scripts/berth/install/install.sh` runs the installed-hook check, `scripts.berth.tests.check_installed_hooks` from the checkout root, as its last step; a failed check fails the install.

- **Override defaults stay as they are.** Each default is pinned by a test that runs the real script or module with the override unset and observes the default through behavior: the sleep argument, the attempt count, the clock source, the fsync/PRAGMA call, the computed module value. No test reads a literal from source. A new override needs the same pin.

- **CLI contract kept.** A script converted to in-process tests keeps one subprocess test for parsing, exit status and launch. A moved test replaces its subprocess form; it never sits beside it with the same inputs and assertion.

- **No trivial tests.** A test is trivial when it cannot fail for a real defect: (1) it asserts a constant, literal or default against itself; (2) it repeats the implementation; (3) it tests the standard library or a mock it configured; (4) it only checks that a name exists or a module imports; (5) it duplicates another test's inputs and assertion. A short test that pins behavior a user or another script depends on is not trivial; when unsure, keep it. `docs/direct/write_prompt_contract.md` section 6 (`## Work Specification`) carries this as one line copied into every worker prompt that writes tests.

- **Phone-send guards stay.** `whoami/test_quota_alert.py::test_setup_blocks_real_phone_sends` and `lint/test_sweep.py::test_base_blocks_real_phone_sends` pin the fixture patch that stops real sends.

- **Signals.** A test that signals a child restores `SIG_DFL` before exec and waits for a ready marker written after the child installs its handlers (for example `runner-signals-ready`).

- **Fixture cleanup.** A fixture that times out reaps its process group and owned threads (`communicate_launcher`) before restoring the app-server fixture or HOME.

- **In-process cases are synchronous only.** `invoke_cli` suits scripts that do not mutate containers held in module globals.

- **The gate kills only what it started:** its own process groups, never by pattern.

## Calibration / gotchas

| Item | Value |
|---|---|
| Queue reservation | `program_first_peak_gib.gate=4`, with the progress window after admission |
| Runner governor | `gate_memory_limit_gib=4`, read when the gate starts |
| Recorded job reservation | Last sampled peak × 1.2 (`MEMORY_PEAK_MARGIN`) |
| Unrecorded module reservation | Largest recorded module peak × 1.2, or 640 MiB without module records |
| Unrecorded type group reservation | `type_checker_heap_mib` plus `TYPE_CHECK_OVERHEAD_MIB` |
| Memory sampling interval | 0.25 s or more; scheduler loop sleeps 0.05 s |
| Fixture hang guards | The one 600-second hang guard in `scripts/lib/test_hang_guard.py` (`wait_until`, `communicate_launcher`, script launches, follow tests) |
| Agents quota-handoff start timeout | 30 s, so socket round trips under load never race the five-second task deadline |

Representative gate runs on natedev (32 cores):

| Run | Wall time | 1-min load | Peak |
|---|---|---|---|
| Sequential | about 30 min | | |
| Parallel | 75 s | 6–22 | 2.3 GiB |
| Parallel | about 101 s | 30–58 | 2.54 GiB |
| Parallel | 150–195 s | 64–123 | 2.3–2.5 GiB |

The largest module peaks near 0.5 GiB. The gate's wall time is its slowest module, dependent on load and the changed test modules. The Mac verify tests run by subject in `test_verify_mac_*.py`: options (`offload`, `local`, `local_arguments`), fixture safety (`fixture`, `pressure`), configuration (`configuration`, `configuration_errors`, `result_paths`), results (`results`, `malformed`, `result_shape`, `result_status`, `failed_status`), routing (`fallback`, `fallback_announcements`, `fallback_diagnostics`, `arguments`, `routing`, `routing_changes`, `wait_records`, `holder_history`, `pacing`), release (`release`, `local_release`, `release_events`, `withdrawal`), retries (`lifecycle`, `memory_retry`, `memory_retry_clock`, `retry_clock`, `retry_hold`), copy races (`copy_results`, `copy_ownership`) and signals (`signals`, `signal_boundaries`). They share `verify_mac_offload_test_support.py`. Each class builds one private tool seed, restored at the same path before every test. The seed supplies the complete toolchain without host Nix discovery and matches its memory budget to its private 64 GiB reading; zero-memory and PSI-pressure tests still block real admission. File and child-exit events advance the fixtures; real Bash routing, token ownership, admission, copy watching and signal delivery remain exercised. Synchronous Mac claim commands run in process while their signals to copy subprocesses stay real. Token tests run in `test_verify_token_wait.py` (acquisition and clock defaults), `test_verify_token_queue.py` (supersession), `test_verify_token_fifo.py` (queue order and indefinite waits), `test_verify_token_history.py` (token-wait records), `test_verify_token_memory_history.py` (memory-wait records), `test_verify_token_build.py` (build arguments and binaries), `test_verify_token_check.py` (check argument ordering), `test_verify_token_release.py` (step ownership and release failures), `test_verify_token_detach.py` (worker detachment), `test_verify_token_ownership.py` (reclaim and signals), `test_verify_token_handoff.py` (memory and hold handoffs), and `test_verify_token_reservation.py` (reservations across token waits), sharing `verify_token_wait_test_support.py` and retaining real Bash, board and admission checks. Each token class builds one tool seed and restores a private copy at the same path for each test. The seed pins the Python interpreter cache and supplies the complete toolchain without host Nix discovery. Its 48 GiB memory reading and build budget admit both 12 GiB fallback promises without an unrelated 120-second ramp wait; zero-memory cases still block real admission. Output waits subscribe to log modifications, and memory and hold stubs wait for release events. These subjects are sized by summed child CPU (about 100 seconds or less per module), because CPU work spread across parallel modules lowers the gate floor; poll sleeps use immediate state rechecks or release events. Times taken at different loads are not comparable; compare at matched load.

Token ownership tests use `verify_token_ownership_test_support.py` on the unchanged shared token fixture. Each class restores its private seed at the same path. Subjects run in `test_verify_token_ownership.py` (live expired holder), `test_verify_token_same_copy.py` (overlapping generations), `test_verify_token_reclaim.py` (dead holders and old builds), `test_verify_token_signals.py` (step interruption), and `test_verify_token_cancellation.py` (waiting-call cancellation and portable cleanup). Real Bash, board acquisition, Cargo stand-ins, process groups and signals remain exercised. Linux test observations read live group/session metadata directly instead of spawning machine-wide `ps` scans. The existing sleep stand-in publishes a failed board acquisition then execs the same real sleep; acquisition and child-exit events replace the cancellation test's fixed polling. Waits use the one 600-second hang guard in `scripts/lib/test_hang_guard.py` under load.

Hold waits run by subject in `test_verify_hold_wait.py` (admission and command counts), `test_verify_hold_history.py` (phase attribution), `test_verify_hold_workers.py`, `test_verify_hold_director.py`, `test_verify_hold_mac.py` (remote bypass), `test_verify_hold_lint.py` (lint admission and width), `test_verify_hold_steps.py` (between-step accounting), `test_verify_hold_signals.py`, `test_verify_hold_events.py` (notification and fallback contracts), and `test_verify_hold_memory.py` (memory/hold ordering). They share `verify_hold_wait_test_support.py`, which reuses the Mac tool contract and builds one seed per class, restoring a private copy at the same path for every test. The complete fake toolchain and private memory budget avoid host discovery and unrelated admission delays. Real Bash verification, board ownership, admission, history writers and signals remain exercised; synchronous recorder and hold operations run in process. Their private Python shim directly execs the selected interpreter or recorder observer, omitting repeated version probes while preserving real script processes. Completed calls drain without repeated process scans; the original final marker scan still checks detached children before fixture cleanup. The release helper subscribes to nested waiter publication and cancellation events instead of polling.

The immediate Mac bypass test supplies ready evidence from its private provider on the first placement pass.
When the Mac evidence is pending, Verify can announce the natedev hold before the Mac passes.

Lint scope runs in `test_verify_lint_scope.py` (workspace and package fix/judgment commands), `test_verify_lint_selection.py` (check-only, feature refusal and examples), and `test_verify_lint_output.py` (shell output, tee failures and skipped commands). They retain every original assertion and the real Bash verification and invocation libraries. `verify_lint_scope_test_support.py`, also used by the lint cache, edits, fixes and formatter suites, builds one private tool seed per class and restores files and environment at the original paths for each test. Standalone fixture users retain their own temporary lifecycle. The fixture supplies Cargo metadata, fake Cargo/Taplo/Git tools and private memory readings, and marks that toolchain ready rather than rediscovering the host Nix environment. Interpreter selection still uses the real cached Python shim. There are no fixture sleeps, poll intervals or unrelated admission waits to advance; the 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs. The tests prove shell process boundaries, so those commands remain subprocesses.

Step routing runs in `test_verify_step_routes.py` (admission and refusals), `test_verify_step_routes_lint.py` (formatting and Mac judgment), `test_verify_step_routes_helpers.py` (helpers after a local mend), `test_verify_step_routes_results.py` (declined, lost and invalid Mac replies), and `test_verify_step_routes_restart.py` (stopped local steps). They share `verify_step_routes_test_support.py`, which reuses the committed Mac fixture contract and builds the route tools once per class, restoring a private copy at the same path for each test. All original assertions, fake-tool observations and the final child-leak check remain. Real Bash routing, admission, record transitions and tool processes remain because the tests prove their process boundaries. Holds change at fake-tool events rather than elapsed intervals; private memory and interpreter state avoid unrelated admission and discovery waits. The 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs. The original module still exports the route stubs for token-wait tests.

Unit status tests cover registered units, Claude liveness, tick health, user gates, and routing.
The modules are `test_unit_status.py`, `test_unit_status_decisions.py`, and `test_unit_status_routing.py`.
They share `unit_status_test_support.py`.
It builds one script tree per class and restores private copies at the same paths for each case.
Shell dispatch tables supply exact fake-herdr replies and argument logs.
The real status shell, production lookup, session registry, and pane readers remain subprocesses.
Registry processes wait for pipe EOF during cleanup.
The 600-second limit in `scripts/lib/test_hang_guard.py` detects hangs.
Dailies parsing and its separate test module were retired on 2026-11-11.

Example verification runs in `test_verify_untested_examples.py` (clean package) and `test_verify_example_acceptance.py` (accepted examples), `test_verify_example_markers.py` (test attributes and module files), `test_verify_example_manifest.py` (manifest refusal and diagnostic ordering), `test_verify_example_cache.py` (new tests invalidate passes) and `test_verify_example_edits.py` (edits during tests and session writes), `test_verify_example_dependencies.py` (dependency-scoped invalidation), and `test_verify_example_commands.py` (targeted tests and the removed verb), and `test_verify_example_final.py` (final command ordering). They share `verify_examples_test_support.py`, which seeds the private tools once per class and restores a copy at the original paths for every test. The seed pins the interpreter cache, marks its complete toolchain ready and matches its memory budget to its 64 GiB reading. Real Bash verification, Cargo metadata calls, command ordering and pass-cache writes remain exercised. Existing users of the unseeded workspace fixture keep their original lifecycle and environment through compatibility exports; the 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs.

- **Inherited SIGINT.** A suite started in the background of a non-interactive shell inherits SIGINT ignored, and bash cannot forward a signal it ignores. `SUITE_BOOTSTRAP` resets dispositions for gate jobs; a signal test still restores `SIG_DFL` itself.

- **The governor controls starts.** A job can exceed the governor after admission.
  A memory peak does not kill the job or fail the gate.
- **Module time limit.** For regular runs, the gate stops a module at `DEFAULT_MODULE_TIME_LIMIT_S` (1800 seconds, `--module-time-limit-s`).
  Its result starts `killed: still running after 1800 s, the module time limit`, and the gate fails.
  This prevents a stalled module from holding every gate behind it.

- **macOS has no inotify.** `local_release_waiter` and `wait_until` fall back to interval polling there.

- **pidfds stay readable** after the process exits; `wait_until` observes each one once and drops it.

- **Import-time paths.** A module computes its default paths when it is imported.
  Import it before changing HOME to a fixture path.
  `invoke_cli(production_state=True)` and `recorder_fixture.py` preserve caller paths this way.

- **Bindings, not containers.** `invoke_cli` restores module bindings, not mutable containers in module globals.

- **Shell override defaults.** Launcher and token tests remove test overrides when they check configured defaults.
  Claude launch checks use the current `test_assign_claude*.py` fixtures.

- **Red-suite reruns.** The gate retries eligible failed modules once, alone, as described above. A later full-suite rerun is the showrunner's rule.

- **fsync on tmpfs is already cheap.** `UNIT_SYNC_WRITES=0` matters on disk-backed TMPDIRs; `test_progress_history`'s remaining cost is process launches.

- **`build_targets` is already at 4 launches per module run.** Further launch cuts belong elsewhere.

## Why

- **The cost was process launches.** Measured `setUpClass` cost was negligible; production ran about 26,000 execs (about 15,000 git, about 4,000 Python) and worker about 22,000. Each fix therefore removes launches (in-process CLI, per-class git seeds, shell fakes, interpreter cache) or removes fixed waits, rather than reworking setup.
- **One job per module, not per suite.** Whole suites in parallel are bounded by worker (about 7.5 min). Per-module jobs are bounded by the slowest module, so further speed comes from shortening the slowest modules.
- **Separate memory settings.** The queue reservation controls admission of the gate.
  The governor controls parallel job starts inside the gate.
  Recorded peaks and remaining reservations prevent small startup readings from permitting too many jobs.
  The empty-run exception ensures that a job larger than the governor can start.
- **In-process CLI over subprocess.** A `python3 <script>.py` launch cost 380–440 ms, about 150 ms of it import. Running the real `main()` in-process keeps the parser, handlers and child commands real; the one subprocess case per script keeps the launch contract covered.
- **The interpreter cache is fixed in the fixtures, not in `lib/py`.** The cache misses only because tests point HOME at a temp dir; production resolution was already correct.
- **One shared restore implementation.** Worker reuses `scripts.production.cli_fixture.invoke_cli` through `recorder_fixture` rather than keeping its own copy; one implementation of environment, signal and binding restore is simpler to keep correct.
- **Overrides, not shorter production waits.** The production polls and timeouts are tuned for real agents and machines. Tests set a variable, a module attribute, a config value or a clock file; production behavior stays the same and is pinned by default tests.
- **Event waits over polls.** inotify and pidfd waits wake on the change itself, so tests are both faster and immune to load, where a fixed poll or deadline gives only one of those.
- **The phone-send guards are kept.** They look like tests of a mock, but they pin the patch that stops a fixture from sending real phone messages.
- **Trivial tests were rare.** The audit of 5,713 tests deleted five and moved no gate time; the criteria live in the worker prompt contract so new ones are not written.

Registration tests use `update_registration_test_support.py` and split into `test_update_registration.py` (timer registration), `test_update_registration_commands.py` (copied executable and usage-error boundaries), `test_update_registration_log.py` (time, log and scratch-state migration), `test_update_registration_review.py` (question review), `test_update_registration_questions.py` (stored questions and reports), `test_update_registration_open.py` (listing and urgency), and `test_update_registration_answers.py` (filing, answers and locking). Each class builds one Git fixture and restores a private copy at the same paths per test. Ordinary registration CLI calls and the current Python notifier stub execute their real code in-process with environment, argv, cwd and import-time paths restored; Git and copied-command boundary tests retain subprocesses. The list-lock test proves a real child holds the exact lock with a nonblocking acquisition, then releases it through a pipe instead of sleeping. Original assertions remain, with the elapsed-time lock assertion replaced by direct contention and acquisition assertions. The 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs.

The Bevy upgrade CLI tests (`scripts/bevy_upgrade/test_cli.py`) build one synthetic checkout, lockfile, upstream fixture and tool seed per class, then restore private copies at the same path for each test. Behavioral cases run the real parser and handlers with isolated process state and network rejection. The current Python tool fixtures run in-process, preserving their record reads, lock probes, event ordering and failures; the start case retains a real CLI interpreter and both tool wrappers. Save/fetch tracing still checks the real record lock and single-save behavior. No sleeps, polling or scheduler budgets are involved.

The unit-transfer tests use `transfer_unit_test_support.py` with private staff, Git, configuration, and terminal fixtures.
They check parent changes, retained worktrees, unchanged configuration bytes, tab reconciliation, and repeated transfers.
The tests also retain staff-keyed stall files across the transfer.

Lint cache checks run by subject in `test_verify_lint_cache.py` (record scope, fixed and formatted trees), `test_verify_lint_cache_fix_limit.py` (a passing judgment at the repair limit), and `test_verify_lint_cache_mend.py` (mend rewrites). `verify_lint_cache_test_support.py` reuses the committed lint-scope fixture, including its one seed per class and private copies at the same paths. It enables pass records through `UNIT_RUN_DIR` with no team role, so cache checks do not also open a director Cargo token or progress window. The real Bash verification, cache keys, invocation policy and existing fake tools still run as processes. Every original assertion remains; waits use the one 600-second hang guard in `scripts/lib/test_hang_guard.py`.

`collect_test_support.py` builds one source fixture per class and restores private copies for each test.
`test_collect.py` checks local collection, the pass lock and the SSH guard.
`test_usage_report.py` checks historical Mac reports against a local ledger.

`test_verify_tree_cancel.py` keeps source and external-document coverage; lint,
progress-history, token reacquisition and Mac cancellation live in
`test_verify_tree_cancel_{lint,history,reacquire,mac}.py`.
`verify_tree_cancel_test_support.py` seeds the full Git workspace once per class
and restores private copies at the same absolute path. The real verifier,
watcher, Git edits, process descendants, cancellation signals and original
completion bounds stay in use. Fake lint rewrites wait for parent acknowledgments,
which also check that judgment watching has not begun; memory transitions use
file events. Simple tool replies use shell builtins, and session cleanup reuses
the token ownership fixture's process metadata observer.

Lint repair ordering runs in `test_verify_lint_fixes.py` (successive fixes before judgment, with cache off and on) and `test_verify_lint_fix_failures.py` (formatting after failed repair and preservation of the final judgment status). Both reuse the committed lint-scope fixture, which builds once per class and restores private copies at the same paths. The convergence test inherits `VerifyLintCacheFixture`, enabling pass records through `UNIT_RUN_DIR` without an unrelated director token or progress window. Real Bash verification, source hashing, fake Cargo/Taplo/Git processes and every original assertion remain. There are no fixture sleeps or polling intervals; the existing 600-second hang guard in `scripts/lib/test_hang_guard.py` only guards hangs.

Tree watcher scope tests use the Git workspace fixtures in `scripts/direct/tree_watch_test_support.py`.
The tests run the shell watcher and advance its clock after each file check.
Git snapshots and file writes use production code.
The tests require two checks without a change before they check a change that must fire.
The change and parent-exit tests keep their 2.5-second bounds.

2026-11-11: Dailies input, rendering, and their dedicated test fixtures were retired.
Use [/showrunner:units](../../commands/showrunner/units.md) to read current unit status.

## List 527 run word migration

The migration changes `merge-gate` to `gate` and `targeted-test` to `test-affected` in the live AWS launch journal.
The live migration ran on 2026-12-02 at 09:54 EST.
The post-migration count was zero in the AWS launch journal and the other checked stores.
Tip 2 removes the old aliases from the AWS cost report, the AWS prices page, and the queue.
New gate test fixtures use `gate-tests` as their parent.
Nightly notices use the `gate-nightly:` and `gate-nightly-not-run:` keys.

The AWS writer takes `cloud-gate-launches.lock` before it opens the journal.
Buildlog appenders compare the locked inode with the current path.
They reopen the file if a replacement changed the inode.
The migration preserves the byte offsets of complete rows and the bytes of any incomplete tail.

If set, use the queue service's absolute path for `BUILD_TARGETS_STATE_DIR`.

1. Deploy Tip 1 with the writer changes and the reader aliases.
2. Wait until every cloud gate worker and journal appender from before the deployment exits.
3. Record the `AWS launch log` count from the preview in the deployed checkout on natedev.

   ```sh
   ./scripts/lib/py -m scripts.production.migrate_gate_words ~/.local/state --dry-run
   ```

4. Keep new AWS callers with older or unknown revisions idle until migration ends.
   Check `ps -eo pid,lstart,args` for AWS callers, including `gate.py --types-only` and cloud gate workers.
   Identify each caller's checkout from the script path or `/proc/<pid>/cwd`.
   Wait for every caller whose revision is unknown or lacks Tip 1 to exit.
5. Wait until no row in the queue view shows `waits for launch`.
6. Run the migration on natedev.

   ```sh
   ./scripts/lib/py -m scripts.production.migrate_gate_words ~/.local/state
   ```

7. Check that the preview now reports zero old AWS launch rows.

Keep the services running.
A concurrent ranking read can detect the journal replacement and end its AWS attempt before launch.
The queue can place the run on another machine if its request permits that machine.
If the launch journal lock is busy, wait for it to clear and try again.
If a run stops during replacement, the next run removes its staging file under the launch journal lock.

A live preview also counts old words in the ledger, admission records, and buildlog.
It reports retained fixture folders and unidentified profile hashes.
If a writer holds `anon_peaks.jsonl`, the preview reports the skipped file.
A live run writes only to the AWS launch journal and its migration files.
A private state copy also supports changes to the cost ledger, admission records, buildlog, and retained fixtures.
Use `--gate-parent PATH` to add a fixture parent in the copy.
Use `--profile-keys PATH` to supply original affected-test profile keys as a JSON list.
Each key has the host, repository identity, old step, shape, test scope, package, sorted filters, and requested width.
Use the repository name if the reservation has no repository identity.
Use `"unknown"` if the reservation has no requested width.
The migration keeps records whose profile hashes it cannot identify.

## Cloud gate resource names

The feature uses `scripts/aws_target/cloud_gate_run.py`, `scripts/aws_target/cloud_gate.py`, `scripts/aws_target/gate_availability.py` and `config/cloud_gate.conf`.
The machines use the name `cloud-claude-gate`.
The instance `Name` tag and the resource `Workload` tags use `cloud-claude-gate`.
The instance profile has no CloudFormation tag property.

| Resource | Name |
| --- | --- |
| Bucket, role, profile, security group, launch template | `cloud-claude-gate-${DeploymentId}` |
| Expiry role, expiry function, schedule | `cloud-claude-gate-${DeploymentId}-expiry` |
| Log group | `/aws/lambda/cloud-claude-gate-${DeploymentId}-expiry` |
| Regional security group, launch template | `cloud-gate-${DeploymentId}-${AWS::Region}` |
| Regional expiry role, expiry function, schedule | `gate-${DeploymentId}-${AWS::Region}-expiry` |
| Regional log group | `/aws/lambda/gate-${DeploymentId}-${AWS::Region}-expiry` |

IAM role, Lambda function and schedule names allow 64 characters.
The regional expiry names use the shorter `gate-` prefix, so a region name of up to 19 characters fits.
The 2026-11-16 deployment failed in `ap-northeast-1`: its 65-character `cloud-gate-` role name passed the limit.

The box sends logs every `log_push_s=5` seconds.
The route reads module counters from each log download.
It writes the existing queue progress format through `progress_profile.publish_counter`.

The route admits with `CloudPlace("aws")` before it requests a box.
The route uses its own pid as the run identity.
The build queue releases the slot when the route ends.
The route passes the reservation sidecar path to the scaler service.
The service writes module progress and `CloudProgress` beside that path.
The cloud state records the phase, vCPU count, failed module count, and update time.
The phases are `requesting`, `setup`, `running`, and `uploading`.
The route reports an uncertain launch to the queue as pending settlement.
The route requests no local memory for a cloud gate.

## Verify function tests and process lifetime

`scripts/direct/shell_function_test_support.py` supplies `shell_functions(path, *names)`.
It extracts named top-level Bash definitions in the requested order and refuses a missing name.
Fixtures must supply each extracted function's current dependencies from their owning modules.
For example, `run()` needs `buildlog_step_compiles` from `scripts/lint/invoke.sh`.
A missing helper produces status 127 and does not test production behavior.

Direct tests call real production functions when no process boundary is part of the assertion.
`NextestArgumentTests` calls `compose_nextest_args` with the real metadata helpers.
The real Mac-argument runs retain decline-to-local, busy-result, and plain-package `no_tests` coverage.
The `no_tests` run observes `--no-tests=warn` at both consumers and counts one call at each.
A composed argument alone cannot prove what its consumer receives.

`call_mac_functions` supplies private tools and records for real result and retry functions.
`run_unblocked_step`, `invoke_taplo_at`, and `start_owned_step` provide direct calls for their subjects.
The lint judgment tests call `run_lint_judgment`, `run_lint_held_sequence`, and `run_lint_sequence` directly.
`FirstJudgmentRepairTests` calls `first_judgment_permits_repair` with a private log.
Real verifier cases retain status 1 and signal-status coverage because the hold-stop path depends on status.
A retry-deadline check retains its real routing path when a direct call would miss a removed consumer check.
See [Verify test cost](verify-test-cost.md) for the measurement method and module costs.
Compare paired runs under the same load; isolated wall-time changes do not prove a CPU improvement.

Each fixture that reaches repository setup provides a root `Cargo.toml` at its temporary Git top level.
A no-manifest case calls Bash directly because the inherited `verify()` helper reads the manifest before Bash starts.
A subprocess with no `cwd` inherits the caller's repository.
Script-copy fixtures must also copy the helper's current library dependencies.
DEBUG hooks that observe commands inside moved functions require functrace.
A hook that matches `BASH_COMMAND` must match the current command text.
Otherwise the test can wait until its hang guard without reaching its observation.

`VerifyHoldWaitFixture.fixture_cleanups` includes each failed inner cleanup's traceback.
`reap` reports each remaining PID with its command line.
`assert_nothing_outlives` fails with those identities after its cleanup attempt.
`wait_for_marker_exit` observes marked process exit; reaping remains a separate operation.
`start_memory_queued_lint` parks a real verifier through private zero-memory admission for signal tests.
A sleep stand-in accelerates only the intended admission poll, while renewer sleeps retain real delays.

`local_hold_environment` restores only keys that it changed.
It does not clear the whole environment while another thread can read it.
Both hold-environment contexts use `hold_recorder_exits` before restoring environment or removing the fixture root.
The helper records each `hold-event-recorder` thread as `HoldRecorderStart` before its `start()` returns.
It waits for startup, then joins only threads with an assigned `ident`.
On timeout, it kills recorder children and reports `fixture hold recorder never exited`.
A detached hold recorder does not carry the normal test process marker.
Without this wait, a late write can make directory removal fail with `ENOTEMPTY`.
The next fixture copy can then fail because that directory still exists.
Deadline tests watch private folders, so another test's event cannot end their wait.

Mac signal-boundary tests control both sides of `MAC_RUNNER_PID=$!` and include TERM and INT.
They wait for log removal before permitting the delayed runner or tee to continue.
Their final checks require the signal status, no runner or local work, no token record, and an empty temporary folder.
Fixed sleeps and retries cannot replace these ordering checks.
A group-signal test uses `scripts.lib.process_group.send_process_group`.

`OffloadSettingsTests`, `OffloadCommandFixture`, and `RepositoryClaimTests` use `copies_environment` for private mirror leases.
The private `copies.conf` in their `CONF_DIR` selects that root.
The Linux fake `df` selects units from option arguments only.
A letter `G` in a mirror path must not select GiB output.
`LinuxShellTests` need a usable rustup toolchain because they reach real rustc.

The renewer-boundary test observes the exact sleep PID assignment.
Only the renewer's sleep may stop; inherited jobs must survive.
Memory-growth reproductions use a bounded scope, such as `MemoryMax=3G` with swap disabled.
`step_selection.py` must remain cheap because every target command imports it.
`parse_port_cell` imports `cell_value` locally, so progress-history startup avoids unrelated production and message imports.

The gate owns each module folder through a `tool_folder` context.
The gate passes the absolute path of the module folder in `MERGE_GATE_MODULE_DIR`.
The runner puts its config-read log, scratch root, and review root inside that folder.
Before test discovery, the runner guards the real home’s `.claude/config` against Python reads and writes.
Python child processes inherit the guard through a temporary startup hook.
The runner removes the hook at the end of the run. A child checks that the hook still exists before it records a violation.
The guard records a violation in the module folder even when a test catches the error.
The gate reads that record as a tripwire and fails the module without a rerun.
For directory entry changes, the guard resolves symlinks in the parent path.
For file content writes, it also resolves the final symlink.
For a read, the guard checks only the open of a file. A list or a stat of the live folder passes.
It compares the path as the program gives it, without extra slashes and dot parts, and resolves no symlink.
The error for a read says to set `CONF_DIR` or to give the test its own settings.
In a run of `module_run.py` by hand with no `CONF_DIR` or an empty one, the tests read the settings of the checkout that holds the runner.
This is true for the launcher of the worktree and for the installed launcher in `~/.claude`.
The startup hook of the installed launcher reads its own live settings, so the runner prepares the test process before it starts the guard.
The runner removes `CONF_DIR` again after the tests, because the removal of its folders on the live build root fails while a test has `CONF_DIR` set.
With a `CONF_DIR` from the caller, such a run ends with this removal error and exit 1, also when each test passes.
If the checkout that holds the runner is the live folder, the guard refuses the read. Use the runner of a worktree.
On an AWS test machine, the live folder is a link to the settings of the tested checkout, so a resolved path cannot show a live read.

The guard covers the opens and the changes of files that Python reports as audit events. Non-Python programs, such as shell scripts, run outside the guard.
All modules of one run share the settings folder of the tested checkout. The guard does not protect that folder.
Python children can bypass the hook by replacing `PYTHONPATH` or disabling Python startup hooks.
Writes through an already open file descriptor also fall outside the guard.
The Python open audit event omits the directory descriptor. The guard skips relative paths in this event.

The runner supervisor removes these folders after it reaps the test processes, including after gate death on Linux.
The gate repairs permissions if necessary when it removes the module folder.
After gate death, recovery reports the retained gate folder for removal.
Standalone runners keep separate leases for their folders.
Style lint uses a temporary leased folder and keeps its standing Cargo target.
Style review keeps its input folder because the review worker reads it after preparation exits.


## Synchronous verify helpers

`verify.sh` shares one Python process across synchronous helper calls.
See [Synchronous verify helpers](build-targets.md#synchronous-verify-helpers) for the protocol, process exceptions, recovery, and trace format.

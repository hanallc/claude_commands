# Build targets

## What it is

Each build target has its own platform, capacity, hold, and admission rules.
natedev uses the local memory gate, Cargo token, and build-folder limits.
SSH targets use their configured runner and claims.
The Mac admits one job per repository, so different repositories can run together.
`verify.sh` selects targets through `step_routing_rule` and the configured target order.
A held target admits only work that its hold rules permit.
[Mac step offload](mac-test-offload.md) describes remote execution and claims.

## How it works

### Targets: `config/build_targets.conf` and `scripts/build_targets/target_config.py`

- `scripts/lib/conf.py` reads the config as `key=value` lines.
  No job selects `cargo-aws` until Nate adds it to `targets` and sets `enabled.cargo-aws=on`.
  The target accepts direct `cargo nextest run` commands only for cargo-liner. Both unit and merge tests qualify.
  Local steps, tree writes and macOS tests cannot use it.
  The hourly Spot cap is 0.157 USD. The queue tries the next target if the box cannot run the test.
  natedev uses `kind.natedev=local` and `platform.natedev=linux`.
  The Mac uses `kind.mac=ssh`, `platform.mac=macos`, and `settings.mac=mac_test.conf`.
  `config/mac_test.conf` retains the Mac settings.
  The user removed the permanent AWS builder.
  The registry lists the cloud gate scaler and the Cargo test target.
- The `needs` key beside an AWS lane names its machine kind.
- The `cap` key gives its maximum Spot price in USD per hour.
- A Hana GPU test counts in the Hana lane and the GPU test lane.
- `target_config.py` reads configuration through `scripts.lib.conf` without importing coordination state readers.
  `LocalTarget(name, platform)` and `SshTarget(name, platform, settings)` form the `Target` union.
  `Platform` is `linux` or `macos`. `ConfigError` aliases `conf.Unusable`.
  `read_targets` returns the configured targets in order.
  Names must be distinct and nonempty.
  Missing or unsupported kind, platform, or settings values raise `ConfigError` with the key.
  A missing settings file also raises `ConfigError`.
  `CONF_DIR` selects private test configuration.

- `targets.py` re-exports those names, so callers import them from one place. `build_hold.py` imports `read_targets` from `target_config` directly; going through `targets` would form the import cycle `build_hold` → `targets` → `build_hold`.
- A new `ssh` target needs a registry entry and its own settings file.
  It reuses the configured runner for probes, copies, execution, and release.
  `mac_test.state_paths(target)` resolves each registered target's claim, block, and backoff state.
  The Mac uses `~/.local/state/mac-test`.
  Other targets use `~/.local/state/build-targets/<target>/`.
  `BUILD_TARGETS_STATE_DIR` changes the root, and tests use it.
  The former AWS target has no shipped registry entry.
  Cloud gates and teardown read the AWS state folder without target registration.
  [AWS cloud gates and the former build target](builds-aws-target.md) describes that state.

### Temporary files for Cargo and hand commands

On `mac-linux`, the private `/tmp` uses at most half the guest memory, with an upper limit of 8 GiB.
The command handles write errors when `/tmp` fills.
After a command fails, the guest prints the memory limit for `/tmp` and keeps the exit status.

Before the first command, the AWS Cargo box checks that `/dev/shm` has at least `gate_box_module_memory_gib` GiB free.
The box reports an error if the folder is missing, lacks space or refuses writes.
It counts program memory and temporary files together against the same limit.
The log gives peak temporary storage, peak program memory and the capacity of the memory file system in bytes.

### Gate placement

A Claude gate keeps its configured targets in registry order, including targets with a closed switch or lane.
The queue reads each switch and lane on each pass.
An automatic gate that can use AWS waits for AWS while it is on.
A request with caller-chosen targets skips the AWS-first hold after the queue confirms producer authority.
A unit request waits for its producer to grant permission.
An automatic gate can use a ready target while another target needs a reading.
Hand test and type-check commands submit their commit through the prepared copy wrapper.
The queue can place a prepared gate on the local target, Mac Linux, or AWS.
A gate without a prepared handoff sends the `no-handoff` fact when it requests placement.
The queue uses the registry to select only the local target or a Mac Linux guest for this request.
The queue refuses the request if all direct targets are off.
Named module tests on `mac-linux` use `run.time_limit_seconds` for each module and the full run.
The controller writes a gate record for a full or `--affected` guest run in the `mac-linux` folder of Buildlog.
The record selection is `full` or `affected`, as on natedev. A named run writes no record.
The record includes module times and Mac load at the start and end.
A nested gate reuses its parent's placement and runs one job at a time.
On natedev, the gate checks the live parent reservation.
In a guest, it checks the parent gate process proof.
Promotion without tests uses natedev.
A hand test or type check uses the configured targets.
No build or test command has a word that names a machine (L2602 part a). A gate takes its targets from the configuration only.
A request carries what the step needs in the `facts` field: `macos` and `linux-only` (`--needs`; `verify.sh build --linux-only`), `tree-write` (`--writes-tree`), `gpu` (`--gpu-targets`) and `local-only` (the `gate.py` flags that keep a gate on the local machine).
The queue builds the route from `facts` and keeps no route that the caller sent. A gate's route is any eligible target; its candidates hold its targets.
When the configuration excludes every machine but the local one, the route shows the local machine with the exclusion reasons (`placement.constrained_step_route`).
Each placement request sends its command kind. A request with no command kind is refused for every caller with one line.
A gate request sends the `gate.py --box-type` and `--region` pin (List 931) in `aws_only`, and a named module under its parent's reservation sends that reservation in `reservation`. The queue reads no argv for either.
`linux-only` names any Linux machine: natedev, mac-linux and the AWS scaler. The queue keeps only those candidates. It needs no proof.
`macos` needs proof: a Mac job of the code (the nightly run or the folder sweep), an earlier lint step of the run that failed on the Mac, or a lint step under a natedev hold. A Mac permission is also proof. A request without proof gets one refusal line.
The admission service reads the peer process from the socket and walks its parent chain to the first Claude session. The staff row of that session holds the permission.
A detached run has no session on its chain. Its run record (`UNIT_DETACHED_RECORD`) names the staff row, and its supervisor must be on the chain.
The record must be in the `detached_runs` folder of that staff row's open run or of its staff folder (`unit_runs.staff_run_folder`). A run that starts with no open run keeps its record in the staff folder. The staff folder does not count for a producer, because no tool starts a director run for one. A record path in another folder proves nothing.
A failed read refuses only that request; the service keeps serving.
A unit that needs one machine sends a normal message to its producer. The producer runs `allow-machine`. The next run of that unit goes to that machine.
The rule checks the permission at each send. The assignment of the run takes it, so a run that waits keeps the permission free until it starts.
The first run that the permission pins keeps the pin past `--until` while it waits, for example for a busy Mac. A closed machine can end the pin of a gate or a hand command (List 2754, below). Its assignment then takes the permission.
A run or step that is in line at the grant does not take the permission. Only a run that starts after the grant takes it (L2602 part b).
When the queue cannot read a step's configuration and refuses it, the refusal also names a permission of the caller that does not cover the run, and the reason.
A producer can pin the next run of one staff member to one machine: `admission_client.py allow-machine <member> <machine> --until <time> "<reason>"` (List 2602).
`<member>` is a staff name, staff id or session id.
`--until` is `HH:MM` today or `YYYY-MM-DD HH:MM`, in the user's zone. A past time is refused. The reply prints the date.
The service keeps the permission in its state. A unit or showrunner holds its own permission; a worker's permission is held by its unit.
A permission that names a worker covers only that worker. A permission that names a unit or showrunner also covers its workers (L3152).
A holder keeps one unused permission for each machine, so a unit can hold a Mac permission and a natedev permission at one time.
A second permission for the same holder and machine is refused while a live run holds the first.
A second permission for the same name keeps the pin of a run that the first one pinned and that still waits, so that run takes the new permission (L3116).
A second permission for another name in the unit, for example for one worker, takes no pin. The run that waits keeps its own permission, and the new permission is for the next run of the named worker (List 6007).
While a run lives and waits with its pin, the permission belongs to that run only, before and after the end time. No other run of the unit gets it. When the pinned run ends without a place before the end time, the next run gets the permission.
A run holds one permission. A new run takes the waiting permissions in grant order.
The assignment of the next request of that holder that the rule lets through takes the permission. A refused request does not take it.
Later steps of the same run keep the permission until the run ends.
A step outside a run (for example `mac_queue_run.py --kind install`) binds the permission to its one runner process (pid and start time). A busy-Mac retry of that process keeps the pin. A new process of the same session finds no permission, and the permission ends when the runner ends.
A permitted request that asks for nothing keeps only the candidates on the permitted machine, pinned to that machine.
A step with the `macos` fact stays on the Mac when the permission is for a machine that is not a macOS target. The permission stays for the next run that fits.
The queue does not pin a gate or a hand command to a machine that is off or has 0 lanes for it. The run goes where it goes with no permission, and the permission stays for the next run that fits (List 2754). A gate can never run on the Mac, and some hand commands can run only on natedev. The queue does not pin such a run to the Mac, also when the Mac has an open lane (List 6427).
When the Mac has no lane or a lane of 0 for the repository of a permitted gate or hand command at the first request of the run, the wait text in the run log and on the Builds page says: "This repository has no place on the Mac, so the permission has no effect." The producer gets one message with this sentence for each permission (List 6427).
When the machine closes while such a run waits with a pin, the queue removes the pin at the run's next request. The run keeps its place in the line, and it gets no pin again. When no other machine can take the run, it keeps the pin. A run that already has an assignment on the machine keeps it.
A verify step keeps its pin, because `verify.sh` reads the same permission.
An unused permission ends at its `--until` time.
A natedev permission whose words name a reservation (reserve, hold, blocked, claim, busy, showrunner, ruling) is refused. To keep tests off the Mac, use `/build:mac block <why> hours N` (user, 2026-10-18).
A machine reservation of the pinned run that fails after the `--until` time ends the permission. The run's next request gets the one-line refusal, so the run stops, and the producer gets one notice.
The service log names the producer each time a run takes a permission.
A direct Codex call gets no permission. A detached Codex run uses the staff row in its run record.
The record must be in the detached runs folder of that row's open run or, except for a producer, of its staff folder. A worker's record can also be in the open run folder of the unit it reports to (List 2762). The staff folder of the unit does not count for a worker.
`verify.sh` asks the queue for the caller's permission at each verify call, and sends its run (`BUILDLOG_RUN`). The queue answers with the permission that the run holds, also after its end time, or else with an unused one. So after a step takes the permission, each later step of the `verify.sh` list has the same pin. A run that was in line at the grant gets no pin (L3152). No variable sets the pin. A fixture queue answers a test with the test's `FIXTURE_MACHINE_PIN`.
A Mac pin makes a Mac-only run. A natedev pin makes a local run with the reason `producer <name>: <reason>`.
A pin to another machine pins the movable steps to that machine.
`verify.sh` refuses `--mac`, `--local` and `--target` with one line: "You may not ask for a machine; only a producer can authorize a named machine."
The configured default needs no proof.
The queue builds the candidates and the selection of each step from the request fields and its own configuration (List 2760).
The client's candidates, its selection and its settings files name no machine and are not read. A caller's `CONF_DIR` changes nothing.
No request field names a machine. A producer permission or a proved Mac copy makes the pin.
The `facts` field gives the route: `macos` without a tree write makes a Mac-only selection and no pin, and `linux-only` keeps the Linux candidates.
A step whose candidates are only Hana GPU targets (`--gpu-targets`) keeps the configured `gpu_test_targets`.
A step with a repository path that is not an absolute folder is refused with one line: the queue cannot read its configuration. The command kind is required.
A read error of the queue's configuration files refuses the step with one line: "The queue cannot read its configuration for this step".
A Mac copy (`copy_watch.py`) runs on the Mac target the same `cargo nextest run` words as a live `cargo nextest` step of the caller's own run. The parent's profile words are left out.
The queue pins that copy to the Mac and drops its local candidates. Any other copy of a caller that is not a producer is refused: "The queue cannot prove this copy".
A direct `offload.py` run sends the `macos` fact. `offload.py` has no `--target`; an assigned run reads its machine from the assignment.
The rule and its configuration reading run at the first send of an episode. A repeat send of the same bytes passes as the first send did.
It keeps the route and candidates that the rule gave the first send, and it takes no permission again. The service saves the digest of the first send, so a reload keeps the check.
A later configuration change cannot refuse a waiting step. A send with changed bytes is a new ask.
`mac_queue_run.py` sends each Mac command with `--needs macos`. The queue proves macOS for a Mac command kind (`shot`, `install`, `probe`, `run`) only for a Mac job of the code:
a caller whose full cgroup path is the system unit `/system.slice/build-folder-sweep.service`, or the user unit
`claude-nightly.service` under `app.slice` of the queue user's manager. A unit of the same name in another tree is not a Mac job.
Root sets the system cgroup. The user can start a unit in its own tree, so the nightly proof holds against the flags,
arguments and fields of our tools, not against a process that forges its unit on purpose (bob, 2026-12-10 17:00).
The Mac smoke (`mac_run.sh`) has no service, so each Mac smoke needs a producer's permission for the Mac (bob, 2026-12-10).
The command kind alone is the caller's claim and proves nothing. A hand Mac command needs a producer or a producer's permission for the Mac.
A lint step that names `macos` is proved when an earlier lint step of its run failed on the Mac, or when a natedev hold applies to its caller.
The queue decides a lint step from its command words (`cargo clippy` or `cargo mend` with no `--fix`), not from its kind.
It records an earlier step as a lint step by the same command words.
A step that names `linux-only` is proved when an earlier lint step of its run failed on natedev, or when an earlier Mac step of its run skipped Linux-only code of this package.
The second proof is for every step kind: `run_step` in `verify.sh` gives each Mac step of a Linux-only package its natedev follow-up.
An earlier step proves a fact only for its own run: the run's process (pid and start time) must be on the caller's chain.
A natedev lint step runs as a transient user unit, `build-step-<hash of episode and attempt>.service` (List 2681).
`invoke.sh` starts it with `systemd-run --user --pipe --wait -p 'ExecStopPost=/bin/sh -c "exit 1"'` when the grant names the unit.
The failed stop-post command keeps the ended unit loaded as failed. `RemainAfterExit=yes` keeps the unit active, and then `systemd-run --wait` never returns.
`systemd-run` then exits 1 for each step, so `invoke.sh` reads the step status from the unit's `ExecMainCode` and `ExecMainStatus`.
The unit runs the step wrapper around the granted command, and it takes the caller's exported variables with `-E`. `invoke.sh` reads their names with `env -0`, because the bash of `nix develop` has no `compgen`.
At the step report, the queue reads the unit's ExecStart argv and its main exit status from the user manager, then removes the unit.
The queue records the step only when the argv is the wrapper around the granted command and the main process exited by itself.
The status in the caller's `finish-step` report does not count for a natedev lint step. A report from another process records nothing.
The queue also removes the unit of a natedev lint step whose owner ended with no report.
Cost: two `busctl` calls and two `systemctl` calls in the service for each natedev lint step that ends.
The hold proof is for a lint step only. It reads the kernel's peer process and the session of the caller's staff row, not the request.
A caller with no staff session, or a peer that is gone, proves nothing.
A declined or failed step ends a permission after its end time only when the step ran on the permission's machine.
A held natedev sends the lint judgment to the Mac. The Mac fix pass judges the formatted tree on the Mac with the same proof.
`--gpu-targets` keeps the configured `gpu_test_targets`; a caller cannot name the GPU targets.
Checkpoint gates and batch probes pass no target names; `copies.py gate-step` selects the configured default.
A gate that does not request placement uses natedev.
The queue makes the gate's targets (`gate_targets.queue_gate_request`). The queue reads the enabled targets.
The `aws_only` pin keeps only AWS. A `local-only` gate keeps natedev. A gate under its parent's reservation keeps no target.
`GateTargets` records candidate names in registry order and reasons for excluded machines.
The Builds page shows these reasons in the Because field.
The AWS gate scaler uses its scaler registry entry.

The registry holds the AWS scaler `claude-aws`. It supplies `claude-aws`, mac-linux and natedev to Claude gates, in that order.
The admission service requires a synced [Mac Linux state root](mac-test-offload.md#mac-linux-guest-folders) before guest placement.
If setup fails, the next guest placement request retries it. Other targets remain available.
To register a scaler, include its name in `targets` and set `kind.<name>=scaler`.
Set `settings.<name>=cloud_gate.conf` for a scaler. Enable the target and its lane in `build_targets.conf`.
The queue checks the scaler on each placement pass.
It counts unbooked AWS grants against the spending limit.
A scaler assignment uses a cloud slot until the queue confirms settlement.

### Target state and eligibility: `scripts/build_targets/targets.py`

- `target_state(target) -> TargetState` writes nothing and opens no connection. `TargetState = Free(kept_claims) | Running(jobs: tuple[RunningJob, ...], kept_claims) | Held(holder, reason, since, end: HoldEnd, holder_session, kept_claims) | Unreachable(reason) | StateUnreadable(reason)`, with `RunningJob(what, since, idle: IdleSince(when) | NotSeenIdle, holder_session)`, `KeptClaim(what, repository, since, holder_session)` (`kept_claims: tuple[KeptClaim, ...]`, default empty), `holder_session: HolderSession(session_id) | NoHolderSession` (default `NO_HOLDER_SESSION`) and `HoldEnd = ExpiresAt(when) | ReleaseEstimated(when) | UntilReleased | AwaitingBlockRemoval`. All are frozen dataclasses.
- A `RunningJob`'s or `KeptClaim`'s `holder_session` is the claim record's `holder_session`. A `KeptClaim`'s `repository` is the claim's repository scope name, else the name of its worktree folder. natedev's `Held` carries the local hold key (the holder's Claude session id, or its given name when it is no live session); the Mac block's `Held` carries its `RecordedSession` name, else `NO_HOLDER_SESSION`.
- natedev is `Held` while `build_hold.home_holds` finds a hold in force: `ReleaseEstimated` with an ETA, else `UntilReleased`. The last release removes its file at once and natedev becomes free. Old cycle records still identify files left by a completed hold.
- The Mac is `Held` whenever a block record exists (`read_claim_block`, the same reader `claim` uses): `ExpiresAt` before its expiry, `AwaitingBlockRemoval` after it. It is `Running` when `mac_test.read_claims` finds a claim that holds work (`mac_test.run_holds_work`), with one `RunningJob` per such claim, oldest first, otherwise `Free`. Each kept claim (`mac_test.run_is_kept`) gives one `KeptClaim` in the `Held`, `Running` or `Free` state. `Unreachable` and `StateUnreadable` carry no kept claims. The state does not change or remove a kept claim. `status_claims` splits the Mac claim folder by `mac_test.claim_kind`: a `GUEST` claim belongs to `mac-linux`, and the `mac` state reads only the other claims. `TargetSnapshot.claims` keeps every claim. A claim file it cannot read, `claims/<repo>.json` or `run.json`, is `StateUnreadable`.
- `StateUnreadable` carries the `OSError`, `UnicodeError` or `mac_test.StateReadError` text. A failed-probe record also makes a target `Unreachable`, before any AWS state lookup.
- `target_eligibility(repo_root, package, routing: Routing) -> tuple[EligibleTarget | ExcludedTarget, ...]` gives one result per configured target in config order. `Routing = AnyEligibleTarget | LocalRequired(reason)`, with `ANY_ELIGIBLE_TARGET` as the shared value. A `linux` target is always eligible. A `macos` target is excluded with the `LocalRequired` reason under a natedev pin, with `repo` when the repository is unknown, its settings have no `linux_only.<repo>` key, or its workspace cannot be read. It is excluded with `linux_only` under the one rule in `eligibility.linux_only_policy`: a named package is checked alone, and no package checks every workspace member. A `check`, `lint` or `doc` step ignores `linux_only` (`eligibility.linux_only_applies`). Each `ssh` target is judged by its own settings file.

A Mac block lets each run that already started on the Mac or its Linux guest finish all its steps.
The pending block shows how many of these runs remain. New work waits except for the holder’s own work.
The watcher sends the free message once when the last run and any CI Mac job finish.
Only on nate’s order, use `/build:hold clear mac` to stop Mac steps that the queue started.
Only on nate’s order, use `/build:hold clear mac-linux` to stop guest gates that the queue started.

### The target command: `scripts/build_targets/build_targets.py`

Every command checks holds through `target_state`. The sole holder may run its own builds and launches. Another holder in force still makes it wait. Exit 0 permits work, 10 means held, 12 means unreadable hold state and 2 means a usage or config error.

| Command | Role |
| --- | --- |
| `status [--probe]` | Shows one line per target in the user's zone. See the status details below. `/build:status` runs it. |
| `eligible --repo-root <p> --package <n> [--local <why>] [--kind <kind>] [--target <name>] [--gpu-targets]` | Each target row has five tab-separated fields: name, eligibility, reason, settings path and platform. Eligibility is `eligible` or `excluded`. An eligible target has reason `-`. An SSH target has its settings path and platform (`macos` or `linux`). A local target has `-` for settings and platform. Errors print `build targets: <error>` and exit 2. |
| `register-local --call-id <id> --pid <pid>` | A nonblocking hold check for routing. Stores no call record. |
| `wait-local --call-id <id> [--pid <pid>] [--leave-hook <command>] [--caller <name>]` | Waits while a hold is in force. Release events wake it at once; polling checks every 15 s as a fallback. Prints the holder once and the 2 h notice once. An unmatched run adds `<speaker>: build has no run pointer (<run>); waits on <holder> hold for <purpose>.` Without a session, it adds `<speaker>: build has no session; waits on <holder> hold for <purpose>.` It prints this line once and sends the same line to the holder once. `hold_sender_timeout_seconds` limits the send to 30 seconds by default. A failed send prints `<speaker>: could not tell <holder>: <reason>` and the wait continues. A timeout reason names the limit in seconds. Invalid sender bytes use replacement characters. SIGINT and SIGTERM exit 130 and 143. From the second poll, a successful leave hook exits 75 for the free Mac. Records wait seconds and its PID for interruption, with no hold-cycle call record. |
| `check-local [--caller <name>]` | A nonblocking hold check. Without a caller, records a refused launch session for its release notice. |
| `interrupt-local --call-id <id> [--signal INT\|TERM]` | Signals a running `wait-local` for that call, checked by pid and process-start identity. |

An active Mac mirror busy backoff shows `mac: busy for <repository> until <HH:MM>` when the Mac is otherwise free.
Other Mac states show `busy for <repository> until <HH:MM>` after the state.
If several records apply, status shows the latest end time.

`eligible` uses the same five fields for plain, `--kind` and `--target` answers.
`verify.sh` reads platforms from this table in Bash.
Each loop uses its row's platform directly.
`target_platform` scans the saved table for other callers and starts no process.
Without a matching row, `target_platform` returns no answer and status 1.
`eligible` supplies platform data; there is no separate platform command.

- `status` shows `free`, `held by <holder> since <time>`, or `running <what> since <time>`.
  A held line adds `until <time>` or `release expected <time>` when the record has a release time.
  A running line adds `idle since <time>` when the watcher records idle time.
  Status also reports `unreachable` or `state unreadable` with the reason.
- The natedev line shows the live build queue when natedev has no hold, also when natedev is switched off.
  On the Mac, the line names natedev as the place to read the queue:

  | Queue | Line |
  | --- | --- |
  | One run at work | `natedev: running <step> (<repository>, unit <name>) since <time>; <n> runs wait` |
  | More runs at work | `natedev: <n> runs at work, the oldest is <step> (<repository>, unit <name>) since <time>; <n> runs wait` |
  | No run at work | `natedev: no run at work; <n> runs wait` |
  | No run at work, none waits, a run is between two steps | `natedev: no run at work` |
  | No live run and none waits | `natedev: free` |
  | No answer on natedev | `natedev: the queue did not answer` |
  | Not asked, because the command runs on the Mac | `natedev: the queue is on natedev; read it there` |

  On natedev, `queue_line` reads the queue one time with `admission_client.view()` and counts runs, not steps.
  A run is at work when one of its steps uses a reservation on natedev. A run between two steps is not at work.
  A run that prepares on natedev for another machine holds a reservation there, so it counts as at work.
  A run waits when natedev can take one of its waiting steps.
  When natedev is switched off, a run that waits for it to be switched on also counts.
  A run that starts on another machine counts as waiting until that start is confirmed.
  A gate that waits for AWS and a step with a closed natedev lane do not count.
  A start on an earlier day shows its date. A run at work does not also count as a waiting run.
  The line leaves out an unknown repository or unit, and the last part when no run waits.
- A kept claim adds ` · kept for cleanup: <owner> <what> since <time>` to the target line.
  Status uses the holder session name or the repository name.
  For a claim from an earlier day, status includes the date and zone.
- A guest claim shows on the `mac-linux` line.
  A consumed guest slot shows `mac-linux: busy · <row> [<row-id>] since <time>` from the saved queue state.
  The row ID contains the first eight hex characters of the SHA-256 hash of the full attempt key.
  This line also applies when the claim file is missing.
  The start time is when the queue records that the gate consumed its launch permission.
- `command_status` collects holder sessions and calls `roster.unit_labels_for` once.
  `format_state` and `running_job_text` add the showrunner and unit through `unit_label_suffix`.
  Missing relationships use `—`.
  An unknown session or failed lookup leaves the suffix absent.
  The recorded session identifies the holder.
- `--probe` adds a read-only `ssh true` check for each SSH target.
  It uses `offload.probe_reachability`.

- `BUILD_TARGETS_POLL_S` and `BUILD_TARGETS_ESCALATE_S` replace the 15 s short wait time and the 2 h escalation; `BUILD_TARGETS_NOW` replaces the clock. All three are test overrides.

### Holds: `scripts/build_hold/build_hold.py`

`build_hold.py clear|drain|release [target]` reads its default from `default_target` in `config/build_targets.conf`.
The shared target reader resolves configured local and SSH targets, including `natedev`, `mac`, and `mac-linux`.
An unknown or unsupported name returns exit 2 and lists the valid names.
The commands have no `--target` option or trailing `target <name>` form.
The Mac maintenance block remains available through `/build:mac block <why> hours N` and `/build:mac unblock`.

Only nate can order a clear, including a renewal.
Agents must give his exact words with `--words`, the tab with `--tab`, and the time with `--time`.
Use `HH:MM` or `YYYY-MM-DDTHH:MM` in the zone of `--zone`.
A time without a date means the most recent occurrence.
The command refuses a future date and time.
A user terminal needs no quote. An unproved caller needs all three values.
The command cannot prove that the words are real.
Each clear notifies the producer of the member with the `BUILD_QUEUE_ALERTS` duty.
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

SSH holds use the same holder files and release cycles in `~/.local/state/build-hold-targets/<target>/`.
The queue reads each hold before placement and checks it again under the release lock before it grants launch permission.
A pinned step waits at its queue position. A step with more options can use an available target.
For SSH targets, the enforcer reads the launch holder of each started step from the saved placement records.
A queued step needs no stop: the queue gives it no launch permission while the target is held.
Clear stops a Mac step that `verify.sh` runs through `offload.py` alone. The run asks the queue for the step again after the release.
The `mac-linux` launch holder is the gate process itself, so clear stops the whole gate. A direct `offload.py` call also stops as a whole.
A run that stops as a whole gets the restart notice, as on natedev.
The runner runs the provider's normal cancellation and cleanup when it receives TERM.
The enforcer waits `TERM_GRACE_SECONDS` plus `leftover_timeout_s` for the exit, then sends one KILL.
Drain keeps the run of each started step by `BUILDLOG_RUN`, as on natedev, so each later `verify.sh` call of the run passes.

`clear` stops existing queued gates and running builds outside the hold's allow rules.
`drain` keeps existing runs that work until they finish, also between their steps; a run that only waits waits for the release.
A drain over a live hold of the same holder looks for no new runs. It keeps only the runs that the hold already keeps and each `--keep`.
Both accept `--keep PID` and require `--release-eta HH:MM --zone IANA`.
Both require a reason with `--for`. The command does not verify the words.
The dated form `YYYY-MM-DDTHH:MM` permits a later date in that zone.
The end must be in the future and at most 2 hours from the command.
The limit comes from `block_max_hours` in `config/mac_test.conf` and includes time for started runs to finish.
The same holder can renew without a gap by repeating the command before the hold ends.
The new limit starts at renewal.
The Mac block requires `--hours N` within the same limit.
The Mac accepts queue work after release or expiry even if the watcher must retry the CI switch.
Both keep the target held until the release time or an earlier release.
A holder file uses its holder's fixed staff ID.
Its `release_eta` stores the release instant; old `"unknown"` values remain readable.
At that instant, the enforcer releases the hold and sends the holder one message (List 288).
The user gets no message for a hold that ends.
The holder can release the hold earlier, or repeat clear or drain with a later ETA to extend it.
Under the release lock, the enforcer reads the holder file again, so an extended hold stays.
If the enforcer does not run, status shows `release overdue since HH:MM <zone>`.
`HolderIdentity.name` supplies the current display name.
An explicit holder outside staff keeps its given key.
Without `--holder`, the caller's native session must resolve to a staff member.

`home_holds(directory)` reads holder files once and never reads the cycle.
Every present file remains in force.
Release removes the holder file before recording delivery state.
See [build-memory-admission.md](build-memory-admission.md) for the keep list, enforcer, audit, and release records.

### Hold checks and release

- `run_resolution(environment) -> RunOwner(session_id) | NoRunNamed | RunNotInStaff(run: Path)` reads the staff row whose open run matches the call's run folder.
  It checks `UNIT_RUN_DIR`, `PLAN_DELEGATE_BOARD_DIR`, `UNIT_SESSION_DIR`, and `PLAN_DELEGATE_SESSION_DIR` in that order, with exact path text.
  A matching row with `current_session` returns `RunOwner`.
  No run variable returns `NoRunNamed`.
  An unmatched run or an unreadable staff snapshot returns `RunNotInStaff`.
  `owning_session() -> OwningSession(session_id) | NoOwningSession` uses this result before the shell session.
  A `RunOwner` supplies its session. Otherwise, `staff.lead_identity` selects the shell session.
  It uses `CODEX_THREAD_ID` only if a producer, showrunner or unit owns that thread. Every other caller keeps `CLAUDE_CODE_SESSION_ID`.
  Without either session, `owning_session` returns `NoOwningSession`.
  `scripts.build_hold.owning_session` defines both functions, both session types and the three run results.
  It imports no repository module at load; `run_resolution` imports `staff` only when a run variable is set, and `owning_session` only when `CODEX_THREAD_ID` is set.
  So a session lookup does not load `build_hold`.
  All callers import the functions and types from this module.
  `placement.SubmittingSession` uses their union directly.
  A worker can inherit a shell session id from an earlier server session.
- Hold files decide whether work can run. The memory gate decides which build can start with the available memory.
- After the last holder file is gone, release sends each live recipient one notice.
  It records a confirmed missing session as `RecipientGone`.
  If the staff row is also absent, it removes the recipient from the cycle's recipient list.
  Release omits that recipient from `Not reached` and skips it on retry.
  It records `WorkerClosed` when the sender finds a closed Codex worker with no route.
  The next assignment starts a closed worker.
  The notice names each hold, its purpose, and its start time in the user zone.
  For example: `fps hold for frame capture, from 07:33:20 EST`.
  An old cycle without a purpose still names the hold and its start time.
  The cycle keeps each purpose after the holder file is gone.
  The release intent keeps each cycle holder's name, purpose, and start time for broadcasts and cycle recovery.
  An old release intent without cycle holders still names its one holder.
  Release does not wait for an answer or an allocation.
  The result names each gone session once: `Not reached, tell them yourself: <name> (session gone)`.
  It names each session with unsent notices once: `Release notices still pending for <name>, ...`.
- Hold records and release delivery are described in [build-memory-admission.md](build-memory-admission.md) ("Release").

### Where a job runs: `scripts/direct/verify.sh`

`step_routing_rule` selects `any_target` or `natedev_only`.
`AnyTarget` records carry eligible target names and Mac target names.
The target table supplies each remote target's platform.

1. Run tree-writing steps on natedev under every flag.
2. Run `final` on natedev unless a flag pins it.
3. Run unpinned `build` steps on the first eligible target in configured order.
4. Run other movable steps in the same order.

`build`, `test`, `check`, `doc`, `example`, and lint judgments use this order from their first step.
The default order is Mac, then natedev.
A producer's pin to a named target pins movable steps to that target and waits for it.
A producer's Mac pin runs movable steps only on the Mac.
A producer's natedev pin runs all steps on natedev.
A pin keeps admission, spending, and version checks.
Remote steps take no natedev grant or cargo token.
A remote refusal never sends a pinned movable step to natedev.
A `busy` decline after a Mac assignment does not end a pinned step: the step waits in its queue episode for its next assignment.
Lint repairs run on natedev, including under a Mac pin. The one exception is the Mac fix pass after a held Mac `mend-check` finding.

| Step | Remote verb | Kind |
| --- | --- | --- |
| test | nextest | test |
| check | check | check |
| doc | doc | doc |
| lint judgment | clippy, mend-check | lint |
| Mac lint fix pass | mend-fix (mend --fix, then clippy) | lint |
| example | clippy with example arguments | example |
| build | build | build |
| final | check, nextest | check, test |

Verify refuses plain Linux SSH offload.
Hana check and clippy steps use the Hana control transport.
Remote builds print `binary: <target>:<path>`.
An unpinned final keeps the local clean-tree and compiler checks and can save a pass.
A pinned final runs both steps on its target and keeps the clean-tree check.
It saves no pass because a saved pass describes this machine.

- `route_test` runs after the per-call wait files and cleanup trap exist, and before the per-call `wait-local` and the cargo token. It reads the `eligible` table and records an excluded Mac at once (`BUILDLOG_MAC=declined`, and its reason in `BUILDLOG_MAC_REASON` and `BUILDLOG_LOCAL_REASON` unless a natedev pin was given), also when `offload.py` is never called. It then visits the eligible targets in config order:
  - natedev: `check_routing_hold` (`register-local`). Exit 0 sends the test to natedev. Exit 10 or 12 goes on to the next target, so a filtered test can still pass on the Mac when natedev's hold state cannot be read.
  - an `ssh` target: `try_mac_test <settings>` runs `offload.py run --settings <path>`. A pass or failure ends the call with the target's status. A pass on the Mac prints `verify.sh: PASS on the Mac (macOS), so nothing ran on natedev.` and records `passed_full` or `passed_filter` with `host=mac`. A temporary decline or a lost run keeps the target on the retry list. Permanent exclusions (`no_tests`, `off`, `repo`, `linux_only`, `local_flag`) stop retries for that target.
- With a retry list and a held natedev, the call waits for either machine. Each pass checks the hold with `check_routing_hold` (`register-local`), waits in `wait_for_placement`, then checks each Mac retry. A hold release wakes the wait early. A free Mac is tried before the next hold check. Only `busy` and `blocked` are passed as `--last-decline`.
- `remember_mac_retry` and `mac_retry_hook` apply one rule to routing and local waits. After `busy` or `blocked`, the next normal poll may try a free Mac. After any other temporary result, including `lost` or `runner`, the call waits 180 s from that attempt's end before another try. The deadline uses a monotonic clock and resets after each such result. One stderr line explains this delay per call. The deadline never delays a local step that can start.
- Leaving for the Mac (`run_local_test`): `MAC_LEAVE_SETTINGS` keeps an eligible Mac after every temporary result. `LINT_QUEUE_LEAVE_HOOK` checks the retry deadline, then `mac_test.py free-now --settings <path>`. `build_hold_wait_local` passes the same command to `wait-local`. A hold that starts during the memory wait can still send the call to a free Mac. Status 75 means that the local step left its wait before starting, with no memory reservation. The call tries the Mac again. A pass or failure ends the call; another temporary result keeps the hook; a permanent exclusion removes it. `try_mac_test` restores the caller's signal traps.
- The hold and routing messages repeat only when their text or decline reason changes. `verify.sh: running on natedev` marks local execution.
- After routing, every command checks the hold before taking the cargo token. A test gives this wait the same Mac retry hook, so a hold that starts just after routing still permits a Mac run. Per step, `scripts/lint/invoke.sh` checks it again after memory admission. A new hold returns the memory reservation, waits, then repeats memory admission. Mac runs answer to Mac claims, not natedev holds.
- `verify.sh` and `invoke.sh` create a missing, nonempty `$TMPDIR` before they make temp files. The lint CLI sources `invoke.sh` before it runs a command, so it uses the same setup.
- `buildlog-sample.timer` checks once per minute on natedev. `/build:page` and `/build:status` show the saved Mac idle alert. After three minutes without natedev work, `MAC IDLE` appears when eligible steps wait. A block and an idle claim count as idle. A parked app does not count as build or test work. An active backoff or an unexpired failed probe shows `MAC UNREACHABLE` while eligible steps wait. Unreadable or stale state shows `MAC IDLE WATCH`. The page and status show `off` while the Mac switch is off.
- Every pass atomically saves `~/.local/state/mac-idle/alert.json`. The views read that file and shared timing config without subprocesses or locks. Before a view shows a Mac condition line, it checks the local block, claim, backoff and failed probe files. The line shows only when the saved condition agrees with the live state. The watch message uses the reading from the current pass. After three minutes by default, the watch sends one message to the `build-queue-alerts` duty holder. The machine watch sends the phone push. The idle interval resets after a queue step works on the Mac. A GitHub job does not reset it while a step waits. See [mac-test-offload.md](mac-test-offload.md) for each end of an idle outage. While an install hold with a sent alert stays on the Mac, the install alert is the one message. The idle line requires waiting steps.
- The machine watch, `scripts/buildlog/machine_watch.py`, is the one watch for every registered and pinned target: natedev, mac, mac-linux and hana-gpu. `buildlog sample` runs it each pass on natedev. It runs the Mac idle watch first, then one rule for each machine. A machine whose switch `enabled.<machine>` is on sends one notice when, for longer than its notice time, it is unusable or steps wait for it and it runs none.
- The notice time is `excluded_notice_seconds.<machine>` in `config/build_targets.conf`, else `excluded_notice_seconds`. The Mac uses 600 seconds; every other machine uses 3600 seconds.
- `mac_test.machine_switched_off` reads the machine switch `enabled.<target>=off` for every target (List 2531). It is the one switch for machine messages. A block or a `/build:hold` hold stops work, not messages, so a machine that does not answer while its switch is on is reported. An unreadable record or a bad value counts as on.
  If both the live and committed settings lack the switch, the settings check counts the target as on without a warning.
- The unusable test follows the target kind. The Mac uses the saved Mac idle reading: unreachable while steps wait. A Hana control target is unusable when its image is stale. A Hana GPU target is unusable when its setup is refused, or when the AWS page shows a credential refusal. The watch uses `launch_evidence.launch_evidence`, the same read as the AWS page. That module imports no page code, so a watch pass stays small. That read takes the refusals after the newest good launch as the current run, and a capacity or price refusal stays in the run. The outage starts at the first refusal of the run, with no time window. The watch saves the evidence in `machine-watch/launch_evidence.json` with the journal stamp (device, inode, size, mtime, ctime). When the journal has not changed, the next pass reads no journal or index byte. A journal changed less than 2 s before the read is read again in the next pass. Only a credential code or `BLOCKED` as the newest refusal makes the target unusable. A plain SSH target is unusable when its target state is `Unreachable` (failed probe or retry backoff). A busy, starting or unprovisioned Hana box does not count. The work test counts live step records that wait for the target while no step runs on it. A `waiting_hold` step waits for the local target. A `waiting_mac` step waits for an eligible macOS target. Each `waiting_ssh` record names the target. When `hana-gpu` or `cargo-aws` refuses an unpinned step, `verify.sh` writes `waiting_hold` unless the reason is `busy` or `blocked`. The Mac takes this count from its saved reading: a free Mac, an idle claim or a disk exclusion while steps wait. A GitHub job on the Mac or a younger step that waits keeps the saved outage.
- The Mac watch restarts the wait for an unsent outage message if it cannot read the Mac state.
  The same rule applies if the Mac does not answer and no step has reached its wait limit.
  The wait starts at the first good reading that shows steps past the limit on an idle Mac.
  The watch keeps the start time and delivery mark of a sent message.
  An install hold with a sent alert ends the outage.
- A phone push goes to nate only when natedev, the Mac or mac-linux is unusable: only nate can repair a machine that does not answer. A macOS target other than `mac` can leave and return at any time. While it does not answer, it sends no push and no message. While it answers, waiting steps send the usual message. The Mac push keeps `mac_idle.unreachable` and its `mac-idle-<since>` key. Another machine uses `machine_watch.unreachable`, with the key `machine-watch-<machine>-<since>` and the clear check `machine_watch.py cleared --machine <machine> --since <since>`.
- The `machine-outage-alerts` duty holder gets a message when a machine runs no waiting steps or a Hana target is unusable. The key `machine-watch-<machine>-<since>` prevents duplicate deliveries. The watch retries until it confirms the send. These cases send no phone push.
- One outage sends one notice. The saved file `~/.local/state/machine-watch/<machine>.json` records `since`, `sent` and the notice kind, `push` or `message`. The `sent` mark clears only when the outage ends, the notice kind changes, or the machine switch is off. A change of kind starts a new outage, so its receivers get their own notice. The clear check `machine_watch.py cleared` exits 0 when the saved kind is no longer `push`. A lost or unreadable state file can send one more notice.
- The `build-queue-alerts` duty holder gets one message when a unit block keeps the Mac idle past the Mac notice time. The block holder's showrunner also gets a message. The watch uses the showrunner on the block or finds it from the holder's unit labels. A block whose reason names nate sends no message. `enabled.mac=off` also stops the message. An install hold with a sent alert stops it until that hold ends. The wait starts when the Mac is both idle and blocked.
  While a step waits, each GitHub job reading, missed answer or unreadable Mac state restarts the wait for this block.
  The watch keeps the list of receivers who already got the message.
- Repairs still run only when no block or live claim exists. Buildlog schema 21 includes `mac_idle`, one row per cause per call; `message_showrunner` names its message action and failed sends stay pending without more rows. State lives under `~/.local/state/mac-idle/`. See the idle Mac watch in [mac-test-offload.md](mac-test-offload.md).
- Exports for the build log: `BUILDLOG_TARGET` is `mac` from the start of a Mac attempt and for a call that ends there, empty after a decline or a lost run, `natedev` once tests start locally (a Mac pass confirmed on natedev is `natedev` with `BUILDLOG_MAC=passed`). `BUILDLOG_HOLD_WAIT_S` sums every wait a hold caused: routing sleeps, each declined Mac retry's seconds, and `wait-local`'s; memory waits are not counted. `BUILDLOG_MAC_HOLDER` carries a `busy` decline's `holder=` value and is passed on the `record.py call` line, never exported.

### The no-hold shortcut: `scripts/lint/memory_gate.sh`

- `build_hold_nothing_held` returns 0 only when the holder directory (`BUILD_HOLD_DIR`, default `~/.local/state/build-hold`) is a readable, searchable directory with no entry at all (dot files and dangling links count), and the shell expands patterns unfiltered (no `noglob`, `GLOBIGNORE` or `failglob`). `BUILD_HOLD_DIR` set but empty, a missing directory, or any doubt returns 1, and the Python runs.
- `build_hold_wait_local`, `build_hold_check_local`, `check_routing_hold` and the per-call `wait-local` in `verify.sh` all return through it before starting Python. With nothing held a local call starts no hold-check process anywhere, and an unreadable target configuration refuses a call that needs an eligibility answer.
- Every local compiling caller checks natedev's hold.
  `build_hold_applies` skips the wait for `verify-mac`, Darwin, or a missing holder directory.
  A caller without a verify call id creates `BUILDLOG_HOLD_CALL_ID` after the shell shortcut requires a Python check.
  That identity remains local to the shell, so call records keep a null `call_id`.
  `wait-local` and `check-local` receive `--caller <BUILDLOG_CALLER or lint>`.
  Their output uses that caller's label and names the holder.
  `caller_holds_only_own` permits the holder when no other hold applies.

- Wait, check and launch lines name the oldest hold in force that the calling session does not own, with that hold's reason. A caller with no owning session sees the oldest hold. The own-hold check and the named hold use the same hold list.

### The launch gate: `scripts/hooks/pre-tool-use-brp-launch-gate.sh`

- The hook sets `CLAUDE_CODE_SESSION_ID` from its input, sources `memory_gate.sh`, clears `BUILDLOG_CALL_ID` and runs `build_targets.py check-local`. A non-zero exit becomes a PreToolUse deny with the printed reason (`natedev is held by <holder> for <why>; launch after the release.`, or the hold-state diagnostic); a denied launch does no memory admission and writes no mark. Otherwise it runs the memory gate.
- `command_check_local` permits the sole holder with no write. A refused launch records its session for the release notice. After release, it can enter the memory gate.

### Installed-script guard: `scripts/build_hold/override_guard.sh` and `override_guard.py`

- An installed script writes one line to stderr and exits 2 when a guarded override is set, including an empty value.
  The guard checks `ADMISSION_SOCKET`, `CONF_DIR`, `BUILD_HOLD_DIR`, `BUILD_HOLD_RELEASE_DIR`, `MAC_TEST_STATE_DIR`, and `MAC_TEST_CONFIG`.
  It also checks `BUILD_TARGETS_SCRIPT` and `BUILD_TARGETS_NOW`.
  It refuses a `HOME` value that differs from the account home.
  A checkout's script accepts the overrides for tests.
  Run ownership comes from the staff row's `run` field.
- "Installed" means the same file (device and inode, links followed) as `<home>/.claude/scripts/<fixed path>`, where `<home>` comes from the password database, never from `HOME`. Shell uses `[[ a -ef b ]]`, Python `os.path.samefile`.
- The line: `<file>: <NAME> is set to '<value>'; the installed scripts under <home>/.claude/scripts do not run with it. Unset it and run again.` The shell guard also refuses every script when `HOME` is read-only in the shell.
- `override_guard.sh` is sourced, bash 3.2 syntax, builtins only. `verify.sh` and `memory_gate.sh` source it first, above any line that reads `HOME`, and call `build_override_refusal "${BASH_SOURCE[0]}" <path under scripts/> || exit 2`. Status 2 is also how a PreToolUse hook blocks its tool call, so the launch hook blocks with no code of its own.
- `main` calls `override_guard.refuse_overrides(Path(__file__), "<dir>/<file>")` first in `build_hold.py`, `build_targets.py`, `mac_test.py`, `offload.py`, and `audit.py`.
  `rust_release.py` calls it first in `build_hold_active`.
  `refusal(...) -> OverridesAllowed | OverridesRefused(line)` reads no file when no override is set.

### The Mac side

The runner, the claim and the block are covered in [mac-test-offload.md](mac-test-offload.md). The parts this feature depends on:

- The probe checks reachability and free disk space. Claims and blocks provide coordination checks.
  `ProbeSnapshot(free_gib, hostname)` contains no process count or power state.
  A Mac on battery can run tests.
  The report still decodes legacy `battery` and `mac_busy` decline reasons.

- `offload.py run --settings <path>` reads that target's settings; `--last-decline busy|blocked` silences a decline line (and the claim's holder output) that repeats the last reason. A failed probe prints `mac_test: could not reach the Mac: <reason>`.
- Native Mac and mac-linux each admit one claim per repository.
- Linux cleanup checks the saved mirror for each old numbered claim before release.
- A lost run keeps the Mac busy until its leftovers are gone. The runner claims with `--remote <host>`; the claim (`RemoteJobClaim`) outlives its process until the printed `mac_exit=<n>` line with a confirmed cleanup marker, or a leftover check that counted no process (`check_leftovers` → `LeftoversEnded | LeftoversRemain(count) | LeftoverCheckFailed(reason)`). A later `claim --remote` for the same repository takes a kept claim over (exit 13). Leftovers decline `busy`; a failed check declines `unreachable`.
- Every claim, remote or process-bound, starts a claim watcher (`mac_test.py watch-claim`, one at a time under `claim_watch.lock`). Every `claim_poll_seconds` (60) it checks the claim's host over ssh for the user's mirror work, `cargo`, `rustc`, `cargo-nextest` or binaries under a `/target/` path, sending no signal. When the owner ended and left nothing on the host, it deletes the claim at its first check. After `claim_idle_minutes` (15) with none it deletes the unchanged claim and messages the holder's session (`holder_session`) how to claim again. A failed check changes nothing. Details are in [mac-test-offload.md](mac-test-offload.md) ("The idle claim").
- A `busy` decline names its holder: `BusyMacDecline(holder: MacHolder)`, `MacHolder = KnownMacJob(what) | LostRunLeftovers | UnreadableMacHolder`, written as `holder=` in the result file.
- `remote_test_command` sets `MACOSX_DEPLOYMENT_TARGET=14.0` (module constant `MACOSX_DEPLOYMENT_TARGET`), so a test binary that reaches a Swift bridge loads on the Mac. It also sends `BUILDLOG_SENT_TREE_KEY` when `copy_tree_with_key` read the same known tree key before and after the copy, and `LINT_SKIP_SWEEP=1` so the Mac's steps start no detached sweep. After the tests it removes the mirror's `target` folder only when the Mac's free space is below `free_floor_gib` (100 GiB), and keeps it otherwise (`mac_cleanup=kept`); a run that names `--target-dir` skips the cleanup with one line.
- `scripts/production/mac_run.sh` requests placement from the Mac queue. It runs Hana and the examples in a numbered copy with `MACOSX_DEPLOYMENT_TARGET=14.0`. It sends a bundle only when the Mac source lacks the requested commit.

### The commands: `commands/build/`

| Command | Script | Role |
| --- | --- | --- |
| `/build:hold` | `build_hold.py` | Clear or drain a named target at Nate's request. Release a named target or check for quiet. `/build:status` shows the holds by target. |
| `/build:mac` | `mac_test.py` | Block a target at Nate's explicit request. Unblock the target, settle and show its state, or audit Mac packages. |
| `/build:status` | `build_targets.py status [--probe]` | Reads each target's state and kept claims, and the runs of the build queue on natedev. Shows the holder's showrunner and unit when its session is known. |
| `/build:move <selector> [--place <n>]`, `/build:move grant …`, `/build:move revoke …` | `build_move.py` | Saves an approved move of one waiting run, or a move grant, with nate's words. A bare command prints usage and the Builds page link. |
| `/build:page` | `memory_feed.py link` | Prints the shared build page link. Use the `buildlog` CLI for detailed records. |
| `/build:mac_report` | `buildlog mac-report` | How often tests finish on the Mac when it is usable. |

Each command shows its script's output unchanged; each script answers in about a second. There are no stubs at the old names `/builds`, `/build_hold` or `/mac_test`.

### What the reports read

- A call row has `target`, `hold_wait_s` and `mac_holder` (index schema 14 and later); older rows read `not recorded` / `holder not recorded`. `record.py hold-event <began|ended> <target> <key> <holder> <reason> <at> [<until>]` writes one row per hold beginning or end, for natedev's holder files and the Mac's block alike, through a detached recorder started after the coordination lock closes. The index's `holds` view pairs them into intervals.
- `scripts/buildlog/holds.py` is the one read of recorded intervals and of what is in force now (`read_current_holds`, from the coordination records, never from `hold_events`). Both reports open with its `Now:` lines.
- `buildlog report` splits by host. `mac_outcome.natedev_step_predicate(step="steps")` returns `{step}.host = 'natedev'`, and every step reader in `report.py` takes it: the kind tables, Rebuilds, the lead block's counts, waits, test routing, the caller-host count, the Summary tables, Power profile and Memory pressure (through `memory.instrument_lines` in its unqualified form). With one host left, callers carry no `(host)` suffix. `mac_section` then shows every step with `host <> 'natedev'`, by caller and kind; its layout is in [mac-test-offload.md](mac-test-offload.md) ("Build log and report"). `mac_report.py` reads Mac steps through `is_mac_step`, never through the predicate.
- `mac_outcome.usable_share` is the shared reading of the Mac's usable share: a candidate is a `verify.sh test` call that reached the Mac decision for a package the Mac may run; `blocked`, `backoff`, `unreachable`, `battery`, `disk` and `off` are set aside as "not usable".
- `power_profile_section(connection, day)` emits `### Power profile` directly after the Test builds section. It reads natedev's power profile from the 60 s samples (`samples.power_profile` and `power_profile_since`, [buildlog-memory-stalls.md](buildlog-memory-stalls.md)):
  - `profile_changes(connection) -> list[ProfileChange]` walks natedev's samples with a non-NULL profile in time order and keeps the first sample of each run of one profile as `ProfileChange(at, profile)`, `at` being its `power_profile_since`, else the sample's own `at`. A later sample of the same profile with a newer `power_profile_since` is the daemon rewriting its file, not a change.
  - The section counts only changes before the end of the report day. It opens with `Profile now: <profile>, since <YYYY-MM-DD HH:MM:SS zone>.` for the latest of them. Then, for each change in the 7 days ending at the end of the report day, newest first: `Before <local time> (<previous profile>) vs after (<profile>):`, the earlier side reading `profile not recorded` when no change precedes it.
  - The before window starts up to 7 days before the change. A more recent prior change sets its start. The after window ends at the next change or the end of the report day. `moments_section(connection, day, classes)` takes the caller's `RebuildClasses`. The instance reads `report.max_edited_crates` at first use. `profile_step_durations(connection, start, end, classes, *, hana_only=False)` groups passing natedev steps (`natedev_step_predicate`, `status = 0`) by kind, caller, and rebuild class. It excludes sweep steps (`step <> 'sweep'`) and steps with unknown `duration_s`. It uses `classes.label(crates_compiled, warm)` for known crate counts and `—` for unknown counts.
  - The table is `Kind | Caller | Rebuild | Before runs | Before p50 | After runs | After p50 | Change`: one row per group with runs on both sides, the busiest after side first; Caller is `caller_label`, p50 is `nearest_rank`. Change is `(after − before) / before` as a signed whole percent, shown only with at least `MIN_PROFILE_RUNS` (10) runs on each side, else `—`. Its `Source:` line says load and time of day are not matched.
  - With no shared group the table is replaced by `No step ran with the same kind, caller and rebuild class on both sides.` A latest change older than the 7 days gives only the `Profile now:` line; with no profiled natedev sample the section is omitted.
- Report layouts, the share lists, interval rules and the same-tree comparison are in [mac-test-offload.md](mac-test-offload.md) ("Build log and report", "Hold events and tree evidence").

### Build output retained by the sweep

`sweep.py` reads its resource limits through `scripts/lib/conf.py`.
`lint.conf` holds the `sweep_*` keys for discovery, indexing, alerts, and history.
`CONF_DIR` selects the configuration folder for private tests.
The moved values retain their previous defaults. `config/README.md` lists each key.
`hold_floor(floor, dry_run)` reads `sweep_floor_roots` when the pass starts.
Floor records and `floor.lock` use `tmp_sweep.state_dir()`.
Disk measurements and build history use `scripts/buildlog/store.py::root()`.
The first `sweep_message_path_widths` entry supplies the default alert path width.

`scripts/lint/sweep.py` keeps a free-space floor on each filesystem that holds build output.
The root filesystem keeps `sweep_free_floor_gib` (300 GiB on natedev).
Other build filesystems use `sweep_free_floor_percent` (20 percent of their total size).
A missing or invalid live percent stops the floor pass with one line.

`cargo_output.py` reads `workspace_root`, `target_directory`, and `build_directory` from Cargo metadata.
Older Cargo metadata uses `target_directory` for both output roots.
A step row's output roots use its command's Cargo inputs. The recorder omits them when `target_directory` differs from `target_dir`.
Start-time capture applies config files, then `CARGO_BUILD_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR`, then inline and file values from `--config`.
It applies `CARGO_TARGET_DIR` next, then `--target-dir`.
The workspace budget sweep and each real floor pass save these mappings in `cargo-output-roots.json` beside the floor records.
The floor reads output pairs from every recorded step kind on this host.
It keeps each attempt's target and build directories together, keyed by `worktree`, or `cwd` when `worktree` is unknown.
The floor uses recorded pairs first, then the saved output cache and its prior pairs.
It keeps saved pairs when their checkout no longer exists.
It runs no Cargo metadata command.
An unavailable build index leaves only the saved cache as evidence.
Unknown roots, relative roots, and steps with target folder overrides authorize no deletion.
A discovered target with neither source has `NoRecordedEvidence` and stays protected until a new queue step builds it.
The natedev low-space report lists protected folders by size so natedev can choose what to delete.
The sweep keeps prior mappings for cold-rebuild attribution.
No separate setup is required when the build drive is absent.

The floor reads free space and computes the shortfall for each filesystem.
A shortfall selects logical units by their bytes on that filesystem, in target last-use order.
Each selected unit includes its intermediate files and copied artifacts on both filesystems.
Only bytes freed on the selected filesystem reduce its shortfall.
A held checkout protects both output roots.
A process use or build hold on one output root counts as a use of the other roots of that root's own saved mappings (`pair_roots_for`).
A target is held (`PairHeld`) when a root of its own mappings is in use. A held target makes no other root held.
A lock or a live use that the take finds on a held target replaces the hold, and the target is then in use.
Example: the mappings are (one, shared), (two, shared) and (two, three), and a process uses one. One and shared are in use, two is held, and three is free.
The closure of the mappings (`connected_roots_for`) has five uses: scan clusters, batch order, group last use, the CI exclusion and the filesystem floor's target list.
The take checks both roots' processes, Cargo locks, use stamps, and observed output before deletion.
The take records both roots in `target-deletes.json` before it removes any output.
A saved trim intent retains the paired paths after an interruption.

The root filesystem keeps `floor.json`, `floor.lock`, and `floor-alert.lock`.
Other filesystems use `floor-<major>-<minor>` with the same suffixes.
Each filesystem keeps its own growth measurements and alert receipts.
Old root floor records remain readable.
Each other sweep keeps its failure record in the same folder, with its own `-alert.lock`.
Target discovery uses `floor-discovery.json`.
A workspace sweep uses `workspace-<sha256>.json`, named from its sorted output roots.
A run from the workspace root and a run from a member folder share that record.
The temporary sweep uses `temporary-sweep.json`.
A failure sends one message to the `disk-floor-alerts` duty holder per episode. A clean pass ends the episode.
A workspace pass that finds no output root is skipped, so it keeps the episode open.
A workspace sweep reads its working folder once, at start, for its output roots and budget.
A gate can remove that checkout during the sweep, and the sweep continues.
A sweep that starts in a removed folder prints one skip line and keeps the episode open.
A clean workspace sweep with no saved record writes no state file.
Each new `floor_scan` row names its filesystem and probe path.
CI paths come from `sweep_ci_targets`; missing paths are skipped, and the sweep never takes CI output.

When free space is below the floor, it takes only the shortfall. Orphaned
copies go first from any idle target. Then whole takes and build-unit batches
share target last-use order, oldest first, across all locations. A whole take
has no special priority over a target with build units. `/tmp` targets have no
special priority. A target's last
use is the newer of its `.lint-sweep-used` stamp and its build units' last uses.
A target folder is disposable; keep nothing you need in it. An idle target with
no build-unit groups is a whole take: its contents go through the same
write-ahead trim intent, confirmed deletion account and `sweep_trim` publication
as build units. Orphaned copies keep their first place even when their target
has no build units; a whole take covers the remaining contents. The target
folder and its lock files stay. A held `doc/.lock`, Cargo lock or style sync lock
keeps the target. Before the first unlink, the target root is saved durably in
`target-deletes.json`, so memory admission refuses a warm promise even if the
take stops. The doc-budget sweep uses this same record-before-delete rule: a
record failure keeps that doc folder, reports a failure and continues with the
next target. Cargo markers go last, after every payload delete succeeds. If a
payload delete fails, the markers keep the target discoverable for the retry. Without a use stamp or build units, the newest mtime of
the target's top-level entries supplies its last use. An entry that holds a
nested target does not count as the outer target's use.

Nested Cargo targets outside Cargo's build trees are separate targets, with
their own last use, locks and busy checks. The outer scan and whole take leave
them alone. One owner index per floor pass resolves each target once. Paths from
`/proc` are already resolved by the kernel and need no further resolution. The
index rejects paths outside every target root before checking parent folders,
and remembers each distinct path's deepest owner for the pass. Build-tree paths
from other sources are resolved once. The first process check reads each pid's mappings once. Before each take,
its live recheck tests only that target: executable and working-directory paths
are checked by prefix, and mappings are searched as bytes before any matching
process's lines are decoded. Cargo-nextest still keeps its workspace's target
between test binaries. Every check uses the same deepest-owner index. Each batch
still checks live processes, so a use that starts during the scan keeps its target.
The scan reuses the nested roots from the pass's one target discovery. Paths and
processes belong to the deepest target, and the byte
totals count nested output once. A Cargo target inside a build tree belongs to
the build unit that holds it, including its bytes and change checks. Linker temporary files named
`.<name>-<hash>.<pid>` in `deps/` go with the unit whose hash they carry;
copied-up output still goes with its unit.

Build locks, live processes and build holds still keep their targets out of the sweep.
Candidate and size scans hold no cargo locks. Up to four target scans run
together; combined inode accounting counts shared blocks once. The floor takes one target's locks
without waiting, deletes its selected output, and releases the locks before
moving on. A busy target, or one used since candidate discovery began, is skipped.
File identity, size and mtime are checked before deletion; changed output stays.
Removing a hard link in another target does not change this check.
The pass stops when successful deletions cover
the shortfall.
A dry run takes no `floor.lock`, so it can plan while a real floor pass holds
that lock and cannot block a real pass. Real passes still take it without waiting and save their pid and hold start
in the lock file. If a known holder keeps a real pass below the floor from
running longer than `floor_lock_alert_minutes=15` in `[sweep]`, the waiting pass
sends the holder's PID, command, and free space to the `disk-floor-alerts` duty holder.
The start time sets the age. The pass saves one receipt per PID and start time in the floor record.
A failed send retries on the next pass. A pass
that sees no holder keeps that receipt, so the same holder does not alert again.
A hold whose start time is unreadable alerts once per pid, from the time a pass
first saw it. Waiting passes serialize the receipt
check, send and success record under a separate stable `floor-alert.lock`.
The active pass updates its measurement under that same lock, reading the
latest receipts before it writes, so neither pass can restore an older record.

The floor takes the least recently used idle target first, then orders build
units within that target by use. Recent targets are not held back. After each
scan that finds free space under the floor, it writes one `floor_scan`
build-log row; a dry run writes none. The row records `at`, `free_after_scan` (bytes),
`floor` (bytes), `shortfall` (bytes), and `idle_targets` in oldest-first order.
Each idle target has `folder`, `last_use` (epoch seconds), and `bytes` (allocated
file bytes measured in the scan). When this differs from what that target's
candidates could free, `takeable_bytes` gives that estimate and `reason` names
why: `links outside the target`, `links outside the take candidates` for links
to unclaimed output inside the target, or `output outside take candidates`.
Each estimate takes that target alone with no shortfall limit, so links shared
by two targets are takeable from neither alone. Busy and held targets stay out
of the row. These rows keep the scan's capacity and use evidence for later replay.

`recent_minutes=60` orders only build units inside one target under its budget:
older units first, then recent units. Within each group, whole days since last
use come first, then oldest compile time. Orphaned copies and the separate
rustdoc index limit keep their existing rules.

The timed tmp sweep keeps top-level `/tmp/claude` entries and direct
`unit`/`delegate` run folders without recorded end evidence until they are
unchanged for 7 days. Top-level files and links also wait 7 days.
The sweep checks processes, ownership and saved work.
It lists eligible entries for vetted manual removal and gives the reason.
It reports a count for each reason it keeps entries.
Tempfile-named entries, invoke/verify logs and other roots keep their
existing rules; hand cleanup still requires end evidence.

Run `scripts/lib/py scripts/lint/sweep.py rebuilds --days 7` to see cold rebuild
compile-hours by clone kind and cause: `floor take`, `budget take`, `tmp sweep`
or `none`. The command reads steps and trims from natedev's monthly build-log JSON lines, the
journal and legacy `~/.local/state/lint-sweep/removals.jsonl`. It writes no report, index or sweep state. `BUILDLOG_DIR` selects a
different build-log root.

A cold step has `crates_compiled >= 50`. Its cause is the latest matching
removal between the same workspace's previous step end and the cold step start.
The workspace is `worktree` when set, otherwise `cwd`; it also sets the clone
kind.
A historical tmp sweep removal can match the workspace, the working folder or an ancestor.
The journal's `the floor took` lines name floor removals. A `lint sweep: removed`
line for build units uses the budget header from the same journal stream;
orphan cleanup does not count.
Historical `tmp sweep: deleted` lines name removed folders.
The report groups gate and merge copies, phase
clones, mktemp folders, scratchpad clones, scratch.py folders, other `/tmp`,
`~/rust` worktrees, and other folders. Compile-hours use `finished_s`, with
`duration_s` when that field is absent. The table also gives totals per day.

Real budget and floor takes write one `sweep_trim` build-log row per affected
target through `record.sweep_trim`. It records the host, absolute `folder`, UTC
`at`, confirmed `bytes_freed`, `extent` (`whole` or `partial`) and `cause`
(`budget take` or `floor take`). Mac session removals, mirror removals and numbered copy releases also write the causes
`abandoned session`, `mirror removal` and `copy release`; the natedev readers skip them. `whole` means none of the scanned build units
or incremental directories remain. Only successful last-link unlinks count as
freed bytes; artifacts still linked from a clone free nothing. The floor writes
the row before releasing the target's locks. Orphan cleanup alone writes no
trim, and dry runs write none. A write failure prints one line and does not fail
the sweep.

`sweep_trim` is the one record of a trim. `rebuilds` reads those rows through the
same build-log reader as its steps and merges them with the journal and legacy
`removals.jsonl` rows by path, cause and second. Nothing writes `removals.jsonl`;
its read-only legacy source remains until 2026-12-05. `LINT_SWEEP_STATE_DIR`
selects that legacy file's directory. The report reads sweep state without
changing it.

`none` means no matching evidence, including a workspace's first recorded step.
It does not prove that no deletion occurred. Attribution uses recorded paths;
it cannot connect an external custom target directory to a workspace when
the log does not record that connection. Journal retention also limits the evidence.

## Invariants

- A remote pass or failure ends its step. CI checks platform differences.
- The routing rule permits remote read-only steps. Tree-writing steps always remain on natedev.
- Unpinned `build` can run on any eligible target. The configured order selects the target. Unpinned `final` remains on natedev.
- natedev's own limits are unchanged: the memory gate, the cargo token, build-folder turns.
- A job never runs on a held target and never falls back to one. When every eligible target is held or full it waits and says what it is waiting on.
- Code that picks a target counts `StateUnreadable` and `Held(end=AwaitingBlockRemoval)` as not free, and every reader of `TargetState` handles all five cases.
- A release removes the last holder file at once. Every waiting call can then enter the memory gate, which orders builds and checks memory. Old release records still read.
- Hold checks store no build call records. A Mac attempt needs no local registration.
- A hold nobody releases still escalates after 2 h: the waiter prints the holder and asks the agent to ask them.
- Defaults are "go": no load threshold and no check for others' processes on any target. The claim watcher's activity check counts processes only to release an idle claim, never to turn a test away.
- Run `mac_test.py block --hours N` only at Nate's explicit request. Quote his words in `--for`. The command does not verify them.
- `build_targets.py` uses exit codes 0, 10, 12, and 2.
- `mac_test.py claim` requires `--pid` and `--what`. `watch-claim` starts the claim watcher.
- Guard lines precede every read of `HOME` or a listed variable in `verify.sh` and `memory_gate.sh`.
  The guard runs at an entry point, never inside a directory reader.
- The installed callers require `override_guard.sh`. Both machines need compatible installed helpers.
- `MACOSX_DEPLOYMENT_TARGET` stays at 12.0 or above and follows the value hana's development shell exports on the Mac; `offload.py` and `mac_run.sh` carry the same value.
- Repository imports use package names such as `scripts.build_hold.build_hold`.
  Modules in different packages can share a filename without import-path changes.

### Copy records and lifetime

Standing gate checkouts retain their own build folders.
They use no target seed or shared build directory.
Legacy copy records still load, but their shared-folder field has no effect.
Style lint uses a standing gate checkout with its own real `target/` and holds
`.claude-busy` through verification and cleanup. The checkout and cache survive
the run; the floor sweep discovers the configured gates root and may reclaim
idle marked caches. See `gate-checkouts.md` for configuration and removal.
The sweep still reads Cargo's general `build.build-dir` templates.

The copies root is `/tmp/claude/copies` on natedev and the Mac (`roots.copies` in `build_folders.conf`).
The root holds copies at `<pair>/<copy>`.
The tmp sweep lists each eligible copy for vetted manual removal.
The scratch guard keeps the root.
`scratch.register_copy` writes `.scratch.json` atomically with source path and commit, copy commit, target mode, seed source, borrowed git directory, owner unit, task, land target and copy identity. A phase record also names its run directory and phase id. Registration, renew, hand-over, task end and removal use one read/change/publish path under the copy's record lock. Only `.scratch.json` and `.claude-busy` are excluded in the copy's own Git exclude file; ordinary untracked files keep the copy.

Record lookup returns `Registered`, `NotRegistered` or `UnreadableRecord(reason)`. A copy's lifetime is `Live(why)`, `Ended(evidence)` or `Unknown(reason)`; cleanup removes only `Ended` copies and names the repair reason for unknown state. An open phase keeps its copy at any age; the recorder's completed, stopped and error states end it. A `landed:<unit>/<branch>` copy ends only when `origin/<branch>` is an ancestor of its recorded land target (default `origin/main`) in the recorded source checkout, whose sessions keep its refs fresh, and all copy work is saved; cleanup never fetches. The tmp sweep then requires seven days without a change. A parent stays while an existing child record borrows its Git objects.

Holders create `.claude-busy` and use a shared flock for the whole run. Judges and dry runs do not create the mark. 
The affected gate takes the shared lock after it accepts the prepared copy.
The integrate job takes the shared lock before tests start.
The tmp sweep takes an exclusive lock on existing busy marks without waiting before it lists a copy.
The floor sweep also checks existing busy marks before it lists build output.
Scratch end records task completion and keeps the folders.
A folder with a maker lock beside it (`<name>.lock`) is a managed folder.
Both `scratch.removal_lock` and `scratch.judgment_lock` check its lease before the busy mark.
`scratch.removal_lock` creates a missing busy mark and holds it through removal.
A held lease is busy, even when no busy mark is held. The collector then creates no busy mark.
A collector judges a lock file, a lease record or an unfinished lease record by its folder's lease, so it never removes a live owner's records.
`scratch.removal_lock` also walks the folder without following links and holds every lease lock below it through deletion.
A held lease below the folder, or an unreadable folder, is busy. `judgment_lock` does not walk, so status reads stay fast; removal makes the final call.
The tmp sweep, the floor sweep and copy removal use these locks.
 A holder checks the present mark and removal evidence before it starts work. Shared holders can run together; a process exit releases its lock. Hana can set the same mark in a target with `flock`, without importing these scripts. `scratch.py hand-over <path> --to <unit> --task <new-task>` replaces owner and the complete task atomically and keeps the path, so child alternates and recovery records retain valid paths. One task-field function clears the old end evidence, run directory, phase id and land target; a phase hand-over supplies `--run-dir` and derives its phase id from the new task, and a landed task can supply `--land-target`.

Explicit task copy removal rechecks the task under the removal lock. A hold on a copy's ancestor judges each copy separately and removes only empty containers. Before deleting a copy, cleanup records removal evidence in its pair folder, outside the tree being removed; a rerun finishes a partial deletion even after its scratch record is gone, and that copy no longer keeps a borrowed parent. The certificate records the copy identity and its directory's device and inode; a new copy at the same path discards a stale certificate instead of inheriting its end evidence.

## Calibration / gotchas

- Placement wait of `verify.sh` (`wait_for_placement`): a shell loop looks one time each second and starts no Python program. These events wake it, and the run asks the queue again:
  - The line of its own episode file differs from the line before the last ask. `build-memory-admission.md` lists the lines.
  - The tree changed.
  - The helper recorded a group signal that this run did not send again yet. A signal that the run ignores wakes it one time.
  - A hold changed. The wait watches the holder directory and its files, not the release record: only the removal of a holder file ends a hold. `local_release_wait.py` runs one time at the start and one time for each change there, and decides if the change ends the wait.
  - The wait time passed.
- The wait time follows one rule. `waiting <kind>` means that the service changes the line when the kind of the wait changes, or when the run must ask. The run then waits half of `estimate_refresh_seconds` (300 s). That ask sends a new estimate time, so the estimate does not expire in the wait. A step that can use only the Mac has the line `waiting mac` also while the Mac is absent or blocked. With each other line, and with no line, the run asks again after `BUILD_TARGETS_POLL_S` (15 s).
- These waits also keep the 15 s: a reply with a short passing reason (start spacing, ready), a token that the queue does not know yet, a leave hook, a Mac-only retry, an unsafe episode name, and macOS.
- A new target in the configuration does not change the line. It enters for a waiting run at the next ask of that run, at most half of `estimate_refresh_seconds` later.
- Local wait poll of the other waits: 15 s (`BUILD_TARGETS_POLL_S`), with release events waking it sooner. Escalation: 2 h (`BUILD_TARGETS_ESCALATE_S`). Session lookup: three tries (`LOOKUP_TRIES`), one second apart (`LOOKUP_RETRY_S`).
- While a holder file exists, a local compiling step checks the hold before and after its memory gate. With an empty holder directory, the shell check answers without starting Python.
- On a machine that never held, the holder directory is missing, so steps keep starting Python until the first hold creates it.
- The launch hook always starts `check-local`; it has no shell shortcut.
- `build_targets.py` loads project modules inside their users. Local-only commands do not load `mac_test` or `offload`.
- `targets.py` separates local hold state from SSH state. An import of `build_targets` alone does not load `mac_test`.
- `step_selection.py` defines `Routed`, `Pinned`, `TargetSelection`, and `ROUTED`, and imports only `dataclasses`.
- `step_record.py` re-exports these selection types for existing AWS callers. Each type has one definition.
- `BUILDLOG_TARGET` becomes `mac` when a Mac attempt starts, before the claim is decided; it names where the call was when it ended, not proof that tests ran there.
- A launch without a session waits while any holder file exists. A staff caller maps its current session to its fixed hold key. An explicit holder outside staff keeps its given key.
- `holders_in_force`, `home_holds` and local hold checks use present holder files, never cycle release fields. A damaged cycle cannot admit a waiter; removing the last holder file permits it even when that cycle remains damaged.
- `configured_hold_target` reads the hold target after argparse. A `ConfigError`, `OSError` or `UnicodeError` from the target config prints `build_hold: <error>` and returns 2.
- `mac_test.py unblock` matches the stored holder key. Human-readable lines resolve that key to the current staff name when possible.
- Installed hold and claim writers must use compatible code. A running waiter retains the code that it started.
- The build log carries two Mac host names (`Mac` and `Nates-MacBook-Pro-2023`), so report code selects the Mac as `host <> 'natedev'`, never by one name. The `scripts/buildlog/buildlog` wrapper runs the installed copy; check worktree report code with `~/.claude/scripts/lib/py scripts/buildlog/cli.py` and `BUILDLOG_DIR` on a scratch copy of the log.
- The claim watcher's ssh activity check has a fixed 10 s total limit beside the configurable connect timeout. A live check of worktree claim code runs `mac_test.py` through `~/.claude/scripts/lib/py` with scratch `MAC_TEST_STATE_DIR` and `MAC_TEST_CONFIG`; the installed copy refuses those overrides.
- The leftover check selects the current repository's mirror. A whole-Mac scope selects every mirror.
- A shell or editor inside the selected mirror can match. Printed completion markers determine the remote result.
- Remote commands use a non-login SSH shell outside the development checkout. They must set `MACOSX_DEPLOYMENT_TARGET` explicitly.
- Below macOS 12.0, Swift concurrency linkage can fail at load. A changed deployment target requires a rebuild.
- Guard limits: a checkout or any other copy of the scripts accepts the variables, so a worker that runs a copy still passes a hold. Report-only programs and variables outside the list (`VERIFY_MAC_RUNNER`, `LINT_CONFIG_READER`, `MAC_TEST_SESSIONS`, `MAC_TEST_SEND`, the `BUILDLOG_HOLD_*` files) are not guarded. A shell caller started through a link outside `scripts/` looks for `override_guard.sh` beside the link and stops with status 2.
- Tests use private `BUILD_HOLD_DIR`, `BUILD_HOLD_RELEASE_DIR`, `STAFF_FILE`, and run folders.
  They clear `BUILDLOG_CALL_ID` and `BUILDLOG_CALLER`.
  A fixture that reaches installed scripts through the real `HOME` can change the live release record.
  Shared support and guarded suites call `override_guard.require_checkout(Path(__file__))` at import.
  Installed scripts raise this error: `<suite file>: this suite runs from a checkout, not from the installed scripts under <home>/.claude/scripts; run it from a worktree.`
  The guard gets the home from the account database and follows links.
  Run the suites from a worktree.
  The guard does not skip tests.
  Tests change `cycle.json` under `release_lock()` through `change_cycle`.
  Tests that write hold events use a private `BUILDLOG_DIR`.
  They wait for the detached recorder before they check that no further event appears.
  The complete `scripts/direct` suite takes about 12.5 minutes.
  It also checks sibling imports when tests import a module as `scripts.<dir>.<file>`.
- The test stand-in for `mac_run.sh` answers "not an ancestor" when the sha equals the clone head, where git answers "is an ancestor"; the bundle-path cases depend on that.

## Why

Separate target rules let a hold stop one machine while other machines keep working.
The tools enforce holds before execution, so a notice needs no recipient action.
The configured order uses free remote capacity before local capacity.
Local admission still checks memory and Cargo ownership.

A remote claim remains until cleanup confirms that its work ended.
An idle claim watcher can release an unused claim through a separate activity check.
[Mac step offload](mac-test-offload.md) defines those checks.

A hold ends when its last holder file disappears.
The memory gate then orders local builds without a release acknowledgement.
The installed-script guard compares file identity, so tests can use private checkout state.

Reports separate hosts and match comparable step kinds and rebuild classes.
Hold events supply report evidence; coordination records determine current holds.

Removal-log append, retention and readers take a separate stable lock before opening the log; retention replaces a complete temporary file, so a stopped pass keeps the rows and the next append uses the current log.

## Verify commands and metadata

On natedev, Verify copies the clean `scripts/` tree at one commit before it enters the queue.
Local steps use that copy through cleanup and detached result delivery.
A detached run keeps the copy in its own `TMPDIR`, so the end of the run removes the copy with that folder. Other runs keep it in `tmp/` of the unit run folder, else in `TMPDIR`.
Orphan reaping removes the copy of a detached run whose waiter stopped. Each new copy removes the copies in the same folder whose owner process ended; the sweep lock keeps a copy that a sweep still uses.
This prevents an install from changing local helper arguments during a wait.
Configuration stays live.
Remote routes use their current scripts. The pin does not cover them yet.
Help and saved-pass queries use the current scripts.

Every command uses `verify.sh <command> [<package>] [flags]`.
No package selects the whole workspace.

| Command | Selection |
| --- | --- |
| `check [<package>]` | Workspace check; a package owns feature names without a slash. |
| `build [<package>]` | Workspace build; a package owns feature names without a slash. |
| `test [<package>[,<package>...]] [--test <name>]` | One nextest call runs the workspace or the named packages. Use `--test` with at most one package. |
| `lint [<package>] [--check]` | Workspace judgment and scoped local formatting. |
| `doc [<package>]` | Workspace rustdoc against staged content. |
| `example [<package>] [--name <name>]` | Workspace or named example selection. |
| `final [<package>] [--saved] [--tree <tree>]` | Workspace check and selected tests, or a saved-pass query. |
| `test,lint,doc [<package>]` | Run a comma list of `test`, `lint`, and `doc` in the given order. |
| `check + lint + test hana + test hana_diegetic + doc` | Run a step list in the given order. |

A comma list accepts one optional package and no verb flags. A lone `+` cannot be the package.
A step list uses a lone `+` between `check`, `test`, `lint`, and `doc` steps.
The splitter keeps `+` when a flag expects a value.
Each step uses its own package and flags. A routing flag applies only to its step.
Verify checks the argument form of every step before it starts the list. A usage error exits 2.
Each step checks its package when it runs.
The first failure ends either list with its status.
A step list reports the command and exit status for each step it runs, including the package of a failed test step.
On Linux, the parent initializes `BUILDLOG_RUN` once. Each step inherits it and uses its own call record.
Both list forms keep the queue place during checkout, including for `doc`.
The `doc` step acquires its own checkout and uses ordinary memory admission.
It releases its grant without a memory handoff.
The `doc` step counts in the repository's Verify run limit like each other step.
A busy Mac leaves a mend step at its existing queue rank for the next placement.
The Cargo token report uses the existing `wait_s` field to locate the end of the token wait.
The `admission_wait_s` field totals the waits for memory, routing, holds, and the Cargo token.
The `step_wait_s` field gives the wait for each step, including separate waits for mend and clippy.
Verify counts the placement samples after it receives a grant, a refusal, or a confirmed cancellation.
A confirmed cancellation includes the cancellation that Verify requests before lint formatting.
The mend wait ends at the last queue reply before Verify cancels and starts formatting.
The cancellation call takes about one second and adds no time to that wait.
If Verify stops before it reads a final reply or a sample is missing, it records null for the step and admission totals.
A skipped hold check records zero in `hold_wait_s`.
A hold check without a valid sample records null.
A standalone step with its own numbered copy uses `NO_RUN`.
Steps with `NO_RUN` can leave their grants without a memory handoff.

`parse_routing_arguments` removes routing flags into named shell values and returns the remaining `ARGS`.
`parse_command_arguments` reads the command form.
The caller restores positional arguments from `COMMAND_ARGS`.
A refusal prints its reason and exits 2.
An unknown command exits before detachment, run identity, target queries, or step records.
The positional integration-test name, positional example name, `lint --workspace`, and `final-pass` forms refuse with the replacement usage.
No alias accepts them.
Call records use the package name or `workspace`.

After help and saved-pass query exits, verify reads the Git top level.
If the root has no `Cargo.toml`, Verify prints `verify.sh: <root> has no Cargo.toml; verify.sh checks Cargo repositories only` on stderr and exits 2.
If the root has `scripts/copies/copies.py`, Verify also prints the `copies.py run` command on stderr.
This refusal precedes environment setup and Cargo calls.

`gate.py --affected` submits the worktree's current `HEAD` through `copies.run_copy`.
Commit changes before you start the gate.

In a Claude session, use a detached run for the `claude_commands` affected gate.
Set `RUN_FOLDER` as shown in [Targeted tests](merge-gate-and-test-speed.md#targeted-tests).
Run this command from the worktree root.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/agents/detached_runs.py start \
  --session-dir "${RUN_FOLDER}" --kind python-tests --label "Affected gate" -- \
  ./scripts/lib/py scripts/production/gate.py --affected
```

Add `--module <module>` after `--affected` to select a module.
Merge-line gates use `--tests-only`.

The final run contract chooses the repository's unit gate when the root has no Cargo manifest.
For `~/.claude` in a Claude session, use the detached affected gate above.
No configuration maps repositories to unit gates.
[Checkpoint documentation and final targets](rustdoc-once-and-final-targets.md) defines the Cargo doc and final behavior.

`read_metadata` uses `GATE_METADATA` or runs `cargo metadata --no-deps --format-version 1`.
`load_metadata` decodes it once through `verify_metadata.py` and saves the shell answers.
The helper reads JSON on stdin and writes shell-quoted `NAME=value` answers.
Requests cover members, example features, test targets, build targets, untested examples, workspace root, and target directory.
Queries and early doc exits need no metadata helper.
`dev_features.py` reads the root manifest directly in the per-run helper, so an invalid dev-feature list refuses before Cargo.

`verify.sh check` passes `--all-targets`, so it compiles test, example and bench code as well as libraries and binaries.
A compile error in test code therefore stops at check, before lint or a gate.
`--all-targets` selects only the targets that exist, so a binary-only workspace checks successfully.

`hash_stream` uses `sha256sum`, or `shasum -a 256` when the former is unavailable.
It returns failure when the hash command fails.
`lint_code_key` uses framed present or absent file bytes under `pipefail`.
An unreadable file gives an empty key and a cache miss.

`VERIFY_PY_TRACE=<file>` records one row per helper call: helper name, wall milliseconds, and CPU milliseconds.
The CPU value excludes child processes.
Inline helpers use `VERIFY_PY_HELPER` as their name.
The trace runner records at exit, exec, or SIGTERM and preserves the signal status.
Without the trace variable, the wrapper adds no interpreter start.
Repository Python helpers use the `scripts/lib/py` interpreter shim.
User-zone timestamps use the direct `python3 -S` helper path.
Bash clocks use `EPOCHREALTIME`; the initial step write supplies the wall-to-monotonic offset.
A wall-clock jump can move a retry deadline because that offset is read once.

## Verify cache and tree cancellation

`scripts/direct/tree_watch.py` owns both the verdict key and the watched-input key.
`TreeInputs(args, metadata)` applies the call's scope to one Git snapshot.
`--key --with-tree-content` also returns the key without script-file hashes.
`cache_record` keeps a separate lazy tree-content read for a mismatching verdict key.
A content key ignores touch-only changes.

A lint key includes the compiler, mend, nightly rustfmt, clippy, and Taplo versions.
Plain lint has one key. `LINT_RECORD_SCOPE` adds the package to the record name, or `--all` for the workspace.
A workspace pass answers the workspace and each package. A package pass answers only that package, because package lint formats only that package and the members that differ from HEAD.
A failure of mend, Taplo or Clippy answers each plain lint, because these tools read the full workspace. Its record name has no scope.
A rustfmt failure, or a failure with no known step, answers only the same call.
A new record removes each record of the other kind with the same key, and its log.
Verify checks a named package before it returns a cached lint result.
Per-call version files avoid repeated probes.
Unknown or empty tool versions prevent reuse and publication.
`lint_code_key` covers verify.sh, the installed invoke.sh, and the selected lint configuration.
A lint verdict cannot publish if that code key differs from its value at script load.
The fix-loop change check uses tree content without script hashes.
A lost-token status 125 is never cached.
`cargo mend` status 125 ends lint with that status.

Test verdict keys include the result environment policy and explicit forwarded values.
The key reader receives explicit values through `VERIFY_RESULT_ENVIRONMENT_FD`.
The build key excludes filter names and run-only `NEXTEST_*` values, except `NEXTEST_CARGO_PROFILE`.
It includes both Cargo output roots.
`refresh_test_build_inputs` refreshes the key at test start and after a build-hold wait.
It also refreshes `BUILDLOG_TREE` when recording has started.
`BUILDLOG_TREE` alone cannot prove a fresh test build.
[Memory admission](build-memory-admission.md#test-selection-and-fresh-build-evidence) describes the freshness check.
[Mac step offload](mac-test-offload.md) defines result-environment forwarding on every route.

### Watched scope and exit 77

A test watches its package, path dependencies, workspace-member manifests, and Cargo root inputs.
Cargo root inputs are `Cargo.toml`, `Cargo.lock`, `rust-toolchain`, `rust-toolchain.toml`, and `.cargo/`.
These paths use metadata's workspace root, which can differ from the Git root.
Without a known workspace root, root inputs do not trigger cancellation.
Files inside `UNIT_SESSION_DIR` and `UNIT_RUN_DIR` do not count.

`start_tree_watch` and `finish_tree_watch` enclose nextest, including a remote nextest run.
Lint watches only the clippy judgment after mend, fixes, and formatting.
Other commands have no tree watcher.
At startup, Python saves file details for the watched inputs and their directories.
It also saves details for the global Git excludes file and its parent directory.
`tree_watch.sh` checks these details every five seconds.
`VERIFY_TREE_WATCH_S` can change this interval.
The shell starts Python when the details change.
The shell uses Python on every check until the file details cover all key inputs.
Each check runs in a separate process group.
Verify stops the watcher during cleanup. The watcher then stops the check group.
The watcher retries after a check dies.
A changed nonempty key writes `FIRED` and records the changed path.
Python stops the registered workload after it writes the result.
Verify reads the result and cancels the run.
An unreadable snapshot cannot prove a change and does not fire.
A missing parent ends the watcher with status 3.

`cancel_tree_run` stops the watcher and remote runner, releases the Cargo token, and stops the local step group.
It removes this call's token waiter files, including `.again`, and its recorded memory resources.
It records `cancelled`, prints the resubmit message, and exits `TREE_CHANGED_STATUS=77`.
It writes no verdict cache and starts no retry.
The final `cache_record` tree check still prevents a stale pass.
Progress history uses `canceled`; `finish_activity` converts the build log's `cancelled` spelling.

The build report excludes `cancelled` from failure counts.
Detached run output identifies exit 77 as cancellation and requests resubmission.
`merge_checkpoint.stop_cancelled_test` stops on a first or flaky-test rerun with status 77.
It performs no retry or rollback.
A child handoff writes `checkpoint-tests-pending/<checkpoint>` before merging.
A resumed handoff runs those tests before any push or promotion and removes the marker after success.

### Signal ownership and output

`verify_interrupted` handles a local group stop and records exit 128 plus INT, TERM, or HUP.
`verify_interrupted` and `hold_interrupted` ignore repeated signals during cleanup.
The parent retains `RUN_STEP_PID`, including during mend.
The existing `run()` tee captures `MEND_LOG`; an outer pipeline must not hide the step PID in another shell.

`run_log_tee` ignores INT, TERM, and HUP and reads to EOF with `tee -i`.
This preserves the last cleanup output and avoids SIGPIPE status 141.
The local stop path waits for the step leader.
It does not prove that every stopped descendant has exited before verify releases its resources.
[Pending verify work](../plans/verify.md) records that remaining limit.
Remote launch signals use `find_mac_runner_pid` and the rules in [Mac step offload](mac-test-offload.md).

## Cargo token ownership and wait holders

`config/direct.conf` supplies `verify_token_hold_seconds` and `verify_token_renew_seconds`.
The shipped values are 3600 and 60 seconds.
The renewal interval cannot exceed one third of the lease.
`start_token_renewer` and `stop_token_renewer` maintain one renewer while a step command runs.
No placement, memory, remote claim or hold wait holds the token, so no wait renews it.
`renew_token` passes `--pid $$` to `board.sh renew`.
An inconclusive busy guard returns 2 and does not end renewal.
A different recorded holder PID refuses renewal.

The renewer records only its own sleep PID.
Its launch flag and prior-job value recover `$!` before the PID assignment when a signal arrives during launch.
Its trap stops and waits only for that sleep.
A bare `wait` or `kill $(jobs -p)` can reach inherited jobs that the subshell did not start.

`board.sh` retains an expired token when the live holder and recorded process group still match.
`scripts/lib/process_start.py` supplies `Started`, `Zombie`, `Gone`, and `Unreadable` process-start results.
Linux reads field 22 from the process stat file; Darwin uses `ps -o lstart=` under `LC_ALL=C TZ=UTC`.
Different result kinds never compare equal.
Unreadable start evidence retains ownership; a gone owner or a different start permits reclamation.
All token, claim, and watcher readers must use the same host-specific start form.

`STEP_OWNER_PY` checks ownership before a step starts.
Lost ownership writes `VERIFY_TOKEN_LOST_FILE` and returns 125 without running the command.
`buildlog_retry_unstarted_step` releases memory, reacquires the token, and repeats admission without recording an attempt result.
`run()` wraps `run_step` and `finish_step_token`.
It releases a token that the step acquired on success, failure, or an early return.
It preserves a token that the caller already owned.
The detached sweep calls `run_once` without board acquisition, so a verify call cannot wait on its sweep's token.

`release_token` keeps `.given_back` across repeated releases from pipeline shells.
`sync_token_state` checks that mark before either acquisition path.
Only `token_acquired` removes it after successful acquisition.
A local formatter uses `acquire_token local`, so a preceding remote step cannot send formatting to another target.

### Recorded wait holders

`phase_wait_start` supplies resource kind, resource, and a session or unit to the progress recorder.
An absent identity records `HolderNotNamed`.
`wait-holder` records a changed holder or its disappearance.
No separate holder watcher runs beside a wait.

Token lookup checks the roster key, implementation-worker slot or file stem, roster slot, then the herdr pass record.
The herdr match uses the dispatch key or one matching `worker_name`.
One staff identity resolves through the staff row's `current_session`.
Missing or ambiguous matches give no session.
The fallback unit comes from `unit_runs.run_owner`; `director` uses `unit_runs.director`.
The lookup cache uses `slot:holder_pid` and retries unresolved identities on the next observation.

Hold waits read `hold_waited_on`.
Remote waits read overlapping claims owned by live runs of another session.
Memory waits read the `holder <json>` event, including explicit `none`.
The event pipe can open separate intervals after a refused remote claim while preserving the first queued time.
A failed memory close writes `phase-close.<pid>.memory.<id>` for a later close attempt.

A pinned target waits only while another live session holds its target claim.
This includes a Linux reserve that loses a claim race and returns 1.
Other refused answers retain their refusal.
The pinned interval closes before execution starts, and a remote reservation closes the Cargo-token interval.
Pinned routing skips the ordinary remote retry delay.
Token wait timestamps read `scripts/lib/user_zone.py` directly and need no `USER_ZONE_SCRIPT` variable.


## Synchronous verify helpers

`verify.sh` starts `verify_helper.py` with `coproc` before its first synchronous helper call.
The helper imports each Python program once and calls its existing `main` on the main thread.
`verify.sh` holds the lock on descriptor 72 while it writes a request and reads the reply.
Each field ends with a NUL byte. The fields have this order.

1. An empty field and the form name `verify-request-2`.
2. The program, working directory, argument count and arguments.
3. The input text, forwarded entries and an empty field.
4. The raw output of `command env -0` and an empty field.
5. The end marker `=verify-request-end`, a space and the exit status of `env` in one field.

The helper reads through the end marker and uses the last form name as the start of the request.
This discards any partial request from a writer that stopped.
The helper requires a valid argument count, enough fields, an empty field before the end marker and status zero.
It ignores other empty fields in the environment.
For an incomplete request, it returns `fallback` and two empty fields without starting a program. It then accepts the next request.

If the first nonempty field differs from the form name, the helper cannot locate the end of the request.
It closes the request pipe, returns one `fallback` reply and stops.
The shell runs this call and later calls in separate processes.

The helper keeps only ASCII names that match `[A-Za-z_][A-Za-z0-9_]*` and excludes `_`.
The request writer ignores SIGPIPE only during the write and restores the default action before it continues.
The helper restores its arguments, working directory, environment and streams after each call.
Between calls the helper waits in `/`, so a call can remove the folder where verify.sh started the helper.
Each call runs in a copy of the helper's context, so a `ContextVar` value lasts for one call, as in its own process.
It returns the exit status and captured output to the caller.
The helper replays stderr when each call ends.
The helper exits when its input pipe closes.
Group signals can also end the helper.
On Linux, the kernel sends SIGKILL to the helper when its parent exits.
The helper checks its parent again after it sets this Linux option.
It also checks for a changed parent after each one-second input timeout.
Its idle process holds no caller output pipe.

The background tree watcher keeps its own PID and signal handlers.
The detached step recorders from `invoke.sh` also keep their own processes.
Shell fixtures and scripts with no line that starts `def main(` use their original process path.
The helper finds that line with a text search, not a parse.
The helper changes only the environment names that differ between calls.
A failed helper request also uses that path. A `SystemExit` while the helper loads a program is a failed request.
Only a call that the helper did not start uses that path: the helper is gone before the request, or the helper replies `fallback`.
When the helper gets a request and then stops with no status, `verify.sh` does not run the call again.
It prints `the Python helper stopped during <program> <command>; the call was not run again` and the helper's traceback, and returns 2.
The helper closes its request pipe before it sends that traceback, so each later call uses its own process.
The change does not wrap or re-execute `verify.sh`.

`VERIFY_PY_TRACE` retains one timing row for each helper call.
The adjacent `.calls` file records each shared call's program file name and first argument, separated by a tab.
Fallback calls appear only in the interpreter wrapper's observations.
Calls inside `verify_helper.py` therefore remain visible without claiming another process start.

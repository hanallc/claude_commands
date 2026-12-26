# AWS cloud gates and trials

## Current model

AWS runs temporary Spot boxes for gate jobs, paired AWS trials, and the GPU size trial.
No job selects `cargo-aws` until Nate adds it to `targets` and sets `enabled.cargo-aws=on`.
The `cargo-aws` target uses one CPU Spot box per direct `cargo nextest run` command for cargo-liner.
Unit and merge tests can use it. The queue sends macOS tests to the Mac.
The lane permits four simultaneous tests. The hourly Spot cap of 0.157 USD keeps 180 seconds of compute below 0.01 USD.
If the price exceeds the cap or the box returns no verdict, the queue tries the next target.
The queue accepts a failed test as final. It never retries this step on `cargo-aws`.
The `hana-gpu` target runs Hana GPU verify steps.
A pinned run uses it for any Hana step kind. A run with no pin uses it for check steps (List 132).
The former permanent `aws-build` target is absent.
Cloud gates use `~/.local/state/build-targets/aws` without an `aws` target registration.
`regions` and `spot_candidate_regions` in `cloud_gate.conf` list the same 11 US and EU regions.
The saved deployment record identifies the regions available for launch.
CPU gates use the CPU image where deployment records a regional copy.
Other gate boxes boot the official NixOS image and fetch their tools at boot.
GPU trial boxes then import the prepared GPU system and reboot.

`config/aws_target.conf` supplies the account spending caps and billing settings.
`config/cloud_gate.conf` supplies launch, expiry, trial, and artifact settings.
The ledger reserves spending before launch and records confirmed termination.
The configuration files remain the source for cap values.

The spending guard reads the duty from `notification_recipient` and the time limit from `notification_timeout_s` for each notice.
The ledger keeps the recipient and timeout from when the guard created the notice.
Each notice names the day or month that reached the limit.
A placement refusal, booking refusal, or launch recheck saves the notice before delivery starts.
Delivery runs after the ledger releases its lock.
If the settings file changes before the send, the guard reads it again.
`notification_settings_read_attempts` limits the total to three reads by default.
The notice shows the estimate and limit to two decimal places.
The ledger keeps the exact amounts.
One notice is saved for each limit and period, so a second refusal on the same day sends nothing.
The guard retries a failed notice after its saved retry deadline if the accounting period is still open.
The account refresh attempts pending spending notices before it starts a Cost Explorer read.
The tick uses one deadline for delivery and the paid read.
The guard rounds the saved retry deadline up to a whole second for older readers.
When the period ends in `accounting_zone`, the guard expires all pending notices for that period.
The guard checks expiry before and after it saves the delivery attempt.
The ledger records an expired notice as `"delivery": "delivered"` with `"expired": true`.
Older readers treat the record as delivered.
A retry after a recipient change can send the same notice to both recipients. A duplicate notice is safer than a lost notice.
Code older than this change still sends a pending notice after its period ends. That ends when every branch has this change.

Floors from Eastern accounting days before the UTC change can overstate the November 2026 month count by at most USD 1.99.
These floors leave the month window on December 1, 2026.
A legacy notice ID expires when its period ends.
The code has no special handling for these cases.

`report.py` reads the AWS state folder without target registration.
Its AWS section retains the account bill, daily gate spend, and historical builder comparisons.
The AWS lead line uses one UTC accounting day for cost, uptime, steps, and savings.
An explicit report date selects the UTC day with that date.
A report without a date uses the UTC day at the report time.
`sync.hosts.aws=aws-build` identifies historical steps.
The report shows no synchronization status for the removed builder.

One resolver selects the scaler credential file for deployment, services, key creation, and teardown.
It uses a nonempty `AWS_SHARED_CREDENTIALS_FILE` override before `credential_file` from `cloud_gate.conf`.
It expands `~` in either path.
Deployment uses encrypted administrator credentials for resource changes.
Gate services use the private scaler profile.
Boxes receive signed URLs and no scaler credential file.

## AWS off

The AWS target switches and repository lanes are in `config/build_targets.conf`.

- `enabled.claude-aws` switches the cloud gate target.
  The worker refuses a new gate launch when the switch is off or `lanes.claude-aws.claude_commands` is closed.
  The hourly job reads no placement scores.
  The refusal gives the reason `cloud gates are off (check the switch and lane in build_targets.conf)`.
- `enabled.hana-gpu` switches the pinned Hana GPU target.
- `enabled.cargo-aws` controls AWS placement for cargo-liner unit and merge tests.

AWS account work stops when all three switches are off.
Then `aws-target.service` reads no account charges, and the hourly job reads no prices or quotas.
The hourly job also skips the hours-gap check, because a bill that no charge refresh updates stays provisional.

`aws_switch()` in `scripts/aws_target/config.py` reads the named target switches for AWS account work.
Account refresh runs while any AWS target is on.
An invalid live switch does not enable its target.

With `enabled.claude-aws=off`, the gate route refuses new launches and retries.
When a gate reservation is due for cleanup, the route starts only the reconcile step, which ends that box and launches no box.
A reservation is due for cleanup when its worker is dead, or when it has no known worker and its time is up; `cleanup_due()` in `cloud_gate.py` holds this rule.
A live gate worker ends its own box, and with no reservation due for cleanup the route makes no AWS call.
An error when the route starts the reconcile step prints its own line, and the route still gives the off reason.
With `enabled.hana-gpu=off`, `gpu_setup()` refuses the pinned Hana GPU route.
A manual `gpu_size_trial.py` launch checks the Hana GPU switch and lane before it starts.

## AWS plan identity

Run this command in a terminal on natedev.

```sh
deploy.py plan-identity --approve-resources
```

For a new key, the command checks encryption to the GPG key that protects the GitHub token.
Run `github-warmup` in a terminal on natedev if the GPG agent is cold.
Enter the administrator passphrase when the command asks for it.
The command creates the `aws-build-plan` IAM user and one managed policy.
It checks the user with STS, reads EC2 availability zones, and simulates seven denied actions.
After these checks pass, it saves one access key in `~/.config/aws-build/plan.gpg` with mode `0600`.
If STS still rejects a new key after retries, setup revokes the unpublished key.
Run `deploy.py plan-identity --approve-resources` again after one minute.
If setup fails before it publishes `plan.gpg`, it revokes any new key it finds.
During setup, `plan.gpg` must be absent before the command revokes a key.
If directory sync or cleanup fails after setup publishes a verified key, the command warns and reports that the identity is ready.
If IAM lists no key after a failed creation, a key can appear later.
Run the same approved command again to revoke the late key and create a new key.
If `plan.gpg` is absent, the command revokes all keys that IAM lists for the plan user before it creates one key.
Setup keeps the local key when it matches the sole key that IAM lists.
Setup refuses if IAM lists no key, a different key, or more than one key.
If STS rejects a saved key, setup preserves the local file and the IAM key.
Setup also refuses if it cannot read or decrypt `plan.gpg`.
This refusal preserves the local file and the IAM keys.
Setup uses GPG without a passphrase prompt for these checks.
The command compares the default policy with the current configuration and sets a new default version when they differ.
Run `deploy.py plan-identity` without flags to print the plan without contacting AWS.
Run `deploy.py plan-identity --check` to verify the saved plan key with STS without a prompt.
Setup and the check use the region in the AWS target configuration.
If AWS does not answer the check, run the check again.
If AWS rejects the saved key, run the approved removal command below.
Use the same command if `plan.gpg` is damaged or has invalid fields.
Then run `deploy.py plan-identity --approve-resources` to create a new key.

The policy allows setup reads, IAM simulation for users in the account, and S3 object listings in account buckets.
The policy allows reads of applied service quotas and quota request history.
The command prints the configured names and regions of the home stack and the regional gate stacks.
The policy limits CloudFormation stack details and templates to those stacks.
It allows creation and deletion of change sets named `aws-build-plan-*` on those stacks.
The policy blocks the `TemplateURL` request parameter.
CloudFormation accepts an inline template body or `UsePreviousTemplate` when the stack has a template.
A `CREATE` change set for an absent stack leaves an empty stack in `REVIEW_IN_PROGRESS`.
The policy denies deletion of every stack.
It denies change set execution, role passing, EC2, IAM and S3 writes, and S3 object reads.
It denies EC2 instance attribute and Spot request reads because those calls can return user data.

Sessions use `plan_credentials()` to decrypt the key without a prompt.
If the agent is cold, run `github-warmup` in a terminal on natedev.
If natedev cannot open the key for a different reason, the AWS page shows: `natedev could not open the key for AWS.`
The approved removal command removes the IAM resources before it removes `plan.gpg`.
It removes `plan.gpg` even if it cannot decode the file.
It refuses if the decoded key belongs to a different AWS account.

```sh
deploy.py down --workload plan-identity --approve-destroy
```

## AWS test identity

1. Sign in to the AWS console for the management account.
2. Switch to `OrganizationAccountAccessRole` in the test account.
3. Create the IAM user `aws-build-test` with the path `/aws-build/` and the `AdministratorAccess` policy in the test account.
4. Create an access key for that user.
5. Run `deploy.py test-identity` in a terminal on natedev.

Enter the access key ID and the secret access key at the hidden prompts.
The command checks the key format before it calls AWS.
It uses STS with the saved plan key to identify the build account.
It uses the region in the AWS target configuration for this STS call.
It refuses a build account key or a test key whose account it cannot confirm.
It stores the key in `~/.config/aws-build/test.gpg` with mode `0600`.
The local AWS state folder holds the account ID in `test-identity.json`.
The command saves the account record before it publishes the encrypted key.
If setup stops after it saves the record, run the command again with a key from the same account.
Run `github-warmup` in a terminal on natedev if the GPG agent is cold.
If GPG cannot identify the encryption recipient, restore `~/.config/gh/token.gpg` with one GPG recipient.

Run `deploy.py test-identity` again with a key from the same account to replace the key.
The command refuses a key from a different account.
Run `deploy.py test-identity --check` to verify the saved key and account without a prompt.
If AWS does not answer, run the same command again.
If you interrupt the check, run the check again.
If the test key is locked, run `github-warmup`.
If the private test key is unreadable, run `deploy.py test-identity` with a key from the recorded test account.
`test_credentials()` checks the saved test key against the recorded account with one STS call.

## Run a setup plan

To plan a gate infrastructure update, run this command in a terminal on natedev.

```sh
deploy.py up --workload gates --plan
```

The plan checks the home StackId, account, region, deployment parameters, and installed scaler credentials.
The gate plan takes the exclusive account stack lock at `gate-up/controller.lock` without an approval flag.
`up --workload gates`, including `--trial-instance-types-only`, takes this lock for changes with `--approve-resources`.
`apply` and `gate-image` also take this lock only with `--approve-resources`.
`remove-images`, `retire-gate-regions`, and `down --workload gates` take this lock only with `--approve-destroy`.
This lock protects the account stack, regional gate stacks, and `gate-deployment.json`.
Each command tries the lock once.
If the lock is busy, the command prints one line and refuses before it prompts for credentials or contacts AWS.
The plan builds the same template and parameter values as approved gate setup.
The plan previews updates in the home region and in each configured gate region.
It removes each change set and confirms removal before it checks scaler permissions.
Each removal has one deadline for all deletion and confirmation calls.
An absent stack refuses because a CREATE change set can leave a stack in `REVIEW_IN_PROGRESS`.
The plan identity has no permission to delete a stack.
An existing stack in `REVIEW_IN_PROGRESS` also refuses.
In a region with a rolled-back first create, the plan checks scaler permissions.
Approved setup must delete and recreate that regional stack.

The plan reads the change sets for managed policies that the updates remove or replace.
If a preview fails or its removal is unconfirmed, all regions that share the scaler policies refuse.
The simulations exclude those policies and the live versions of the proposed gate scaler policies.
If the plan cannot identify a policy to exclude, it names the policy and refuses.
The simulations include the proposed gate policies and the proposed S3 bucket policy.
The proposed `GateImageReadScalerPolicy` uses `GateImageReadRegions` for the image and snapshot reads.
The simulations use the regional VPC, image, and Spot request conditions.
The plan simulates `ec2:GetSpotPlacementScores` in each gate region.
The plan reports each region in configuration order.
It passes when every region passes.

## Account controller

`aws_target.py serve` supervises bounded `tick` child processes for the existing `aws-target.service`.
Each child refreshes the account charges while an AWS target is on.
The service starts a tick at once.
`account_refresh_interval_seconds` sets the pause between ticks.
The service checks the AWS switches each second and ends the pause when AWS turns on.
If AWS turns on during a tick, the service starts the next tick at once.
`account_refresh_timeout_seconds` limits each child process.
When AWS refuses the key itself (`KEY_REFUSED_CODES` in `aws_cli.py`, such as `AuthFailure`), the child writes `key_refused.json` in the account directory and stops.
While that record exists, each child makes no AWS call.
The hourly job also makes no AWS call while the record exists.
The cloud gate route gives `key_refusal.REFUSED_REASON` without an AWS call.
When the cloud gate is off, `run_cloud` returns the off reason and skips cleanup of open gates while the record exists.
`aws_trial.coordinate_trial` reports `key_refusal.REFUSED_REASON` and returns 1 before it sweeps expired trials when the record exists.
While the record exists, `GateWorker.reconcile` raises `AwsUnavailable` with `key_refusal.REFUSED_REASON` before it enters `ledger_writer` or calls AWS.
This check covers `--reconcile`, paired trial reservations and direct reconciliation after a service start failure.
For `--reconcile`, `cloud_gate.main` prints the reason and exits with status 1.
The Hana GPU route (`gpu_setup` and `gpu_step`) refuses the step with `key_refusal.REFUSED_REASON` before any AWS call.
While the record exists, `request_assigned_gpu_cleanup` skips reconciliation and `start_service` refuses prepared GPU trials with `key_refusal.REFUSED_REASON`.
At service entry, `gpu_size_trial.online_main` checks the record again for `--worker` and `--cleanup`.
If the record exists, both commands report `key_refusal.REFUSED_REASON` and exit with status 1 before any AWS call.
The record clears only after one child sees every AWS machine off and a later child sees one on.
Set the AWS switches to `off` in `build_targets.conf`. After one controller tick, set one switch to `on`.
An unusable `enabled` value does not count as off for this rule.
An unreadable record holds the calls, as a refusal does.
`scripts/aws_target/key_refusal.py` owns the record.

When an install changes a loaded Python source, the serve loop exits with status 1 before the next tick.
Systemd restarts the service with the new code.
The supervisor continues after a failed or timed-out child.
It releases all child-owned locks when the child exits.

### CPU gate image alert

While an AWS target is on, the account tick starts the image worker before it refreshes charges.
The process uses the scaler profile to read self-owned images in each `cloud_gate.conf` gate region.
Before each regional read, the worker checks for a refused key.
A refused key stops queued reads and keeps the last complete result.
Each region needs one available image with the description for the configured packages and the host's locked nixpkgs revision.
A missing image or a failed AWS read sends an urgent alert to the `aws-gate-faults` duty holder on the first failed check.
When a regional read succeeds but finds no current image, the alert says `CPU gate images are unavailable`.
The missing image group starts with `No current image` and lists the regions.
The notice asks the holder to run the CPU gate image step.
For failed reads, the notice says `The CPU gate image check cannot read AWS`.
Each reason has one line with the affected regions.
A timeout reason reads `AWS gave no answer (timeout after 30 s)` for a 30-second timeout.
If one group covers every region, its line starts with `All N gate regions`.
The read failure notice says `Do not build the images again. The check reads AWS again at the next check.`
If the check finds both types of failure, the notice includes both groups and their actions.
The Alerts page shows only the group text in What happened.

`cpu_gate_image_check_interval_s` sets the check interval to 300 seconds.
`cpu_gate_image_alert_repeat_s` sets the repeat interval to 900 seconds while any region fails.
The worker repeats the latest known failures on the first tick at or after the repeat deadline.
When every region passes again, the worker resets the repeat deadline.
If the switch is on, it sends one recovery message to the `aws-gate-faults` duty holder.
`cpu-gate-image-alert.json` records the check and alert times and the first failure time.
It records the region count and the type and reason for each failed region.
The AWS section of the Alerts page shows alert 68, `CPU gate images unavailable`.
The row shows the configured intervals and turns red while a region fails.
Open the row to see the failed regions, their reasons, and the date and time of the first failure.
Use the row's switch to silence messages. The row still shows the current state.
The row returns to green when all regions pass.

Run `scripts/lib/py scripts/aws_target/aws_target.py cpu-gate-image-preview` to print the current result.
The preview sends no message and saves no alert state.

### AWS page read alert

Alert 69 sends routine notices to the `aws-notices` duty holder.
Each publication groups new AWS page read failures into one notice.
It groups recovered reads into one recovery notice.
A read stays failed until a good read clears it.
Each failure notice gives the cause and the AWS error code or exception class.
For a permission failure, the notice also gives the AWS action.
If natedev cannot open a plan key that is not locked, the notice gives only this cause: `natedev could not open the key for AWS`.
The default publisher records notices in private state.
The hourly publisher, the console, and `publish --notice-route=live` use the live sender.
The settings reader starts `publish --notice-route=private`.

### AWS service restart alert

Alert 77 reports failure restarts of `aws-target.service` to the `aws-notices` duty holder.
At startup, the supervisor reads `NRestarts` and checks that systemd reports its PID as `MainPID`.
The AWS state folder holds the last count, boot identity, and supervisor PID in `aws-service-restart-alert.json`.
Before a code-change exit, the supervisor saves its PID under the same lock.
If the saved PID matches the previous `MainPID`, the next start records the increase without a notice.
Each other increase starts one notice. The notice shows the count and asks the holder to check the service journal.
The first successful tick clears the alert. The saved count remains available for the next start.

Every AWS launch uses a one-time Spot request that terminates its box. `test_one_time_spot.py` checks the gate template and the launch calls.

Fixtures in `scripts/aws_target/fixtures/` supply settings for `aws_target` tests.
The tests do not read tracked configuration.

## Removed builder: 2026-11-10

`builder-removal.json` records the removal. Commit `1b1fa1842` removed the target on 2026-11-10.
The persistent `aws-build` instance, Tailscale device, and data volumes were removed.
`routing.json` records `enabled: false`.
The registry no longer includes the former `aws` target.
The ledger and teardown retain historical records for the former builder.
The foundation template has no builder instance, launch template, data volume, roles or stop action.
The `remove-builder` command and the `down` compute stage are removed.
The foundation template has no builder parameters or outputs, such as `EnableCompute` or `ComputeEnabled`, since 2026-11-15.
`deploy.py` has no legacy record migration, data volume adoption, saved builder image or compute request reconcile.
`down` reads a record without `ComputeEnabled` as a foundation with no builder.
The ledger still prices the recorded builder hours with `instance_type` and `spot_max_usd_per_hour`.

On 2026-11-04 an `up` with `cloudformation deploy` replaced the builder instance, and the update failed.
The rollback terminated the new instance, so its persistent Spot request opened again.
AWS then launched a stopped box with no tags, which stayed until the user removed it.
Since that day, `up` uses a change set and refuses an instance or volume replace before it executes.

`deploy.py down --approve-destroy` can remove the remaining gate resources without registering the former target.
Teardown resolves former builder claim and lock paths directly from the AWS state folder.
It preserves the existing lock and live claim checks.
The builder controller and remote agent have been removed.
Teardown still checks retained claims before deletion.

## CPU machine trials

Run one set of gate modules on one named CPU Spot box.

```sh
scripts/lib/py -m scripts.aws_target.aws_trial --repo REPO --commit SHA \
  --cpu-trial-id TRIAL --cpu-box-type c7a.large --modules SUITE/test_one.py SUITE/test_two.py
```

The trial accepts configured CPU types and the two extra types, `c7a.large` and `c7a.xlarge`.
The type must also appear in the deployed gate manifest.
The trial uses only US and EU subnets.
It uses the CPU gate image selection, tags, Spot price cap, and lifetime.
The trial uses one cloud slot for the full module list.
Use the same trial ID, commit, and module list for each comparison.
Each command reports the verdict, timing, estimated cost, and total cost for the trial.
The estimate uses the live offer for the box's type and zone.
The estimate uses the reserved Spot price cap when no offer price exists.
The trial stops if the booked cost and the new reservation would exceed $2.
Normal gate placement does not use CPU trial launch events.
The trial reports an incomplete result if a box ends before it returns a verdict.

Nate can add the extra types with one approved stack update.

```sh
scripts/lib/py scripts/aws_target/deploy.py up --workload gates --approve-resources \
  --trial-instance-types-only --trial-instance-type c7a.large --trial-instance-type c7a.xlarge
```

The command changes only `GateInstanceTypes` in the home stack and `instance_types` in the manifest.
The home scaler policy uses this parameter for the `ec2:InstanceType` condition on `ec2:RunInstances`.
The normal gate still uses the CPU types in `cloud_gate.conf`.
Omit both `--trial-instance-type` options to remove the temporary types.

```sh
scripts/lib/py scripts/aws_target/deploy.py up --workload gates --approve-resources --trial-instance-types-only
```

## Cargo tests on a CPU box

Run a trial with the nextest arguments last.

```sh
scripts/lib/py -m scripts.aws_target.aws_trial --repo REPO --commit SHA \
  --cpu-trial-id TRIAL --cpu-box-type c7a.4xlarge --nextest --workspace
```

The controller sends separate Git packs for the guest and the local cargo-liner commit.
For a queued test, the local commit includes edits, deletions and untracked files that Git does not ignore.
The box does not receive files inside Git submodules.
The queued Cargo worker saves the offer order before it uploads the two packs in sequence.
Each pack uses the same host lock as a Python gate.
The worker checks the key after it gets each pack lock and before each launch attempt.
After upload, the worker reads the Cargo price cap again.
It uses the lower cap for the bid and excludes offers above that cap.
If no offer remains, the worker declines the step.
If every zone refuses the launch, the cost report shows `0 USD, no box launched`.
The box checks both checksums, commits and trees. The commit needs no remote branch.
The box installs the minimal Rust toolchain and the components from `rust-toolchain.toml`.
In parallel, it downloads the caller's cargo-nextest version and gets system libraries with `nix develop`.
It checks the version and runs `cargo fetch --locked`.
The box removes signed links, known credential values and credential assignments before it writes to `gate.log`.
It cannot identify unknown secrets without a label.
It keeps preparation output when a command reaches the memory or time limit.
It writes each record as UTF-8 and replaces invalid bytes with the replacement character.
For a record over 1 MiB, it writes `[record over 1 MiB omitted]` and continues with the next record.
It keeps the final record without a newline.
If that record ends with the start of a known credential, it replaces that part with `[redacted]`.
During nextest, it writes each complete stderr record to the log once.
The parser reads the original output.
One `cargo nextest run` tests the selection in private folders.
The tests can use the systemd user session through D-Bus.
Only the box reads `cargo_test.debug_info` in `cloud_gate.conf`.
The default `off` sets `CARGO_PROFILE_DEV_DEBUG=0`. Set `on` to keep the project profile.

A pass requires nextest evidence for the selected tests.
A failed test gives `fail`.
For a build failure, the box checks Cargo JSON diagnostics against each failed crate.
It reports a build failure as `fail` only for `E0308` and `E0425` with primary locations in each failed crate's Rust source.
A procedural macro fault, a build script fault or a stopped compiler gives `error`.
An unclear compiler failure, a resource fault, a preparation fault or a lost box gives `error`.
The report gives the exit code, totals and counts per crate for passed, failed and skipped tests.
It includes preparation, build and test times, peak memory and the CPU trial cost.
The CPU trial uses the AWS switch, the daily limit and the $2 limit per trial ID.
The box checks the combined memory of parallel commands and their children.
It stops all descendants when a command ends or reaches a limit.
It reserves time for the result before shutdown.
A Spot price above about $0.157 per hour puts a run of about 180 seconds above $0.01.

## Paired speed trials

Run `python3 -m scripts.aws_target.aws_trial --base <ref> --changed <ref> --modules <folder>/<file.py> --rounds 3`.
Both refs can name local commits in `~/.claude`.
The trial pushes each commit to a fresh `gate-trial-<expires>-<id>-base|changed` branch with a plain push.
The expires field records the trial's fixed expiry epoch in seconds.
The trial folder's UUID supplies the id; `trial_branch_prefix` configures the prefix.
At trial end, cleanup lists the trial's remote branch namespace and deletes each branch, including after errors and Ctrl-C.
The trial installs no signal handler.
Ctrl-C and terminal command exceptions stop the paired service.
SIGTERM or SIGHUP to a standalone terminal can skip branch cleanup.
The trial controller can then run to its normal end and clean its boxes.
The paired unit uses `ExecStopPost` with `aws_trial --paired-cleanup <folder>`.
After a service stop, systemd runs this cleanup after killing the coordinator and its children.
Cleanup requests termination for all recorded boxes before searching uncertain launches.
Cleanup requests termination for each discovered box before the next search.
Cleanup checks final states after these requests.
Cleanup uses one deadline from `termination_timeout_s` for all boxes.
Each API call uses the time that remains before this deadline.
The service stop timeout adds twice `api_timeout_s` to this deadline duration.
The coordinator gives its module processes the same duration to end their boxes (`aws_trial.module_cleanup_deadline`).
It kills a module process that still runs, and cleanup then ends its box.
After a service stop, `ExecStopPost` does this cleanup, because the service stop timeout has the same length.
Cleanup records confirmed termination in the cost ledger.
Confirmed termination is final for every later ledger outcome.
Later running, absent, or terminated updates cannot change its end time or cost.
A worker rejects an ended booking before checking for a launch file.
The ledger rejects reservations for closed attempt IDs.
A retry uses a new attempt ID.
Cleanup resolves a booking as `GateAbsent` when it checks the journal and finds neither a launch token nor an instance.
The module and coordinator also call this cleanup from `finally` blocks.
Repeated cleanup does not change resolved reservations.
AWS failures leave reservations unresolved for later recovery.
Before reservation, the coordinator cleans expired earlier trials with unresolved reservations.
The sweep checks each attempt's owner and passes only due attempts to cleanup.
The sweep preserves boxes with live owners, even when another owner in the same expired trial has ended.
The sweep also removes expired trial packs when the service is absent and no booking remains open.
The sweep preserves trial folders.
Guest expiry and the AWS expiry function remain independent termination controls.
AWS failures can delay termination beyond the configured expiry and confirmation timeout.
Gate units also use `ExecStopPost` with `cloud_gate --cleanup`.
Trials and gate runs use the same attempt cleanup code in `cloud_gate.py`.
The gate process routes a run through `cloud_gate_run.py`.
The worker, cleanup and reconcile units run `cloud_gate.py`, which does not import the gate process code.
The `scaler_reading` child reads availability from `gate_availability.py`, which imports only the code of that check.
The caller records the exact unit name before it submits a worker or a cleanup command.
A plain file in the attempt folder stores the registration.
A detached run keeps a link to the registration in its runtime directory.
A detached run stop and the queue action that calls it use this record after the local slice ends.
Ctrl-C in the gate caller uses the same stop check.
The worker and the cleanup command save their systemd invocation ID before they can use AWS.
The stop reads the current invocation ID before it calls `systemctl --user stop` for the exact unit.
The stop skips the unit when it reads a different invocation.
The submission, cleanup submission, and stop use one lock in the attempt folder.
Successful cleanup saves the invocation ID in its receipt.
An invocation that started needs a matching receipt even after systemd collects its unit.
An ended invocation without a receipt preserves the record.
If the launch region of a gate run reports no machine and the booking is still open, the stop gives its end time in the user's zone.
It says “No machine was found. The booking stays until HH:MM.”
Otherwise, the stop reports the missing receipt and gives the unit name.
For gate runs with this warning, the stop also gives the controller log path.
The controller and its cleanup command append output to this log.
Cleanup closes a booking as absent when its launch record has no send arguments and identifies no instance.
When the launch record is missing, cleanup can use the booked client token to look up the instance.
The cleanup log reports when termination is unconfirmed.
If AWS confirms termination but the booking is open, the cleanup log reports the cause of the pending close.
The stop saves the invocation ID in the `.ended` record when it confirms the end without a receipt.
The detached run can then finish.
Queue Kill shows `Stop unconfirmed` and logs the unit name.
The dispatch journal keeps the queue claim while a registered controller has neither a matching receipt nor an end record.
Reconciliation checks an ended caller's registered units before it checks for bookings.
The paired trial sweep checks prior controller records even when they have no booking.
The submission lock protects a trial whose caller is still active.
The exact stop check records the end when systemd no longer knows the registered unit after a reboot.
A unit that stays active reports a stop failure with the unit name.
After any client exit without a matching receipt, the caller checks and stops the exact unit.
A paired trial reports its recorded costs and unconfirmed cleanup after a stop failure.
The worker checks for a stop before it starts work.
The worker installs no signal handler.
The ledger records each worker's PID, process start identity, and attempt folder.
Reconciliation preserves live workers and workers whose identity cannot be read.
Reconciliation terminates expired attempts and attempts whose recorded worker has ended.
Before a launch, a gate worker starts the `cloud-gate-reconcile` service when a booking is due for cleanup (List 781).
The worker does not wait for that box to end. Its booking stays in the spending cap until the service confirms the end.
When the service does not start, the worker prints `The cloud gate reconcile did not start: <error>` and cleans up in its own process.
Trial workers clean up in their own process before each launch.
A hard kill without a later start can leave the booking open.
The ledger continues to estimate its cost for the spending cap.
The AWS expiry function ends the box.
The next gate or trial start closes the booking after confirmation.
Before new pushes, a start sweep deletes parsed trial branches whose expiry is earlier than the current time.
The sweep reads no current lifetime setting.
A lower lifetime setting leaves existing trials' fixed expiries unchanged.
The sweep preserves unexpired branches, malformed names, and unrelated branches.
A sweep failure prints one stderr line and the trial continues.
This cleanup covers a push accepted remotely before the client reports an error.
Each network Git call uses `git_network_timeout_s`, which defaults to 60 seconds.
A timeout or cancellation kills the Git process group, including SSH children.
A cleanup failure prints one stderr line for the trial or branch and preserves the trial's exit code.
The pushes use the invoking terminal's Git credentials.
Each module uses one disposable gate box.
All boxes launch after the full trial obtains its cloud slots and cost reservations.
The trial refuses costs above the daily or monthly room.
It does not change either limit.
It uses the scaler service, the existing launch template, and presigned transfers.
It reads no administrator secret.

Each box checks both trees and runs a separate `module_run.py` process for every sample.
Each box first runs base and changed once in separate processes without measurements.
These warm-up runs use the same process isolation as measured runs.
The result rows and medians exclude the warm-up runs.
The default remains three measured rounds.
The reserved box lifetime includes both warm-up runs and all measured rounds.
The guest divides the available time across warm-up runs and measured rounds.
Odd rounds run base first; even rounds run changed first.
The changed candidate supplies the supervisor, environment, and memory sampler.
Each tested tree supplies `module_run.py` and the test module.
Periodic log transfers stop before measurement.
The guest transfers each sample between measurements.
Each paired run writes a UTC `stage=` line through the shared stage writer.
Warm-up stages are `warm-up base` and `warm-up changed`.
Measured stages are `round <r> of <N> <variant>`.
The guest writes `finish` after the last run.
It publishes the current stage before each run through the existing per-run log transfer.
The final transfer includes `finish` and the last result rows.
These transfers include `boot.log`, `gate.log`, and `timeline.log`.
The gate box passes signed URLs to curl in private files. A transfer failure reports the stage, curl exit code, and HTTP status.
The bootstrap removes each known signed URL and its query from the result records and logs it sends.
Older paired candidates can send logs directly. The bootstrap cannot filter those uploads.
The upload count and measured result fields remain unchanged.

When the worker publishes progress, `cloud_gate.BoxLog` reads the log one line at a time.
The same pass reads the stage, module results, box use, Spot notices and upload marker.
The progress record adds `stage`, `region`, and `zone` beside the existing fields.
Before the first box log line, the state is `requesting` and the stage is `launch`.
The last UTC `stage=` line supplies the stage text.
A `round` stage sets the state to `running`.
Once the merge runner writes `Runner:`, the stage text becomes empty and the existing module counter applies.
`Cloud gate: uploading` sets the stage text to `uploading`.
Each log download publishes the progress beside the reservation sidecar in `.cloud.json`.
After launch, every progress publication includes the launched region and availability zone from the saved variant.
Before launch, the region and zone are empty.
Older records default all three new fields to empty strings.
Older readers ignore these extra fields.

Stdout contains run JSON lines, module JSON lines, and one final cost JSON line.
The module summary gives the median CPU saving across complete pairs.
A failed or missing sample makes `all_passed` false.
The final line contains `total_cost_usd`, `cost_basis: "estimate"`, and `cleanup_complete`.
The estimate counts only this trial's boxes, allowances, and new bill-query fees.
Unconfirmed termination uses the reserved lifetime and returns a nonzero status.
The command terminates boxes after results, errors, or cancellation.
Uncertain launches retain their requests and reservations for reconciliation and expiry cleanup.

The paired trial replaces the size/start trials.
The old size/start trial settings are removed.
The paired trial uses the existing `cloud_gate.conf` settings.

## Cloud gate placement and region retries

The deployed region list comes from `regions` in `cloud_gate.conf`.
The list must start with the home region and must not repeat a region.
The list holds every region of `spot_candidate_regions`, so a region that becomes the cheapest gets the next gate.
The user, 2026-11-15: "i want all regions availble so if one becomes cheaper then it will immediatelyh start being used".
`us-east-2` remains the home region for shared artifacts.
The list can include other regions that the account policy permits.
The gate ranks deployed types and public zones by the Spot USD per hour before launch.
Equal prices retain the configured region, type, and zone order.
Capacity refusals and unsupported types select the next variant.
The registry supplies each gate target's provider (`local`, `ssh`, or `scaler`).
The SSH target uses the Mac Linux guest protocol.
The queue keeps the configured gate targets and checks their switches and lanes on each pass.
An automatic gate that can use AWS waits for AWS while it is on.
A request with caller-chosen targets skips the AWS-first hold after the queue confirms producer authority.
The registry order decides between targets that can start in the same pass.
If no target can start, the run keeps its place in the queue.
The Builds page and assignment record show the reasons for each candidate.

A hand test or type check submits its commit through the prepared copy wrapper.
The nightly requests placement for the fetched checkout before it starts the prepared child.
The nightly uses the registry and ignores caller target lists and AWS pins.
The queue reads the registry and excludes AWS for a gate that sends the `no-handoff` fact.
`--promote-only` uses the configured local provider.

Alert 66 uses the `machine-outage-alerts` duty and includes the AWS wait reason.
It sends at once for an off, daily limit or retry limit wait when no backup can start.
This also applies while another step runs on the scaler.
When every gate target is off, Alert 66 reports waiting gates as blocked at once.
When another gate target is on, a closed AWS switch clears the AWS notice.
A capacity refusal uses `excluded_notice_seconds`.

The queue checks slot availability and daily spending room before it grants AWS.
The availability and spending checks use `GateSpendingReader`.
The availability spending preview reads and prices its snapshot before it takes the ledger and journal locks.
Under those locks, it checks the input versions and saves any limit notice for the older ledger format.
For a compact ledger, the availability child keeps spending totals for the checked periods in memory.
It reuses the totals while the preview terms, input versions, resolved pricing settings, and spending periods still match.
It checks the resolved history database and its WAL before and during the spending locks.
It checks the database version again after it reads the WAL version to detect a checkpoint between the reads.
An expiry or another time change that affects the totals causes the child to calculate them again.
The spending check keeps separate totals for each daily limit scope.
The times of the granted gates that the check adds move with the preview, so a later check reuses the totals.
Both checks keep the price of each ended booking until the booking, its launch, a bill, a Spot price or a price setting changes.
It releases the old decoded ledger rows when it first reads the compact format.
It reuses the in-memory journal tail until it can read those rows from the disk index.

Each check runs in a child process of the admission service (`scripts/build_queue/scaler_reading.py`).
A child without an answer within `api_timeout_s` ends, and the check shows "the AWS child process gave no answer in N s".
The next check starts a new child.
The reader reuses the decoded ledger, bills, and launch records while their file stamps match.
After a ledger rewrite, it reuses unchanged observations and gate reservations.
It validates changed rows and checks all rules that use more than one row.
It reuses the launch index when the journal version matches.
The reader compares up to 4 KiB from the end of the cached journal with the same bytes in the file.
It reads only new journal rows when that check passes.
It checks that the spending inputs still match the snapshot used for the decision.
It refuses a booking when another booking starts or ends during the check.
The legacy reader checks the file stamps for the ledger, launch journal, bills, and saved Spot prices.
It reuses closed gate prices and compute intervals for the retired builder when their inputs match.
It recalculates the current booking, open charges, and bill eligibility for each request.
The worker reads launch history again before it checks a start or saves costs.
The worker keeps AWS CLI call times in memory, including times for failed calls.
The `started_at` field holds the wall-clock start time.
The `ended_at` field adds the monotonic duration to that start time.
Each launch reply or `finished` row can save those times in `aws_cli_calls`.
The worker excludes direct HTTPS reads from this list.
Each of those rows also saves `attempt_started_at`, the wall-clock time at which the worker started the attempt (List 781).
The time from `attempt_started_at` to the first call is the local work before the first AWS call.
Those rows also save `local_steps`: the name, start and end of each local step before the box starts (List 781).
The steps are `launch_switch`, `reconcile`, `read_snapshot`, `charges`, `reserve_gate`, `gate_owner`, `check_launch_booking`, `launch_access`, `module_seconds` and `check_booking_after_upload`.
A step that makes AWS calls includes their time; `aws_cli_calls` names those calls.
Only the offline reader returns `local_steps`.
The worker discards times with no later row to save them.
Examples include an upload failure before launch and a price read that ends after the final row.
Only the offline reader returns those times.
The worker writes the launch inputs (source, request, guest program and module times) to S3 at the same time.
The box reads them only after `run-instances`, so their order does not matter.
A failed write fails the start after all writes end.
The budget check counts each current grant until the worker records its booking.
The queue reads the registry again when it returns an unused grant or consumes launch permission.
Prepared copies can run nightly suites and named modules on AWS.
Promotion without tests uses natedev.
When the AWS box runs type checks, it reads `MemAvailable` before the first job.
The runner starts groups while their reservations fit the available memory and a CPU slot is free.
It counts the larger of each running job's reservation and its measured peak.
Each group reserves the larger of its heap plus overhead and its recorded peak with the memory margin.
One group can always run alone.
The runner starts groups with longer recorded times first. It orders groups without times by Python source size.
The AWS upload currently supplies times for test modules only.
If the AWS box cannot install the checker, natedev runs the type check after the tests pass.
A gate without an assignment runs its tests on natedev.
An AWS assignment occupies one slot under `lanes.claude-aws.claude_commands`.
The route checks the cloud gate switch and lane before it reads deployment state.
The worker checks both values again before it sends a launch request.

The legacy slot queue sorts requests by unit rank, then by queue time.
Grouped requests keep their unit rank and use the group start time.
The placement pass assigns scaler requests separately.

The queue supplies these paths beside the placement progress file.

1. The dispatch journal
2. The AWS cost ledger directory
3. The AWS account settings
4. The target registry

The worker reads the account settings from the assignment.
The caller saves and syncs its prelaunch record in the queue state directory before it consumes launch permission.
The caller adds each service folder to the journal before it starts the worker.
The worker holds the journal lock while it runs.
The queue uses the exact claim, caller identity, and saved local records to settle an ended dispatch.
If a dead caller left no reservation or launch record, the queue closes the journal with `no launch`.
A closed journal prevents a late worker from reserving spend or starting a box.
Queue recovery makes no AWS call.
A booking without a saved launch request can close while the journal lock excludes workers.
A request has one current AWS dispatch across worktrees.
A second caller waits in its own process and uses the current caller's verified result.
The claim file stores the absolute path to the result in the build log store.
If the import fails or keeps no result, the claim file stores the full verdict.
After the build log store keeps the result, the caller removes `source.bundle`, `guest.py` and `module_seconds.json` from its own run.
Recovery and `--import-saved` keep these files.
The caller waits at `result_poll_s` intervals for up to the gate request lifetime.
It releases the request lock and waits outside the checkout controller lock.
`cloud_gate_run.py --check-request JOURNAL CLAIM_ID` checks the holder identity and result in the saved dispatch.
The queue removes the journal after it forgets the ended episode.
The waiter keeps the result path from its last journal read.
A removed journal then gives the saved result, or `ended with no result`, and the second caller claims.
`--result-file PATH` gives `--check-request` the saved result to read when the journal is gone.
The second caller can start cleanup after the current caller exits.
It launches only if the current caller has no result and the journal confirms closure.
The queue syncs the ledger directory before it records closure.
If AWS might have accepted a launch, the worker keeps its first token until it confirms the result.
An open reservation or an unconfirmed launch keeps the assignment current until local records confirm its end.
A confirmed Spot interruption before a final result starts another cloud attempt.
A lost box or a result with the wrong attempt, commit, or tree uses the same retry budget.
A result transfer fault or a deadline without a complete result uses the same retry budget.
After the guest test deadline, the controller allows `result_margin_s` for the final log and result.
The guest logs whether the request lifetime or the history limit stopped its tests.
At box expiry, the controller checks once for a final result before it records machine loss.
A post-launch progress write fault uses the same retry budget.
`spot_interruption_retries=2` permits two retries, which can reach another zone and then another region.
The retry uses the next choice in the saved launch order.
The route keeps its cloud slot across retries.
The route saves the interruption count and the next choice in the claim state before each retry.
Resume restores both values under the same claim.
A resume can use an unused retry after the ledger confirms the end of the previous box.
The worker records a replacement send before it calls AWS.
The send uses a retry even if the reply times out.
A retry starts after the ledger confirms the end of the box it replaces.
A new AWS assignment gets its own retry budget.
Each retry gets a new attempt ID and passes the existing spend and attempt checks.
The worker confirms cleanup of the previous box and reservation before the retry.
The ledger can confirm termination after finding the instance by its launch token.
Only a Spot log tied to the run's launch and source can supply passed modules to the next box.
The route checks the attempt, commit, and tree again before it restores saved passes.
The final fallback row includes the interruption count when retries or capacity choices end.

### Gate worker

The AWS user unit starts `cloud_gate.py --worker FOLDER`.
The worker owns the booking until it terminates the box and closes the booking.
For a complete gate, `outcome.json` refers to the result in `remote-result.json`.
After a stop, `cloud_gate.py --cleanup FOLDER` confirms termination and writes the receipt after the booking closes.
Both commands require `--directory` and `--sidecar`.

One process runs three programs in turn, so the long wait needs little memory.

1. The controller (`cloud_gate.py` from `gate_fork_server.py`) books the box and starts it. When AWS names the box as running, it records this time in the ledger and saves `gate-wait.json`.
2. The wait program (`gate_wait.py`) reads the box log for the Builds page. It uses less than 30 MB.
3. The controller starts again with `--resume`, reads `gate-wait.json` and ends the run.

Each program replaces the one before it with `os.execv`.
The process keeps its pid, its start time, its file locks and the status pipe to the unit.
So the booking has one owner at each moment, and the service stop and the Kill button find the same service.
The wait program ends for each fact that the controller must handle:

- a result, a boot error, the final log line or a Spot notice;
- a box that AWS does not name as pending or running;
- a time limit, or a box that is silent for too long;
- an AWS failure that is not a short outage, or an error in the wait program.

The controller reads the box again and decides. It does not go back to the wait program.
If the controller cannot save `gate-wait.json` or start the wait program, it waits in its own program.
A paired trial always waits in its own program.
A stop signal ends each program at once, also during a change of program. The `--cleanup` command then ends the box.
`gate-wait.json` holds no credentials.
The wait program imports no ledger and no controller code. `test_gate_wait.py` checks its imports and its memory after the import.

The worker lists the artifacts in S3 every `result_poll_s` seconds (default 2).
It checks the box every `instance_check_s` seconds (default 30).
It compares log ETags and downloads the log when it changes.
The worker signs each read for the bucket region and sends it over one shared HTTPS connection.
It reads one response at a time. It reconnects once if S3 closes an idle connection.
The worker makes up to three attempts for connection failures and HTTP 500, 502, 503 and 504.
One deadline covers the wait for the connection and all attempts.
If S3 rejects the credentials, the worker reads them again and retries once.
The worker accepts a complete chunked response or a body that matches `Content-Length`.
It rejects a response that uses only the connection close to mark the end.
It replaces the destination only after it receives the complete body.

An assigned gate exits 79 when the journal confirms no launch.
It exits 75 when a known machine fault prevents a verdict and the AWS assignment cannot retry.
A checkpoint without replacement placement stays blocked.
It exits 80 when the route cannot classify the launch or the missing verdict.
The route sends the `aws-gate-faults` duty holder one alert per claim.
A complete gate failure keeps its failed result and gets no retry.
An uncertain launch or termination keeps its cost reservation until reconciliation confirms the end.
The route reports pending settlement to the queue while the launch remains uncertain.
A SIGTERM or SIGINT during permission or execution triggers settlement for the exact claim and holder.
The route keeps a validated verdict for that claim before it imports the record or prints the log.
The worker saves the verdict before it requests termination.
After a termination timeout, the worker checks the instance state and repeats the stop within the cleanup deadline.
If termination remains unconfirmed, the worker keeps the verdict and sends the `aws-gate-faults` duty holder one alert for that attempt.
If import or log output fails, the route prints the error and keeps the verdict.
The route omits the fallback launch row when it has a validated verdict.
The gate defers stop signals from the start of settlement through the report.
The original interrupt continues after the report.
A completed AWS run with open settlement keeps its verdict and prints one warning on standard error.
The stop cleanup looks up an unknown instance by client token.
When a start falls back before it sends a launch, the worker closes its booking as `absent` at the current time.
This close releases the spending reserve. The worker can close the booking if it prepared the token and sent no launch.
The worker keeps the booking open when the launch record shows a request that may have reached AWS.
Cleanup accepts a saved termination for the same booking, region, and set of instances.
An empty lookup proves absence only if the lookup starts at or after the booking expiry.
If the reconciler cannot read a launch journal, it prints the file path and keeps that booking open.
It continues cleanup for the other bookings.
The queue reads settlement for the exact claim from its dispatch journal.
The queue also checks deployment and Spot quota evidence from local files.
The worker checks the current spending caps before each fresh assigned launch.
A wrapper that owns the placement can request settlement after status 75 or 80.
It asks for replacement placement in the same episode.
A prepared checkpoint requests replacement placement only after status 75.
After a confirmed machine fault, the queue offers the next open target.
The same AWS target can take a new assignment after the decline wait and a new availability reading.
The wrapper preserves the status if the settlement request or replacement fails.
When cleanup is due, the queue requests the reconcile service for an expired booking in the journal.
The service uses the ledger directory and account settings from the assignment.
The request returns before reconciliation completes.
The queue prints one warning per attempt if the service cannot start.
The reconciler records the confirmed end in the local ledger.
The launch path uses Spot only; it has no on-demand choice.
Paired trials use the same regional launch and cleanup path.

The home stack owns the artifact bucket and the global gate role and instance profile.
Each fallback region has a separate gate stack in its default VPC.
The deployment generates each regional template from the home template.
The regional template contains network, launch, scaler policy, and expiry resources.
The regional scaler policy keeps the home tag, type, Spot, and launch-template restrictions.
The regional expiry function terminates expired boxes in that region.

Run `scripts/lib/py scripts/aws_target/gate_instances.py` to list gate boxes that AWS still shows as not terminated.
The command is read-only and sends one `describe-instances` call per configured region, plus calls for additional pages.
It lists boxes in launch order and prints each box's region, type, state, and launch time in the local time zone.
The last line counts the boxes and the regions read.
For a failed region, it prints only the region and error class to stderr.
It exits 0 for a complete empty list, 1 when it lists boxes, or 2 when any region fails.

The deployment resolves the pinned image by Name and owner or copies it when no matching image exists.
It records copies before it waits for image readiness.
The deployment record stores ordered regional launch resources and keeps artifact resources at the top level.
The reader migrates an old single-region record once.
Launch state, launch logs, and reservations retain the box region.
Recovery looks up the saved client token in the saved region.
Status, termination, and expired-launch searches use that region.
Reconciliation searches every configured region for an expired reservation without a recorded region.
The controller closes the booking only after AWS confirms termination.
The charge ends at the earliest available time among valid result receipt, the billing stop and termination confirmation.
The same rule applies when reconciliation closes a booking after the expiry sweep.
If recovery records the launch after the billing end, the ledger uses the billing end as the start for pricing.
Results include `kernel_boot_at` from `/proc/stat` and `user_data_started_at` from the first user data command.
Each timestamp is a UTC epoch time from the box.
Results include `instance_running_at` when a cached instance identity document supplies `pendingTime`.
At boot, the box log records the first CPU model, microcode and MHz values from `/proc/cpuinfo`.
It records the kernel release and command line.
It replaces command line tokens that contain an AMI ID, instance ID, or 12-digit number with `<id>`.
It reads the instance life cycle, instance type, and availability zone ID in the background with IMDSv2.
It records the first 12 hexadecimal characters of the AMI ID's SHA-256 hash.
The guest times a fixed CPU workload on one core.
A short calibration sets about five seconds of equal work on each available logical CPU.
The log records the box load averages before and after the all-core sample.
The log gives the minimum, median, and maximum for worker times and for MHz from `/proc/cpuinfo` at the midpoint.
It also gives the MHz range from APERF and MPERF when it can read the counters and the nominal frequency.
The log gives the logical CPU count, physical core count, reported cores per socket, threads per core, and socket count.
It runs the workload after the tools are ready and before it starts the metadata reads or copies the source.
The workload holds the upload lock to prevent overlap with a periodic upload.
Periodic log uploads start after the first boot log upload, before tool preparation.
The boot log records the cpufreq driver and governor, the cpuidle driver and states, and the CPU vulnerability status.
It also records the transparent huge page settings for enablement and defragmentation.
At boot and after tests, the log records the aggregate CPU counters in kernel ticks and the total swap in KiB.
The guest takes the final sample before it waits for the metadata reads.
The existing final upload carries the sample.
If the supervisor omits the final sample, the bootstrap or boot shell records it locally with `supervisor=unavailable`.
A failed read records `unavailable` for that value.
For a public clone, the result records the start and end of each source step that runs.
The steps use the prefixes `source_clone`, `source_bundle_get`, `source_bundle_fetch`, `source_checkout`, and `source_tree_check`.
The result also records `result_summary`, `log_collection`, and `log_put` start and end times for those steps.
Each pair uses the suffixes `_started_at` and `_finished_at`.
The guest uploads the final log first so it can report a log upload error in the result.
Only the final log footer contains `Cloud gate: uploading` before the UTC timestamp.
If the listing misses the result, the worker requests it as soon as it reads that footer.
If the result is still absent, the normal poll continues.
The guest sets `result_put_started_at` after it encodes and filters the result and before it starts the PUT.
The controller decodes a Python gate result one row at a time and keeps only the fields that prove the result.
The test outputs and the module records stay in `remote-result.json`; a damaged or incomplete row still refuses the whole result.
The controller adds `result_received_at` to the end of the local result after it validates the result and downloads the final log.
If this write fails, the controller completes the gate with the downloaded result.
The controller reports the write error when stderr is available.
The receipt time bounds the PUT completion time from above and includes polling and download time.
A result omits timestamps for steps it did not measure.
The controller accepts absent timestamps, including summary timestamps from an older candidate.
The gate box gets `packages` from `config/cloud_gate.conf` at the deployment host's locked nixpkgs revision.
The list includes bubblewrap, and the packages that the natedev tests need: noto-fonts and hack-font for the page width checks, imagemagick for `magick`, and firefox.
The user approved these four packages on 2026-11-28: "add the fonts, the image tool and firefox to  the tools of the aws machine if it needs them".
On the official image, the boot script writes `fonts.conf` with the `share/fonts` folder of each pinned package.
The CPU image includes the tool profile and `fonts.conf`.
Both font files include `/etc/fonts/fonts.conf`.
`FONTCONFIG_FILE` names that file for `gate-trial`.
The boot script links each pinned tool into the system profile `/run/current-system/sw/bin`, and that folder comes first on the `gate-trial` PATH.
So tools and `sys.executable` have the natedev paths, as the test fixtures expect.
The boot script also makes `/build` (root:users 1775) and `/session` (gate-trial:users 755), the natedev folder layout.
Before the guest checks tool versions, the boot script runs `bwrap --ro-bind / / true` as `gate-trial`.
Success writes `stage=bwrap ready` to the boot log.
Failure reports that bwrap or unprivileged user namespaces do not work for `gate-trial`.
The boot log and the boot error record include this reason.
A failed check prevents the gate box from running tests.
A new disk loads each block from its snapshot at the first read, and the first Chromium start of a run can be slow.
After the tool checks, a gate guest reads the files `chromium`, `resources.pak` and `icudtl.dat` in the background with four threads.
The read starts after the tool checks, because the cold tools need the same disk.
No test waits for the read, and the guest can end during the read.
At the end, the guest writes `browser files read` with the size and the time to the boot log. This line is not a stage.
The guest continues without this line when Chromium or its files are absent.
Cargo gates and paired trials do not read the files early.
The production EXIT handler attempts to send any boot error before it requests poweroff.
The handler requests poweroff and keeps the boot session exit status even if it cannot write the boot error record.
Cloud gates and paired trials use this boot script.
GPU size trials use their own boot script and prepared system.
The live `gate_box.GUEST` program contains the bootstrap code.
The launcher writes the bootstrap from the installed main code, so an older candidate checkout also gets it.
The launcher loads `sitecustomize.py` and `runtime_test_proof.py` from the installed `scripts/lib/python_startup` package.
It embeds both sources in the bootstrap before the clone.
For an ordinary public-clone gate, the boot script downloads the guest and request before it starts the source copy.
The guest starts the public clone and optional bundle download and fetch as `gate-trial` in the private box directory.
The copy uses the pinned Git while the boot script links and binds the profile and checks `bwrap` and tool versions.
The boot script checks the hash of the complete guest program before it runs the supervisor as root.
A saved guest with a different hash uses the serial path.
Large user data uses a compressed copy of the same boot script to keep the overlap within the EC2 limit.
The boot supervisor stops and reaps the copy process group on boot failure or SIGTERM.
A tool check error cancels the copy before the guest starts the failure uploads.
A copy that exits before it writes a record reports its exit status.
The guest joins the copy before it sets the base ref, checks out and verifies the tree, and sets the origin URL.
It records `source ready` after these steps.
After the clone and checkout, the guest loads both embedded startup sources as one package.
When a timing file is available, the public-clone guest starts its download before it joins the source copy.
The candidate reads and checks the downloaded JSON after the bootstrap verifies the source and finds the entry point.
If the early download fails, the candidate uses the original timing URL.
It prepares the environment and calls the candidate's `scripts.aws_target.gate_box.run_guest` entry point.
The entry point accepts the box directory, links, and mutable result dictionary.
The candidate supplies its own suite, timing, and record code.
The guest installs no signal handler.
The module time limit and process groups stop the gate.
The box stops a module above `gate_box_module_memory_gib` and reports a red result with the module name and peak memory.
A paired trial uses the changed candidate's entry point to supervise both verified trees.
A candidate without the entry point publishes `candidate predates guest entry point` through the existing boot error link.
The controller reports the failure to the queue.
The result fields and transfer links keep their existing format.

A guest result with verdict `error` for the current attempt ends the gate red and reports the error text.
The controller launches no retry box for that result.
It marks the result as consumed so a new gate run can launch.
If the result is missing or names another attempt, the controller treats the box as lost.

### AWS launch problems

The minute `buildlog sample` submits the AWS launch watch to the user service manager on natedev with `systemd-run --no-block`.
The watch reads complete rows from `cloud-gate-launches.jsonl` and `cpu-gate-trial-launches.jsonl` in the AWS build-targets state folder.
The cloud gate also submits the watch after a refusal or a confirmed launch.
On the first run, the watch saves the end of the last complete row and skips the rows already in the journal.
The watch counts refusals and fallbacks from both journals.
It skips capacity, quota, price and daily limits, disabled cloud gates and empty GPU trial fallbacks.
The watch skips a fallback that repeats the machine type, zone and refusal code.
For AWS CLI errors, the watch uses the operation as the reason and omits details such as request IDs and encoded messages.
The watch removes the `TimeoutExpired: ` prefix.
It uses an unknown code from `error_code` only when the reason is empty.
For other faults, the watch groups reasons after it removes retry prefixes and replaces quoted values and counts.
A cause needs no region or machine type.

`aws-launch-causes.json` saves the journal positions, open causes, clear times and pending notices.
A run that finds a field or a value form that its code does not know prints one line and changes nothing in this file.
Code that changes the form keeps the file name.
Each watch also makes alert 70 agree with this file.

Branches without `OLD_PROBLEMS` in `launch_watch.py` still write `aws-launch-problems.json` and can send their own notice.
The watch reads that old file once, while `aws-launch-causes.json` does not exist, under `aws-launch-problems.lock`.
The aws unit removes the old file by hand after the showrunner approves the exact path.
The removal waits until no such branch can start an AWS run.
The same change removes `OLD_PROBLEMS` from the code.
If a cause lacks a delivery field, the watch merges matching causes and preserves their counts, times, steps and first mark.
The first run and the upgrade save the current time in `replay_after`.
The watch checks the journal inode and size.
It hashes up to 4096 bytes before the saved position.
If the inode changes, the size decreases, or the bytes differ, the watch reads from the start and counts unseen row occurrences.
On this read, the watch skips rows at or before `replay_after`.
The journal is append-only. The watch assumes that older rows stay fixed.
Each open cause holds the count, first and last time, steps, a sample row, its unit when available and any mark.
The watch removes AWS identifiers before it saves the cause and its sample.
Alert 70 queues one notice per open cause for the duty in `aws_target.notification_recipient`.
When the switch is off, the watch records new causes without notices and cancels pending notices.
Each cause without a notice gets one when it next occurs with alert 70 on.
Each repeat increases the count. A successful launch leaves the cause open.
The Alerts page shows one line per cause with a pending or accepted notice.
Each line shows the cause, count, last time, delivery status and first eight characters of the key.
The page shows the present name of the receiver and the last time in the time zone of the user.
A sender writes each time in the text of an active alert with `active.time_mark`. The page changes the mark at each render.
The page also changes each `staff:<id>` address to the present name, or to `Name unavailable` for a missing member.
The default duty is `aws-notices`.
If the duty has no holder, the watch sends the notice to the console owner when available.
The notice omits the sample row.
The service uses the message send budget for each pending notice.
The service checks that the cause is open and the notice token still matches before each send.
The service releases the state lock before it sends the notice.
The next watch retries failed sends with the same notice key.

Use the full key or a unique prefix from the Alerts page.

1. Run `~/.claude/scripts/lib/py -m scripts.aws_target.launch_problems mark <key> --bug L<N>` to record a bug.
2. Run `~/.claude/scripts/lib/py -m scripts.aws_target.launch_problems mark <key> --duplicate L<N>` to mark a duplicate.
3. Run `~/.claude/scripts/lib/py -m scripts.aws_target.launch_problems clear <key>` after the fix.

A clear removes the line from the Alerts page and cancels its pending notice.
Only a row after the clear time can open the cause again and start a new notice.

### Compact ledger staging

The live `cost-ledger.json` uses version 3. It holds open bookings, quota refusals, and spending totals.
`cost-ledger-history.sqlite` stores ended bookings by booking ID and the account evidence for each ledger epoch.
A new history stores each distinct JSON value once per field and epoch in `account_parts`.
`account_revision_ids` identifies each revision. `account_revision_parts` records its fields in order.
The `account_revisions` view preserves the compact JSON that `write_account` writes with distinct, plain field names.
An insert trigger saves all three sets of rows in one transaction.
Older histories keep the full `account_revisions` table. Both forms accept the same inserts and reads.
The spend-day reader uses the saved account evidence and the open bookings in `cost-ledger.json`.
It uses the booking index to read closed boxes that can affect the spend days.
It also looks up attempts by ID when a launch in that window can change a booking's priced start time.
The AWS publisher reads bookings for the accounting month and for bill periods that overlap it.
It keeps bookings for the current UTC day when the accounting month starts later.
The next-size estimate reads open bookings and quota refusals. The image card reads saved account inventory.
The hours check uses the `booking_usage_end` index to select closed gates whose launch and close times overlap the UTC window.
It then limits each interval to the observed termination time when that time is earlier.
The publisher reads a version 1 or 2 ledger as one JSON document because it holds the bookings in that file.
`CostLedger.migrate_gate_start_copy` reads a legacy ledger and its pricing inputs from a source folder.
It publishes both files together in a new scratch folder after it checks that the source revision still matches.
It keeps the original booking facts and uses the saved pricing inputs to calculate the spending totals.
For a migrated ledger, the queue spending check reads ended bookings under both spending locks.
Queue passes on the same thread reuse the parsed ledger and selected bookings while file versions and selection criteria match.
A nonempty SQLite write-ahead log prevents history reuse.
`ended_booking_summary` in the history file saves the number of ended bookings, the highest booking number and the longest box time.
A close writes the booking and this summary in one SQLite transaction.
SQLite triggers remove the summary after any other change of a booking row.
A cost check uses the summary to make sure that no ended booking is missing.
If the summary is absent, damaged or does not match the start record, the check counts all ended bookings.
The check also counts them if one of these triggers is absent.
A saved bill read, a refused reservation and a refused recheck read the account and the open bookings, and use the same check.
The reader selects the ended bookings since the first day without a complete bill.
A cost floor above its bill adds only the bookings of its own period.
The longest box time limits how far after that period the reader searches.
The reader fetches ended bookings in groups.
The pricing code selects launch terms in groups and applies bill corrections after the last group.
It adds charges in the version 2 order to preserve the same Decimal rounding.
The backup stages the ledger before it takes an SQLite snapshot of the history.
Backup and restore check that the snapshot contains the ledger's ended bookings.
Other staged ledgers use grouped closed charges while the input revision and accounting day match.
It reads the shared resource evidence from the start record when the evidence fits within the 32 KiB target.
Before publication, the ledger checks that bookings, spending totals, account evidence, and pricing inputs still match the projection.
An open booking uses the same spending formula before and after launch.
The worker accepts changes to the runtime facts of open bookings, including heartbeats and launch and cleanup details.
It keeps the latest facts and increments the current revision.
The worker accepts journal changes that preserve the launch times, instance types, and launch counts used for pricing.
Launch counts affect pricing when a closed booking uses a share of billed S3 costs.
The worker takes `cloud-gate-launches.lock` before it takes `cost-ledger.lock`.
If the ledger lock is busy, the worker releases the launch journal lock before it waits.
Refresh, cleanup, reserve, both booking rechecks, and account pricing hold both locks through the spending decision and publication.
The queue spending check holds both locks from the spending snapshot through the spending decision.
Staging holds the source and target locks while it reads and publishes the staged record.
The worker releases both locks before it delivers notices or sends the AWS launch request.
The launch journal lock protects launch appends and Spot snapshot replacements.
The Spot refresh syncs the temporary file before it takes the launch journal lock.
The publication check uses directory versions to detect replaced bills and Hana provider files.
Cleanup writes the confirmed outcome to history before it replaces the start record.
Cleanup keeps the recorded facts of other open bookings.
Before cleanup publishes, it also checks that the booking it closes still has the same owner, instance, and runtime facts.
A retry keeps the first outcome for an unchanged booking.
A history row can change only if the booking ID matches, the open booking changed, and the close revision is newer.
A crash can leave a provisional absence in history while the booking stays open.
The worker tries to close an unsent booking even if the request deadline has passed.
It retries a conflicted close within the request or cleanup deadline.
After the deadline, the worker leaves settlement pending for reconciliation and logs the cause.
If a lock remains busy, the worker reports the wait in whole seconds from the first contention.
The worker includes the holder PID when the kernel supplies it.
The worker keeps the launch decline if settlement remains pending.
Confirmed termination retries use the same termination evidence.
`aws_target.py migrate-ledger` compares versions 2 and 3 in a temporary folder outside the live ledger folder.
The dry run uses existing source locks while it copies the spending inputs.
It checks the source locks to settle abandoned GPU copies in the comparison.
It releases the reserve for an abandoned copy with no parts at risk.
It reports the exact spending totals, admission decisions, and installed writers that need version 3 support.
Version 3 account writes save an immutable revision in SQLite.
The JSON record selects the current revision and marks spending totals stale after an account change.
The writer checks the spending inputs before it replaces JSON.
An archive allowance update uses the booking number and preserves the confirmed end facts.
Install the version 3 writers and stop any processes that loaded older writer code before using `--apply`.
The migration fences new writers and drains writers that hold the shared account lock.
It saves a checksummed backup of version 2 and the inputs used to price it.
It restores that backup into scratch space and runs the same comparison as the dry run.
It publishes and syncs SQLite before it replaces `cost-ledger.json`.
The JSON replacement selects version 3.
If the final sync fails, the fence stays until a later apply verifies the published pair.
Keep the verified version 2 backup for recovery.
An older request uses the record's spending time if that time is later.
The start record stores the closed charges for trials with open bookings.
The worker uses that subtotal while the spending inputs match.
A booking for a trial without a subtotal reads that trial's ended bookings from history.
The live ledger uses version 3.

### Current files for a gate run

Gate deployment verifies the pinned Linux tool paths in the Nix binary cache.
It prints Nix diagnostics on stderr only when the Nix command fails.
After the administrator enters the passphrase, `deploy.py up` shows which source new gates use.
Before the final verdict, it reads the record again and shows whether the source changed.
If the source stays the same, the line gives the reason by saying whether the deploy passed or failed.
The trial-only form of `up` omits both source lines.
A refusal before the first save leaves the previous `gate-deployment.json` unchanged.
The deployment omits `source_tool_paths` from each save before the Spot price read and setup checks.
After the price read, the deployment saves the verified paths once if the setup checks pass and no gate failure occurred.
New gates then use form C to transfer the current files in a source pack.
Between the first save and the final file replacement, a failure leaves the new deployment data without `source_tool_paths`.
If the final save replaces the file but cannot confirm directory synchronization, the deployment reports failure.
New gates then use the packed files.
Each gate checkout uses the origin URL of the tested repository.
Without these paths, new gates use the public clone at `clone_url`.
For these deployments, the controller sends an incremental bundle for commits beyond `origin/main`.
Saved launches keep their source method.
Keep the repository public and retain `clone_url` until an AWS gate proof passes.

If the first gate with a source pack fails after deployment, run this command.

```sh
scripts/lib/py scripts/aws_target/deploy.py use-public-clone
```

Add `--directory DIR` to select a different deployment directory.
The command removes only `source_tool_paths` from `gate-deployment.json`.
The next gate uses the public clone.
The command needs no AWS credentials and makes no AWS calls.

The controller packs the candidate commit and the captured `origin/main` commit with the objects in their trees.
The pack contains no older commits or objects found only in older trees.
The scaler uploads the pack once to the home bucket alongside the request and guest program.
A lock in the build-targets state folder permits one source pack upload per host at a time.
The cargo-style pack and the small inputs upload in parallel without this lock.
The upload timeout of the cargo-style pack is the remaining launch time. The upload does not start without remaining time.
For a public clone run without an assignment, this timeout is the time to the request expiry.
Each small input has the usual timeout.
The scaler excludes variants that the placement history rules out.
It uses the latest eligible launch deadline without headroom, subject to the request and booking expiry times.
If the lock wait expires, the scaler reads the current result margin again.
It waits again only if the new budget leaves time for the upload.
The scaler takes the host lock before the shared account stack lock.
It checks the margin and the remaining time again before the upload.
If the lock wait consumes the launch budget, the scaler refuses the upload and ends the run.
Otherwise, the upload timeout is the greater of the remaining time and `api_timeout_s`.
After the upload, the scaler reads live Spot offers and checks the launch deadline again.
After the Spot price read, the scaler reads the result margin again.
The reserved hourly rate and the current Spot cap both limit the bid, including on resume.
If history excludes every offer, the scaler records the reasons and skips the upload.
If the estimate and reserve exceed the remaining time before or after upload, the queue ends the run.
An expired request or booking takes precedence over the estimate.
Each launch region receives a signed GET and the expected SHA-256.
The launch journal keeps the client token, instance type, and other launch metadata.
The worker saves the AWS `LaunchTime` in epoch seconds as `launched_at` in `launch.json` with the instance ID.
It uses the reply to `run-instances` or the existing lookup by client token.
If the reply omits the time, the worker saves it from the first EC2 check that returns a valid `LaunchTime`.
Signed user data stays out of controller records.
For an EC2 launch timeout, the failure reason and launch history record the operation and timeout duration.
The local pack stays until settlement and is removed after an interrupted submission when no worker can use it.

The guest checks the SHA-256 before it imports the pack.
It checks both commit and tree IDs before it starts tests.
The guest writes a source rejection to the log before the boot-error upload.
The boot-error record is the only result for a source rejection.
If the upload fails, the shell retries with the saved error.
The guest records the captured main as `origin/main` and imports the commits as shallow tips.
Paired trials include both trial revisions and the captured main in one pack.
The paired checkouts share the verified Git objects and have separate indexes.
After a failed paired submission, the caller removes the pack if the service is absent and no booking remains open.

The scaler tries the shared account stack lock once for package uploads and launches.
It holds the lock during those operations.
Teardown holds the exclusive lock.
Teardown verifies the live deployment tag before it empties the home bucket.
Each S3 request for this deletion specifies the expected account owner.
If a late write blocks deletion, teardown verifies the stack and bucket again before it retries.
Teardown removes `gate-deployment.json` with the other local deployment records.
Run `deploy.py down --workload gates --approve-destroy` to remove the regional Hana input buckets.
After it removes the scaler and the stacks, teardown finds the regional buckets by deployment name.
It verifies the account owner, deployment tag, and workload tag.
It aborts incomplete uploads, empties each bucket, and deletes it.
It names each refused bucket and returns an error after it checks all regional buckets.

The guest reads the NixOS metadata cache or the cloud-init metadata cache without network requests.
It omits `instance_running_at` when the cache is absent or invalid.
Results omit `source_ready_at`. The boot log records the `source ready` stage.
All regions use one spend ledger and the existing caps.
Gate costs use bill rates for the recorded region and UTC day.
A day with its own completed bill keeps that day's rate when newer bills arrive.
An unbilled day uses the newest earlier bill until its own bill arrives.
A day before every bill uses the oldest available bill.
Reservations store the selected rates and bill days for each UTC day.
Each pricing pass builds one bill index for each type and region.
Reservations that start after the current time retain their full reserved compute cost.
Intervals that cross UTC midnight use each day's rate for that part of the lifetime.
The minimum charge applies once per lifetime.
The older builder and paired trials use the same daily rate rule.
Reservations without a region use the highest configured regional rate.
A region without a usable bill rate uses the configured rate ceiling.
A closed gate in such a region uses the lowest zone price for its type and region in `spot-prices.json`.
That rate has the source `saved Spot price`. A closed gate with no saved price keeps the ceiling.
An open gate keeps the ceiling, so the reserve stays the same.
Completed gates also use bill rates for non-compute costs.
Public IPv4 and gp3 root storage use regional rates over the gate's actual box hours.
The root charge uses `root_gib` and the number of hours in the bill's month.
S3 requests, storage, and outbound transfer use the bill day's totals divided by its gate launch count.
The ledger charges the S3 share once per gate.
The hourly charges use each UTC day's rate across midnight.
These rates use the same bill day rule as compute rates.
The ledger stores the selected cost and its bill source.
Paired trials use this booked cost for completed gates.
Open reservations retain `attempt_allowance_usd`.
Admission includes these allowances when bills exist.
An own-day bill corrects saved estimates that still include configured allowances.
For an unbilled day to count as idle, all runs that started before the day ended must be closed.
Billing for each run must end before the day starts.
An expired permit or reservation still counts until the ledger confirms closure.
The page, spending guard, and admission use the usual prices and bill carry on run days.
After the latest bill, an unbilled idle day carries retained resource costs and unknown usage types.
An idle day skips usage linked to runs.
The carry excludes Cost Explorer request rows. The ledger counts each day's Cost Explorer reads.
The page, spending guard, and admission use the same idle-day rule.
The guard keeps any higher established charges.
The ledger excludes a closed Hana exposure only when its START record has a valid `start_refusal_code`.
A possible start or an observed acceptance in any generation of the exposure keeps the full exposure.
Legacy cancellations and stopped states retain the full exposure when the journal has no refusal code.
Reports keep the existing reconciliation floors.
The account checks adjust the existing total for each qualifying UTC day inside the limit window.
They subtract that day's existing usage and add the newest qualifying AWS amount.
An account bill qualifies when the name, day label, and bounds match one full UTC day.
The bill must exclude credits and give at least USD 0.01 before rounding.
The newest read time must be valid and cannot be in the future.
The charge file keeps each read time and amount. A legacy file without a list supplies one read.
Known limit. Concurrent refreshes can record one USD 0.01 fee for two Cost Explorer reads.
Within the lookback, the last `cost_explorer_unchanged_reads` reads after the UTC day ends must report the same amount.
Reads less than `cost_explorer_interval_seconds` apart count once.
A different amount starts a new count. The AWS service logs the day and both amounts when the day becomes unsettled.
Outside the lookback, the latest valid amount qualifies.
The spend days and the AWS page show the settled bill after this rule applies.
Until then, they show the ledger estimate with the label “estimate”.
The Yesterday card is the only exception and shows the AWS bill so far when a read is available.
The adjustment preserves query fees and any open gate allowances or reservations already in the total.

Each scheduled Cost Explorer read requests the last `cost_explorer_watch_days=45` completed UTC days.
The watch must cover at least `cost_explorer_lookback_days=7`.
The account refresh makes one scheduled query each day.
The setup probe shares the same limit for paid requests.
A gate start and a trial reconcile the saved bills.
A failed read keeps the last good bill.
The next scheduled attempt waits for `price_refresh_seconds`, one hour by default.
It saves the lookback days before it saves the older days.
It logs a save error for an older day and continues with the other days.
The query groups costs and quantities by usage type.
AWS charges USD 0.01 for each page of the answer.
The 45-day answer can take more than one page.
The service stores the request count and fees in `cost-ledger.json`.
Each page and retry counts separately.
`cost_explorer_request_retries` allows one retry per request by default.
The request count resets at 00:00 UTC.
The request that reaches the cap starts one notice for that UTC day.
Alert 73 sends an urgent notice after the second consecutive failed scheduled read.
It counts the result after the pages and retries finish.
A skipped read, a capped read, and a setup probe do not change the streak.
The tick starts delivery in a separate service.
The sender uses a separate lock and records delivery when `send.py` exits with status zero.
A later tick retries a pending notice. A good scheduled read ends the streak and clears the notice.
Alert 74 reports an overdue read after the read interval plus two refresh intervals.
Both notices stay eligible across day and month boundaries.
Before it calls the sender, the watch checks that the overdue notice still applies to the current read status.
A new read result ends the old overdue streak. The watch marks a pending notice for that streak as done.
Both alerts go to the holder of the duty in `notification_recipient`, which is `aws-notices`.
The minute machine watch reads `cost-read-status.json` for the last attempt, last success, failure streak, and current UTC day count.
The `cost-refresh.lock` modification time marks a status that needs replacement.
The watch also sends alert 74 when the status is missing or stale.
The watch reads the status while the refresh holds the lock.
The watch derives the first settled amount from the first sequence of equal counted reads.
The last section of the AWS page, `Late bill changes`, gives one summary line: the count of changed days, the total change and the largest change.
Its day table lists each day with a different current amount and stays closed until it is opened.
The section is hidden when no settled day changed.
Spend shows a late change only when it puts a day over the daily limit, and names that day.
nate, 2026-12-01 (List 1085): the other late changes need no action, so they go lower on the page and closed.
The history keeps earlier differences when the newest read returns to the first settled amount.
The watch sends one message for each read that finds changes that it has yet to report.
The message goes to the holder of the duty in `cost_explorer_change_recipient`.
It uses the page wording and includes one line for each changed day.
It checks all saved days, including days outside the query range.
After a successful send, each charge file records the reported amount.
A write error after delivery can cause the next message to repeat that day's line.
After a failed send, the next read collects and tries all pending changes again.

The report's costs pane must call `CostLedger.accrued_cost` for the current day or month to date.
The function returns `cost`, `limit_count`, and the cost and bill state for each UTC day in the window.
`cost` is the ledger estimate plus the same complete-day adjustment that the guard uses.
`limit_count` is the admission guard's value, equal to `cost` plus reserves.
The function reports an unavailable limit count when the admission guard cannot calculate it.
The per-day costs add up to `cost` and include separately named query fees and any rounding adjustment.
The pane displays a counted bill as “Billed, final” only when the bill sets `provisional` to JSON `false`.
The pane displays all other counted bills as “Billed, not final”.
The pane displays other days as “Estimate”.
An estimate can show the newest valid AWS amount in `aws_amount_so_far` while the day remains unsettled.
The tooltip labels this value “AWS amount so far”.
Missing cost rows contribute zero.
The configured allowance supplies the cost when no needed bill rows exist or the S3 share has no launch count.
The spending limits do not change.

### A run outside the daily limit

nate can put a gate run outside `daily_limit_usd` (List 930).
The flag is `gate.py --outside-daily-limit "<his words>"`; the words must not be empty.
`scripts/aws_target/daily_limit.py` holds the flag, the saved key and the scope types.
The marked run can start when the day is at its limit.
The monthly limit still counts the run.
`merge_checkpoint.py` takes the same flag for a merge run: a single run, a `--batch` run or a `--from-child` hand-off (List 1095).
`land_queue.py run-group <id>` takes the same flag for a group run, and a code reload of the run keeps the words (List 2683).
Only a production named in `outside_daily_limit_productions` of `config/merge_checkpoint.conf` can use it. With no key, no production can.
Each use needs `--approved-by <production>`: the showrunner of the group's production approves it.
The group record saves the words, the approver and the time of each use before the run starts.
It adds the flag and the words to each Merge tests command, so each gate, rerun, base check, batch probe and after-merge gate of the run carries them.
Each Merge tests entry must be gate.py; if one is not, the run stops before any merge.

1. `first_step` puts the gate words in the placement request. Admission reads the scope from those words, so the wire does not change.
2. Admission keeps one scaler reading and one spending answer for each scope type.
3. `cloud_gate_run.run` writes the words in the worker request key `outside_daily_limit`.
4. The worker books the run with the scope. The ledger saves `outside_daily_limit` on the reservation only for a marked run.
5. For estimated costs, the daily check excludes charges for marked runs, including open runs (source `gate:<attempt>`).

On a billed day, the ledger matches Spot rows by region and machine type.
It reserves matching billed hours for counted gates, builder compute, compute requests, and Hana compute first.
The amount outside the daily limit uses the remaining hours.
The ledger caps this amount at the billed cost of the observed runtime.
The guard and the booking check use the same cap.
The monthly count includes the full bill.

The Builds page reads the words from the run owner's command line.
A marked cloud row adds "outside the daily limit" to its status.
Its tooltip shows the words.
Each AWS day tile shows the cost inside the daily limit, the cost outside it, and the day total.
The tile shows a run count below each amount and uses the same type size for all three amounts.
The tile uses the warning color for the amount and run count outside the daily limit, including zero.
The tooltip shows the words for marked runs.
A billed day can show runs outside the daily limit with USD 0.00 outside when the bill supports no outside share.

European deployment needs account and policy changes before the regional stacks can start.
Enable `eu-south-1` and `eu-south-2` on the AWS Account page and wait until each status is `ENABLED`.
See [AWS Region activation](https://docs.aws.amazon.com/accounts/latest/reference/manage-acct-regions.html).
Before deployment, allow the 11 regions in the `RegionFloor` statement of `AdvancedModeRegionRestrictionSecurityControlPolicy`.
No other statement in that policy may deny EC2 in these regions.
Keep the existing home and US region permissions.
The runbook gives the preparation steps.

`deploy.py up` always checks and updates the home stack.
For each additional region, it hashes the rendered template, stack name, and parameters passed to CloudFormation.
The deployment state folder stores each successful regional digest with the live stack ID and last update time in `regional-stack-digests.json`.
Deployment reports `gate stack is up to date` when all three fields match and the live status is `CREATE_COMPLETE` or `UPDATE_COMPLETE`.
It leaves that stack unchanged.
Deployment reads the outputs from that status reply and records the elapsed time for the region.
Deployment warns once if it cannot read the digest file or finds an invalid record.
It then deploys every region.
Each deployment call uses a private template file that it removes after the call.
Run one `deploy.py up` at a time. Two runs from different state folders can save a digest for the other run's stack revision, and a later run can then skip that region.

`buildlog.timer` runs the hourly Spot snapshot through `buildlog hourly` on natedev.
The existing timer uses `OnUnitInactiveSec=3600s` and calls the installed scripts.
The hourly job refreshes the Spot snapshot and placement scores. It also checks billed hours.
`python3 scripts/aws_target/aws_target.py snapshot` runs the same operations manually.
`aws_target.py tick` refreshes account charges.
`price_refresh_seconds` limits snapshot attempts to one per configured interval.
`deploy.py up` runs the same reader with `force=True` after the stack update, so prices fill at once.
A forced read does not move the interval, so the next hourly read still runs.
The hourly timer starts one hour after the last run ends, so two hourly reads are always more than 3600 s apart.
A failed regional read can leave older values in the snapshot.
It tries `deploy_price_fill_attempts=3` times, `deploy_price_fill_pause_s=10` seconds apart, while IAM shows the new policy.
The deploy prints the reasons and sends no alert; a failed fill does not fail the deploy, and the hourly refresh sends the alert.
The snapshot takes `spot-prices.lock` without blocking to prevent overlapping refreshes.
It takes `cloud-gate-launches.lock` only when it publishes the snapshot.
A refresh can read from AWS while the ledger commits a booking.
It reads each distinct `spot_candidate_regions` region once.
Each regional read requests Linux/UNIX prices for all standard and GPU types.
The AWS CLI reads all pages, and the reader selects the latest price for each type and zone.
The reader also reads applied Standard Spot and G and VT Spot quotas.
It uses the scaler `credentials_profile` and the private `credential_file` without an administrator passphrase.
It removes inherited administrator keys and profiles from the AWS process environment.
The snapshot calls `ec2:DescribeSpotPriceHistory` and `servicequotas:GetServiceQuota`.
The CLI service name is `service-quotas`; the IAM prefix is `servicequotas`.
See the [AWS authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_service-quotas.html).
The snapshot test derives IAM actions from every request in the real snapshot path.
It checks the scaler policy for each action, all resources, and no regional condition.
The scaler policy also allows `ec2:GetSpotPlacementScores` on all resources.
The grant has no regional condition because a score request can name several target regions.
`GateImageReadScalerPolicy` allows `ec2:DescribeImages` and `ec2:DescribeSnapshots` only in the regions listed in `spot_candidate_regions`.
The home stack gets the region names through `GateImageReadRegions` and omits malformed entries.
A missing deployed policy requires `deploy.py up --workload gates --approve-resources`.
The table and snapshot commands never deploy a policy.
The snapshot atomically writes prices and quota values together in `spot-prices.json`.
The existing `prices` array keeps its ranking format: `region`, `zone`, `instance_type`, `usd_per_hour`, and `read_at`.
The new `regions` array stores `region`, `read_at`, `standard_vcpus`, and `gpu_vcpus`.
After that write, the snapshot adds each read to `spot-price-days.json`.
For each type and region, it adds the lowest zone price of the read to that UTC day.
Each `days` row keeps `instance_type`, `region`, `day`, `usd_sum`, and `reads`; the mean is `usd_sum / reads`.
The file keeps the last `spot_price_days_keep` days from `config/aws_target.conf`.
A run estimate can then use the Spot price of each billed day.
A failed history write leaves `spot-prices.json` written and returns a failure status.
A regional failure preserves that region's previous prices, quotas, and read time.
Other regions still refresh, and the command returns a failure status.
The `failures` array saves the latest failed attempt for each region.
Each record contains `region`, `at`, `read`, `error`, and the bounded, redacted `reason`.
A successful regional read removes that region's failure record.
Old snapshots without failure records remain readable.
The `failure_streak` record stores `since` and `notice_claimed` while any candidate region fails.
The reader also accepts the previous `notified` field.
The snapshot saves each failure before it attempts a user notice.
It renders the registered `aws.snapshot_failed` text and sends it through `push_texts.user_send_argv`.
The message key comes from the streak's start time.
The notice names each region and read that AWS refused. The saved failure keeps the AWS error code.
`AccessDenied`, `AccessDeniedException`, `UnauthorizedOperation`, and `not authorized` permit a notice.
The notice directs the user to the AWS read fix under **For you** on the console.
The notice says that after two hours without the reads, test runs on AWS can pick a region that costs more.
The first permission refusal files the **Allow AWS price reads** action with `deploy.py up --approve-resources` on natedev.
The card reason says, "After 2 hours without the read, test runs on AWS can pick a region that costs more."
The card shows **Completion: Automatic** and also has a **Done** button.
The streak saves the action key before it files the action.
A new streak withdraws any open action from the previous streak before it files an action for the current regions.
It records successful action creation separately from the notice claim.
A later permission refusal retries a failed action creation, even after the notice goes out.
Completing the action leaves the creation record in the streak.
A clean read saves the snapshot and ends the streak before it withdraws the open action.
A withdrawal failure sets status 1. The next clean read or permission refusal retries the withdrawal.
That command updates permissions but does not replace scaler credentials.
Credential errors, timeouts, network errors, and throttling send no phone notice.
`deploy.py apply --approve-resources` replaces the scaler key and checks its identity.
The table continues to show each regional failure.
A failure without a notice preserves the streak without claiming a notice.
A later permission error in that streak can send one notice.
The registry requires user approval for the new text.
The approval file remains unchanged.
The snapshot saves the notice claim before it calls the message process.
The claim prevents another send for that streak after a crash.
A crash before delivery can suppress that streak's notice.
A normal delivery failure clears the claim for the next snapshot attempt with the same key.
A completed streak drops any unsent notice.
A later failure starts a new streak and permits a new notice.
`snapshot_notification_timeout_s=120` bounds message review and delivery in seconds.
Each failure logs the region, the failed read, the error class, and a redacted reason on one line.
The read name is `price`, `Standard quota`, or `G and VT quota`.
The shared `admin_secrets.redact` helper removes AWS account ids, ARNs, access key ids, and instance, subnet, AMI, volume, and snapshot ids.
The helper first removes credential field values and all following text, including wrapped values.
It preserves credential fields that already contain `[redacted]`, so repeated redaction keeps appended deployment reports.
It then removes known credentials and AWS identifiers, including wrapped account ids, access key ids, and ARNs.
The snapshot first removes request dumps, response dumps, headers, structured dump lines, and all lines after each dump marker.
It redacts the remaining raw text and selects the first AWS or CLI error line that matches `SNAPSHOT_ERROR_PATTERNS`.
Every pattern matches only at the start of a line.
The patterns accept both CLI error formats, `aws: error:` and `aws: [ERROR]:`, with any letter case for `error`.
They also accept standalone `Invalid choice` and `Parameter validation failed` lines.
If no line matches, it selects the first non-empty line.
It discards all other lines, including usage text and request dumps.
It normalizes that line's whitespace and redacts it again.
`snapshot_error_reason_max_chars=240` limits the reason after both redaction passes.
A successful regional read removes previous prices for types or zones absent from the new reply.
The snapshot does not change `controller.json`.

`spot_table.spot_tables` reads only the local snapshot, cost ledger and configuration.
It is the one source of the price tables of the AWS page; no terminal output remains.
The user, 2026-11-15, removed the `/aws_prices` command and its `deploy.py spot-table` output because the page shows the prices.
It supplies Spot prices and quotas for Standard and GPU. It calculates gate estimates only for Standard.
Each data table has one row per candidate region.
Spot prices use the lowest zone price in USD/h.
The snapshot retains prices and quotas from the last successful read.
The snapshot lines give the age and result of each region's last read.
A failure line gives the time, failed read, error class, and AWS error message.
A region without a snapshot says that it has no snapshot.
The AWS page and the hourly snapshot read both machine lists through `scripts/aws_target/machines.py`.
The reader uses the declared kind and vCPU count for each type.
Below the Prices and quotas card, the page shows one run table per standard type.
Each run table has one line per candidate region.
The user asked for this layout on 2026-11-14 through builds. Each line has these columns.

1. The median box time for the selected runs in minutes, from launch through finish or expiry, with one decimal such as `7.5`.
   Times come from `cloud-gate-launches.jsonl` over the last `run_cost_days` days.
2. Runs gives the number of runs used to calculate the median.
   A region without its own runs uses the type's runs in other regions, and the cell says `elsewhere`.
   A type without runs uses the runs of the types with its vCPU count, and the cell says `same vCPUs`.
3. Paid USD/h divides the bill's `SpotUsage:<type>` cost for the type and region by its billed hours.
4. Paid USD/run gives the selected runs' share of the bill, which splits between runs of both kinds by box time.
   The cell also counts the runs whose day has no bill yet, such as `0.0314 (17 bill due)`.
   A bill comes up to about a day late.
   A region whose runs all wait for a bill shows `17 bill due`; a region with no own runs of the type shows `no runs`.
5. Paid runs gives the number of runs that Paid USD/run covers.

The bill names the region by its usage type prefix, such as `USE2-SpotUsage:c7a.8xlarge`.
`ledger.REGION_USAGE_PREFIXES` maps each prefix to a region.
A launch row without a region ran in the home region, `region` in `aws_target.conf`.
The next line names the cheapest gate by estimate.
Below them, two tables show the refused requests and the launched boxes of each type and region.
Refused requests are capacity and quota refusals.
The last card asks “Did AWS bill more machine hours than we used?”
It uses `run_cost.hours_checks` over the days with a bill in the configured window.
When a higher bill exceeds the limit, the answer sums the displayed differences for those rows and gives their count.
If only lower bills exceed the limit, the answer sums the displayed differences for those rows and gives their count.
If all comparisons pass, the answer gives the total billed hours and the total recorded hours.
If the answer is “No” and the displayed billed total is higher, a second sentence gives the limit above each row's recorded hours.
The visible table includes only higher bills that exceed the limit.
The closed “All rows” control opens a table for every type and region with hours in the selected regions.
The tables show billed hours, recorded hours and the signed difference to one decimal place.
The difference subtracts the full values before rounding.
If a marked difference or its sum rounds to zero, it shows as “less than 0.1 hours.”
If the bill for a row is due, the billed hours and the difference show a dash in “All rows.”
The hours tables show checks for configured regions.

The AWS page shows the same tables, published by `aws_page.publish`.
The user renamed it from AWS prices to AWS on 2026-11-15, because it holds spend, prices and quotas.
The published file stays `aws_prices.html`, so older links still open it.
A launch alert above the Spend card shows only when AWS does not run the gates (user, 2026-11-30, List 928).
It shows a red edge for a launch refusal, `enabled.claude-aws=off` or an invalid switch value.
It does not show when launches work or when no launch is recorded.
The Spend card shows Today, Yesterday, and Month to date (Lists 1023 and 1241).
Each tile puts the UTC day or month at the upper right.
The day tiles show Used, Fixed, Booked rest of running machines, and Total inside the daily limit (picture 58b35fc5f5fd).
Used is Spot and On-Demand machine time. Fixed is the remaining cost and shows its Hana storage cost.
Booked is the reserved gate and Hana machine time for the rest of the UTC day.
The day total adds the displayed amounts inside and outside the daily limit, including booked machine time.
Yesterday uses the AWS bill so far when available and the ledger estimate when there is no bill.
Yesterday shows the highest daily limit from that day's `aws_target.conf` history (List 1042).
The month tile sums both amounts for all days of the UTC month and shows the total run count.
The month breakdown shows the amount outside the daily limit in the warning color and includes it in Total.
The monthly limit counts spend inside and outside the daily limit.
Alert 21 on the Alerts page says until what time the daily or monthly limit applies.
The run count includes each launch attempt once.
Today counts gate runs that started after 00:00:00 UTC today and finished by the page time.
It divides their machine cost by their count.
It includes runs inside and outside the daily limit.
For a past day, the page uses the machine cost from the bill so far, the settled bill or the estimate.
It divides that cost by the larger of the total run count and the count outside the daily limit.
Month to date adds the unrounded machine costs and divides by the sum of the corresponding run counts.
The page omits the cost per run when the divisor is zero.
The Today chart uses accrued charges inside the daily limit, and the month chart includes all accrued charges.
Both charts include Cost Explorer fees.
The month chart adds recorded fees to estimates and uses saved AWS bill totals as recorded.
The charts show the limit and extend a forecast line from the last saved spend point.
The Today forecast uses the fitted slope, with a minimum slope of zero.
A forecast at or above the limit says "over the limit".
The page shows each available tile's breakdown and note on load and refresh.
The page hides the separate Month forecast line when a Spend chart appears.
The buildlog report and the AWS page share `spend.read_spend` and `spend.month_spend`.
Read spend on the AWS page. The user removed `/aws_spend` on 2026-11-16.
The hourly buildlog run collects AWS readings and publishes the page.
`/tune`, main synchronization, publish setup and promotion start the AWS page reader when they change its configuration.
The reader uses saved data for the price, quota and spending tables.
The reader uses `aws_page.conf`, `aws_target.conf`, `build_steps.conf`, `cloud_gate.conf`, `console.conf` and `user_zone.conf`.
Changes to `aws_target.conf`, `build_steps.conf` and `cloud_gate.conf` also request a Builds report refresh on its next feed cycle.
After each push to main, `.claude/config/post_push.sh` publishes it again
when the push changes the page code and the pushing checkout is at the pushed commit, as the promotion step's ~/.claude is.
The Image storage card follows the Spend card (List 2478).
It shows each owned `hana` and `claude_commands` image in the configured Spot regions.
It shows the region code, region name, snapshot size in GiB, and image age in UTC days.
It marks a copy as Replaced when a removal record names the copy and AWS still lists it.
The page uses the scaler to read images with the deployment tag and their Standard snapshots.
It also reads legacy CPU gate images by their saved IDs.
The publisher keeps each successful regional read for 24 hours and reads again when the saved image IDs change.
The hourly buildlog and image deployment commands start the publisher.
Last read shows the time of the image read in the user's zone.
Read now starts the same image read and refreshes the table.
A failed read shows an error for that region. The next publish reads that region again.
Read now saves the alert changes for the next regular publication.
The regular publisher sends the grouped notices after it releases the page lock.
Day, Week, Month and Year show costs by UTC period.
The estimate divides the monthly snapshot price by the days in each month.
The estimate counts the image's creation day through the current day.
All periods use the same rounded daily balances. The Total sums the displayed costs.
CPU gate deployment records monthly prices from the AWS Price List in the cost ledger.
The table also uses saved prices for old Hana images.
A copy with no recorded cost shows `no price` in each cost column.
The Prices and quotas card follows the Image storage card.
Each successful regional Spot reading saves all requested instance types in `requested_types`.
A failed read preserves the prior regional reading and its requested types.
The card uses the regional snapshot's `requested_types` list to classify missing prices.
A requested type with no offer in a current regional snapshot shows `Not sold here`.
If the current regional snapshot has no request record for a type, the card says `price not read yet`.
The user approved the combined table on 2026-11-18.
1. The first row of the sticky filter area shows Geography, Regions, and Types.
   The second row shows Show, Rows, and Runs.
   Geography shows one chip per configured geography.
   Show starts with Spot price, Cost per gate, and Quota on.
   Each Show chip toggles its columns.
   Types selects Standard or GPU, with Standard on the first view.
   Rows has one chip, `only with offers`, on by default (user, 2026-11-30).
   It hides a region with no Spot price for any type of the selected types.
   A region with one or more Spot prices always shows. `offers=all` in the URL keeps the chip off.
2. The first two columns show the region and its quota in vCPUs.
   The region cell shows the code and the AWS console name, for example `eu-north-1 Europe (Stockholm)` (user, 2026-11-30).
   The quota is Standard quota or G and VT quota for the selected types.
   The quota has a blue-gray tint and stays visible when all Show chips are off.
   The next three columns show the requested vCPUs, request state, and request age.
   A region without an open request shows a dash in those columns.
   A request that AWS closed does not show (user, 2026-11-30).
   The line under the title counts the open G and VT requests, for example `G and VT quota (32 vCPUs): 9 open`.
   It counts every region, also a row that a chip hides. With no open request the line does not show.
   The user tracks a request amount on the page (user, 2026-11-30, List L927). Nothing goes to AWS.
   One pencil in the wanted header opens every wanted cell for edits; Save keeps all of them at once.
   A field takes whole numbers of 1 or more; an empty field removes the amount.
   The console saves the amounts in `quota-request-amounts.json` in the AWS state folder, then publishes the page.
   The file holds `{"version": 1, "amounts": {"standard": {region: vCPUs}, "gpu": {...}}}`.
   A saved amount wins in the cell. An open AWS request with another amount shows beside it, as `256 (AWS 300)`.
3. Each type header includes its vCPU count.
   When multiple values show, each type groups the Spot (USD/h), Gate (USD), or Fit (boxes) columns.
   Fit divides the region quota by the type's vCPU count and rounds down.
   GPU types omit Gate and show `GPU types have no gate runs.` when only Cost per gate is on.
   Gate estimates use the Spot price times the median box time, plus the refusal wait cost.
   A region with a cached Spot price shows `read failed` or `old` next to its name.
   A ban icon with the title `Not sold here` identifies a type that the region does not sell.
   Unavailable values show a dash with the reason where known.
4. The Runs chips show when Cost per gate is on.
   Gates, Targeted runs, and Both select the Gate estimates and the run tables.
   The choice also selects the refused and launched tables.
   The billed hours table does not depend on the run choice.
   The run tables omit Spot price and estimate because the Prices and quotas card shows them.
5. The Spot and Gate columns use separate color scales and marks.
   The scale uses green for the minimum and red for the maximum.
   A median between those limits uses the theme's middle color.
   A white box with a dark edge marks column extremes when the column has more than two values and the extremes differ.
   Gold marks the cheapest value of each measure, and black marks the most expensive value.
   These marks replace the scale and white box for those cells.
   Quota and Fit cells have no scale or marks.
6. One legend, the snapshot lines, and the quota case instructions follow the table.
   A page refresh keeps the horizontal scroll position.

The region filter shows all configured regions by default.
The publisher reads `cloud_gate.conf` once for each publication.
The filters and regional tables use `spot_candidate_regions` from that read.
The spend, quota and run calculations use the regions and machine settings from the same read.
The next publication reads the file again.
The Geography row uses the groups in that list. It currently shows `us` and `eu`.
A geography chip shows a mixed state when some of its regions are selected.
On refresh, the page removes quota amount drafts for regions that left the list.
Save keeps stored amounts for regions outside the list.
Save removes an amount when the user clears its visible field.
The publisher leaves historical costs and account totals in the cost records.
When the filters hide every price row, the table names the filters.
It names Runs only when the price table has run-cost columns.
**Show all items** restores all regions and the default Show, Types and Runs choices.
It focuses the first geography chip.
1. The Regions button shows the selection count and opens a popup with a chip for each region.
   Each chip toggles its region.
   Use Escape or click outside to close the popup.
   The popup also closes when focus leaves the button and popup.
   In a short window, scroll the chips to reach more regions.
   The footer shows the selection count.
   **All** selects every region. **None** clears the selection.
   `aws_page.region_filter_key` sorts the chips by group in the order `us`, `eu`, `ap`, `ca`, and `sa`.
   It sorts each group from A to Z and puts other groups last.
   With no region chosen, the empty price table names Regions when the snapshot has price rows.
   Other tables with rows can still say `No region chosen.`
   A reload with no region saved shows every region.
2. Every section follows it: tables with a region column drop the other columns, and tables with a region row drop the other rows.
3. The colors, the box and the table marks use only the chosen regions. `Table.values` holds the number of each cell.
   One region has no column scale or column box.
4. The cheapest line names the cheapest estimate in the chosen regions (`RunCosts.estimates`, cheapest first).
5. A snapshot line for one region shows only when that region is chosen.
6. The page keeps the region choice in browser storage. The URL keeps Show, Types, and Runs as `?show=spot,cost,quota&types=standard&runs=gate`.

### Billed hours check

The user asked for this check on 2026-11-14 through builds.
It compares the billed Spot hours with the recorded box hours for each type, region and UTC day.
1. Billed hours: the `UsageQuantity` of `<CODE>-SpotUsage:<type>` in the bill read for that day.
   A day with a bill read and no usage row for the type bills 0 hours.
2. Box hours count each closed gate from booking (`reservation.at`) to the billing end (`reservation.state.at`).
   The ledger uses the earliest of the result time, the billing stop time and the confirmed end.
   The first observation of `stopping`, `stopped`, `shutting-down` or `terminated` sets the billing stop time.
   An earlier time in `StateTransitionReason` takes precedence if it falls on or after booking.
   A shutdown reply keeps the machine place in use until AWS confirms the end.
   The check also limits the interval to `reservation.termination_observed_at` when available.
   The check splits the interval at UTC midnight. It excludes open and absent gates.
   If the ledger records termination, the gate needs a running record or a guest boot to count.
   The first hour is free if AWS interrupts the Spot box during that hour and the termination record names that interruption.
   The hour starts at the first running record or, without that record, at guest boot.
   The check uses the first interruption time or, without that time, the observed termination time.
   An interruption at or after 3,600 seconds gives no exemption.
   A gate without a region ran in the home region.
   The builder box also counts, as the `aws_target.conf` `instance_type` in the home region.
   Its time runs from each `running` observation in the cost ledger to the next other state.
   A `running` observation with no later state counts to the window end.
   Reason: on 2026-11-08 the builder box ran 8.8 h, and the check reported its Spot hours as a gate gap.
3. The gap ratio is `|billed hours - box hours| / box hours`. The limit is `billed_hours_gap_max_ratio` from `aws_target.conf`.
   With no box hours, any billed hours are over the limit.

`run_cost.day_hours_checks` gives one `HoursCheck` per type, region and day in the window.
Days run from the window start day up to, but not including, the end day, like the bill split.
`run_cost.hours_checks` sums the days with a bill read for each type and region, for the billed hours table on the AWS page.
`HoursCheck` records `billed_hours`, `box_hours`, `hours_gap_ratio`, and `hours_gap_over`.
Without a bill read, the recorded hours count every day in the window.
`aws_target.hourly` checks the last `run_cost_days` days after its price read.
`buildlog hourly` and `aws_target.py snapshot` both call it.
The notices and the table use the same list of gate types.
For each type, region, and UTC day above the limit, the check sends a message to the `aws-cost-changes` duty holder.
The message gives the billed hours, ledger hours, gap, and limit.
It asks the holder to file an investigation and add it to the list.
The check saves the key `aws-hours-gap:<type>:<region>:<day>` in `hours-gap-notices.json` after `SENT`, `SKIPPED`, or `QUEUED`.
After a failure or timeout, the next hourly run tries again.
The check uses the sender's full time budget for the subprocess.
The check uses only its claim file to suppress duplicate messages.
The check keeps the two claims from the old phone route, which bob tracks in investigation I7.
The check removes claims for days before the window.
Live, 2026-11-14: the days since 2026-11-12 are within 4.5 %.
Before that day, the box hours were 7 to 13 % above the bill.

`python3 scripts/aws_target/aws_target.py open-gates` reads only the local cost ledger.
It prints the ledger path, file write time, age, counts by state, and pending compute request count.
It lists each open attempt, state, reservation time, expiry, instance type, region, and mode.
It never prints an instance id.
`ledger.gate_is_open` defines open entries as `GateLaunchPending` or `GateRunning`.
The spending report uses the same function for open reservations.
Expired reservations remain open until AWS confirms their closure.
The command calls `CostLedger.read_snapshot()` and `pending_compute_requests()` without locks, writes, or AWS calls.
It returns 1 when a gate reservation is open and 0 when none is open.
Missing or unreadable evidence returns 2.

A new gate ranks only variants from its deployment.
`cloud_gate.conf` lists the instance types, kinds and vCPUs in `machines` and `test_machines`.
An `off` fourth word disables the type for new launches and keeps its kind and vCPUs available for old ledger records.
A gate can use an enabled type of the kind in `needs.claude-aws.claude_commands`.
The gate reads that kind and `cap.claude-aws.claude_commands` from `build_targets.conf`.
When that cap exceeds `spot_max_usd_per_hour`, the gate sends the higher cap as `MaxPrice`. AWS uses the request value for that launch.
The reader uses the tested checkout's value if the live file lacks one of those keys.
This also applies to `machines`, `test_machines`, and `cap.trial` in `cloud_gate.conf`.
With `CONF_DIR` set, a missing key in the fixture file causes a refusal.
An invalid live value causes a refusal.
The AWS gate ranks eligible types and regions from the deployment.
`deploy.py up` records the CPU and GPU grants in `gate-deployment.json`.
The stack allows each saved type.
A gate skips a configured type that this list does not name, and prints `Run deploy.py up`.
When the list names no configured type, the gate refuses before launch.
A manifest without the list keeps every configured type.
An `UnauthorizedOperation` refusal skips that type for the rest of the launch while another type remains.
`launch.json` saves the skipped types in `unauthorized_types`.
For a new unpinned CPU gate, the assigned worker reserves costs before it uploads the inputs.
For gates without a source pack, the compact ledger checks the booking while the worker reads Spot prices and exports credentials.
With either ledger, the assigned worker checks the booking before it uploads the inputs in parallel.
It checks the booking again after the uploads because the spending cap or bill can change during transfer.
If the worker ranks offers before upload, it saves `uploads_pending` in `launch.json` so a restart can complete the uploads before launch.
Trials and retries keep the serial order.
Before its first ranking, it reads live Spot prices in parallel from each deployed region.
Each region receives one Linux/UNIX request for the types of the run's deployed variants.
`spot_price_live_read_timeout_s=3` bounds the whole parallel read in seconds.
The reader selects the latest price for each deployed zone and type.
Live rows replace matching hourly rows for this ranking only.
Failed or slow regions retain their hourly rows.
The live read never writes `spot-prices.json`.
`launch.json` saves `spot_price_reads`, with `region`, `seconds`, and `used` for each regional call.
Launch and refusal rows copy this evidence into `cloud-gate-launches.jsonl`.
Every fallback row includes `spot_price_reads` and `dropped_offers`.
An empty list means the worker supplied no evidence for that field.
Each dropped offer has one entry with its region, type, zone, and reason.
The reason can come from the offer ranking, the launch deadline, or an EC2 refusal.
A ranking entry records an active zone refusal cooldown when it applies.
The worker saves offer refusals with the next offer index in `launch.json`.
On restart, the worker skips saved offer records that lack a valid reason.
The worker ignores invalid Spot price evidence when it resumes a box.
A fallback records the offer in `launch_unknown` if an inconclusive EC2 reply prevents a retry before the deadline.
Every launch, refusal, fallback, and finish row in this file includes `gate_job`.
It uses the queue's tagged `StepJob` record with `step`, `unit`, `branch`, and `modules`.
For AWS tests, `unit` contains the name of the unit that starts the run.
If the run has no unit, the gate uses the caller's name from the staff list.
For example, a merge test can have the name of the showrunner that starts it.
If the caller has no unit and no entry in the staff list, the gate leaves `unit` empty.
CPU trials, including Cargo trials, save the name in `cpu-gate-trial-launches.jsonl`. GPU trials and other Cargo runs save it in `cloud-gate-launches.jsonl`.
The daily cost report reads both files and groups charges by this name.
The gate leaves unknown branches empty.
When the job is unknown, the field contains `{"kind":"GateJobNotRecorded"}`.
Readers accept rows with missing or unreadable `gate_job` values.
The controller saves the job with the attempt ID in `current.json`.
The request and every launch history row for the attempt use that saved job.
An attempt uses `GateJobNotRecorded` if its saved job is missing or unreadable.
A resumed launch checks live offers before it sends a new request.
An uncertain earlier send uses the saved token to find the instance.
Placement skips a type and region when the median box time, including boot, exceeds `max_gate_minutes=20`.
For the gate mode, the median uses `test-all` and `test-nightly` only. The affected mode uses `test-affected`.
Rows without a recorded step supply no placement time evidence.
The user, 2026-11-14: a slow type costs more gate time than its lower price saves.
The median uses the type's runs in that region, or its runs in all regions when the region has none.
Placement can try a type without run history.
The live offer policy ranks eligible offers by price within the cap.
A box that expires without a final result writes an `expired` launch history row.
Placement skips a type and region if the latest outcome for the sampled step is an expiry.
A later finish restores eligibility when the median box time meets the limit.
Pricing and reports use measured box times from launch to finish or expiry.
The run window includes a finish or expiry even when its launch is before the window.
The Spend card lists finished runs by size for the last `run_cost_days` days.
The table shows Test all, Test affected, Test named, and Total. Test all includes nightly runs.
Each group shows its count, median box time, and the cost of that time at the cheapest deployed Spot price.
The cell tooltips show the totals for the window. The Test all indicator turns green at `min_runs_per_instance_type`.
The Machine sizes table marks the first choice for the next gate with **gate now**.
The publisher applies the gate placement rules to saved Spot prices.
The gate uses fresh Spot prices when it launches.
The mark is absent when the gate is disabled or the saved prices give no eligible offer.
Runs without a recorded step supply no table data.
Gate price estimates, the break-even report, and placement use the same full-run box times.
Only `test-all` and `test-nightly` supply those times. The Both scope adds the targeted run times.
Named runs and runs without a recorded step supply no full-run box time.
The gate run table uses those same times for its median and count.
The billed run list keeps only finished runs.
The worker excludes regions with a recent quota refusal or insufficient quota room.
The quota check adds the new box to known live gate vCPUs.
A type of kind GPU uses the G and VT quota. A type of kind CPU uses the Standard quota.
The check uses quotas from the hourly snapshot within `price_max_age_seconds`.
The worker logs why it skips each type and region during ranking.
If the run time rules remove every variant, the gate refuses before launch.
The median check uses past box times.
The worker checks request expiry before and after each test history read.
It checks expiry before it reads startup history.
The worker reads only the time and attempt from the launch index for this calculation.
It keeps the newest launch in the window for each attempt.
If an append interrupts the read after the journal bytes match, startup timing keeps the last validated snapshot.
Startup timing skips damaged rows. Spending checks still require valid rows.
Before each launch send, it reserves test time, measured startup time, the AWS call timeout, and `result_margin_s`.
The worker reads startup times, module times and run durations from the current build log index (`_gate_history`).
During the rebuild after a schema change, it reads the newest older complete index with the same gate tables.
With no such index, it has no known times.
For each module, admission uses its slowest recent pass at the candidate vCPU count.
The worker divides the sum of module times by the vCPU count to estimate the parallel work.
The worker identifies full runs by the queue step (`test-all` or `test-nightly`).
If the request has no job record, the worker uses `gate` mode to identify a full run.
For a full run with all module times, the worker uses the median duration of recent complete AWS runs when available.
Those runs must include tests and match both the vCPU count and the job limit from `whole_machine_jobs_per_cpu`.
The worker excludes runs that reuse results from earlier boxes.
For `test-affected`, the worker scales that median by the selected share of module time.
The worker sums the slowest recent passes for the selected modules.
It divides that sum by the total for all distinct modules in those runs and the request.
This includes new selected modules in both totals.
The worker keeps the sum per vCPU if the histories share no modules or lack times.
The worker uses the larger of the parallel estimate and the longest module time.
The worker increases this estimate by `estimate_headroom_percent` for the first placement attempt.
The default is 25%.
Set the value to 0 to keep the previous estimate.
Admission keeps each known module time when other modules have no measured pass.
It estimates each missing time from its share of the previous admission estimate, when available.
The previous estimate uses the history stop limit divided by `gate_time_limit_factor`.
The worker omits startup time when startup history is missing.
It skips the reserve check when neither estimate is available.
A variant that passes the median check can still need more time than the request has left.
The worker skips that variant and checks the next one.
The worker keeps the whole gate on one box.
If the first pass starts no box, the worker tries offers that exceeded the time budget at factor 1.0.
A capacity refusal excludes that offer from the second pass.
The queue can retry if AWS lacks capacity for a fitting offer.
A permission refusal alone cannot cause a retry.
If no offer fits at factor 1.0, the worker refuses the request before launch.
The reason gives the shortest estimate with its reserve, the box lifetime and the remaining time.
The queue ends the request and shows the reason.
A resumed controller returns the saved refusal without submitting the request again.
If the request expires during placement, the worker returns `The gate request expired before launch`.
A gate that reaches its time limit fails with the results from that box.
The caller starts no extra box for unfinished modules.
If an earlier send is uncertain, it keeps the booking for reconciliation.
The worker chooses the cheapest live Spot offer that fits the lane cap and has quota room.
List order breaks an exact price tie.
The worker refuses to launch when it has no live offer within the cap.
The AWS page shows the expected USD per run for each variant; the rank does not use it.
That cost includes the hourly Spot price times the expected box hours and the remote region transfer charge.
It also includes regional extra seconds times `gate_wait_usd_per_minute`, divided by 60.
`region_extra_gate_seconds={}` holds a JSON map from region names to measured extra seconds.
Missing regions contribute zero extra seconds.
`unmeasured_region_extra_seconds` holds a JSON map from region names to seconds.
A region without its own runs borrows box time from the other regions and adds its seconds from this map.
The seeds come from the 2026-11-14 runs: Europe 15 s, Canada 10 s, South America and Asia Pacific 30 s.
After the first run in a region, its own median box time replaces the borrowed time and the extra.
`gate_wait_usd_per_minute=0` disables the wait cost until the delay trial and builds review set it.
It also includes the expected refusals: refused requests per launch for the type and region, times the median wait of one refusal, times `gate_wait_usd_per_minute`.
Refusals count the zone and quota codes below over the last `run_cost_days` days; `UnauthorizedOperation` does not count.
Expected box time is the median measured box time for the type, region, and selected runs over the last `run_cost_days` days.
A region without its own runs uses the type's runs in all regions.
A type without runs uses the runs of the types with its vCPU count, so m7a.8xlarge uses the c7a.8xlarge runs.
The user, 2026-11-16: "it should be entirley based on who has the lowest price per run".
Without runs of that vCPU count, it uses all runs of the mode.
Without any runs, it uses `lifetime_minutes` for the fewest vCPUs among the configured CPU machines.
A type with more vCPUs gets that time divided by its share, so twice the vCPUs gives half the time.
The AWS page shows the same expected cost and refusals per launch, without the remote transfer and regional delay.
Its expected cost includes the unmeasured seconds.
`remote_region_transfer_usd=0.00015` applies when the region differs from the home region.
Local measurements cover 692 gates with a source bundle, request, and result.
Their median sizes are 10,157, 32,926, and 7,051,583 bytes, respectively.
The median combined size is 7,107,672 bytes.
At $0.02 per decimal GB, this costs $0.00014215344; the configured value rounds upward.
`region_transfer_usd` holds a JSON map from far regions to their transfer USD per gate.
Each value is about 10 MB per gate, the 2026-11-14 bill, at that region's inter-region transfer price.
A region outside the map uses `remote_region_transfer_usd`.
Equal costs keep configured order.
Missing or stale prices follow fresh prices.

The launch worker ranks fresh offers by price and skips offers that this launch already tried.
`InsufficientInstanceCapacity`, `InsufficientSpotCapacity`, and `SpotMaxPriceTooLow` affect one region, type, and zone.
`capacity_pause.initial_seconds=30` sets the first pause for that region, type, and zone.
Each refusal since the last launch doubles the pause, up to `capacity_pause.maximum_seconds=1800`.
A successful launch in the same pair clears the pause and resets the streak.
Paused offers keep their price order at the end of the list.
An offer returns to its usual price order when its pause ends.
The ranking history keeps the last launch and at most 18 refusals per pair in memory.
Eighteen refusals reach the highest possible pause, even when the first pause is one second.
When the journal grows, the ranking history updates the streaks from the new rows.
The ranking history ignores repeated launch records for an attempt.
The worker uses the EC2 launch time when available.
Successful and refused launch rows save `cheapest_zone` from the live offers within the price cap.
Both rows keep `dropped_offers` with each skipped offer and its reason after the worker removes the gate folder.
The journal saves the selected zone in `availability_zone`.
`skipped_capacity_pauses` lists the pairs that ranked ahead by price and were skipped due to a pause.
Each entry includes `pause_seconds` and `pause_ends_at` as Unix seconds for the end time.

The worker records one Spot interruption per attempt when EC2 reports a Spot stop code.
During polling, the worker uses the first Spot stop code that EC2 reports.
Resumed batch cleanup also uses the Spot stop code in the saved booking.
The worker logs a write failure and continues to check the result file.
A notice in the box log can start a retry before EC2 reports the stop.
New launches skip all machine types in that zone during the Spot pause.
Each retry checks whether the unused variants in the saved list have an active Spot pause.
Placement reports AWS unavailable while every deployed variant with current Spot quota room has an active pause.
The Spot pause starts at the recorded interruption time and lasts for `capacity_pause.maximum_seconds`.
Placement reads this evidence from `cloud-gate-launches.jsonl`.
`MaxSpotInstanceCountExceeded` and `VcpuLimitExceeded` affect all variants in one region and Spot quota class.
The launch walk skips the remaining variants in that pool after a quota refusal.
A resumed walk uses the launch history index because workers can append older rows late.
It rebuilds its skipped pools from quota refusals for the same attempt.
A zone refusal advances to the next variant.
The ledger keeps the latest refusal time for each pool when writes arrive out of order.
The ledger clears the refusal early only when a valid launch reply confirms a request sent in a later second.
The request must use the same pool. The ledger stores refusal times in whole seconds.
The quota pause still applies after token recovery, a retry after an uncertain send, or box termination.
The worker logs launch evidence before it reads the instance ID.
Launch ranking and cap pricing read and publish the index of `cloud-gate-launches.jsonl`.
They read the latest committed version of `cloud-gate-launches.index.sqlite` through SQLite WAL without taking the update lock.
The updater skips a write if `cloud-gate-launches.index.lock` is busy.
Reports and the AWS page read the checkpointed database when it is present and valid.
They read newer rows from the journal and scan the journal if they cannot use the checkpoint.
The AWS publisher checks the source record and the last indexed row.
It queries launch counts and run evidence by time, and pricing facts by attempt ID.
Spend days, gate timing and the launch alert use one journal snapshot for the publication.
The `report_outcomes` table in the launch index stores the fields for gate timing and the saved source mark.
The price estimates, next gate size and machine size summary use these fields.
The publisher checks the saved mark and resumes at the saved byte offset when the journal grows.
A replacement, truncation, tail digest mismatch or missing mark causes a full read and an index rebuild.
The publisher uses one SQLite read transaction for its launch queries.
Spend days, measurement and billed hours share the saved account and overlapping bookings during a publication.
The Spend card uses the ledger record and journal rows it reads, even when runs save new costs.
If bills or Spot prices change, the page retries once. If they change again after calculation, the page shows the amounts without saving days.
Settled bills supply the charges for counted gates that have no reserve or reconciliation adjustment to calculate.
The launch alert reads request and fallback rows from the newest good launch on.
It looks up earlier requests for the fallback attempts. Without a good launch, all recorded requests can affect the alert.
The regular publish, Read now, and quota Save use these reads.
The AWS page can update the existing launch index.
The cost report of the Builds page can create or update the index.
Other reports read it without writing to the state directory.
The `report_rows` table in the index stores the fields of each journal row that the cost report uses.
The cost report reads only missing or damaged rows from the journal and saves them in this table.
It skips the save if the index lock is busy or the journal changed during the read.
It reads the full journal if the index cannot supply the rows.
The index selects recent rows by time and matches outcomes to launches by attempt ID.
The index keeps one database row for each journal row, with its time, attempt, first launch and capacity fields.
A read selects only the rows of its time window or its attempts through SQL.
A run keeps no row in memory for each past start. It keeps only the journal rows after the indexed end.
After the launch, the run drops its ledger and journal reads and returns free memory to the system.
The server that starts the runs imports no gate runner and no staff code. An alert imports the staff code when it needs it.
Its close reads only the ended boxes that affect spending, not the full history.
An index with the old layout fails the read, and the next ranking read rebuilds it from the journal.
The index stores the file identity, end offset, and the offset and SHA-256 digest of the last complete indexed row.
When the same file grows, the reader verifies that row before it decodes the new rows.
The reader reads the source journal after a replacement, truncation, failed match, or index damage.
Cap pricing defers index updates while it holds `cost-ledger.lock`.
The same call tries the update after it releases the ledger lock.
The updater publishes a rebuilt index by switching the link to the new database.
The launch row records the time for the ranking history read as `read_launch_history` in `local_steps`.
`launch.json` saves the ranked region, type, subnet, and zone list before the first launch step.
Resumed launches keep that list and their offset-based ClientToken values.
Older files with only `variant` retain configured order.
Refusal handling, regional cost bookings, and the $35 daily and $400 monthly limits remain unchanged.

Run `deploy.py cloudtrail-export --dry-run` first in a terminal.
The dry run checks the encrypted administrator file and the terminal.
It prints the regions, the 90-day window, the output path, and the AWS commands without credentials.
Run `deploy.py cloudtrail-export` to read the event history with one passphrase prompt.
The command reads the ordered union of `cloud_gate.conf` regions and the `aws_target.conf` region.
It saves sorted counts by region, username, event source, and event name in `cloudtrail/summary.tsv` under the AWS target state directory.
A failed regional read preserves the previous summary.

The prices command prints regional Spot prices without resource identities.
It reads gate regions, then `spot_candidate_regions`, without duplicates.
It preserves the configured order within each list.
`spot_candidate_regions` supplies the candidate regions for Spot work and price reads.
The price table reads all declared CPU and GPU types.
The table header follows the administrator passphrase prompt.
Whole quota values have no decimal suffix.
`deploy.py prices` shows the Standard Spot vCPU quota (`L-34B43A08`) for every region in its combined list.
`deploy.py prices` also shows the G and VT Spot vCPU quota (`L-3819A6DF`) for each region in its list.
The reads use the encrypted administrator key through the admin executor.
A region whose quota is below the largest configured type prints a request for a quota increase.
The vCPU count comes from the type size: `large` is 2, `xlarge` is 4, and `<N>xlarge` is 4 × N.
A type with another size has no known count, and the check skips it.
A failed read prints the quota as unknown with the redacted reason, and the command continues.
The administrator IAM policy is outside the repository and needs `servicequotas:GetServiceQuota`.
`deploy.py quota-request` requests Standard Spot quota (`L-34B43A08`) in each gate region from `regions`.
Credential refusals print their message once and stop the command with a nonzero exit status.
AWS failures still print the AWS error code and allow the next region's request.
It uses `spot_quota_request_vcpus` from `cloud_gate.conf`.
The configured request is 136 Standard Spot vCPUs per gate region.
`lanes.claude-aws.claude_commands=8` in `build_targets.conf` limits concurrent cloud gates.
`trial_module_limit=9` in `cloud_gate.conf` limits the module count for one paired trial.
The same command requests G and VT Spot quota (`L-3819A6DF`) in each gate region from `regions`.
A region in `spot_candidate_regions` only has no gate stack and gets no quota request.
The GPU quota request uses `gpu_spot_quota_request_vcpus=32` for one GPU box up to 8xlarge.
These settings are in `cloud_gate.conf`.
Both quota codes use one helper for regional requests.
The command uses the encrypted administrator key through the admin executor.
It skips regions with sufficient quota and prints existing open requests instead of creating duplicates.
It prints the region, desired value, and request status without request, case, or account identifiers.
A failed call prints only the AWS error code or Python error class and does not stop other regions.
Any regional failure makes the command exit with status 1.
The external administrator IAM policy also needs `servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota` and `servicequotas:RequestServiceQuotaIncrease`.
Both quota codes use these same three IAM actions.
`deploy.py quota-status` reads both quotas and their request history with the read-only plan identity.
If the key is missing, the command names the plan identity setup command.
If the key is locked, the command tells you to run `github-warmup` in a terminal on natedev.
If AWS rejects the plan key during any call, the command stops and names `deploy.py plan-identity --check`.
It shares the quota codes and region lists with `quota-request`.
Each region starts one terminal block with its name as the heading.
Each quota shows its applied vCPUs and the vCPUs needed from `cloud_gate.conf`.
The newest request shows its status, requested vCPUs, and age.
The command uses creation time to select the newest request and calculate its age.
If a request has no creation time, the command uses its last update time.
A request that has neither date shows `age unknown`.
The report keeps unknown status text and counts the request as open.
A quota with no requests prints `No requests.`
The final summary lists regions whose applied GPU quota fits the trial and requests that remain open.
The summary uses the vCPU counts for the GPU types in `test_machines`.
It does not use the requested quota as proof of an applied quota.
When every applied quota is too small, the summary says `no region has enough applied quota`.
An unread applied GPU quota adds `unknown for <regions>` after the regions that fit.
An unread request history makes the summary say `open requests: unknown` and name the unavailable region and quota.
The report omits account IDs, case IDs, request IDs, and ARNs.
Other regional failures print the AWS error code or Python error class and permit the remaining quota reads.
Any regional failure makes the command exit with status 1.
The command uses only `GetServiceQuota` and `ListRequestedServiceQuotaChangeHistoryByQuota`, including every history page.
It makes no quota request, paid API call, or local state write.
The plan identity policy grants both read actions in `ReadSetupInputs`.
`down` searches configured regions and regions in the saved manifest and stack records.
It terminates boxes before it deletes their regional stacks.
Image removal requires `--image-removal-list FILE`.
Put one approved EC2 image name on each line.
The command prints the image name, region, and reason for each image it keeps.
It saves the records for kept images and records the snapshots before it deregisters an image.
Run `down` again with the list to remove a kept gate image after the stacks are gone.
`remove-images` switches the home gates to the official image if the list names the current home image.
It removes the named home gate and former builder images and their snapshots.
It keeps regional stacks and reports each CPU image it keeps outside the home region.

### Deploy the CPU gate image

Build the disposable image from this checkout on the deployment host.
The build uses the Nixpkgs revision of the running system on the deployment host.
It reads `nixpkgsRevision` from `/run/current-system/sw/bin/nixos-version --json`.
The image uses the gate tool shell’s package outputs except for Python.
It builds Python with `--enable-optimizations`.
The image adds the CPU gate profile and fonts to the headless NixOS Amazon image.

```sh
revision=$(scripts/lib/py -c 'from scripts.aws_target.aws_trial import host_nixpkgs_revision; print(host_nixpkgs_revision())')
packages=$(scripts/lib/py -c 'import json; from scripts.aws_target import cloud_gate; print(json.dumps(cloud_gate.settings().words("packages")))')
nix --extra-experimental-features 'nix-command flakes' build --impure --file scripts/aws_target/gate-image.nix \
  --argstr revision "$revision" --argstr packagesJson "$packages" image --out-link result-cpu-gate
scripts/lib/py scripts/aws_target/deploy.py gate-image --image result-cpu-gate --approve-resources
scripts/lib/py scripts/aws_target/deploy.py up --workload gates --approve-resources
```

`gate-image` registers one AMI in Ohio and saves its identity in `cpu-gate-image.json`.
It converts the disk to `image.raw` in a `cpu-gate-image` tool folder under `<build root>/claude/.aws`.
The folder lease removes the work folder when the upload scope ends.
Deployment records stay in `~/.local/state/aws-build/deployment`. Old image work folders stay where they are.
It records the Ohio snapshot cost in the fixed inventory at registration.
Approved `up` reads the source snapshot's full stored bytes and the current Standard snapshot rate for each configured region.
It prints the monthly cost of one full copy in each region before it requests a copy.
It stops if a copy costs more than USD 0.50 per month or the required size or price is unavailable.
It checks the account spending guard before each copy request.
It records each regional snapshot cost when AWS confirms the copy request.
This estimate covers Standard snapshot storage.
The source snapshot size comes from `FullSnapshotSizeInBytes`.
The AWS Price List provides each regional rate.

Approved `up` uses the registered image in each configured region when the revision and packages match the live settings.
It finds each regional copy by name and requests a copy only if necessary.
The scaler policy permits both images until the regional stacks are ready and the launch record names the replacement.
Then the command limits image permissions to the current images.
Without a removal list, `up` names the image in use and each other CPU image that stays in each region.
The old image and its snapshots stay in AWS.
The image record stays in `regional-images.json`. The fixed inventory includes both snapshot costs.

To use the previous image again, specify its build folder in the first command.
The revision and packages must still match.
`gate-image` finds the image by name in Ohio without an upload. Then `up` uses the existing regional copies.

```sh
scripts/lib/py scripts/aws_target/deploy.py gate-image --image old-build-folder --approve-resources
scripts/lib/py scripts/aws_target/deploy.py up --workload gates --approve-resources
```

To remove old images later, put one old EC2 image name per line in `remove.txt`.
The next command removes only the listed old CPU images and their unshared snapshots in regions with replacements.
It prints a `kept:` line for each image that stays. An empty file permits no removals.

```sh
scripts/lib/py scripts/aws_target/deploy.py up --workload gates --approve-resources --image-removal-list remove.txt
```

Run the same approved `up` command again if a copy or deletion stops before completion.
Running instances retain their own root volumes during this cleanup.
If the registration is missing or the revision or packages differ, `up` checks the launch record and the saved image records.
It also checks pending copy requests that have a saved copy token.
It refuses before it changes AWS resources if the removal list omits a saved CPU image.
Run the image step or include the old image name in the removal list.

Both image steps print the image status of each configured region and the total available.
`gate-image` counts the Ohio registration and deployed copies only when EC2 reports them as available for the live packages.
If EC2 cannot read a region's image, `gate-image` reports the region as unknown.
It prints the total and returns the first error.
`up` exits with status 1 when any configured region does not use the registered CPU image for the live revision and packages.
After the image summary and any page notice, `up --workload gates` prints `Deploy passed.` or the first failure and exit code.
The command `up --approve-resources` also runs the gate deployment.
The first failure determines the verdict. Later errors appear on stderr.
If AWS cannot delete an empty change set, the command prints a warning. The empty change set has no effect.
An interrupt returns 130. An option refusal after parsing returns 2. Other deployment failures return 1.
The plan command prints its own result.
The launch templates keep the official image for paired trials, GPU trials, and CPU gates without a recorded copy.
If the package list changes, CPU gates fetch the configured tools until the new image is deployed.
The CPU image supplies local tool paths at boot.
Both CPU boot paths run the same bubblewrap probe and tool version checks.

### Retire gate regions

`deploy.py retire-gate-regions` lists the saved regional stacks outside the configured gate regions.
With `--approve-destroy`, it gets the exclusive account stack lock before it prompts for the administrator passphrase.
It checks the account, saved StackIds, regional gate resources, instances, and pending Spot requests before any deletion.
It refuses if the gate manifest still lists a region to retire.
It deletes by StackId and checks CloudFormation for `DELETE_COMPLETE`.
It prints storage counts before and after deletion and removes verified entries from both regional stack records.

### Remove the old Hana snapshots

`deploy.py remove-hana-snapshots` uses the admin passphrase to list the two old Hana snapshots in Ohio.
It shows each snapshot's size, start time, and image references.
Listing and approved deletion bypass the account stack lock and can run during gate launches.
If either snapshot has an image reference, the command refuses both deletions.

## GPU size trial

`gpu_size_trial.py` provides local preparation, a transient scaler service, cleanup, and local comparison.
The session prepares and compares the trial without AWS calls:

```sh
python3 -m scripts.aws_target.gpu_size_trial prepare --commit SHA
python3 -m scripts.aws_target.gpu_size_trial compare --trial-folder DIR
```

The user installs the policy and starts the service:

```sh
python3 scripts/aws_target/deploy.py up --workload gates --approve-resources
python3 scripts/aws_target/deploy.py gpu-size-trial run --trial-folder DIR --approve-resources
```

Preparation uses build admission and natedev holds.
It builds one archive and one NixOS GPU system closure.
The Rust tools and nextest come from Nix store paths.
The Hana toolchain output takes precedence when it exists.
Otherwise, the pinned host nixpkgs supplies Rust through its locked overlay.
A Hana `rust-toolchain.toml` selects the Rust version when that file exists.
Preparation uses a private Cargo cache.
It never copies the user's Rust or Cargo directories.
It checks toolchain wrappers for home paths and tests Cargo with an empty `HOME`.
Preparation builds all features and discovers shared libraries in the Cargo target directory.
A nextest archive profile inherits `ci` and includes each shared library through `archive.include`.
The archive retains the workspace's existing archive includes.
Nextest lists the extracted tests before preparation builds the NixOS closure.
An archive validation error includes nextest's diagnostic, which names a missing shared library.
Each measurement run creates its extraction directory before passing it to nextest through `--extract-to`.
Nextest 0.9.143 returns setup exit 96 when that directory does not exist.
A failed preparation copies up to 200 final lines of each failed `nextest.log` into `prepare.log`.
The reader seeks backward in 64 KiB chunks and reads at most 1 MiB per log.
It retains diagnostics when a run has no valid status record.
It then keeps only `prepare.log` and removes the other files and GC root links.
Host trial folders must be canonical direct children of `~/.local/state/gpu-size-trial`.
The commands refuse nested paths, outside paths, and paths through directory links before deletion.
A new preparation lists earlier trial folders for manual removal.
It refuses to create another folder while a live run holds an earlier folder.
Preparation, its worker, the service launcher, and the online worker hold folder locks.
The locks and cleanup receipts stay in `.locks` under the trial root.
New trials store inputs in `<build root>/claude/.aws/trial-<id>`.
The target folder stays available after preparation ends.
On SIGTERM, SIGINT or SIGHUP, a direct Hana runner tries to create `stop-requested` in the trial folder.
During preparation, the runner requests input removal before it waits for the preparation program to end.
After submission, the runner requests a stop of its service by name even if the write fails.
If systemd cannot find the service, the runner requests normal service cleanup for a trial with `online.json`.
For a trial without `online.json`, it requests input removal under the trial lock.
If the removal service cannot start, the runner releases its leases before it tries local removal.
A worker that finds a stop request before the trial starts reports an error.
An online worker can recover a saved result. It checks for a stop request before each new launch.
SIGKILL can interrupt the runner before it finishes these steps.

Service cleanup first waits for AWS to confirm that no machine remains open.
It removes the build folder of an assigned Hana run, including any partial upload.
For a direct Hana run, it removes the folder after a terminal result or a recorded stop request.
A direct run without either record keeps its inputs for a retry.
A manual service stop alone does not record a request.
Manifest schema 3 uses the trial ID to find the inputs.
Manifest schema 2 reads the inputs from the state folder.

A successful preparation keeps `hana-tests.tar.zst`, `closure.export`, `source.tar`, and `cargo-home/` in the target folder.
A new trial uses its target folder for `payload.tar` and transfer work.
The trial folder keeps `runtime.env`, `gpu-trial.nix`, `gpu_trial_wrapper.py`, and `prepare.log`.
It also keeps `closure.json`, `request.json`, `manifest.json`, `inventory.json`, and the reports under `machines/`.

After the archive and closure exist, preparation replaces the build tree with the source tar's clean contents.
It removes that source copy and the temporary Nix profile links after baseline measurement.
Each measurement removes its extraction directory, source copy, and Cargo target directory when the run ends, including failures.
Preparation saves the baseline reports, samples, and logs in the trial folder when measurement returns or fails.
The measured inputs imply an estimated peak near 32 GiB during preparation and about 12 GiB after preparation.
Local measurement needs about 19 GiB because only one extracted archive remains at a time.
These estimates cover host trial files. Nix store use is separate.

The service reads the applied G and VT Spot quota in each deployed candidate region.
A failed quota read excludes that region from the comparison.
The service refuses a type with no configured vCPU count.
For each type, the service uses the cheapest live Spot offer within `cap.trial` in a region with enough quota.
If no region fits, the refusal reports the required vCPUs and each region's applied value.
The quota request size remains separate from this selection rule.
It checks regional offerings and current Spot prices.
It uses the regional gate template and its NixOS image.
A separate policy statement permits the configured GPU types with the existing tags and a `GpuSizeTrial` tag.
The CPU gate statement remains unchanged.

After deployment, `deploy.py up --workload gates --approve-resources` checks GPU access with the trial scaler profile.
Run `deploy.py up --workload gates --approve-resources` once to install the grant for regional Hana input buckets.
This grant permits creation and setup of the deployment's EU and US input buckets.
The grant lists bucket names from `spot_candidate_regions` and binds creation to each bucket's region.
It permits object operations only under the root `requests/gpu-size-trial/` prefix in each listed bucket.
The command creates the home bucket as part of the home stack.
The first Hana run in a supported region outside Ohio creates that region's input bucket.
Setup compares the profile's caller ARN with the stack's scaler user ARN. A mismatch fails setup.
It reads instances, offerings, Spot prices, and quota in the home region.
It uses the trial's Cost Explorer reader and probes local credential export.
It sends a tagged `RunInstances` DryRun with the trial launch template when a saved subnet offers the type.
If no saved subnet offers a type, setup reports the launch as unverified for that type.
Setup reports each wait before it retries a denied launch DryRun.
The `gpu_setup_dry_run_retry_timeout_s` and `gpu_setup_dry_run_retry_interval_s` keys in `cloud_gate.conf` set the deadline and interval.
The template supplies the instance profile.
The launch request checks tagging at creation. [EC2 tag permissions](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/supported-iam-actions-tagging.html)
If a matching GPU Spot instance exists, setup checks termination with DryRun.
The administrator simulates the scaler user's termination grant in each saved Spot candidate region with subnets.
Each simulation uses a sample instance ARN, the required tags, and `aws:RequestedRegion`.
A simulated denial fails setup.
If the administrator lacks `iam:SimulatePrincipalPolicy`, setup reports termination as unverified.
Setup writes one fixed probe object under each GPU trial prefix and checks the contents through GET.
Setup lists the exact result key. The trial lists result keys only.
Setup creates and aborts a multipart upload on the input probe key.
A failed required probe makes setup exit with status 1.
Setup prints one result per operation and one advice line per error kind.
Setup directs the user to check the grant for authorization failures or repeat setup for transient failures.
The probe creates no EC2 instance. The pilot still checks capacity and guest boot.

Preparation asks Nix to read each closure path's metadata from `cache.nixos.org`.
It accepts an exact path only when Nix verifies its signature with the NixOS cache key.
Preparation keeps content-addressed paths in the export because Nix can trust them without a signature.
It saves successful answers for one day.
The export contains every path without an accepted answer.
The export keeps the Rust overlay, NVIDIA driver, and NVIDIA kernel modules when the public cache lacks them.
The measured rebuild times and regional read estimates favor importing all three parts.
The export cache uses those paths as its key.
New trials share the export cache at `<build root>/claude/.aws/closure-cache`.
The full Linux sweep removes approved packages after two days without use.
Each trial holds a hard link to the export while it needs the package.
If the sweep stops after it removes the export, the next trial rebuilds the package under both locks.
It removes the remaining checksum just before it renames the new package onto the empty folder.
Any other file prevents the rename.
The state folder keeps the cache lock, public path answers, and older exports.
The bucket uses the export's SHA-256 as its key.
Each box substitutes the public paths with the NixOS cache signing key.
The prepared manifest records the checksum of `closure.json`.
The worker checks those bytes before it creates the public path list for upload.
The box checks both files before it substitutes any path.
When a saved payload lacks the required checksums, the worker verifies the old upload and repacks it before launch.
A checksum in the new object name lets the worker keep the old upload until it saves the new record.
A failed substitute ends bootstrap and prints the last Nix output lines.
Both run kinds report the failed start and request box termination on the next poll.
The box imports the private export, activates the prepared system, and reboots once.
After reboot, the run script installs a failure reporter before it loads the runtime environment.
The guest writes a marker after its progress upload receives its first HTTP 2xx response.
A marker write failure stops the guest immediately.
If setup or the guest fails before the marker exists, the script reports `start failed` with the last stderr line.
The script uses the same progress record and signed URL as the bootstrap.
The worker keeps a private copy of the source that it reads at import.
Before it assembles `guest.py`, the worker compiles that source and checks it against the imported code.
If the code differs, the worker refuses the trial with `GpuGuestSourceMismatch`.
The worker compiles the current guest before upload or reuse.
The worker reuses a saved payload only if its guest bytes match the current guest bytes.
Compilation and saved guest refusals report `GpuGuestCompileError` before launch.
Hana CPU and GPU runs in supported regions outside Ohio read their inputs from the box's regional bucket.
The worker uploads the payload, source, and Cargo home to that bucket.
The bucket name is `cloud-claude-gate-<DeploymentId>-<region>`.
The worker applies the home bucket's encryption, public access block, TLS policy, lifecycle, and tags.
The lifecycle expires objects after `artifact_days` and aborts incomplete multipart uploads after one day.
The worker finds existing regional buckets by name.
It uses the home bucket if a regional bucket has a missing or incorrect cost tag.
It uses the home bucket in the home region and if the scaler lacks the grant or the name exceeds 63 characters.
Regions outside the EU and US use the home bucket.
On a regional closure cache miss, the worker seeds the home bucket if necessary and uses an S3 multipart copy.
The worker checks the size and SHA-256 before it signs the regional download.
Later runs reuse the verified closure in that region.
The worker signs input links for the bucket's region and sends results to the home bucket.
The worker checks shared inputs in S3 before it takes any input lock.
If an input needs a copy or upload, the worker locks its region and object key.
It checks S3 again under that lock and skips the transfer if it can reuse the input.
Each transfer takes its input lock before the shared bucket write lock.
The bucket write lock lets teardown take exclusive access.
The closure copy takes the account lock after those locks.
The worker uploads source and then Cargo home while it copies the closure.
The closure path seeds the home bucket before the copy if the closure is missing there.
The worker uploads the payload and manifest after both paths succeed.
A failure or interrupt stops both transfer paths at the next lock check or transfer boundary.
The copy aborts its multipart upload and settles its reservation if the stop occurs before completion.
The main thread waits for both paths to end before it removes the staging files.
The main thread records SIGINT during the batch so a second interrupt cannot interrupt the join.
The worker reports the first error and logs any other transfer error.
The worker logs the time and holder before it waits for an input lock.
It logs the wait duration when it takes the lock.
It also logs the time when it skips an upload.
For each shared transfer, it logs the UTC start time, destination region, and size in GB.
At the end, it logs the UTC time and elapsed seconds.
The spend guard reserves the estimated transfer cost before the worker starts the closure copy.
The reservation counts against the current spending periods while the worker holds that input lock.
Before a spending decision, the ledger checks the lock for each pending copy without waiting.
It settles the copy only after its worker releases the lock or exits.
It releases a reservation if the worker sent no parts.
The ledger records the completed copy against the trial, even if EC2 refuses the launch.
Another trial can verify the copied object and complete the original ledger record.
The ledger releases the reservation if S3 refuses to start the upload.
The ledger records each part on the UTC day of its transfer.
If the part reply is lost, the ledger uses the request time to estimate when the bytes transferred.
The estimate matches copy charges to billed transfer by UTC day and route.
It preserves the remaining transfer charges from the latest bill.
Later runs with regional inputs have no download transfer estimate.
Runs that use the home bucket from another region retain the bundle download estimate.
The worker checks the cost tag on a saved regional bucket before a new launch.
If the check fails and the local inputs remain, the worker verifies the inputs in the Ohio bucket before it signs the links.
If the local inputs are gone, the worker stops and preserves the saved input bucket and upload evidence.
When the saved bucket passes the check again, a retry can use its uploaded inputs.
Cleanup keeps the prepared inputs while a retry can select another region.
For a fixed destination, cleanup can remove local inputs after the worker confirms their bucket, keys, and checksums.
The prepared system enables NVIDIA Vulkan and starts the trial runner.
The runner uploads each run's report and memory rows separately.
The wrapper records `ru_maxrss` for the largest single process of each test.
The report excludes GPU memory.

`gpu_size_trial.py archive --repo PATH --commit SHA --instance-types TYPES` builds a Hana workspace test archive on a Standard Spot box.
The command accepts enabled Standard Spot types with a cap in `hana_cpu_spot_max_usd_per_hour`.
The offer must also fit the Hana CPU lane cap.
The guest runs `cargo nextest archive --workspace --archive-file` in the prepared tree with the locked, offline Cargo environment.
The guest measures build minutes from Cargo start to exit on its monotonic clock.
The guest reads the archive size after Cargo exits and publishes both measurements before upload.
It uploads the archive through a presigned PUT under the run's request prefix in the home bucket.
For archives over 5 GB, the worker prepares URLs for a multipart upload in the home bucket.
The guest rejects redirects and checks the stored size through a presigned HEAD before it reports success.
The bucket applies `GateArtifactDays` to the archive and aborts incomplete multipart uploads after one day.
The result reports bytes, GB, build minutes, the S3 key, and the bucket region.
A successful result also reports the bucket name, SHA-256, and upload minutes.
A build failure returns Cargo's exit status and the last lines of output.
An upload failure returns a failure status with the build measurements, the intended S3 key, and the upload error.
The worker uses the published measurements if the box ends during upload.
The worker downloads each result to a temporary file and renames it after the download completes.
On restart, the worker removes a local archive result that it cannot parse.
The worker then checks S3 for the final result and uses the build report if the final result is missing.
The reservation uses the root volume size for S3 writes, retention, and transfer across regions.
The worker replaces this allowance with an estimate based on the verified size after upload.

`gpu_size_trial.py archive-run --repo PATH --archive-result JSON --instance-types TYPES` runs the GPU tests from that result.
Save the successful `archive` command output in the JSON file.
The worker prepares the same source revision and selects a GPU box in the archive bucket region.
A different region causes `HanaArchiveRegionMismatch` before launch.
The GPU guest uses a presigned GET and checks the archive size and SHA-256 before test execution.
Both guests extract `source.tar` to `/var/lib/gpu-size-trial/source`.
The GPU guest uses `--archive-file` and `--workspace-remap` with the CI profile and the `gpu` and `gpu-render` groups.
It uses the normal Hana GPU environment and requires pass evidence for each selected test.
The guest reserves time to publish the result before the worker stops the box.
The download, checksum, tests, and progress uploads share a deadline.
At the deadline, the guest signals nextest to stop the tests before the guest publishes the result.
The result keeps the measurements if the test deadline expires or the pass evidence is incomplete.
The result includes the archive size, build, upload, download, and test minutes, and the storage cost estimate.
The test time includes nextest archive extraction and test discovery.
The worker reads the archive modification time and expiration from S3 before launch.
It refuses an archive that expires before the GPU box stop time.
The estimate includes retained storage, the archive upload requests, one HEAD, and one GET.
It uses the regional S3 rates from the ledger when available.
The GPU reservation adds the HEAD and GET charges to the box allowance.
The archive build reservation includes the storage and upload charges.

The ledger stores the mode, trial budget, and root size with each reservation.
The USD6 check includes completed costs and full open reservations under the accounting lock.
The daily and monthly limits still apply.
A restart retains the trial ID, limit, region, and type order.
A restart can complete a comparison from saved outcomes after the uploaded payload expires or cleanup removes the local inputs.
A saved budget stop ends the trial.
After an online run ends, the worker saves its result or error before removing the archive, closure export, source tar, and Cargo cache.
It removes the temporary upload payload after upload, including an upload failure.
When it removes the inputs of a new trial, it removes that trial's target folder.
Metadata, results, and logs remain for comparison.
A restart uses the saved input bucket, hashes, and uploaded inputs when upload completed.
For Hana trials and comparisons without an upload marker, the worker keeps local inputs until the regional upload is confirmed.
If cleanup removes local inputs before upload completes, prepare a new trial.
The worker and stop cleanup retain local comparison inputs if a saved trial fails before its first upload attempt.
They also retain the inputs while an earlier GPU booking prevents the comparison from starting.
The worker records the attempt after local checks and immediately before it calls S3 to upload data or start a multipart copy.
A comparison with a failed upload and an upload marker requires a new preparation.

Cleanup reports the last known states for each region with unconfirmed terminations.
Cleanup stops querying AWS when less than `result_poll_s` remains before its deadline.
The worker saves a complete result if termination is still pending.
The assigned Hana caller returns the saved result and reports pending termination on stderr.
The queue retains the claim until cleanup is confirmed.
The booking stays open until reconciliation confirms termination.
A size trial saves the current box result and waits for cleanup before it can resume with another box.
A comparison booking in a different region from its input bucket includes the transfer of `hana-tests.tar.zst` from that bucket.
A resumed Hana worker tries the next eligible offer when cleanup confirms that the previous booking sent no launch request.
A Hana worker checks for earlier open GPU bookings before offer selection and again before launch.
The worker checks every `gpu_size_trial_result_poll_s` seconds while it waits.
The preparation wait has its own deadline. The launch wait uses the stop time from booking.
The guest stops five minutes before the lifetime ends.
The expiry tag triggers two minutes before the lifetime ends.
`ExecStopPost` cleans known boxes and uncertain launches.
It saves an error and removes the large inputs if an interrupted worker leaves no final result.
The service uses no new signal handler.

`gpu_size_trial_root_gib=100` is an estimated disk requirement.
It includes the GPU driver, runtime, archive extraction, and two test runs.
The service reserves compute at the type's maximum Spot price for the booked lifetime.
The booking includes the estimated S3 LIST, root disk, and IPv4 costs in the selected region.
Regions that meet the offer rules remain eligible regardless of these estimated costs.

## Hana placement adapter

`hana_placement.py` exports the GPU route: `read_execution_transport`, `gpu_setup`, `open_setup`, `gpu_step` and `run_gpu_assignment`.
`hana_placement_adapter.py` implements them, with the GPU claims, lane limits, Spot caps and evidence reads.
`target_config.read_execution_transport()` selects the transport before any connection settings or provider probes.

### Pinned Hana GPU verify steps

Run the gate setup command on natedev.

```sh
python3 scripts/aws_target/deploy.py up --workload gates --approve-resources
```

Approved gate setup removes the old `gate-probe.json` before it can change gate resources.
An interruption or early setup failure leaves the record absent.
When the probe ends, it saves the verdicts in a private record beside `gate-deployment.json`.
The record includes the deployment ID, the UTC end time, and any failed checks.
Run `deploy.py probe-status` to read the saved verdicts and record age without contacting AWS.
The command shows verdicts only for a readable record that matches the current deployment.
Both commands explain that test requests start or end no boxes.
The permission test also ends no boxes.
It checks the recorded regions and instance types against `gate-deployment.json`.

After the GPU setup probe passes, set `enabled.hana-gpu=on` in `config/build_targets.conf`.
The route checks the deployment grant for each enabled Hana machine type.
Hana GPU tests use the enabled GPU types in `test_machines`.
Hana CPU steps use the enabled CPU types in `machines`.
The Hana route reads the kind and cap from `needs.hana-gpu.*` and `cap.hana-gpu.*` in `build_targets.conf`.
If the live file lacks either key, the route uses the tested checkout's value.
Each route chooses the cheapest live Spot offer within the cap of its lane.

A producer pins the run to hana-gpu with `admission_client.py allow-machine <member> hana-gpu --until <HH:MM> "<reason>"`.
Then the member runs `verify.sh` from the Hana checkout.

```sh
~/.claude/scripts/direct/verify.sh test hana_mimesis_tools --test shader_variants
```

A Hana run with no pin also gets `hana-gpu` as the last place in the configured order (List 132).
The queue gives this place to a waiting `check` step of the `hana_gpu_repository` repository.
Lint steps, tests and other step kinds still need a producer's hana-gpu permission.
A routed step that the box cannot run gets no `hana-gpu` place, so a later producer pin still finds the step's route.
The run names no machine. Verify prints the `hana-gpu cost:` line when the step ran on the box.

The target accepts the repository in `hana_gpu_repository`.
`lanes.hana-gpu.hana` limits all Hana work on this target.
`lanes.hana-gpu.hana.gpu_tests` also limits GPU tests.
A GPU test counts in both lanes.
When `lanes.hana-gpu.hana.gpu_tests` is 0, the machine watch reads the setup of the Hana checks.
`build_targets.target_state` does the same.
A GPU test on this target stays refused.
`hana_gpu_runs_per_region` limits concurrent runs in each region.
The queue records the job and pinned target on the remote step.
Without a recorded job, the queue uses the Verify verb or the request kind, in that order.
Running shows the local preparation step on natedev while it has a reservation.
After preparation releases the reservation, Running shows the repository, job and GPU machine.
Verify takes a Hana GPU claim for local `cargo mend` and `cargo clippy --fix`.
At the AWS run limit, Verify shows `All Hana GPU claims are in use` and waits for a claim.
If another run takes the last slot after assignment, the adapter returns the step to the same wait.
These steps use the claim holder's local admission on natedev.
Verify writes the repairs back before it sends the source for the next AWS judgment.
The held slot of the same run adds no row.
The queue claim ID names the GPU trial folder under `~/.local/state/gpu-size-trial`.
The adapter checks the exact claim for release when the GPU step ends or raises an exception.
It releases the claim if the record is unchanged or if it confirms cleanup for that claim.
The dispatch remains pending if an error occurs when the adapter reads, checks, or releases the claim.
The adapter includes the type and text of the release error in the pending report.
The adapter propagates the original unexpected exception even if the release check fails.
Before launch, the Machine cell uses the type from `online.json` or a single type in the trial's `request.json`.
It can also show the box type from an older saved command.
After launch, the feed uses the actual type from the selected box's `launch.json`.
For older launch records, the feed uses the type from the online selection or the matching running booking.
The box's `launch.json` supplies `launched_at` in epoch seconds and `spot_price` with `usd_per_hour` and `zone`.
The feed uses those local records for the Cost cell.
The worker saves `download` in the box's `request.json` before the booking: `size_bytes` of the inputs, and `usd` from the transfer price of that booking.
The feed uses the instance ID in `launch.json` when present.
For older journals, the feed finds the instance ID in the running booking.
The feed caches successful ledger reads by file version.
After a failed read, the feed tries again on the next reading.

A CPU gate row shows the only eligible configured type before selection when there is one.
For an older saved gate command, the row can show its box type.
The gate's `launch.json` supplies the selected type before launch and the launched type after launch.
The Machine cell shows `—` when the type is unknown.

- `check`, `build` and `doc` run `cargo check`, `cargo build` and `cargo doc` on a standard Spot box.
- `example` runs `cargo clippy` for the requested examples on a standard Spot box.
- `lint` runs the clippy judgment on a standard Spot box. Mend, clippy repairs, rustfmt and Taplo run on natedev.
- `test --gpu-tests none` runs tests outside the GPU groups on a standard Spot box. Plain `test` and `test --gpu-tests only` use a GPU Spot box.
- `final` runs `cargo check` on a standard Spot box. If that step passes, its nextest step uses the same box type rules as `test`.

The test step accepts the whole workspace, a package, a test target, or test name filters.
Both box types use the same nextest profile, test environment, and pass checks.
The pass check uses nextest events for each test and requires no JUnit file.
Before launch, the worker requires one filter that excludes the GPU groups for `--gpu-tests none`.
The worker and `verify.sh` read the GPU groups from `gpu_test_filter` in `build_targets.conf`.

The standard guest uses the Standard Spot quota. It omits the NVIDIA drivers and the hardware Vulkan check.
The worker counts pending and running Standard Spot instances by their default vCPUs.
The worker uses known vCPU counts for current families and supported burstable sizes. It requests other counts from EC2.
The GPU trial scaler policy grants `ec2:DescribeInstanceTypes` after the next `deploy.py up`.
If a lookup fails, the worker skips the region. A failure at the final quota check makes the worker try the next eligible offer.
The GPU guest uses the G and VT Spot quota.

`build` prints no binary path because the box ends with the step.
The worker uses the selected nextest profile.
The test step also accepts features and `--run-ignored only`.
The command selects the tests that the box runs.
`verify.sh test` on a hana-gpu pin omits the implicit workspace dev features.
The box checks that nextest reports a pass for each selected test across all test binaries.
Plain test calls can pass with a warning if nextest selects no tests.
The request carries the configured test environment to the nextest command on the box.
The lint repair check reads the box diagnostics and skips repairs after a compiler signal.
The guest adds `--locked` and `--offline`. It sets `RUSTDOCFLAGS=-D warnings` for `doc`.
The box refuses repair flags and path overrides such as `--manifest-path`, `--config` and `--target-dir`.

The Hana GPU worker selects a box from the configured types and regions for the step.
The worker checks the daily and monthly limits before it creates an input bucket or uploads files.
It checks these limits and the trial limit when it books the box with the transfer and archive costs.
The Builds page can read `--box-type` and `--region` from older `run-hana-gpu` commands.
`run-hana-gpu` ignores both options when it runs the assignment.
`gpu_size_trial.py archive-run` uses the region in the archive receipt.
`--outside-daily-limit "<nate's words>"` excludes the booking from `daily_limit_usd`. The month and trial caps still count the booking.

`verify.sh` prints one cost line after each GPU step. The line gives the USD, the instance types and regions, and the total box time.
The line uses `final` when the ledger confirms every box end. It uses `estimate` when it counts time to the ledger read.
The line shows zero if no box starts. It shows `unknown` when required ledger evidence is missing or unreadable.
The cost counts a box only when a launch record exists or the ledger confirms a launch.

The executor captures the caller tree and sends the commit to the GPU worker.
The worker returns the exit status and both output streams.
Cancellation stops the assigned GPU service and starts cleanup.
The GPU service can continue until the trial expires if only the runner dies.
When Spot capacity is unavailable, the worker checks prices and quota again after `hana_gpu_capacity_retry_s` seconds.
It keeps the prepared trial and reuses its uploaded inputs.
The payload manifest records the guest checksum.
Before a new launch, the worker replaces a payload if its saved guest checksum is missing or differs.
The worker builds the replacement in a private staging directory and reuses the shared S3 objects.
For older uploads that bundled source and Cargo home, the worker uses local copies when available.
After local cleanup, it verifies the saved payload checksum and copies those inputs from the saved archive.
It uploads the replacement payload and manifest to new keys.
One write to `online.json` makes both keys and checksums active after both uploads succeed.
It refreshes shared inputs when their validity does not cover the planned box stop.
The first booking fixes the stop time for all later attempts. A wait before the first booking uses the same lifetime limit.
The worker reserves time for the S3 checks, credentials, quota, usage, price, and launch before it uploads inputs.
It skips the shared S3 checks when their saved validity covers the stop time.
It limits each upload to the remaining time after that reserve.
If a price or quota change makes an offer ineligible before launch, the worker tries the next offer or round.
The worker closes each refused booking before it waits. It excludes regions that return a Spot quota refusal.
The worker writes `capacity-round-<number>.json` in the trial folder at the end of each capacity round.
The fields are `round`, `offers`, `outcome`, and `ended_at` in epoch seconds.
Each offer includes the region, zone, instance type, and result code.
If the retry wait reaches the stop time, the worker updates the outcome and keeps the round end time.
The worker keeps the record for manual removal with the trial folder.
The worker logs the time, round number, offers tried, and outcome to stderr.
The worker checks the regional bucket before it takes the bucket setup lock.
Before the first upload, the worker validates each shared input that needs transfer.
The worker completes the shared transfers before it calculates the timeout for the payload upload.
That timeout counts only the remaining request uploads.
Each shared upload timeout counts that upload and the remaining request uploads.
For an input that needs transfer, the worker takes one lock for its region and S3 key.
It checks S3 again after it also takes the shared controller lock.
A wait for the shared controller lock reports `an older worker` as the holder.
The worker releases the input lock after the transfer.
The worker writes a JSON holder record next to the lock under the cost ledger's `gpu-size-trial/input-locks/` directory.
The name is the SHA-256 of the region, a NUL byte, and the S3 key, with the suffix `.holder`.
The fields are `trial`, `action` (`copy` or `upload`), `region`, `key`, `since` in epoch seconds, `pid`, and `start` for the process start identity.
The worker records a null `start` if it cannot read the identity.
The bucket setup lock uses `gpu-size-trial/buckets/<region>/controller.holder` with action `setup` and the bucket name as `key`.
The worker removes its holder record before it releases the lock.
A crash can leave the record. A waiter names the holder only if the PID and start identity match a live process.
The next lock holder replaces a stale record.
The worker writes `input-wait.json` in the trial folder when an input lock blocks.
The file shows the latest wait if both transfer paths wait at the same time.
The fields are `action` (`copy` or `upload`), `region`, `key`, `since` in epoch seconds, `pid`, and `start`.
The `start` field has the process start identity or null if the worker cannot read it.
Readers can ignore records whose PID and start identity do not match a live process.
The worker removes the record when the wait ends if the file still names that input.
It also removes its record if the directory sync fails after publication.
Each path releases the wait record lock before it waits for its input lock.
Each blocked transfer checks for a stop at least once a second.
The stop cleanup tries to remove the file under the controller lock.
If removal fails, it logs the error and continues the cleanup.
The worker removes any remaining file under the controller lock when it starts or retries the trial.
The guest records launch, import, build start, test start, and end times in `finished.json`.
The guest uses its first boot time when cached EC2 metadata does not give a launch time.
The guest reads the test start time from the JUnit report for this run.
The guest adds the JUnit path to a copy of the repository nextest config.
The request policy refuses both forms of a caller's `--config-file` flag before launch.
The worker saves those times in `steps.json` when it processes the result or resumes a saved result.
The report uses the result times for the setup, compile, and test durations in minutes.
The guest uploads `finished.json` before it measures the Cargo target and nextest archive.
The guest limits the measurement time and uploads the byte counts in `sizes.json`.
If the result arrives at or after the stop time, the worker gives the size read one attempt of at most three seconds.
The report shows the sizes in GB. It shows `—` for an unavailable size.
The guest shuts down by the booking start time plus `hana_gpu_lifetime_minutes`.
The expiry job uses the same deadline. The reservation allows 67 additional minutes for delivery and retries.
The queue retains the claim until cleanup confirms termination or the ledger confirms that all bookings for the trial are closed.
The executor reports pending termination when the command ends before the box stops.
A settled infrastructure refusal releases the slot.
The queue gets a settled refusal only after the exact claim is free.
A `HanaCommandAdmissionRefused` result prevents another attempt on the target for the same placement request.
A pinned call prints the refusal reason and exits with status 2.


## cargo-style for Python tests

Each revision selects a cargo-liner commit in `config/style_reader.conf` with `cargo_style_commit`.
Older controllers still skip the cargo-style tests. A new controller refuses a changed revision without the key.
Before AWS placement, the first Python gate for a commit builds cargo-style and its ticket extension through the natedev queue.
A gate that can use AWS prepares the pack even when AWS is off.
If preparation fails while AWS is off, the gate can still run locally.
A CPU trial prepares only the changed pin before it sets the expiry time.
A paired trial prepares both pins. An older base without the key runs without cargo-style.
The scratch task expires if the build stops.
A lock protects the build until the controller publishes the compressed pack under `cargo-style/` in the AWS target state folder.
The controller refuses a new Python launch without the pin or its pack.
Only a saved launch can continue without the pin.
The pack includes the Nix closure for both files.

The controller uploads one pack per distinct commit under the attempt's source prefix.
For an assigned run, a failed or late upload of the pack gives the status `fallback`, and the queue tries another machine.
A missing pack or a failed installation on the box ends the run as a failure.
The box downloads each pack while it prepares the guest.
Root checks the SHA-256 digest and imports the closure before the test user starts.
Only the Python tests receive the tool folder on PATH.
Only test modules in `scripts/style/` with a pack receive `STYLE_READER_BINARY` and `STYLE_TEST_FINDING_BINARY` set to the cargo-style program.
Each side of a paired trial uses its own selection.
Cargo and Hana boxes receive no pack.

## Machines page

Open `/machines` to edit the live build settings. The console uses the settings journal for each change.

- **AWS usage** reads the matching `lanes.*` and `cap.*` keys in `build_targets.conf`.
  Merge runs use `claude-aws.claude_commands`. Cargo runs use `cargo-aws.cargo-liner`.
  Both Hana rows share `enabled.hana-gpu`.
  The CPU row sets `lanes.hana-gpu.hana` for all Hana runs.
  GPU tests also use `lanes.hana-gpu.hana.gpu_tests`. Each row has its own hourly cap.
  The Trial cap uses `cap.trial` in `cloud_gate.conf`.
- **Local lanes** shows the configured repositories and their limits on each local machine.
  A lane count of zero stops new work. A positive whole number limits concurrent runs.
  Each target switch writes `enabled.<target>` in `build_targets.conf` and keeps the placement order.
  The page dims the lane controls when the target is off.
  The console checks the displayed switch or lane value before each save.
  The journal stores lane counts without leading zeros.
- **machines** and **test_machines** show the ordered lists in `cloud_gate.conf`, including types that are off.
  Each row shows the lowest current Spot price and its zone in the configured regions.
  Only enabled types can start runs. Remove refuses a type that a running machine uses or a pending launch can select.
  A pending gate can select another offer of the same kind. A size trial reserves one specific type.
  Hana ignores CPU caps for types outside both lists.
  Select a row and press minus to remove it. Switch the last row off to keep the list valid.
- **Real Hana limits** come from `hana_lane_caps` in `hana_placement_adapter.py`. Placement uses the same function.
  `hana_cpu_spot_max_usd_per_hour` and `hana_gpu_spot_max_usd_per_hour` in `cloud_gate.conf` map types to caps.
  The lower of the lane cap and the type cap applies.
  When a type that the lane can use has a lower cap, the cap row shows **Real limit** below the lane cap.
  The line names the types when one cap does not apply to all of them. The page reads the line again after each save that can change it.
  When a map is present, Hana uses only the types in the map. If no enabled type is in the map, Hana refuses the run.
  Only an absent map applies the lane cap to all types.
  A machine that is on and outside the map shows **Hana does not use this machine**.
- Press plus to search the AWS instance catalog. The search refreshes `instance_catalog.json` at most once a day.
  A failed refresh keeps the previous results. Add CPU types to `machines` and GPU types to `test_machines`.
  Hana GPU tests require at least eight vCPUs and a supported size in the g4dn, g5, g6 or g6e family.
  Search shows why a type cannot join the list. The switch checks the same rule.
- Add keeps the new type off. The deployment records the grants in `gate-deployment.json`.
  The `instance_types` field grants all listed CPU types from both lists.
  The `gpu_instance_types` field grants all listed GPU types from `test_machines`.
  A type without its required grant shows **Needs deploy** and a disabled switch.
  Add creates a Task for bob when the type needs a grant. Retries use the draft ID and List number in `deploy_items.json`.
  If the Task closes before deployment, select **File task** to request another Task.
- The page shows each edit immediately. It saves changes in order.
  If a save fails, the page restores the saved value and shows the reason beside the item.
  The server also keeps this order after a restart: a newer change waits for the retry of an older one.

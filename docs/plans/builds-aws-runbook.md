# AWS per-run gates and trials: runbook

AWS runs temporary Spot boxes for merge gates, paired gate trials, and the GPU size trial.
The configured build target order is `hana-aws,mac,natedev`.
Eligible Hana check and clippy steps can run on the retained Hana Spot box.
The former permanent `aws-build` target is absent.
Resource changes in this runbook belong to the user at a terminal.
Local fake tests do not prove live quota, capacity, or deployment state.

## Removed builder: 2026-11-10

`builder-removal.json` records the removal. Commit `1b1fa1842a` removed the permanent Linux AWS builder on 2026-11-10.
The persistent `aws-build` instance, Tailscale device, and data volumes were removed.
`routing.json` records `enabled: false`.
The ledger and teardown retain historical records for the former builder.
Use `up --workload gates` for gate deployment.
The default `up` command now selects gate deployment.

## Configuration and state

Read account limits and billing settings from `config/aws_target.conf`.
Read launch and trial settings from `config/cloud_gate.conf`.
The configuration files remain the source for cap values.
Historical builder costs still count in account reports.
The ledger preserves those costs after builder removal.
The current resource inventory excludes the removed builder's ongoing storage costs.

The state folder is `~/.local/state/build-targets/aws`.
`gate-deployment.json` records the bucket, the deployed `instance_types` and regional launch resources.
`gate-probe.json` records the verdicts of a completed gate setup probe, including failed checks.
`deployment.json` records foundation ownership.
The configured region list alone does not prove that all regional stacks exist.
Preserve the ledger, deployment records, launch records, and cleanup records during recovery.

## Credentials

Create or update the encrypted administrator file at your terminal:

```sh
python3 scripts/aws_target/deploy.py secrets
```

The default encrypted path is `~/.config/aws-build/admin.gpg`.
The helper reads hidden terminal input and uses symmetric AES256 encryption.
It removes a plain administrator profile after encryption succeeds.
It preserves the scaler profile and unrelated profiles.
Enter retains a stored value during replacement.
A process without a terminal cannot decrypt through this helper.

To export CloudTrail event history, run the dry run first at your terminal.

```sh
python3 scripts/aws_target/deploy.py cloudtrail-export --dry-run
python3 scripts/aws_target/deploy.py cloudtrail-export
```

The dry run checks the encrypted file and the terminal without an AWS call or a passphrase prompt.
The export prompts once and reads the last 90 days in the configured gate regions and the account region.
The command writes `cloudtrail/summary.tsv` under the AWS target state directory.
The file contains counts by region, username, event source, and event name.

Deployment uses the encrypted administrator key for resource changes and quota requests.
Gate services use the private scaler profile from `credentials_profile` in `aws_target.conf`.
`credential_file` in `cloud_gate.conf` supplies the default private file path.
A nonempty `AWS_SHARED_CREDENTIALS_FILE` overrides that path.
Deployment commands and transient services use the same resolved path.
The resolver expands `~`.
Boxes receive signed URLs and no scaler credential file.

## Regions, prices, and quotas

`regions` and `spot_candidate_regions` in `cloud_gate.conf` list the same 11 US and EU regions.
`us-east-2` is the home region for shared artifacts.
Before deployment:

1. Enable `eu-south-1` and `eu-south-2` on the AWS Account page.
2. Confirm that each status is `ENABLED`.
3. Allow the 11 regions in the `RegionFloor` statement of `AdvancedModeRegionRestrictionSecurityControlPolicy`.

   | Area | Required regions |
   | --- | --- |
   | US | `us-east-2`, `us-west-2`, `us-east-1`, `us-west-1` |
   | EU | `eu-north-1`, `eu-south-2`, `eu-south-1`, `eu-west-1`, `eu-west-2`, `eu-west-3`, `eu-central-1` |

4. Make sure that no other statement in that policy denies EC2 in one of these regions.
5. Preserve the current region permissions.

Use these commands at your terminal:

```sh
python3 scripts/aws_target/deploy.py prices
python3 scripts/aws_target/deploy.py quota-request
python3 scripts/aws_target/deploy.py quota-status
```

Publish the AWS prices page from the local hourly snapshot without an AWS call or a passphrase:

```sh
python3 scripts/aws_target/aws_page.py publish
```

The command prints the page link. The console also links the page.
The rows show candidate regions.
The columns show configured Standard and GPU machine types and the lowest zone price in USD/h.
A `not sold here` cell means AWS sells no Spot of that type in that region.
Each region shows its snapshot age, both applied quotas, and the number of boxes each quota fits.
GPU types use the G and VT quota; other configured types use the Standard quota.
Old snapshots show a stale mark after `price_max_age_seconds`.
A regional read failure keeps that region's previous values and age.

The existing enabled `buildlog.timer` runs `buildlog hourly` on natedev every hour.
The hourly job calls `aws_target.hourly` to refresh prices, quotas, and placement scores and check billed hours.
A job failure does not stop the other jobs.
No new timer, systemd change, or NixOS rebuild is required.
`aws-target.service` runs `aws_target.py serve` for the separate Hana lifecycle and account refresh ticks.
The reader uses `credentials_profile` from `aws_target.conf` and `credential_file` from `cloud_gate.conf`.
It uses no administrator passphrase.
It reads every candidate region and all configured Standard and GPU types.
It atomically stores prices, quotas, and regional read times together in the AWS state folder's `spot-prices.json`.
The existing price rows still support the gate ranking fallback.
`price_refresh_seconds` limits repeated attempts; its value remains unchanged.

After this change reaches the installed scripts:

1. Run `python3 scripts/aws_target/aws_target.py snapshot` to create the first snapshot.
2. Run `python3 scripts/aws_target/aws_page.py publish` and open the AWS prices page to inspect the snapshot.

Later reads run through the existing timer.
`GateGpuTrialScalerPolicy` allows `ec2:DescribeSpotPriceHistory` and `servicequotas:GetServiceQuota` in every candidate region.
It also allows `servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota` for only the Standard Spot and the G and VT Spot quotas.
That permission reads the quota increase requests and their status; the snapshot does not use it yet.
The deployed stack gets this policy only from `~/.claude/scripts/lib/py ~/.claude/scripts/aws_target/deploy.py up --approve-resources`.
The first permission refusal in a streak sends `aws.snapshot_failed` and files the **Allow AWS price reads** action.
A successful read in every candidate region withdraws the action.
The command reads prices and quotas at its end; `aws_page.py publish` then shows them at once.
The snapshot makes only two read calls: `ec2:DescribeSpotPriceHistory` and `servicequotas:GetServiceQuota`.
It does not use Cost Explorer or create resources.

`prices` reads deployed-region configuration and candidate-region configuration without duplicates.
It prints current Spot prices and applied Standard and G and VT quotas.
The `prices` command and the hourly snapshot include the enabled GPU types from `test_machines`.
Add `off` after the vCPU count to disable a type for new launches.
It prints no resource identities.

`quota-request` requests Standard Spot quota in each configured gate region.
It uses `spot_quota_request_vcpus` from `cloud_gate.conf`.
It requests G and VT Spot quota in each configured gate region.
It uses `gpu_spot_quota_request_vcpus` from the same file.
A region listed only in `spot_candidate_regions` receives no quota request.
It skips sufficient quotas and existing open requests.
A regional failure prints its error code and permits other regions to continue.
Any regional failure makes the command exit with status 1.
A requested quota does not prove an applied quota.

On the AWS page, expand **How to open the quota cases in AWS** under **Quotas** for the sign-in steps.

`quota-status` reports the applied quotas and their request history without creating a request or writing local state.
It reads the same regions and quota codes as `quota-request`.
It uses the saved read-only plan key.
If the plan key is missing, run `deploy.py plan-identity --approve-resources` on natedev.
If the plan key is locked, run `github-warmup` in a terminal on natedev.
If AWS rejects the plan key during any call, the command stops and prints one line on stderr.
Run `deploy.py plan-identity --check` to check a rejected plan key.
Each region starts one block with its name as the heading.
Each quota shows its applied and needed vCPUs.
The newest request shows its status, requested vCPUs, and age.
The command selects the newest request and calculates its age from its creation time.
If a request has no creation time, the command uses its last update time.
If a request has neither date, the command shows `age unknown`.
The command keeps unknown status text and counts the request as open.
A quota with no history prints `No requests.`
The final summary lists the regions that fit every enabled GPU type and the requests that remain open.
The report uses the largest vCPU count among the enabled GPU types in `test_machines`.
An approved request does not prove that its value is applied.
When every applied quota is too small, the summary says `no region has enough applied quota`.
An unread applied GPU quota adds `unknown for <regions>` after the regions that fit.
An unread request history makes the summary say `open requests: unknown` and name the unavailable region and quota.

This example assumes one gate region, `us-east-1`, with `spot_quota_request_vcpus=136` and `gpu_spot_quota_request_vcpus=32`.
The largest configured GPU trial type in the example is `g6.8xlarge`, with 32 vCPUs.
The applied quotas and request history are example values.

```text
us-east-1
  Standard Spot: 120 vCPUs applied, 136 vCPUs needed
    Newest request: CASE_OPENED for 129 vCPUs (3h old).
  G and VT Spot: 32 vCPUs applied, 32 vCPUs needed
    No requests.

Summary: GPU trial needs 32 vCPUs; quota fits: us-east-1; open requests: us-east-1 Standard Spot 129 vCPUs (CASE_OPENED)
```

Other regional failures print the error code or class and permit the remaining quota reads.
Any quota failure makes the command exit with status 1.
The report omits account IDs, case IDs, request IDs, and ARNs.
It calls only `GetServiceQuota` and `ListRequestedServiceQuotaChangeHistoryByQuota` through the AWS CLI.
The AWS CLI reads every page of request history.
[AWS provides Service Quotas at no additional charge](https://aws.amazon.com/about-aws/whats-new/2023/03/service-quotas-additional-regions/).

The administrator IAM policy needs these actions:

1. `servicequotas:GetServiceQuota`.
2. `servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota`.
3. `servicequotas:RequestServiceQuotaIncrease`.

The plan identity policy grants `quota-status` the first two actions in `ReadSetupInputs`.

## Deploy gate resources

Update the existing gate foundation at your terminal:

```sh
python3 scripts/aws_target/deploy.py up --workload gates --approve-resources
python3 scripts/aws_target/deploy.py probe-status
```

Approved setup removes the old probe record before it changes resources.
An interruption or early setup failure leaves the record absent.
`probe-status` prints the verdicts and age only for a valid record for the current gate deployment.
For other record states, it prints one status line.
This command makes no AWS calls.

`up` updates gate resources. The current foundation has no builder parameters.
It requires the saved foundation ownership record.
It does not activate the removed builder route.
The home stack supplies the bucket, role, instance profile, and home launch resources.
Each additional region has a separate gate stack and expiry function.
A regional stack holds only the security group, the launch template and the expiry function.
The home stack's two scaler policies cover every gate region, so regional stacks create no IAM policy.
The scaler user then holds 2 gate policies and keeps a free slot for the budget block policy.
AWS attaches at most 10 managed policies to one IAM user.
When a regional stack fails, `up` prints the failed resource events of that run.
`up` deletes a regional stack in `ROLLBACK_COMPLETE` before it deploys that stack again.
Deployment records each completed regional stack in `gate-deployment.json`.
`up` prints each region before network and image preparation.
It prints each region again before the gate stack update.
Each operation shows its position, elapsed seconds, and the existing progress heartbeat.
Before each regional loop, `up` estimates its total duration from `gate-region-times.json` in the deployment state folder.
The record stores the last successful duration for each region and operation.
The record uses the operation keys `network` and `stack`.
An unmeasured region uses the median saved duration for that operation.
Without saved durations, the output says the total is not yet measured.
Each successful region saves its duration before the next region starts.
Failed operations do not replace saved durations.
A failed operation shows `failed after N s`.
If a timing write fails, `up` prints a warning and continues.
The gate path uses the official NixOS image.
Saved regional image copies remain subject to normal teardown.

`up` always runs the home stack update and checks each regional stack.
It skips regional deployment when the template, stack name, and parameters match the last successful deployment.
The live stack ID and last update time must also match the saved values.
The live status must be `CREATE_COMPLETE` or `UPDATE_COMPLETE`.
The output reports the skip and measures the region's elapsed time.
The first run without saved digests deploys every region and saves each digest after success.
An unreadable or invalid `regional-stack-digests.json` produces one warning and deploys every region.
CloudFormation deployment can take several minutes per changed region.
For a home-only change, regional time goes to network and image preparation and stack status checks.

### Retire the List 2209 gate regions

1. Deploy the 11 retained regions with `deploy.py up --workload gates --approve-resources`.
2. Run `deploy.py retire-gate-regions --approve-destroy` after the deploy and its probes pass.
3. Refresh the plan identity with `deploy.py plan-identity --approve-resources`.
4. Open AWS Organizations → **Policies** → **Service control policies** in the management account.
5. Open `AdvancedModeRegionRestrictionSecurityControlPolicy` and choose **Edit policy**.
6. Remove the retired regions from `RegionFloor` → `Condition.StringNotEquals["aws:RequestedRegion"]`.
7. Choose **Save changes**.

Keep `RegionFloor` in place until the retirement command passes and its storage reads are complete.
The command reports account-owned snapshots, volumes, log groups, and general-purpose buckets.
The regional stacks use public NixOS images. Leave those images in place.

## Remove the old Hana snapshots

1. Run `scripts/lib/py scripts/aws_target/deploy.py remove-hana-snapshots` in a terminal.
2. Enter the admin passphrase to list the two Ohio snapshots and their image references.
3. Run the same command with `--approve-destroy` when neither snapshot has an image reference.

The approved command checks both snapshots again before it deletes either one.

## Foundation maintenance

`prepare` validates the retained deployment inputs and records the foundation plan.
`apply --approve-resources` creates or updates the Budget and scaler foundation.
It also confirms the scaler credential file.
These commands do not create a permanent builder.
Gate deployment requires the saved foundation ownership record.
The removed `price`, `bootstrap`, and `setup-start` commands are unavailable.
The removed builder service commands `start` and `stop` are unavailable.
Use `aws_target.py tick` for Hana lifecycle recovery and account bill refresh.
`aws_target.py serve` runs each tick in a separate process with the `controller_tick_timeout_s` limit.
It pauses for `tick_interval_s` after each tick attempt.
Use `aws_target.py snapshot` for regional prices, quotas, placement scores, and the billed hours check.

## Merge gates and ranking

The production merge gate selects the cloud path through `cloud_gate.py`.
Queue admission reserves cloud capacity before launch.
The spending ledger reserves cost before each compute request.
The guest obtains the source and tools for that run.
The queue shows the current setup stage, region, and zone.
The normal module counter replaces the setup stage when tests start.

Before ranking, the worker reads live Spot prices from all deployed regions in parallel.
`spot_price_live_read_timeout_s` bounds the complete read.
Failed regional reads retain applicable hourly prices from `spot-prices.json`.
`buildlog hourly` refreshes cached prices and quotas through the scaler profile.
`aws_target.py tick` does not refresh Spot prices.
A gate's live read does not change the hourly file.

The worker ranks alternatives by recent quota refusals, estimated live quota use, and recent zone refusals.
Within each capacity group, priced variants come first in order of expected USD per run.
Expected cost includes compute for the median box time by type and region, remote transfer, the configured regional delay cost and the expected refusal wait.
If any variant has a current price, equal costs and unpriced variants follow the `instance_types` order, then input order.
If every variant lacks a current price, the worker preserves input order within each capacity group.
The worker saves its ranking and price evidence before launch.
A resumed launch keeps that ranking and its client tokens.
Capacity refusals select the next variant.
A normal gate uses natedev after all capacity choices refuse.
A confirmed Spot interruption before a final result starts another cloud attempt.
`spot_interruption_retries=2` permits two retries, which can reach another zone and then another region.
The retry uses the next choice in the saved launch order.
The route keeps its cloud slot across retries.
The route saves the interruption count and the next choice in `current.json` before each retry.
Resume restores both values, so a crash cannot reset the retry budget.
Each retry gets a new attempt ID and passes the existing spend and attempt checks.
The worker confirms cleanup of the interrupted box and reservation before the retry.
The final natedev fallback row includes the interruption count when retries or capacity choices end.
A complete gate failure keeps its failed result and gets no retry.
An unconfirmed termination or another controller error retains the existing fallback behavior.
The launch path uses Spot only; it has no on-demand choice.

## Paired gate trials

Run a paired trial from the scripts repository:

```sh
python3 -m scripts.aws_target.aws_trial --base BASE --changed CHANGED --modules scripts/PATH/test_MODULE.py --rounds 3
```

The command pushes temporary branches through the invoking terminal's Git credentials.
It uses a fresh gate box for each selected module.
It reserves all required cloud slots and costs before launch.
Each box runs both commits once before measurement.
Measured rounds alternate their execution order.
The command reports samples, median CPU savings, estimated cost, and cleanup status.
Trial cleanup deletes its temporary branches and terminates its boxes.
The command uses the scaler service and reads no administrator secret.

## Results, spending, and cleanup

The build report reads AWS costs without registering an AWS build target.
It includes account bills, daily gate spending, and historical builder comparisons.
Bill rates use the recorded region and UTC day.
Open reservations remain in the spending calculation until reconciliation confirms their result.
Daily and monthly caps apply to gates and trials.

Worker cleanup requests termination after results or failures.
`ExecStopPost` repeats cleanup after the worker stops.
Cleanup requests termination for known boxes before it searches uncertain launches.
A failed AWS confirmation leaves the reservation open for later reconciliation.
Guest shutdown and regional expiry functions supply separate lifetime bounds.
AWS failures can delay termination beyond the configured lifetime.

Remove all remaining gate resources only after reviewing the dry run:

```sh
python3 scripts/aws_target/deploy.py down
python3 scripts/aws_target/deploy.py down --approve-destroy
```

The removal path works without restoring the former AWS target registration.
It checks saved ownership and live claims before deletion.
`down --approve-destroy` removes the complete AWS deployment, not only the gates:

1. It terminates regional boxes, then deletes the regional gate stacks, copied images, and snapshots.
2. It deletes the tagged Tailscale device and keeps the `tag:build-aws` policy rules.
3. It deletes all scaler access keys and removes only the scaler profile from the plain credentials file.
4. It deletes the home foundation stack, which holds the scaler user and its policies.
5. It deletes the retained Budget.
6. It removes `deployment.json`, `up.json`, the setup proofs, and the prepared bundle.

It keeps the encrypted administrator file, the ledger, and the charge history.
After complete removal, run `deploy.py prepare` and `deploy.py apply --approve-resources` to create the foundation again.
Then run `deploy.py up --approve-resources` to create gate resources.
Correct a reported removal failure before repeating the approved command.
Preserve `down.json` until removal completes.

## GPU size trial

The trial compares one prepared Hana archive on natedev and the configured GPU types.
The complete trial has a USD6 reservation limit.
The existing daily and monthly limits also apply.

The session runs these local commands:

```sh
python3 -m scripts.aws_target.gpu_size_trial prepare --commit SHA
python3 -m scripts.aws_target.gpu_size_trial compare --trial-folder DIR
```

`prepare` prints the trial folder.
It waits for build admission and a natedev hold release.
It builds the archive and NixOS closure, then runs the archive twice on natedev.
Use that same folder for the online run and each restart after upload.
Host trial folders must be canonical direct children of `~/.local/state/gpu-size-trial`.
The commands refuse nested paths, outside paths, and paths through directory links before deletion.
A new preparation removes earlier folders under `~/.local/state/gpu-size-trial` when no live run holds their locks.
It refuses to create a second folder while an earlier folder is held.
The active preparation and online service hold those locks.
Preparation deletes the build tree after it creates the archive and closure.
It keeps a clean source copy only until baseline measurement ends.
Each measurement deletes its extracted archive, source copy, and Cargo target directory on success or failure.
The reports, samples, and logs remain.

The prepared folder keeps these files:

1. `hana-tests.tar.zst`, `closure.export`, and `source.tar`.
2. `cargo-home/`, `runtime.env`, `gpu-trial.nix`, and `gpu_trial_wrapper.py`.
3. `closure.json`, `request.json`, `manifest.json`, and `inventory.json`.
4. `machines/` with baseline results and `prepare.log`.

With the measured inputs, preparation peaks near 32 GiB and keeps about 12 GiB when ready.
Local measurement uses about 19 GiB with one extracted archive.
These estimates cover the trial folder; Nix store use is separate.

The Rust tools come from Nix.
Old preparations require a new `prepare` run before the service can use them.
The trial uses the Hana flake's toolchain when that output exists.
Otherwise, the pinned host nixpkgs and Rust overlay supply the toolchain.
A `rust-toolchain.toml` selects its version when the file exists.
The trial fetches dependencies into a private Cargo cache.
It does not copy `~/.rustup` or `~/.cargo`.
Preparation checks Cargo with an empty `HOME`.

The user runs these commands at their terminal after review:

```sh
python3 scripts/aws_target/deploy.py up --workload gates --approve-resources
python3 scripts/aws_target/deploy.py gpu-size-trial run --trial-folder DIR --approve-resources
```

The first command adds the configured GPU types to the scaler policy.
The GPU permission requires the existing gate tags and a `GpuSizeTrial` tag.
The existing gate policy remains unchanged.
The separate GPU policy permits quota and offering reads.

The second command checks the private scaler credential file and starts a transient service.
The service reads the applied G and VT Spot quota in each deployed candidate region.
A failed quota read excludes that region from the comparison.
For each type, the service takes the cheapest live Spot offer within `cap.trial` in a region with enough quota.
An unknown type-size vCPU count stops selection before AWS reads.
If no region fits, the refusal shows the required vCPUs and each region's applied value.
`gpu_spot_quota_request_vcpus` still controls the separate quota request size.
It reports `not offered` for missing types.
It reports `price above max` when no offered zone fits the configured maximum.
The service uploads the archive, closure, manifest, and runtime files to the home-region bucket.
A booking outside the home region includes the cost to transfer `hana-tests.tar.zst` and the other downloaded inputs.
It removes its temporary upload payload after upload, including an upload failure.
When the online run ends, it saves the result or error and removes the archive, closure export, source tar, and Cargo cache.
Metadata, reports, samples, and logs remain for comparison.
A restart uses the uploaded inputs and saved hashes.
A failure before upload requires a new preparation.
Boxes receive signed URLs.
They receive no AWS credential file.
Each box imports the prepared NixOS closure and reboots once.
The system unit then starts the runner.
The setup record includes boot, import, reboot, and total setup seconds.

The service runs one box at a time.
It starts termination five minutes before the configured lifetime ends.
The expiry tag triggers two minutes before the lifetime ends.
An unconfirmed termination blocks the next box.
The service's `ExecStopPost` command repeats cleanup after a failure.
It saves an error and removes large inputs when an interrupted worker leaves no final result.

The ledger reserves compute at the type's maximum Spot price for the booked lifetime.
The booking includes the estimated S3 LIST, root disk, and IPv4 costs in the selected region.
It counts completed costs and open reservations against the same trial ID.
It stops before the next reservation would exceed USD6.
A restart cannot increase the trial's saved budget.
The ledger uses the estimate until bill data establishes the completed cost.

`gpu_size_trial_root_gib=100` estimates space for the driver, runtime, archive extraction, and two runs.
This size is an estimate, rather than a measured closure requirement.
Regions that meet the offer rules remain eligible regardless of their estimated extra cost.

Each machine runs every selected test twice with zero retries.
The report retains both statuses, wall times, and largest-process peak RSS values.
Different statuses on one machine mean `flaky`.
A flaky natedev test makes the comparison `inconclusive`.
Missing measurements mean `incomplete`.

## Prepare the separate Hana workload

Only the user runs these commands.
Hana setup does not change the merge-gates stack.
The setup command needs no active target or slot capacity.
`enabled=on` in `hana_aws.conf` enables placement.

1. Build the reviewed image: `nix build /etc/nixos#nixosConfigurations.aws-hana.config.system.build.images.amazon --out-link RESULT`.
2. Run `scripts/aws_target/deploy.py hana-image --image RESULT` to read the local image plan.
3. Run `scripts/aws_target/deploy.py hana-image --image RESULT --approve-resources`.
4. Run `scripts/aws_target/deploy.py prepare --workload hana`.
5. Run `scripts/aws_target/deploy.py hana-setup` to read the local resource summary.
6. Run `scripts/aws_target/deploy.py hana-setup --approve-resources` after resource approval.
7. Confirm that the command reports a stopped box.

After you confirm Hana is stopped, run `deploy.py hana-release-unknown-stop --approve-release` to record your approval. The command makes no AWS call.
Hana refuses claims until the controller confirms the stop. If the controller finds Hana running, it stops Hana first.
Run `deploy.py hana-release-unknown-stop` again to check for `already released`.

`hana-image` converts the image to a raw disk and uploads it to one EBS snapshot with coldsnap.
Coldsnap applies the cost tag with `--tag Key=...,Value=...` during the upload.
`image_upload_tool` names the coldsnap package.
`image_upload_timeout_s` bounds each long stage, including the snapshot wait.
`image_wait_interval_s` sets the minimum interval between snapshot checks.
The command uses `max(image_wait_interval_s, ceil(image_upload_timeout_s / 255))` as the interval.
Coldsnap uses `image_upload_timeout_s // interval` attempts within that wait bound and its 255-attempt limit.
The defaults use a 15-second interval and 240 attempts.
The command saves the image name and snapshot ID as a pending registration before it waits for the snapshot.
The command registers the snapshot as an x86_64 image that requires IMDSv2.
The registration applies the cost tag only to the image.
It selects the public subnet of the gate VPC in `availability_zone`.
It saves the image, owner, VPC, and subnet in the local `hana/image.json` record.
An empty `ami_id`, `ami_owner_id`, `vpc_id`, or `subnet_id` in `config/hana_aws.conf` uses only a complete registration record.
A rerun with the same image build finds the registered image by name and does not upload again.
If AWS has no image with that name, a rerun waits for the saved pending snapshot and registers it.
Without a matching pending record, the command checks snapshots owned by the account with a description equal to the image name.
It saves one completed or pending snapshot as the pending record, then waits for it and registers it.
It refuses multiple matching snapshots or a snapshot in state `error` and reports the count and states.
It uploads a new snapshot only when no snapshot matches.
A wait failure or registration failure keeps the pending record for the next run.

The local resource summary makes no AWS call.
`hana-setup --plan` uses the read-only plan identity to check root replacement for an existing box.
Approved setup uses the existing encrypted admin session and progress display.
It reserves compute and storage costs before requesting resources.
Setup permission does not enable command permission.
The separate stack creates the launch template, security group, private control bucket, and scaler policy.
Setup reads Spot prices and skips candidates with no price or a price above the ceiling.
It tries the configured type in the registered subnet first when that price qualifies.
It then tries eligible fallback types and subnets in order of price.
If every launch fails, rerun approved setup to use the same stack.
Setup creates the encrypted data volume in the zone of the successful launch.
It saves the instance, Spot request, and data volume identities in `hana/setup.json`.
The root disk keeps its data while the box is stopped. AWS deletes the root disk when the box is terminated.
The Spot request is persistent and uses interruption behavior `stop`.
Setup confirms the instance, request, and stopped state before registering the lifecycle controller.
Repeat approved setup after a timeout to continue an eligible launch or confirm the instance stopped.
An expired reservation cannot authorize a pending launch.
Setup skips the Spot price check if it already has the instance ID.
Setup can change the ceiling on the saved stack after AWS refuses all launch requests.
Other resource changes require a separate replacement review.
If setup finds a legacy instance in the stack, run `deploy.py down --workload hana --approve-destroy` first.
Teardown checks for a pending launch or disk creation before it deletes anything.
If AWS does not confirm a pending request within `intent_lookup_timeout_s`, run approved teardown again.
Approved teardown cancels the Spot request, terminates the instance, then deletes the data volume and stack.

Before a launch, setup checks current Spot prices for the eligible instance types and subnets.
If all priced candidates exceed the ceiling, setup shows the cheapest candidate.
Setup gives a `/tune` command when the effective ceiling key is editable.
If the configuration rejects the command, setup reports the error and the suggested ceiling.

If setup gives a `/tune` command:

1. Run the displayed `/tune` command.
2. Run `deploy.py prepare --workload hana`.
3. Run `deploy.py hana-setup --approve-resources`.

The image must include the independent Hana guard, watchdog, data mount, and root receiver.
The NixOS build installs the guest files from `hana_render.py`.
The image must start the guard and receiver on every boot.
The receiver reads the current user data through IMDSv2 on every boot.
Normal first-boot user-data execution does not provide this behavior.
The image must block IMDS access from every non-root user.
The root receiver uses runtime signed object URLs, rather than guest AWS credentials.
The image must initialize the new data disk once and mount its retained filesystem before tool setup.
It must identify the `/dev/sdf` attachment correctly on NVMe instances.
The image must include Python, TLS trust, the unprivileged `hana-runner` user, and the reviewed systemd resource bounds.
Do not install AWS credentials, repository credentials, SSH keys, or a broad instance role.
No `/etc/nixos` file changes are part of this repository change.

The scaler policy grants these actions:

1. `ec2:StartInstances` and `ec2:StopInstances` for Hana-tagged instances in this deployment.
2. `ec2:ModifyInstanceAttribute` for only their `userData` attribute.
3. `ec2:DescribeInstances`, `ec2:DescribeSpotInstanceRequests`, and `ec2:DescribeInstanceAttribute` for lifecycle reads.
4. `s3:GetObject` and `s3:PutObject` for only this deployment's control objects.

EC2 describe actions need a wildcard resource.
The [EC2 IAM reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ec2.html) defines the action resources and attribute condition.
The [Spot request status reference](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-request-status.html) defines the interruption status codes.
A stopped instance does not prove that a lost start request has settled.
The provider retains that uncertain operation until it can confirm an outcome.
It never repeats an uncertain start automatically.

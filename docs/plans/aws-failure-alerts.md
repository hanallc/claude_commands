# AWS failure alerts (List 2864)

## Sources and current alerts

1. **Launch problem, alert 70.** `GateWorker.record_launch` writes `result`, `error_code`, `region`, and `instance_type` in `scripts/aws_target/cloud_gate.py:1503–1523`.
   The worker records replies and exceptions at `scripts/aws_target/cloud_gate.py:2063–2099`. It confirms recovered launches at lines 1687–1706.
   The writer selects `cloud-gate-launches.jsonl` or `cpu-gate-trial-launches.jsonl` at lines 399–411.
   Alert 70 reads the cloud gate journal from the existing minute sample. It sends once per open cause, which a person clears.
   Its registry row is at `scripts/alerts/registry.py:407–410`. Its sender and manual cause workflow are documented at `docs/as-built/builds-aws-target.md:825–862`.
   The installed `alerts.conf` showed `off=none` on Dec 15 HKT, so alert 70 was on.
   When 70 is off, the watch still records causes and removes pending notices (`scripts/aws_target/launch_watch.py:266–282`).
   Any change to turn alert 70 on requires nate's approval.
2. **Cost read failed, alert 73.** The tick child writes `aws_target: account refresh unavailable: <exception type>` at `scripts/aws_target/aws_target.py:1159–1167`.
   That catch includes local errors. Use the actual Cost Explorer fetch outcome at `scripts/aws_target/ledger.py:6790–6827`.
   The ledger saves failed reads and notice state at `scripts/aws_target/ledger.py:6853–6917`. The saved `failure_streak` is a Boolean at lines 1605–1619.
   Alert 73 currently sends on the first paid read failure. It sends once per streak and clears on the next good read.
   Change alert 73 because it already represents this streak and routes to the same duty.
3. **Service restart, proposed alert 77.** Systemd owns `NRestarts` for the user unit `aws-target.service`.
   `/etc/nixos/modules/linux/aws-build.nix:16–21` starts `aws_target.py serve` and sets `Restart = "on-failure"`.
   The supervisor logs a code-change exit at `scripts/aws_target/aws_target.py:1199–1202`. It logs bounded tick failures at lines 1208–1212.
   The AWS registry rows at `scripts/alerts/registry.py:362–411` have no restart alert for this unit.
   Alert 40 covers agent session restarts. `scripts/aws_target/gate_fork_server.py:74` routes notices for the gate fork server.
   Read the count at supervisor startup with `systemctl --user show --property=NRestarts,MainPID -- aws-target.service`.
   Accept a nonnegative count only if `MainPID` matches the running supervisor.

### Launch classification

Use `result=refused` with a region and instance type as evidence of a failed launch.
Use the classification shared by the AWS page and `scripts/aws_target/launch_evidence.py:12–41, 63–86`.

| Evidence | Rule |
| --- | --- |
| `GATE_ZONE_REFUSALS` at `scripts/aws_target/ledger.py:65` | Skip `InsufficientInstanceCapacity`, `InsufficientSpotCapacity`, and `SpotMaxPriceTooLow`. These describe offers the worker cannot use. |
| `QUOTA_REFUSALS` at `scripts/aws_target/run_cost.py:87, 981` | Skip `MaxSpotInstanceCountExceeded` and `VcpuLimitExceeded`. The pool has no quota room. |
| `OtherLaunchRefusal` or an unknown code on a `refused` row | Count `Blocked`, authorization errors, service errors, and the other codes in this category. A `refused` row with an empty code also counts. |
| A confirmed launch for the same region and type | Clear the streak. Require a confirmed instance in the reply or during recovery. |
| `fallback`, `finished`, `expired`, or `spot-interrupted` | Leave the streak open. These rows describe a route or a later outcome. |

The launch worker can try another offer after `Unsupported` or an invalid instance type (`scripts/aws_target/cloud_gate.py:506–509`).
These codes count because the AWS page classifies them as `OtherLaunchRefusal`.
A switch that stops a launch before a request supplies no launch failure.
A path that reports a refusal only in its result file needs a launch journal row to enter alert 70.

## Send points and text

| Number | Alerts page name | Starts | Repeats | Clears |
| --- | --- | --- | --- | --- |
| 70 | AWS launch problem | First launch failure outside capacity, quota, or price limits | Once per region and type per streak | Confirmed launch in that region and type |
| 73 | Cost read failed | Second consecutive failed AWS cost read | Once per streak | Next good cost read |
| 77 | AWS service restarted | `NRestarts` increases | Once per observed increase | The service completes a tick |

1. **Alert 70.** After the journal append, start the existing launch watch to process the new row.
   Use its saved cursor to process rows in order. Use a cursor for each journal that supplies alert evidence.
   Require `launch_confirmed` on a success row. The current writer can record `launched` before it validates the reply.
   Send `AWS failed to launch <type> in <region> (<error code>). Check the launch log.`
   Use a safe error code or `unknown code`. List the active region and type pairs in the one Alerts page row.
2. **Alert 73.** Count one scheduled Cost Explorer fetch after its request attempts and pages end. Count a terminal failure only if a request started.
   Skipped, deferred, cached, and capped reads supply no outcome. A manual probe also supplies no outcome for this alert.
   Write the counter under the existing account refresh lock. Submit urgent delivery on the second failure in that tick.
   Dispatch with the existing `systemd-run --user --no-block` pattern in `scripts/aws_target/launch_watch.py:243–249`.
   Start delivery outside the tick so its deadline cannot stop the sender. Use `--urgent` and the existing sender timeout.
   Send `Two consecutive AWS cost reads failed. Switch AWS off now. Check the aws-target.service journal.`
3. **Alert 77.** Process the systemd count at supervisor startup before the first tick.
   Send `aws-target.service restarted. NRestarts is <count>. Check the service journal.`
   Use the existing service path to resume pending delivery after a restart.

Use `switch.allowed` and the current sender timeout. Update active records even when the switch silences delivery.
Use `active.record` and `active.clear` as in the CPU gate image alert (`scripts/aws_target/aws_target.py:601–655`).
Show the notice, time, action, and delivery status in the Alerts page details.
Use the existing minute sample to recover a missed launch watch start. Use the existing tick path to recover a missed cost notice start.
Each new event starts from its source. The existing service and sample provide recovery without an added schedule.

## Repeat and clear rules

1. **Launch.** Save active streaks by region and type in the existing `aws-launch-problems.json`.
   Open a streak only on the first failure. Later failures update it. A confirmed launch clears the matching entry.
   Clear alert 70 when the last pair clears. Keep the manual cause list for mark and clear operations.
   Replace the old per-cause sender with the streak sender. Start from the journal cursors at rollout and send for new streaks only.
2. **Costs.** Save the consecutive failure count with the existing cost read notice state. Keep recording the failure history from the first failure.
   A fresh scheduled read clears the count and alert 73. A third failure in an open streak sends no new notice.
   Carry forward a confirmed delivery for a streak that was open at rollout. Count new scheduled outcomes for any unconfirmed legacy streak.
3. **Restart.** Save the last count and boot identity in the AWS target state directory.
   Begin at zero on a new boot or a counter reset. Send once on each observed increase, including a jump of several counts.
   An unreadable count leaves the last sample in place. Log the read fault.
   Clear alert 77 on the current supervisor's first tick with status 0. Keep the count for the next comparison.

Save state before submitting delivery. Reuse the launch and cost state locks for those alerts.
Use a state lock for 77. Use one send lock per alert so launch delivery cannot delay the urgent cost notice.
Claim the current token under the state lock. Release that lock before calling the sender.
Keep the same `--once-per-key` key after an unconfirmed send. A clear cancels an unclaimed notice.
Record an accepted queued message as queued. Recover pending notices through the existing service and watch paths.

## Role

Alerts 69, 70, and 73 use `DutyRoute("aws_target", "notification_recipient")`.
The installed value is `aws-notices`. The staff snapshot on Dec 15 HKT showed bob as its current holder.
Use the same route for alert 77. The Alerts page shows the current duty holder.
At send time, `duty_alert.configured` resolves the holder from the staff snapshot (`scripts/production/duty_alert.py:39–55`).
Use `Recipient.address` and `Recipient.message` for delivery. The existing fallback names a missing duty to the console owner.

## AWS page read alert (alert 69)

Alert 69 already uses the `aws-notices` duty. It groups failed or recovered reads during publication (`scripts/alerts/aws_reads.py:69–95`).
On Dec 11 and Dec 15, two reported notices each listed 11 image storage reads as `failed: other`.
The reports placed both runs outside the live publisher. The live record showed no failure.

### Show the error beside the cause

`read_failure` classifies permission, credentials, and timeout. Its final branch returns `other` (`scripts/aws_target/aws_target.py:106–122`).
`_read_image_region` passes six exception types through it (`scripts/aws_target/aws_page.py:1124–1127`).
These are `AwsUnavailable`, `OSError`, `ValueError`, `KeyError`, `TypeError`, and `subprocess.SubprocessError`.
Render the cause and a safe diagnostic in the alert 69 notice.
For an AWS response use the code from the parsed AWS CLI header. For a local error use the exception class name.
Use the wrapper class when an AWS error has no valid code. Keep the known operation for a permission failure.
For example, show `missing permission (AccessDenied, ec2:DescribeImages)` or `other (ValueError)`.
Build this detail from those fields only. Keep raw exception text out of the notice, saved alert text, and page detail.

### Cause of the private notices

`aws_reads.deliver` checks only the path name (`scripts/alerts/aws_reads.py:100–120`).
A run that mounts a private folder at the live path passes that check.
`send_notice` always uses the live duty and starts the real sender when delivery is enabled (`scripts/alerts/aws_reads.py:31–40`).
The sender of the 10:09 notice is unknown.
The hourly publish (`scripts/buildlog/cli.py:251–269`) and a manual publish in a sandboxed shell are possible sources.
`launch_reader` starts the reader through `systemd-run` with state overrides (`scripts/lib/main_publish.py:137–155`).

### Pass the sender explicitly

Follow the List 431 rule that tests never reach a live route.
Pass the sender through `publish_configured`, `publish`, and `aws_reads.deliver`.
Use a private collector by default. The collector records notices locally without resolving the live duty or starting the real sender.
Select the sender from the argument even when the folder appears to be live.
Pass the live sender only from these production entry points.

1. The hourly AWS page publish in `scripts/buildlog/cli.py`.
2. The production calls to `publish_configured` in `scripts/review_links/serve.py`.
3. The `scripts/aws_target/aws_page.py publish` CLI when invoked with `--notice-route=live`.

Use the live CLI route in the production post-push hook. A manual CLI publish uses the default route.
Pass `--notice-route=private` from `launch_reader` to the AWS page subprocess, including through `systemd-run`.

### Option for bob and nate

Before live delivery, compare the directory device and inode with the host view.
Refuse live delivery if the host view is unavailable or the directory differs.
This option needs nate's approval and is outside this fix.

## New names for bob to review with nate

1. Add alert 77, `AWS service restarted`. Reuse alerts 69, 70, and 73 and their switch numbers.
2. Add `launch_confirmed` to success rows, `streaks` to the launch watch state, and `consecutive_failures` to the cost read notice state.
3. Add `aws-service-restart-alert.json`, `aws-service-restart-alert.lock`, and `aws-service-restart-alert.send.lock` in the AWS state folder.
4. Add `cost-read-notice.send.lock` and a `deliver-cost-read-notice` entry point in `aws_target.py`.
5. Add the `notice_sender` argument and the `--notice-route` CLI option with values `private` and `live`.

## Tests

1. Exercise alert 70 with capacity and quota skips, non-capacity errors, different region and type pairs, and confirmed success.
   Check that the first failure sends, repeats do not, and a failure after clear sends again.
   Check that the former per-cause sender does not deliver a second notice.
2. Exercise alert 73 with failed, skipped, and good scheduled reads. Restart the process between the first and second failures.
   Check that the second failure starts urgent delivery in that tick. Check a third failure, a clear, and a new streak.
3. Exercise alert 77 with zero, an increase, the same count, a reset, and a failed property read.
   Check that a good tick clears the row and that a later increase sends again.
4. Test concurrent delivery and retry after an unconfirmed send. Change the fixture duty holder and check the next recipient.
5. Check alert 69 with a safe AWS code, a local exception class, and raw error text containing sensitive data.
   Publish a fixture with failed reads at the apparent live path. Check that the private collector records the notice.
   Verify that the publish starts no real sender and resolves no live duty.
   Stub the live sender and check that each production entry point passes it to the publisher.
   Verify that `launch_reader` passes the private route to the subprocess.

## Size

| Files | Approximate lines |
| --- | ---: |
| `scripts/aws_target/cloud_gate.py` and `launch_watch.py` for alert 70 | 95 |
| `scripts/aws_target/ledger.py` and `aws_target.py` for alerts 73 and 77 | 140 |
| `scripts/aws_target/aws_target.py` and `aws_page.py` for alert 69 error details | 35 |
| `scripts/alerts/aws_reads.py` and `scripts/aws_target/aws_page.py` for explicit alert 69 routing | 45 |
| `scripts/buildlog/cli.py`, `scripts/review_links/serve.py`, `scripts/lib/main_publish.py`, and `.claude/config/post_push.sh` for route selection | 20 |
| `scripts/alerts/registry.py` for the two revised rows and restart row | 15 |
| Alert cases in `scripts/aws_target/test_launch_watch.py`, `test_ledger.py`, `test_aws_target.py`, `test_aws_page.py`, and `scripts/alerts/test_aws_reads.py` | 225 |
| Route checks for the hourly publish, console, CLI, and subprocess launcher | 45 |
| `docs/as-built/builds-aws-target.md` for the new behavior | 25 |

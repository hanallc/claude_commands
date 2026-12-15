# AWS failure alerts (List 2864)

## Sources

1. **Launch failure.** `GateWorker.record_launch` writes `result`, `error_code`, `region`, and `instance_type` in `scripts/aws_target/cloud_gate.py:1503–1523`.
   The launch worker records the reply at `scripts/aws_target/cloud_gate.py:2063–2078` and exceptions at `scripts/aws_target/cloud_gate.py:2088–2099`.
   The writer selects `cloud-gate-launches.jsonl` or `cpu-gate-trial-launches.jsonl` at `scripts/aws_target/cloud_gate.py:399–411`.
   The worker can confirm an earlier launch during recovery at `scripts/aws_target/cloud_gate.py:1687–1706`.
2. **Cost read failure.** The tick child writes `aws_target: account refresh unavailable: <exception type>` to the service journal at `scripts/aws_target/aws_target.py:1159–1167`.
   That catch also covers local errors. The read outcome comes from `CostLedger._read_cost_explorer` at `scripts/aws_target/ledger.py:6790–6827`.
   The ledger saves each failed read and a pending or delivered notice at `scripts/aws_target/ledger.py:6853–6869`.
   The saved `failure_streak` in `scripts/aws_target/ledger.py:1605–1619` is a Boolean. The new alert needs a count of consecutive failures.
3. **Service restart.** Systemd owns `NRestarts` for the user unit `aws-target.service`.
   `/etc/nixos/modules/linux/aws-build.nix:16–21` starts `aws_target.py serve` and sets `Restart = "on-failure"`.
   The supervisor logs a code-change exit at `scripts/aws_target/aws_target.py:1199–1202`. It logs bounded child failures at `scripts/aws_target/aws_target.py:1208–1212`.
   Read the restart count at supervisor startup with `systemctl --user show --property=NRestarts,MainPID -- aws-target.service`.
   Use the sample only if `MainPID` matches this supervisor. Parse `NRestarts` as a nonnegative integer.

### Launch classification

Use `result=refused` with a region and instance type as evidence of a failed launch.
`scripts/aws_target/aws_page.py:675–682` uses the shared classifier in `scripts/aws_target/launch_evidence.py:12–41, 63–86`.
Use its `NormalLaunchRefusal` and `OtherLaunchRefusal` categories for the journal rows.

| Evidence | Rule |
| --- | --- |
| `GATE_ZONE_REFUSALS` in `scripts/aws_target/ledger.py:65` | Skip `InsufficientInstanceCapacity`, `InsufficientSpotCapacity`, and `SpotMaxPriceTooLow`. These describe an offer the worker cannot use. |
| `QUOTA_REFUSALS` in `scripts/aws_target/run_cost.py:87, 981` | Skip `MaxSpotInstanceCountExceeded` and `VcpuLimitExceeded`. The pool has no quota room. |
| `OtherLaunchRefusal` or an unknown code on a `refused` row | Alert on `Blocked`, authorization errors, service errors, and the other codes in this category. An empty code on a `refused` row also counts. |
| A confirmed launch for the same region and instance type | Clear the streak. The worker confirms one usable instance in the reply or finds it during recovery. |
| `fallback`, `finished`, `expired`, or `spot-interrupted` | Leave the streak as it is. These rows describe a route or a later outcome. An off switch that stops a launch also leaves the streak as it is. |

`capacity_error` in `scripts/aws_target/cloud_gate.py:506–509` also lets the worker try another offer after `Unsupported` or an invalid instance type.
These codes still count as failures for this alert because the AWS page classifies them as `OtherLaunchRefusal`.
The launch journal has `refused` rows for errors. The classifier reads `Blocked` from `error_code`.
The AWS page also accepts some fallback evidence. Route fallback rows can lack a region and instance type (`scripts/aws_target/cloud_gate_run.py:838–856`).
This design uses launch request rows. A GPU path that reports a refusal only in its result file needs a launch row to enter this alert.

## Send points and text

| Alert | Send point | Notice |
| --- | --- | --- |
| 75 | Process the new row in `write_launch_row` after the journal append. Pass launch confirmation from the worker for a success row. | `AWS failed to launch <type> in <region> (<error code>). Check the launch log.` |
| 76 | Process the failed scheduled read inside the account refresh path at the final fetch outcome. Submit delivery when the count reaches two. | `Two consecutive AWS cost reads failed. Switch AWS off now. Check the aws-target.service journal.` |
| 77 | Process `NRestarts` at `serve` startup before the first tick. Submit delivery when the count increases. | `aws-target.service restarted. NRestarts is <count>. Check the service journal.` |

Use an approved error code or `unknown code` in alert 75. Omit raw AWS errors from all notices and page details.
The current writer can record `launched` before it validates the reply. Require the confirmed success signal before clearing a streak.
Process row order under the existing journal lock, then release it before submitting delivery.

For alert 76, count a scheduled Cost Explorer fetch that made a request and returned a terminal failure.
Count one fetch after its request retries and pages. Count an expired request if it started.
A skipped, deferred, or capped read leaves the count as it is. A manual probe also leaves it as it is.
Record the outcome while the account refresh lock orders the reads.
Submit the urgent notice before the existing failure notice can use the tick's remaining time.
Use the existing `systemd-run --user --no-block` pattern in `scripts/aws_target/launch_watch.py:243–249` for delivery outside the tick.
Submit on the second failure in the same tick. Use the existing sender timeout and `--urgent`.
Each source submits its event directly. The existing service resumes pending delivery at startup and after a tick exits.
Use the current service interval for ticks and the current sender timeout for delivery.

Follow the duty and switch path in the hours gap sender (`scripts/aws_target/aws_target.py:432–454, 684–699`).
Follow CPU gate image alert 68 for active records (`scripts/aws_target/aws_target.py:601–655`).
Put the three rows in the AWS section of `scripts/alerts/registry.py`.
Use `switch.allowed` for delivery. Update the active record even when the switch silences delivery.
Use `active.record` and `active.clear` from `scripts/alerts/active.py:37–56`.
The Alerts page uses these records for the details at `scripts/review_links/alerts_page.py:227–238`.

| Number | Alert | Starts | Threshold | Goes to | Repeats | Clears |
| --- | --- | --- | --- | --- | --- | --- |
| 75 | AWS launch failed | An AWS launch fails outside capacity, quota, or price limits | First failure | Duty holder | Once per region and type per streak | A confirmed launch in that region and type |
| 76 | AWS cost reads failed twice | An account cost read fails again | Two consecutive failed reads | Duty holder | Once per streak | The next good cost read |
| 77 | AWS service restarted | The AWS service starts again after a failure | `NRestarts` increases | Duty holder | Once per observed increase | The service completes a tick |

Use the notice text in the active details. Show the time, action, and delivery status.
For alert 75, list all active region and type pairs in its one row.
Alert 70 tracks issues until a person clears them (`docs/as-built/builds-aws-target.md:825–862`).
Alert 73 reports the first paid read failure to the duty in `notification_recipient` (`scripts/alerts/registry.py:384–386`).

## Repeat and clear rules

1. **Launch.** Create one notice at the first failure for a region and type. Later failures update the same entry.
   A confirmed launch clears that entry. Clear alert 75 when the last entry clears.
2. **Costs.** Save the first failure and send once on the second consecutive failure. Further failures stay in the same streak.
   Reset the count and clear alert 76 when a fresh scheduled read succeeds. A cached bill or tick exit alone supplies no read result.
3. **Restart.** Save the last observed count and boot identity. On a new boot or a counter reset, start from zero.
   The first positive count sends one notice. Each later increase sends one notice, even if the count jumps by more than one.
   An equal count leaves the state as it is. If systemd cannot supply the count, retain the last sample and log the read fault.
   Clear alert 77 on the current supervisor's first tick with status 0. Keep the count so the same restart cannot send again.

Keep the counters, open entries, notice tokens, and delivery results in `aws-failure-alerts.json` in the AWS target state directory.
Save each change atomically under `aws-failure-alerts.lock`. This state remains after a service restart.
Use the shared active directory only for the page record. Rebuild those records from the saved state at startup.
Record any new notice as pending before submitting delivery.

Use one sender lock per alert number. This prevents two workers from sending the same notice and lets the urgent cost notice proceed during other sends.
Claim delivery under the state lock if the token still matches the active state. A clear cancels an unclaimed notice.
Release the state lock before calling the message sender.
Use `--once-per-key` with the saved token to cover an exit after delivery but before confirmation.
If the sender confirms that it accepted a message for later delivery, show it as queued. Keep an unconfirmed notice pending with the same key.
Retry pending delivery only through an existing source or service path.

## Role

Add the `aws-failure-alerts` duty to `staff.Duty` in `scripts/production/staff.py`.
Assign it to the producer with `agents duty move aws-failure-alerts --to bob` after approval.
The staff writer saves the duty in bob's `duties` list in `~/.local/state/staff/staff.json` and enforces one current holder.
Set `failure_alert_recipient=aws-failure-alerts` in `aws_target.conf`. The setting holds a duty name.
Use `DutyRoute("aws_target", "failure_alert_recipient")` for all three rows.
At send time, `duty_alert.configured` resolves the current holder through the staff snapshot (`scripts/production/duty_alert.py:39–55`).
Use `Recipient.address` and `Recipient.message` for delivery.
The Alerts page resolves the same duty and shows the current holder's name.
If the duty has no holder, the existing route uses the console owner and names the missing duty.

## New names for bob to review with nate

1. Use the `aws-failure-alerts` duty and the `failure_alert_recipient` key in `aws_target.conf`.
2. Use alert numbers 75, 76, and 77. Use delivery keys of the form `aws-failure:<number>:<token>`.
3. Add `scripts/aws_target/failure_alerts.py` and `scripts/aws_target/test_failure_alerts.py`.
4. Add `aws-failure-alerts.json`, `aws-failure-alerts.lock`, and `aws-failure-alerts.<number>.send.lock`.
   The existing active protocol supplies `alerts/active/<number>.json`.

## Tests

1. Use fixture launch rows. Check the first failure, a repeat, success, and a new failure after success.
   Check separate region and type pairs, skipped refusals, an unknown code, and a reply without confirmed success.
2. Use fixture read outcomes. Check silence on failure one and immediate urgent submission on failure two.
   Check a third failure, a good read, and a new pair of failures. Check retries, skipped reads, and a held key.
   Restart the test process between failures and check that the second failure still sends.
3. Use fixture systemd replies. Check zero, an increase, the same count, a completed tick, and another increase.
   Check a reset, an invalid reply, and a failed tick. Check that a child failure alone cannot open alert 77.
4. Run two fixture sender processes against the same state. Check one accepted notice and safe retry after a lost receipt.
   Change the fixture duty holder. Check that the next notice and the page use the new holder.
   Exercise the three registry rows, active details, and switches.
5. Run a `bwrap` test with private state, configuration, and staff files. Stub AWS, systemd, and message delivery.
   End the second failed tick before the sender finishes. Check that delivery starts at once and continues outside the tick.

## Size

| Files | Approximate lines |
| --- | ---: |
| `scripts/aws_target/failure_alerts.py` for state and delivery | 190 |
| `scripts/aws_target/cloud_gate.py`, `aws_target.py`, and `ledger.py` for event hooks | 75 |
| `scripts/alerts/registry.py`, `scripts/production/staff.py`, and `config/aws_target.conf` for rows and routing | 20 |
| `scripts/aws_target/test_failure_alerts.py`, `test_aws_target.py`, `test_cloud_gate.py`, and `scripts/review_links/test_alerts_page.py` | 230 |
| `docs/as-built/builds-aws-target.md` and `docs/as-built/staff-accessors.md` | 25 |

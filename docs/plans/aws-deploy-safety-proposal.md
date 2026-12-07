# AWS deployment safety

Test both services before each merge. Alert bob and builds when either fails. Give the merge showrunner one command for a clean revert.

**Before live use.** Run both checks locally before AWS dispatch. Require a pass on the final tip, including settings-only merges. See `scripts/production/merge_checkpoint.py:1692`.

1. Run one `serve()` loop with the tip’s committed config. Mock the child and sleep so both real timer reads run. See `e74047694f:scripts/aws_target/test_aws_target.py:97`.
2. Start admission once with the tip’s committed config, temporary state and a private socket. Require a fresh, usable queue reply. Stub all AWS calls. See `scripts/build_queue/test_admission_service.py:16845`.

**Find a fault in minutes.** Extend alert 66 to detect failed or unexpectedly inactive services even when the queue is empty. The next sample starts about 60 seconds after the previous sample ends. See `scripts/alerts/registry.py:345` and `/etc/systemd/user/buildlog-sample.timer:6`.

- Journal each AWS tick’s commit and outcome. Report failures and overdue ticks. An intentional hold counts as a completed tick. See `scripts/aws_target/aws_target.py:766,800` and `config/aws_target.conf:123,127`.
- Flag a missing or overdue admission pass using the `written_at` field in `queue.json`. Only a completed pass writes it. A queue move can refresh the view independently. See `scripts/build_queue/admission_service.py:5298,10327` and `scripts/build_queue/queue_snapshot.py:47`.
- Send the fault and last healthy commit in the detecting sample. Retry each pending recipient with the same outage key each sample. Only `SENT` or a receipt for that recipient confirms delivery. A `QUEUED` result stays pending. See `scripts/buildlog/machine_watch.py:472` and `scripts/message/send.py:88,94,102`.

**One-step rollback.** The merge showrunner runs the proposed `merge_checkpoint.py revert <bad-commit>` to undo a whole change. The command gates the revert on current main, using the first parent for a merge. A conflict or failed gate stops publication. After landing, it clears any restart limit and restarts the affected AWS service or reloads admission. It verifies a fresh tick and admission pass.
**Limit during an outage.** The List 2521 local gate needs admission. If admission is down, the command tries `reset-failed` and `start` on its socket and service. The same installed code runs again. If startup still fails, the command reports the blocked gate and stops before publication. See `scripts/build_queue/first_step.py:203`, `scripts/build_queue/admission_client.py:2328` and `/etc/nixos/modules/linux/development.nix:182`.

**December 7 (EST).** At 05:34:05, merge `76e2460371` reached main. Startup failed because `number()` required `# range:` for two settings marked `# whole:`. The old tick test skipped `serve()`. The proposed test catches the mismatch in seconds. See `~/.claude/.git/logs/refs/remotes/origin/main:518`, `76e2460371:scripts/aws_target/aws_target.py:801,804`, `76e2460371:config/aws_target.conf:122,126`, `76e2460371:scripts/lib/conf.py:776` and `76e2460371:scripts/aws_target/test_control.py:883`.
The service hit its restart limit at 05:34:12 and 10:03:11. Bob’s watch counted account-read errors and missed startup failures. The proposed check would detect the outage in the sample that began at 05:35:10. Delivery could follow later. See the `buildlog-sample.service` user journal and `~/rust/hanadocs/bob/study/synthesis.md:11437`.
**December 7 rollback limit.** Reverting `76e2460371` on `69fc54745e` conflicts in `config/aws_target.conf` after the approved tune from 5 to 60 seconds. An earlier clean revert would restore the retired Hana target. Repair `e74047694f` changes both readers to `whole()` and preserves both decisions. See `f4e06627a5:config/aws_target.conf:123` and `e74047694f:scripts/aws_target/aws_target.py:801,804`.
The offline checks cover startup only. Nate authorized local fallback at 11:21 after AWS-only policy blocked the fix. Local setup failed before module one. Test setup repair `ade8fe65a2` with AWS repair `e74047694f` on the same local gate tip. See `ade8fe65a2:scripts/lib/build_folders.py:1216` and `~/rust/hanadocs/bob/study/synthesis.md:11440,11444,11448,11449`.

## Decisions for nate

| Nate’s choice | Recommendation | Estimated time, AWS cost and merge wait |
| --- | --- | --- |
| AWS startup | Require one `serve()` loop with committed config on every final tip. | Both checks together target ≤10 s per tip, $0 AWS, ≤10 s added wait. |
| Admission startup | Require a usable private socket reply from the same tip. | Part of the combined startup estimate. |
| Unit state | Extend alert 66 to check `aws-target.service` and `build-admission.service` at each sample (`OnUnitInactiveSec=60s`). | Seconds per sample for all watch checks, $0 AWS, no merge wait. |
| AWS tick deadline | Use `refresh_interval_s=60` plus `refresh_timeout_s=45` (105 s). | Included in watch cost. |
| Admission pass deadline | Use the longest of `running_pass_seconds=5`, `waiting_pass_seconds=1`, `min_pass_gap_seconds=0.25`, plus `query_timeout_seconds=0.5` (5.5 s). See `config/build_admission.conf:136,139,143,150`. | Included in watch cost. |
| Idle AWS lane | For eligible waiting work, set `excluded_notice_seconds.claude-aws=180` (currently inherits `excluded_notice_seconds=3600`). | Included in watch cost. |
| Delivery | Attempt in the detecting sample. Require confirmed delivery to bob and builds separately. | Local sends, retry each sample, no merge wait. |
| Rollback | Add the showrunner’s `revert` command. Use the List 2521 local lane when AWS is off. | One gate plus restart. Local $0 AWS. One 20-minute AWS attempt costs about $0.29 at $0.80/h plus $0.02. See `config/build_targets.conf:130` and `config/cloud_gate.conf:175,196`. |

Not recommended: staged release. Two dedicated AWS jobs take about 10 minutes and cost about $0.17 at five minutes each, before retries or paid reads.

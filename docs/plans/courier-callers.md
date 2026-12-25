# Callers of the sender (List 6211, part 2)

> **Status: inventory for review.** No code, route or hook changed.
> **Line numbers** refer to `~/.claude` main at `3e2d511956`. Paths start in `scripts/`, except where a path says otherwise.
> **Accepted by `cargo-courier send`:** `--to`, `--from`, `--text`, `--file`, `--urgent`, `--summary`, `--human`, `--machine`, `--here`, `--timeout`, and text on the standard input. It refuses each other option, `--to user`, `uds:` and `worker:`.

## Result

| Group | Places | Meaning |
| --- | --- | --- |
| 1. Move first | 29 | Uses only accepted options |
| 2. Move after a small change | 83 | Uses a repeat key or `--recipient-kind` |
| 3. Needs a design | 43 | Review delivery, broadcast, delivery ID, owner generation or closed-worker check |
| 4. Stays | 27 | Sends to the phone of nate, or removes such a push |
| 5. Mailbox work | 29 | Starts a release, a retry or a removal, or changes saved state. It writes no new message through the command. |
| Shared builders | 11 | Pass the options of their callers |

No caller uses a shortened option. A search of 235 files found none.

## Recommendation

**Put one check in `send.py` instead of a move of 126 callers before the first transfer.**

For a transferred recipient, `send.py` keeps its own option rules and then gives the text to `cargo-courier send`. It writes no mail of its own for that recipient. Then:

- Repeat keys, review keys and delivery IDs keep their present place and rules.
- No caller can write to the old mailbox by mistake. The design needs this fence for old writers in any case (step 7, item 8).
- Callers move to the direct command later, one group at a time, for speed.

Cost: such a send starts Python and then Rust. The design excludes that path for the remote receiver and for releases, because it exceeds the limit. For ordinary senders it must be an exception that ends when the callers move. iris approved it on December 24 as a temporary exception, with these conditions: `send.py` writes no mail of its own for that recipient; the remote receiver and the releases never use this path; the cost of one such send is measured and written here. The exception ends when groups 1, 2 and 3 use the direct command.

## Before the first transfer

A transfer moves one recipient. Each program that can write to that recipient must know the new owner. The list depends on the recipient.

| Sends | Reach a test session | Reach a unit, showrunner or producer | What they need |
| --- | --- | --- | --- |
| Agent commands and written instructions | Yes | Yes | Start Rust when the recipient is transferred |
| The `SendMessage` hook | Yes | Yes | The native check first (hermes phase 5) |
| `production/broadcast.py:311-371` | Yes, with the group for all sessions | Yes | An ID for each recipient, retry after proof, and no `--announcement` |
| The remote command of `send.py` | Yes | Yes | `cargo-courier receive` |
| Releases in `message/review_hold.py:1313`, `1385`, `1840`, `1941`, `2394` | Yes | Yes | `wake` or the timers |
| Recovery after a restart: `production/staff.py:3313`, `8532` | No | Yes | `wake --mailbox` |
| Account moves: `agents/stop_resume.py:3002`, `3301`, `3536`, `5259`; `message/switch_queue.py:54` | Yes | Yes | The mailbox stays. Only the wake changes. |
| Pause, exit and rename: `agents/shutdown.py:64`, `614`, `3829`, `5895` | No | Yes | The same |
| Run results: `agents/detached_runs.py:1382`, `1573`, `3112`, `3161` | No, if it starts no run | Yes | An owner for run results. The design keeps this route with its present owner. |
| Worker results: `herdr/pass_notices.py:361`, `herdr/turn_end.py:755`, `779`, `1925` | No | Unit directors | The same |
| List notices: `production/the_list.py` | No | Yes | A key rule at the caller |
| Review pages: `review_links/change_page.py:2855-3047` and its callers | No | Yes | An owner for review delivery |
| `production/stall_watch.py:2189`, `2234`, `2805` | Refusal notices only | Yes | A staff address and a key rule |
| Duty notices | No | Each duty holder | Groups 1 and 2 |

**First recipient:** a private test session, one for each family. Only the rows with “Yes” in the second column must move for it. This fits the design, which starts with private recipients.

**First staff recipient:** a test unit with no duty, no List item, no worker and no page owner. Never start with a producer or a showrunner. Most of the rows in group 3 go there.

### One problem that a transfer exposes

cargo-courier gives `staff:<id>` and `session:<id>` two different mailboxes, also when both name the same person (hermes phase 3). Many programs read the staff row and then send to `session:<current session>`. After a transfer of the staff mailbox, their mail still goes to the old place.

Step 4 (phase `courierstaff`) changes these places to `staff:<id>`. It must be on main before the first staff transfer:

- `bevy_upgrade/upgrade_schedule.py:67` and `:89`
- `production/checkpoint_gate.py:1442`
- `production/gate.py:4786`
- `production/showrunners.py:310`, the address of a running showrunner
- `production/stall_watch.py:2499`, the parent of a unit with a prompt
- `review_links/change_page.py:979`, `2875`, `2878` (rows without a durable owner)
- `review_links/images.py:1430`, for each recipient that is not a worker

`production/update_registration.py:993` stays as it is. It writes the target of a timer, and many readers compare that text. It sends no message.

Keep `session:<id>` where the exact conversation matters: `direct/claude_worker.py:389`, `agents/stop_resume.py:3301`, `3536`, `5259`, `accounts/refusal_watch.py:1106` and `production/stall_watch.py:2009`.

## Order of the moves

1. `session_send.py`: one function selects the program for a recipient. The Rust route is off, so nothing changes. The function reads the staff row field `mailbox` (cliff, December 24). No field means the old mailbox. `cargo-courier` means a transferred recipient. Any other value stops the send with an error that names the row.
2. Change the places that send to `session:<current session>` for a staff member to `staff:<id>`. This ends before the first staff transfer.
3. Group 1. Move the callers that also have a “Saved” or “Report” class in part 1. Then move the others.
4. The broadcast.
5. Group 2. The caller keeps a repeat record with its own key and the `SEND_ID`. One shared function does this for all of them. Replace `--recipient-kind` with `staff:<id>`.
6. Group 3, after the first staff recipient works. Until then, review delivery, run results and repeat keys keep their present owners and code.

## The mailbox field: rules of cliff, December 24

1. Resolve a name to its staff row first. The field applies only to mail for `staff:<id>`. A `session:<id>` or `codex:<id>` address follows the route switch of its family.
2. Only the staff authority writes the field.
3. The read in `session_send.py` only selects the program. `send.py` reads the row again under the lock of the old mailbox, just before each write. The transfer command holds that lock while the staff authority writes the field.
4. The releases and the remote receiver make the same check.
5. A refusal says “transferred” and comes before any write, so the caller can start `cargo-courier send`.
6. A rollback removes the field.
7. A rehearsal uses a test staff row, not a bare session.

Rules 3, 4 and 5 are not built. They must be on both machines before the first transfer. Until then, a send with an option that only `send.py` accepts goes to `send.py` without a look at the row.

## Before a route is on: results that the callers read

morty found these points in the review of `send_result.py`. Each one must be complete before `courier.route.<family>` is `on`.

1. One test reads a real output of `cargo-courier send` with `SEND_HANDOFF`, `SEND_ID`, `SEND_STATE` and `SEND_ACTION`. It pins the order that `parse_outcome` expects.
2. `send.py` writes its header text on one line, as `cargo-courier` does. Then no text of a sender can look like a result line.
3. `handoff_wait` gives no wait for KEPT with the state `submitted`. Some callers read “no wait” as “the message arrived”. Decide each one: `production/stall_watch.py` (2260, 2290, 2711), `production/the_list.py` (7036) and `review_links/change_page.py` (2960, 3039).
4. `received` is true only for the state `confirmed`. With `submitted`, `direct/claude_worker.py` reports a failed launch and `hooks/conversation_pause.py` reports no send. The message can still arrive. Each of the two must wait for the final state, or say that the result is not known. It must not send again.
5. `handoff_wait` gives `HELD` for a KEPT result with no `SEND_HANDOFF` line, unless its state is `submitted`. For a KEPT result of `cargo-courier` that goes at once, the page then shows a hold that does not exist (hermes, December 25). A KEPT result with a state line and no `SEND_HANDOFF` line must give no hold. Decide it together with point 3.
   cliff gave the full rule on December 25 (hermes phase 8, not merged):
   - Mail that goes at once prints `SEND_STATE: submitted` when the input went out and the receipt is open. It prints `saved` when the mailbox tries again or when another task delivers it.
   - The first result of a new message prints `SEND_HANDOFF` each time that a real hold exists: `batch` for the quiet period, `resume` for a paused recipient. No line means no hold.
   - `status`, and `send` after a lost reply from the other machine, print `KEPT: the mailbox has the message` with `saved` and no `SEND_HANDOFF`. The hold is not known there. Show “saved”, not `HELD`.

## Answers of iris, December 24

1. `send.py` passes mail for a transferred recipient to Rust as a temporary exception (see “Recommendation”).
2. Review delivery, run results and repeat keys stay with their present owners for the first release.
3. `pending` gets no new command. The session start of a transferred recipient runs `cargo-courier wake --mailbox`, and the mail arrives as input.
4. A session without a staff row uses its native ID and machine as its address. The rule texts change from `uds:` to “reply to the address in the `Reply to:` line”.
5. `received` stays in `send.py` with its present owner for the first release. The crate gets no new command for it now. Condition: `send.py received NAME HH:MM` also shows a message that went through the Rust route to a transferred recipient. The source is the record that `send.py` writes when it passes the mail, or a read of the mailbox. The unit `postmaster` selects one and tells iris the way and its cost before the first staff transfer. The exception ends when the Python route is removed.

## Group 1. Move first: 29 places

Move these three last: `aws_target/gate_fork_server.py:83` runs under a systemd wait. `agents/stop_resume.py:3301` runs in the process of its caller. `agents/stop_resume.py:3536` is saved text for a later shell.

| File and line | Function | Recipient | Accepted options |
| --- | --- | --- | --- |
| `adhoc_review/simplify_report.py:69` | `send_message` | the duty holder that the adhoc_review config names (staff: address through duty_alert) | `--to` `--from` |
| `agents/stop_resume.py:3301` | `_deliver_move_prompt` | session:<identity> | `--here` `--to` `--from` `--summary` `--text` |
| `agents/stop_resume.py:3536` | `_resume_send_command` | session:<identity> | `--here` `--to` `--from` `--summary` `--text` |
| `agents/stop_resume.py:5259` | `_warn_session` | session:<id> | `--to` `--from` `--text` |
| `aws_target/aws_target.py:458` | `send_duty_notice` | duty AWS_COST_CHANGES (450) or AWS_GATE_FAULTS (687) | `--to` `--from` `--timeout` `--text` `--urgent` |
| `aws_target/gate_fork_server.py:83` | `alert_unclean_end` | configured RESTART_ALERT_KEY | `--to` `--from` `--text` `--urgent` |
| `build_queue/admission_client.py:2592` | `down_alert` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--timeout` |
| `direct/claude_worker.py:389` | `_deliver` | the new or opened Claude worker: session:<native id> | `--to` `--from` `--file` |
| `lib/prompt_ledger.py:272` | `alert` | configured alert_to | `--to` `--from` `--text` |
| `lint/folder_audit.py:941` | `main` | session:<maker> | `--to` `--from` `--text` |
| `lint/sweep.py:7177` | `sweep_unused_folders_all_machines` | duty BUILD_FOLDER_SWEEP_ALERTS | `--to` `--from` |
| `message/failed_lookup.py:211` | `send_notice` | notice_owner: the director, parent showrunner or duty holder of the sender | `--to` `--from` `--text` |
| `production/after_merge_gate.py:73` | `run_gate` | the showrunner of the production; for red or blocked also the unit; a producer for a bypass (land_queue.order_producer) | `--to` `--from` `--text` `--urgent` |
| `production/after_merge_gate.py:81` | `run_gate` | the same recipients as line 73 | `--to` `--from` `--text` `--urgent` |
| `production/after_merge_gate.py:142` | `retry_placement` | the same recipients as line 73 | `--to` `--from` `--text` `--urgent` |
| `production/broadcast.py:374` | `send` | a session address that the caller gives | `--to` `--from` `--text` |
| `production/checkpoint_gate.py:1442` | `send_result` | the unit, its showrunner and, with a bypass, the producer; staff.snapshot gives each row, and the address is session:<current session> | `--to` `--from` `--text` `--urgent` |
| `production/gate.py:709` | `tell_memory_stop` | the holder of the GATE_ALERTS duty (staff: address through duty_alert) | `--to` `--from` `--text` |
| `production/gate.py:3864` | `merge_checkpoint` | the holder of the change_record_alert_recipient duty (staff: address) | `--to` `--from` `--text` |
| `production/merge_checkpoint.py:2751` | `install` | the holder of the change_record_alert_recipient duty (staff: address) | `--to` `--from` `--text` |
| `production/merge_checkpoint.py:3062` | `deliver_gate_result` | the showrunner of the production; for red or blocked also the unit; a producer for a bypass | `--to` `--from` `--text` `--urgent` |
| `production/merge_checkpoint.py:6794` | `send_showrunner_message` | a showrunner: the address that the showrunners.py address command prints (staff:<id> or its session target) | `--to` `--from` `--text` `--timeout` `--urgent` |
| `production/unrouted_alert.py:157` | `_notify` | the alert recipient from the config value unrouted_alert_recipient; duty_alert.configured gives its address | `--to` `--from` `--text` |
| `production/worker_capacity.py:355` | `_send` | the parent of the worker (bare staff ID, line 468) or the "faults_to" duty holder (line 480) | `--to` `--from` `--text` |
| `review_links/change_page.py:2875` | `send_to_staff` | session:<current session> of a LegacyOwner, for a send with no key | `--to` `--from` `--text` |
| `review_links/change_page.py:3010` | `send_message` | the address that the caller gives, for a send with no key | `--to` `--from` `--text` |
| `style/style_sync.py:967` | `handoff_notice` | the parent address | `--to` `--from` `--text` `--timeout` |
| `style/style_sync.py:1054` | `wake_waiters` | the address of the waiting unit | `--to` `--from` `--text` `--timeout` |
| `whoami/quota_alert.py:784` | `_fyi.command (inner function)` | duty no_worker_mode_fyi | `--here` `--to` `--from` `--text` |

## Group 2. Move after a small change: 83 places

| File and line | Function | Recipient | Accepted options | Refused options |
| --- | --- | --- | --- | --- |
| `accounts/accounts.py:9874` | `_send_launch_warning` | duty ACCOUNT_LAUNCH_WARNINGS | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `accounts/refusal_watch.py:1106` | `_continue_session` | session:<conversation id> | `--to` `--from` `--summary` | `--key` `--repeat-minutes` |
| `agents/detached_runs.py:1382` | `_send_late_notice` | staff:<id> | `--to` `--from` `--summary` `--text` | `--key` `--once-per-key` |
| `agents/shutdown.py:614` | `_message` | staff ID, session:<id> or codex:<id> | `--to` `--from` `--summary` | `--recipient-kind` `--key` `--once-per-key` |
| `agents/shutdown.py:5895` | `rename_send_notice` | each recipient in the pending rename list | `--to` `--from` `--summary` | `--key` `--repeat-minutes` |
| `agents/stop_resume.py:5150` | `_send_test_notice` | duty ACCOUNT_FAULTS | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `agents/stop_resume.py:5246` | `_early_exit` | the showrunner name | `--to` `--from` `--text` | `--key` |
| `agents/stop_resume.py:7582` | `move_member` | the parent showrunner name or the requester | `--to` `--from` `--text` | `--key` |
| `alerts/aws_reads.py:47` | `send_notice` | configured notification_recipient (staff) | `--to` `--from` `--timeout` `--text` | `--key` `--once-per-key` |
| `alerts/github_sign_in.py:23` | `_send` | duty UNROUTED_ALERTS (duty_alert.recipient) | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `aws_target/aws_target.py:1315` | `deliver_service_restart` | configured notification_recipient | `--to` `--from` `--timeout` `--text` | `--key` `--once-per-key` |
| `aws_target/cloud_gate.py:97` | `alert_gate_fault` | duty AWS_GATE_FAULTS | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `aws_target/launch_watch.py:329` | `send_notice` | configured notification_recipient | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `aws_target/ledger.py:2621` | `send_settled_changes` | duty in cost_explorer_change_recipient | `--to` `--from` `--text` | `--key` `--repeat-minutes` |
| `aws_target/ledger.py:2670` | `send_read_failure_notice` | configured notification_recipient | `--to` `--from` `--text` `--urgent` | `--key` |
| `aws_target/ledger.py:2704` | `_send_cost_notice` | from resolve_recipient (configured notification_recipient) | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `aws_target/ledger.py:4589` | `send_limit_event` | duty event.recipient | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `bevy_upgrade/upgrade_schedule.py:67` | `tell_showrunner` | the production showrunner: session:<current_session> from its staff row | `--to` `--from` `--summary` `--text` | `--key` |
| `build_hold/build_hold.py:759` | `send_holder_message` | holder_address(key): a staff ID or a session key | `--to` `--text` `--from` | `--key` `--once-per-key` |
| `build_queue/admission_alerts.py:74` | `send_admission_alert` | address from the caller | `--to` `--from` `--timeout` `--urgent` | `--key` `--once-per-key` |
| `build_queue/admission_alerts.py:98` | `deliver_source_refusal` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--timeout` | — |
| `build_queue/admission_service.py:570` | `AdmissionAlertSend.send` | address from the caller | `--to` `--from` `--timeout` `--urgent` | `--key` `--once-per-key` |
| `build_queue/admission_service.py:632` | `deliver_reading_alert` | duty BUILD_READING_ALERTS | `--to` `--from` `--timeout` | — |
| `build_queue/admission_service.py:3754` | `_check_saved_remote_slots` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--timeout` | — |
| `build_queue/admission_service.py:5568` | `_check_no_client.notify` | staff:<id> or session:<id> of the session that started the run | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `build_queue/admission_service.py:6357` | `_send_guest_cleanup_alert` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `build_queue/admission_service.py:7406` | `_send_mac_return_alert` | duty MACHINE_OUTAGE_ALERTS | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `build_queue/admission_service.py:7506` | `_install_mac_berth` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `build_queue/head_stall.py:521` | `_send_alert` | duty BUILD_QUEUE_ALERTS (ALERT_DUTY) | `--to` `--from` `--timeout` | `--key` |
| `buildlog/mac_idle.py:247` | `notify_build_queue` | duty BUILD_QUEUE_ALERTS | `--to` `--from` `--text` | `--key` `--repeat-minutes` `--recipient-key` |
| `buildlog/machine_watch.py:662` | `send_session` | duty MACHINE_OUTAGE_ALERTS (736, 737), duty BUILD_QUEUE_ALERTS (801), or the showrunner of the block holder (807) | `--to` `--from` `--timeout` | `--key` `--once-per-key` |
| `buildlog/vault_pull.py:568` | `tell_owner` | staff ID of the root showrunner of the repository | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `herdr/pass_notices.py:361` | `_send` | session:<id> or codex:<id> of the director | `--to` `--from` `--text` | `--key` `--recipient-key` `--repeat-minutes` |
| `herdr/turn_end.py:755` | `_report_missing_worker` | staff ID of the showrunner | `--to` `--from` `--text` | `--key` `--recipient-key` `--repeat-minutes` |
| `herdr/turn_end.py:779` | `_report_hook_failure` | staff ID of the director | `--to` `--from` `--text` | `--key` `--recipient-key` `--repeat-minutes` |
| `herdr/turn_end.py:1925` | `report_ended_turns` | staff ID of the parent | `--to` `--from` `--text` | `--key` `--once-per-key` `--recipient-key` |
| `hooks/conversation_pause.py:699` | `_send_question` | uds:<socket> | `--to` `--from` `--text` | `--key` |
| `lib/main_sync.py:302` | `notify` | unknown: the --notify argument of the command; no caller in scripts/ or config/ gives it outside the tests | `--to` `--from` `--text` | `--key` `--repeat-minutes` |
| `lint/sweep.py:3570` | `send_holder_message` | session of a folder holder, or a duty address (DISK_FLOOR_ALERTS, MACHINE_OUTAGE_ALERTS) | `--to` `--from` `--timeout` | `--key` `--repeat-minutes` |
| `lint/sweep.py:6377` | `send_sweep_keep` | duty BUILD_FOLDER_SWEEP_ALERTS | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `mac_test/mac_test.py:1020` | `send_message` | delivery_target: staff ID, name, holder, or uds:<socket> (line 1000) | `--to` `--from` `--summary` `--text` | `--key` `--repeat-minutes` |
| `mac_test/mac_test.py:1388` | `send_to_block_recipients` | each recipient of the block | `--to` `--from` `--summary` `--text` | `--key` `--repeat-minutes` |
| `mac_test/mac_test.py:2030` | `apply_claim_activity` | session:<holder_session> | `--to` `--from` `--summary` `--text` | `--key` `--repeat-minutes` |
| `mac_test/mac_test.py:2292` | `full_settle` | the target of the block | `--to` `--from` `--summary` `--text` | `--key` `--repeat-minutes` |
| `maintenance/folder_size.py:124` | `_notify` | staff:<producer id> | `--to` `--from` `--text` `--timeout` | `--key` `--recipient-key` `--repeat-minutes` |
| `maintenance/herdr_upkeep.py:136` | `_report_rules_change` | duty UNIT_ANOMALIES | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `message/escalate.py:546` | `forward_review_hold` | the relay recipient or session:<origin> | `--to` `--from` `--summary` `--text` | `--key` |
| `message/rca.py:323` | `tell_owner` | the showrunner of the production, or duty MESSAGE_OWNER_NOTICES | `--to` `--from` `--text` | `--key` |
| `production/cutover_proof.py:348` | `main` | a staff ID in the test box, for the scheduled List notice | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/gate.py:3673` | `notify_style` | the style unit directors or the style showrunner, which style_sync.py finds | `--to` `--from` `--text` `--timeout` | `--key` |
| `production/gate.py:4467` | `_send_main_red_notice` | the showrunner of the team: current_address gives staff:<id> or its session target | `--to` `--from` `--text` | `--key` |
| `production/gate.py:4613` | `alert_main_red_unassigned` | the showrunner of the team (current address) | `--to` `--from` `--text` | `--key` |
| `production/gate.py:4786` | `_send_nightly_notice` | the assigned unit: session:<current_session> from its staff row | `--to` `--from` `--text` | `--key` |
| `production/gate.py:4881` | `tell_nightly_red` | the showrunner that owns the nightly run (current address) | `--to` `--from` `--text` | `--key` |
| `production/gate.py:5809` | `tell_time_limit` | the owner of the run: args.unit (from 3813), or session:<id> / codex:<id> / caller name / source owner (from 5944) | `--to` `--from` | `--key` |
| `production/land_queue.py:2004` | `send_merge_wake` | a staff member by bare staff ID: a claim owner (1704), the unit, its showrunner and List producers (_tell_owners 1432), or the merge units (1943, 1954) | `--to` `--from` `--timeout` `--urgent` | `--key` |
| `production/log_backup.py:532` | `alert_failure` | the duty holder from production_backup config key failure_alert_recipient (staff: address) | `--to` `--from` `--text` | `--key` `--repeat-minutes` |
| `production/merge_checkpoint.py:2836` | `notify_style` | the style unit directors or the style showrunner, which style_sync.py finds | `--to` `--from` `--text` `--timeout` | `--key` |
| `production/nightly_run.py:126` | `tell_not_run` | the showrunner of the production; showrunners.owner_for(production), then current_address | `--to` `--from` `--text` | `--key` |
| `production/plan_write.py:144` | `_send_message` | an active producer, showrunner or unit: its bare staff ID (_recipient, line 120) | `--to` `--from` `--text` `--urgent` | `--recipient-kind` |
| `production/refused_actions.py:606` | `_send_notice_text` | staff:<id> of the member with the refusal, of its review owner, or of the owner that _report_filing_fault finds | `--to` `--from` `--text` | `--recipient-key` `--once-per-key` `--key` |
| `production/showrunners.py:595` | `tell_others` | the showrunner of each production in the dict, except the production of this session; found by current_address | `--to` `--from` `--text` | `--key` |
| `production/stall_watch.py:1608` | `prompt_owner` | the owner of the prompt: session:<parent>, staff:<parent id> or uds:<socket> | `--to` `--from` `--text` | `--key` |
| `production/stall_watch.py:2009` | `queue_top_priority_deliveries` | the caller of the delegate attempt: session:<attempt session> | `--to` `--from` `--text` `--urgent` | `--key` |
| `production/stall_watch.py:2189` | `queue_permission_refusals` | the session with the refusal: the address in the saved refusal file (session: or codex:) | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `production/stall_watch.py:2805` | `send_checkpoints` | the showrunner owners of the checkpoint: staff:<id> or uds:<socket> | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `production/stall_watch.py:3303` | `main` | the showrunner address or the MESSAGE_OWNER_NOTICES duty holder (rca.tell_owner) | `--to` `--from` `--text` | `--key` |
| `production/the_list.py:6939` | `_scheduled_notice_command` | staff:<owner ID> for OWNER_START; staff:<producer ID> for the other notices; both IDs are in the RunDelivery record | `--from` `--to` `--text` `--urgent` | `--key` `--repeat-minutes` |
| `production/the_list.py:7003` | `_send_scheduled_notice` | the owner or the producer of the scheduled item, as staff:<ID> | `--from` `--to` `--text` `--urgent` | `--key` `--repeat-minutes` |
| `production/the_list.py:7215` | `_fire_scheduled_item` | the owner of the item, a staff row; not_before.wake finds it | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/the_list.py:7365` | `remind_late_producers` | the producer of the late items; members.by_id(producer) | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/the_list.py:13633` | `_run_eta_move` | each staff member with ETA move requests; members.by_id(recipient) | `--to` `--from` `--text` | `--recipient-kind` |
| `production/the_list.py:14161` | `_notify_question_asker` | the asker of the withdrawn question; members.by_id(asker) | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/the_list.py:14244` | `deliver_assignment` | the producer or the owner of the item; members.by_id(saved.recipient_id(keeper)) | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/the_list.py:14276` | `notify_producer_assignment` | the producer or the showrunner or unit that owns the item; _assignment_targets finds the row | `--to` `--from` `--text` | `--recipient-kind` |
| `production/the_list.py:14849` | `_cli_add` | the recipient of each start-assignment notice of a new item | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` |
| `production/unit_phases.py:1964` | `send_anomalies` | the duty holder from the production config key unit_anomalies_to (staff: address) | `--to` `--from` `--text` | `--key` `--repeat-minutes` |
| `production/update_registration.py:993` | `register` | the showrunner: session:<owner id>, given to the scheduled notifier job | `--to` | `--every` `--prompt` `--test-role` |
| `production/worker_capacity.py:538` | `_send_account_notice` | the staff ID of a director, or the holder of a duty (duty: resolved by duty_alert) | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `settings/local_key_notices.py:89` | `deliver` | configured local_key_notice_to | `--to` `--from` `--text` | `--key` `--repeat-minutes` |
| `style/style_sync.py:133` | `sync_notice` | director address from the caller (line 163) | `--to` `--from` `--text` `--timeout` | `--key` |
| `whoami/five_hour.py:270` | `send_notice` | duty recipient of the 5-hour notice | `--to` `--from` `--timeout` | `--key` |
| `whoami/quota_alert.py:1957` | `relay` | from the caller | `--to` `--from` `--timeout` | `--key` `--once-per-key` |

## Group 3. Needs a design: 43 places

| File and line | Function | Recipient | Accepted options | Refused options |
| --- | --- | --- | --- | --- |
| `build_hold/build_hold.py:1817` | `send_release_to` | uds:<socket> (from send_release, line 1803), codex:<id>, or the run owner address | `--to` `--text` | `--skip-closed` |
| `build_hold/build_hold.py:1950` | `send_release_broadcast` | all sessions: production/broadcast.py --all | `--from` | — |
| `build_queue/kill_action.py:1432` | `deliver` | staff:<action.recipient> | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `message/notifier.sh:394` | `instance_tick` | $target: the session or staff route of the timer | `--to` `--from` `--summary` `--timeout` `--text` | `--key` `--delivery-id` |
| `production/broadcast.py:318` | `_send_message` | a session or staff address from the roster or from the saved peer proof | `--to` `--from` `--text` `--here` | `--delivery-id` `--broadcast-retry` `--broadcast-notice` `--announcement` |
| `production/broadcast.py:526` | `_retry_peer_proof` | each address in the saved peer proof file, except test roles | `--to` `--from` `--text` `--here` | `--delivery-id` `--broadcast-retry` `--announcement` |
| `production/broadcast.py:678` | `_broadcast.deliver` | each roster entry that the groups select: sessions, showrunners, unit directors, workers and producers | `--to` `--from` `--text` `--here` | `--broadcast-notice` `--delivery-id` `--announcement` |
| `production/document_job.py:883` | `_deliver_document_job_notice` | the caller of the document job, as a bare staff ID; staff.resolve_owner checks its row | `--to` `--from` `--text` | `--recipient-kind` `--key` `--once-per-key` `--delivery-id` |
| `production/showrunners.py:538` | `send_to_address` | a session address that the caller gives; deliver and NoticeBatch.tell find it with current_address or _address_in (the current session of the showrunner of a production) | `--to` `--from` `--text` | `--key` `--delivery-id` |
| `production/stall_watch.py:2234` | `delivery` | the unit director (kind "bump") or the showrunner (kind "tell"): staff:<id> or uds:<socket> | `--to` `--from` `--text` | `--key` `--owner-generation` `--delivery-id` |
| `production/the_list.py:7210` | `_fire_scheduled_item` | the owner of the follower item | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `production/the_list.py:7481` | `_send_question_order` | the owner of the question, or the producer for the second reminder; members.by_id | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `production/the_list.py:8144` | `_after_task_write` | the owner of the follower item | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `production/the_list.py:8227` | `deliver_start_notice` | the owner of the follower item; recipient_id of the saved notice | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `production/the_list.py:9325` | `_send_unpause_notice` | the staff recipient that the saved PageFeedback notice names; feedback.remaining_recipients in list_page.py | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `production/the_list.py:14242` | `deliver_assignment` | the recipient of the saved assignment notice: the producer, the owner or the showrunner; members.by_id(saved.recipient_id(keeper)) | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:979` | `send_question` | the recipient of a page question with no durable owner; session:<current session> | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:1872` | `DeliveryStatus.alert_studio_failure` | the alert route from studio_alert_targets: a showrunner or a duty holder; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:1938` | `DeliveryStatus.send_pending_alerts` | the saved alert recipient, duty holder or studio alert route; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:2003` | `DeliveryStatus.notify_closeout_failure` | the showrunner recipients of the Change row; owner.showrunner_recipients; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:2878` | `send_to_staff` | session:<current session> of a LegacyOwner, for a send with a key (lines 2878, 2880 and 2882) | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--review-ask` |
| `review_links/change_page.py:2889` | `send_to_staff` | staff:<ID> of a StaffOwner | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` |
| `review_links/change_page.py:2955` | `console_words_outcome` | the address that the caller gives: session:, staff: or a bare staff ID | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--review-ask` `--recipient-kind` `--delivery-id` |
| `review_links/change_page.py:2991` | `owned_words_outcome` | staff:<ID> of the StaffOwner, or the bare staff ID with --recipient-kind | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` `--recipient-kind` |
| `review_links/change_page.py:3018` | `send_message` | the address that the caller gives, for a send with a key (line 3015 for console words, line 3018 for an alert) | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` |
| `review_links/change_page.py:3630` | `send_once` | each staff ID in recipients; the outbound message object sends it | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` |
| `review_links/change_page.py:3817` | `OutboundReviewMessage.send` | the staff ID that send_once or deliver_review_question gives | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` |
| `review_links/change_page.py:4083` | `deliver_review_question.send` | each recipient of the saved Review question (delivery.recipients) | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` `--review-ask` |
| `review_links/change_page.py:4337` | `deliver_with_outcome` | delivery.recipients: the staff IDs of the change owner, showrunner or item owner | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `review_links/change_page.py:4469` | `alert_delivery_failures` | the alert routes: showrunners, duty holders or the config value unrouted_alert_recipient; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/change_page.py:5005` | `resend_submission_reply` | the owner of the waiting submission; saved.owner; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--delivery-id` |
| `review_links/images.py:1532` | `ImageAnswerDelivery.send` | each recipient of the picture answer (owner and producer); _image_delivery_routes gives staff:<ID> or session:<session> | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `review_links/images.py:1681` | `_send_image_alert` | the first showrunner above the picture owner; change_page.review_alert_showrunners and alert_recipient; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/images.py:1733` | `_deliver_answer` | the recipients of the saved answer that need delivery | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `review_links/new_item.py:993` | `_deliver_scheduled_notice` | the recipient of the assignment notice with no durable owner, as a bare staff ID; notice.recipient | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/new_item.py:996` | `_deliver_scheduled_notice` | the recipient of the assignment notice with a staff owner, as a bare staff ID; page_frame.console_owner | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `review_links/new_item.py:1124` | `_save_scheduled` | each recipient of the saved scheduled-assignment notices | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/new_item.py:1155` | `resend_reply` | the current owner of the waiting item | — | — |
| `review_links/receipt_alert.py:66` | `_notify` | the staff ID in the alert route: a showrunner, or the duty holder from _route; the address is staff:<ID> for a StaffOwner and session:<current session> for a LegacyOwner | `--to` `--from` `--text` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `review_links/review_actions.py:1382` | `recover_moved_submission` | The item owner, or the item producer when the item has no owner (moved_saves.py:185). For a CHANGES item, the row that already has this page request. | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--delivery-id` |
| `review_links/review_actions.py:1387` | `recover_moved_submission` | the recipients of the saved assignee copy (intent.recipients, a staff ID) | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--review-ask` |
| `review_links/review_actions.py:1646` | `retry_submission_deliveries` | the recipient and the assignee of a New item, from the saved submission | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--review-ask` |
| `whoami/quota_alert.py:733` | `notice (inner function)` | many recipients: production/broadcast.py selects them | — | — |

## Group 4. Stays with `send.py`: 27 places

| File and line | Function | Recipient | Accepted options |
| --- | --- | --- | --- |
| `accounts/login_sittings.py:349` | `send_push` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--timeout` |
| `accounts/login_sittings.py:361` | `retire_push` | user | `--to` `--from` `--key` |
| `agents/stop_resume.py:5074` | `_send_move_push` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--timeout` `--repeat-minutes` |
| `aws_target/aws_target.py:217` | `snapshot_failure_notice` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` |
| `backup/state_backup.py:429` | `run` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--self-clearing` |
| `backup/state_backup.py:431` | `run` | user | `--to` `--from` `--key` |
| `build_queue/admission_client.py:2601` | `down_alert` | user | `--to` `--from` `--need` `--text-id` `--value` `--clears-when` |
| `buildlog/mac_idle.py:471` | `push_outage` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--clears-when` `--recipient-key` `--repeat-minutes` |
| `buildlog/machine_watch.py:692` | `push_to_nate` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--clears-when` `--recipient-key` |
| `lint/sweep.py:3628` | `send_phone_push` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--repeat-minutes` |
| `lint/sweep.py:3661` | `retire_floor_fall` | user | `--to` `--from` `--key` |
| `message/escalate.py:457` | `close` | user | `--to` `--from` `--key` |
| `message/escalate.py:527` | `deliver` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--self-clearing` `--push-reference` |
| `message/rca.py:346` | `retire_alert` | user | `--to` `--from` `--key` |
| `notify/push_texts.py:252` | `user_send_argv` | user | `--to` `--from` `--need` `--text-id` `--key` `--self-clearing` `--value` `--machine` `--question` `--due` `--priority` `--timeout` |
| `notify/push_texts.py:279` | `send_user_push` | user | `--to` `--from` `--need` `--text-id` `--value` `--key` `--clears-when` `--recipient-key` `--repeat-minutes` |
| `notify/push_texts.py:295` | `user_retire_argv` | user | `--to` `--from` `--key` |
| `notify/question_pushes.py:119` | `retire_copies` | user (copies of a question push) | — |
| `production/gate.py:4194` | `push_nightly_result` | user (phone push) | `--to` `--from` `--need` `--text-id` `--key` `--value` `--repeat-minutes` |
| `production/gate.py:5010` | `type_check` | user (phone push), and the showrunner that owns the production | `--to` `--from` `--need` `--text-id` `--key` `--value` `--repeat-minutes` `--text` |
| `production/nightly_run.py:60` | `send_push` | user (phone push); push_texts.user_send_argv sets --to user | `--to` `--from` `--need` `--text-id` `--key` `--value` `--repeat-minutes` |
| `production/nightly_run.py:120` | `tell_not_run` | user (phone push) | `--to` `--from` `--need` `--text-id` `--key` `--value` |
| `production/stall_watch.py:1110` | `retire_key` | user (phone push): it retires a prompt alert | `--to` `--from` `--key` |
| `production/stall_watch.py:1594` | `prompt_alert` | user (phone push) | `--to` `--from` `--need` `--text-id` `--key` `--self-clearing` `--value` |
| `production/stall_watch.py:2015` | `queue_top_priority_deliveries` | user (phone push) | `--to` `--from` `--key` `--need` `--text-id` `--value` |
| `production/update_registration.py:2341` | `_committed_question_writes` | user (phone push): it retires the pushed copies of an answered question | — |
| `whoami/quota_alert.py:2044` | `tell_user` | user | `--to` `--from` `--need` `--text-id` `--value` `--timeout` |

## Group 5. Mailbox work: 29 places

| File and line | Function | Recipient | Accepted options | Refused options |
| --- | --- | --- | --- | --- |
| `agents/detached_runs.py:1573` | `_finish_record_locked` | staff ID in the run record | — | — |
| `agents/detached_runs.py:3112` | `_request_result_delivery` | staff ID of the worker | — | — |
| `agents/detached_runs.py:3161` | `_send_result` | staff ID in the run record | — | — |
| `agents/shutdown.py:64` | `_release_live_director` | the director | — | — |
| `agents/shutdown.py:3829` | `release_retirement_groups` | the retired director | — | — |
| `agents/shutdown.py:3840` | `report_unowned_group` | duty MESSAGE_OWNER_NOTICES | — | — |
| `agents/stop_resume.py:3002` | `_stop` | the director mailbox | — | — |
| `bevy_upgrade/upgrade_schedule.py:89` | `retire_message` | the production showrunner: session:<current_session>; the command retires a message and sends none | `--to` `--from` | `--key` |
| `direct/pass_record.py:859` | `settle_pass_results` | none; it changes the saved queue of the worker (staff ID) whose pass ended | — | — |
| `direct/progress_history.py:2182` | `begin_dispatch` | none; it changes the saved queue of the worker (staff ID) that gets the dispatch | — | — |
| `herdr/worker_panes.py:2466` | `wake` | staff ID of the worker | — | — |
| `hooks/codex-queue-drain.py:26` | `main` | the Codex session that runs the hook | — | — |
| `message/escalate.py:503` | `_cancel_outgoing_codex_holds` | the relay recipient | `--to` `--from` | `--key` |
| `message/notifier.sh:566` | `clear_check` | none | — | — |
| `message/notifier.sh:578` | `question_push_job` | none | — | — |
| `message/notifier.sh:641` | `cmd_tick` | none | — | `--results-only` |
| `message/notifier.sh:667` | `cmd_tick` | none | — | — |
| `message/review_hold.py:1313` | `kept_command` | the mailbox owner that the subcommand names | — | — |
| `message/review_hold.py:1385` | `_release_before_sender` | the mailbox owner that the subcommand names | — | — |
| `message/review_hold.py:1840` | `_release_command` | the mailbox owner that the subcommand names | — | — |
| `message/review_hold.py:1941` | `start_reply_timer_check` | the mailbox owner that the subcommand names | — | — |
| `message/review_hold.py:2394` | `start_legacy_review_release` | the mailbox owner that the subcommand names | — | — |
| `message/switch_queue.py:54` | `keep_for_member` | staff member of the switched session | — | — |
| `notify/pushover.py:646` | `request_template_fix` | unknown: send.py selects the recipient in the template-fix subcommand | — | — |
| `production/broadcast.py:1244` | `_orchestrate` | unknown in this file: send.save_broadcast_failure, send.defer_broadcast_notice (1285) and send.finish_broadcast_notice (1305) select the reader of the failure notice | — | — |
| `production/staff.py:3313` | `_request_unread` | the staff member itself (its new conversation); the messages are the unread ones of the previous conversation | — | `--unread` `--restarted` |
| `production/staff.py:3320` | `_request_unread` | the staff member whose unread release failed to start | — | — |
| `production/staff.py:8532` | `_main` | the staff member that the request-unread command names | — | `--unread` `--restarted` |
| `whoami/five_hour.py:181` | `cancel_outgoing_notices` | the saved recipient | `--to` `--from` | `--key` |

## Shared builders: 11 places

| File and line | Function | Recipient | Accepted options | Refused options |
| --- | --- | --- | --- | --- |
| `agents/restart_support.py:151` | `send_message` | from the caller | `--to` `--from` `--summary` `--machine` | `--recipient-kind` `--key` `--repeat-minutes` `--once-per-key` |
| `message/rca.py:305` | `send` | from the caller | — | — |
| `message/send_later.py:39` | `timer_argv` | unknown: the person who runs send_later gives it | — | — |
| `message/session_send.py:65` | `send_argv` | from the caller | `--urgent` | — |
| `message/session_send.py:68` | `installed_sender_command` | from the caller | `--urgent` | — |
| `message/session_send.py:74` | `session_send_argv` | from the caller | `--to` `--from` `--timeout` `--urgent` | `--key` `--once-per-key` |
| `message/session_send.py:97` | `main` | from the shell caller | — | — |
| `production/stall_watch.py:2278` | `send_all` | the recipients of all Delivery objects in the tick | — | — |
| `production/the_list.py:14099` | `_send_assignment_notice` | a staff row, given as its bare staff ID with --recipient-kind | `--to` `--from` `--text` `--urgent` | `--recipient-kind` `--key` `--once-per-key` `--review-delivery` `--recipient-key` `--repeat-minutes` `--retry-words` |
| `production/unrouted_alert.py:31` | `send_message` | a staff or session address that the caller gives | `--to` `--from` `--text` | `--key` `--once-per-key` |
| `production/unrouted_alert.py:83` | `message_outcome` | a staff:, session: or bare staff ID address that the caller gives | `--to` `--from` `--text` `--urgent` | `--review-delivery` `--key` `--recipient-key` `--repeat-minutes` `--retry-words` `--review-ask` `--recipient-kind` `--delivery-id` `--once-per-key` |

## Written instructions

181 places in commands, documents, hooks, settings and printed text name the sender. Rust accepts 52 as they are. It refuses 129: 39 active texts send to the phone, 31 active texts use another refused form, and the other 59 are descriptions in as-built documents and a plan log. The phone texts stay. The descriptions change when the code changes.

These 31 active texts need a new form:

| File and line | Kind | Refused part |
| --- | --- | --- |
| `commands/message.md:23` | command text | subcommand pending |
| `commands/message.md:39` | command text | --key |
| `commands/message.md:129` | command text | subcommand received |
| `commands/producer/produce.md:11` | command text | subcommand pending |
| `commands/remove_command.md:71` | command text | --recipient-kind |
| `docs/direct/restart_takeover.md:11` | command text | subcommand pending |
| `docs/direct/restart_takeover.md:12` | command text | subcommand pending |
| `docs/direct/write_prompt_contract.md:235` | command text | address worker: |
| `/etc/nixos/modules/common/session-notifier.nix:18` | command text | address uds: |
| `/etc/nixos/modules/darwin/gpg.nix:137` | command text | subcommand clear-check |
| `/etc/nixos/modules/linux/gpg.nix:148` | command text | subcommand clear-check |
| `scripts/message/notifier.sh:384` | command text | address uds:; --key; --delivery-id |
| `scripts/message/notifier.sh:568` | command text | subcommand clear-check |
| `scripts/message/notifier.sh:580` | command text | subcommand question push job |
| `settings.json:77` | permission rule | address uds: |
| `scripts/lib/resume_message.py:117` | printed instruction | subcommand pending |
| `scripts/lib/resume_message.py:138` | printed instruction | subcommand pending |
| `scripts/message/send.py:7` | command text | --key; --repeat-minutes; --once-per-key |
| `scripts/message/send.py:13` | command text | subcommand ack |
| `scripts/message/send.py:14` | command text | subcommand reopen |
| `scripts/message/send.py:15` | command text | subcommand pending |
| `scripts/message/send.py:16` | command text | subcommand received |
| `scripts/message/send.py:19` | command text | subcommand drain-sockets |
| `scripts/message/send.py:20` | command text | subcommand deliver-kept |
| `scripts/message/send.py:23` | command text | subcommand retire; --key |
| `scripts/message/send.py:26` | command text | subcommand clear-check |
| `scripts/message/send.py:320` | printed instruction | subcommand reopen |
| `scripts/message/send.py:5124` | printed instruction | subcommand reopen |
| `scripts/message/send.py:9152` | printed instruction | subcommand ack, reopen, pending |
| `scripts/message/send.py:17113` | printed instruction | subcommand received |
| `scripts/message/send.py:18156` | printed instruction | subcommand pending, received, clear-check and others |

## Not proved

- `message/send_later.py:39` passes the options that a person types. A refused option can occur there.
- `lib/main_sync.py:302` takes its recipient from `--notify`. No caller outside the tests gives it.
- `notify/pushover.py:646`: `send.py` selects the recipient.
- Text that an agent writes at run time is not in this list.

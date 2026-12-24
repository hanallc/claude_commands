# Audit: who reads the result of the sender (List 6211, part 1)

> **Status: audit for review.** No code changed.
> **Line numbers** refer to `~/.claude` main at `3e2d511956`. Paths start in `scripts/`.
> **Method:** three readers covered the 113 files that name the sender. A script then checked that each line exists and that each file that uses `send_result.py` is present. A person must read a row again before its edit.

## Result

- 176 places in 71 files read a send result or its saved state.
- 118 of them treat exit 0 as “the recipient has it”. `KEPT` also gives exit 0, so they are wrong for saved mail.
- The three new lines break no reader. `parse_outcome` reads the header, `SEND_HANDOFF` and `SEND_NOT_ARRIVED`. It puts all other lines in `payload`.
- cargo-courier never prints `QUEUED`, `SKIPPED`, `REPLACED`, `RETRY`, `CLOSED` or `ABSENT`. The branches for those words stay for `send.py` only.

## Recommendation

Do not make each caller wait for a receipt. Use two rules:

1. **Saved.** The caller only had to hand over a notice. It can close its duty when the mailbox holds the message. It must not say “told” or “delivered”. The delivery service gives a notice if the message later fails.
2. **Receipt.** The next action of the caller depends on the recipient. It keeps its duty open until `confirmed`, and it asks with `cargo-courier status <SEND_ID>`.

With these rules, 38 places need the larger change and 76 need the small one. The strict reading, “only `confirmed` closes a duty”, would put 114 places in the larger group. Rule 1 is safe only when the failure notice exists (mercury phase 9). iris confirmed rule 1 on December 24, with these conditions:

- The place does not say “told” or “delivered”.
- No place sends again after `PENDING`.
- Rule 1 goes live only after the failure notice exists.

A sender with no session, such as a timer or a service, gets no sender notice. For those senders the owner alert of the crate must report the failure. The holder of `courier.alert.duty` gets it.

## What each result means for a caller

| Header | Exit | State | A “Saved” place | A “Receipt” place |
| --- | --- | --- | --- | --- |
| `SENT` | 0 | `confirmed` | Close | Close |
| `KEPT` | 0 | `saved` or `submitted` | Close | Keep open, ask by ID |
| `PENDING` | 5 | `uncertain` or `unknown` | Keep open, ask by ID | Keep open, ask by ID |
| `FAILED` | 3 | `failed` | Report, then try again | Report, then try again |
| `REFUSED` | 2 | none | Report. Do not repeat the same command. | The same |
| `HELD` | 4 | none | Report. The repeat rule stopped this copy. | The same |

No place can send again after `PENDING`. A second send can make a duplicate. Today many places try again after each nonzero exit.

## Change these shared parts first

| Order | Part | Change |
| --- | --- | --- |
| 1 | `message/send_result.py:28-60` | Read `SEND_ID`, `SEND_STATE` and `SEND_ACTION` after `SEND_HANDOFF`. Add them to `OutcomeHeader` with a `SendState` enum. Absent lines stay valid, because `send.py` does not print them. |
| 2 | `message/send_result.py:63-75` | `handoff_wait` gives `held` for a `KEPT` result without `SEND_HANDOFF`. Rust prints that result for a submitted urgent message. Read the state first. |
| 3 | `message/send_result.py:94-99` | `send_outcome` also refuses a pair of header and state that is not in the table above. |
| 4 | `message/send_result.py:103-110` | Replace `delivered_or_kept` with two functions: `handed_over` for rule 1 and `received` for rule 2. The name then states the rule at each call. |
| 5 | `production/unrouted_alert.py:78-102` | `message_outcome` returns the ID, state and action. The review pages use this function. |
| 6 | `production/showrunners.py:534` | `send_to_address` returns the state. It reads only the exit code now. |
| 7 | `production/checkpoint_gate.py:1441-1448` | `send_result` saves the ID and state of each recipient. It reads only the exit code now, and it sends a second time after each nonzero exit. |
| 8 | `agents/restart_support.py:84-151`, `build_queue/admission_alerts.py:74`, `message/rca.py:299`, `review_links/change_page.py:2855-3047` | Return a typed result, not a bool or `None`. |

Parts 1 to 4 change no behavior while `send.py` is the only sender. They can merge first.

## Readers inside the sender

`message/send.py` reads the result of the same program on the other machine. These places stay as they are while both sides run `send.py`. For a transferred recipient, the native remote route replaces them.

| Line | Use |
| --- | --- |
| `send.py:3154` | Reads the one-time receipt of the other machine |
| `send.py:8867`, `8895`, `8909`, `8933`, `8968` | Read the reply of the other machine to a forwarded message |
| `send.py:10684` | Reads the review handoff from the other machine |
| `send.py:16460` | Reads the result of its own repeat notice. It already separates `sent` from `kept`. |

## 1. Receipt: 38 places

| File and line | Function | Result now | Change |
| --- | --- | --- | --- |
| `accounts/refusal_watch.py:1106` | `_continue_session` | A kept "Continue where you stopped." message counts as a delivered continuation. | Keep the duty open with SEND_ID until `confirmed`. |
| `agents/shutdown.py:614` | `_message` | `_deliver_pending_resume` (line 637) finishes the resume after an accepted (also kept) continuation. | Keep the duty open with SEND_ID until `confirmed`. |
| `agents/stop_resume.py:3301` | `_deliver_move_prompt` | sent gives SENT; queued or kept gives QUEUED and an anomaly line; another outcome gives UNCONFIRMED or send.enqueue | Keep the duty open with SEND_ID until `confirmed`. |
| `build_hold/build_hold.py:1817` | `send_release_to` | save_outcome (2047) writes "Delivered" for exit 0, KEPT included. cargo-courier has no exit 7 or 8. | Keep the duty open with SEND_ID until `confirmed`. |
| `build_queue/admission_client.py:2592` | `down_alert` | KEPT stops the phone push, and outage_alerts.delivered closes the alert unless the outcome is failed, refused or retry. | Keep the duty open with SEND_ID until `confirmed`. |
| `direct/claude_worker.py:389` | `_deliver` | SENT, KEPT and SKIPPED all count as a delivered opening prompt. | Report the assignment as delivered only for SEND_STATE confirmed. For KEPT, keep SEND_ID with the pass and show SEND_ACTION. |
| `hooks/conversation_pause.py:699` | `_send_question` | The caller (line 828) changes the phase to Asked, so a kept question counts as asked. | Keep the duty open with SEND_ID until `confirmed`. |
| `production/document_job.py:883` | `_deliver_document_job_notice` | For a StaffOwner it ignores the result and returns staff.delivery_recorded. For a LegacyOwner it returns True for exit 0 with a first line that starts with SENT: or SKIPPED:. | Save SEND_ID in the job outcome and accept only SEND_STATE confirmed. Remove --recipient-kind, --key, --once-per-key and --delivery-id. The staff.delivery_recorded check needs a new source. |
| `production/gate.py:4786` | `_send_nightly_notice` | Any exit 0 saves the notice as received, KEPT included. | Edit in the helper: scripts/production/showrunners.py:534. Save NightlyNoticeReceived only for SEND_STATE confirmed. Add a "saved" state with SEND_ID. |
| `production/gate.py:4881` | `tell_nightly_red` | Any exit 0 returns a "received" value. | Edit in the helper: scripts/production/showrunners.py:534. Return a received value only for SEND_STATE confirmed. Return SEND_ID and "saved" for KEPT. |
| `production/the_list.py:7003` | `_send_scheduled_notice` | For PRODUCER_START, PRODUCER_HELD and PRODUCER_TIMEOUT, KEPT gives ACCEPTED, and the List never checks the notice again. For OWNER_START, KEPT gives HELD, so that notice knows the difference. | Map SEND_STATE confirmed to ACCEPTED and saved or submitted to HELD for each notice kind. Save SEND_ID in the notice and use it for the next check. Replace the --key repeat. |
| `production/the_list.py:7215` | `_fire_scheduled_item` | KEPT or SKIPPED returns ACCEPTED. The log entry NotBeforePassed then stops each later send. | Use staff:<ID> in place of the bare ID with --recipient-kind. Move the once-per-key rule to the List record. Save SEND_ID and close the notice only when SEND_STATE is confirmed. |
| `production/the_list.py:7481` | `_send_question_order` | KEPT returns ACCEPTED, and the receipt file stops this urgent reminder. | Use staff:<ID> in place of the bare ID with --recipient-kind. Move the once-per-key rule to the List record. Save SEND_ID and close the notice only when SEND_STATE is confirmed. |
| `production/the_list.py:14099` | `_send_assignment_notice` | AssignmentDelivery.ACCEPTED does not say if the message is only saved. Callers write receipts and set state "sent" on it. | Return a result that has SEND_ID, SEND_STATE and SEND_ACTION, with one value for saved and one for confirmed. Remove --recipient-kind and the key options. |
| `production/the_list.py:14242` | `deliver_assignment` | KEPT gives the state "sent", and deliver_feedback removes the pending notice from the item log. | Use staff:<ID> in place of the bare ID with --recipient-kind. Move the once-per-key rule to the List record. Save SEND_ID and close the notice only when SEND_STATE is confirmed. |
| `production/the_list.py:14244` | `deliver_assignment` | KEPT gives the state "sent", and deliver_feedback removes the pending notice from the item log. | Use staff:<ID> in place of the bare ID with --recipient-kind. Move the once-per-key rule to the List record. Save SEND_ID and close the notice only when SEND_STATE is confirmed. |
| `review_links/change_page.py:987` | `_send_result` | SENT and a proved SKIPPED give state SENT. QUEUED gives QUEUED. FAILED, REFUSED and REPLACED give FAILED. Each other result, also KEPT, gives UNKNOWN. deliver_page_question (1191) saves the state. | Map SEND_STATE to QuestionSendState and save SEND_ID in the receipt. Add a state for a saved message. |
| `review_links/change_page.py:1872` | `DeliveryStatus.alert_studio_failure` | A reached alert counts as received by the team. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Count only the state confirmed. Put SEND_ID in the error text. |
| `review_links/change_page.py:1938` | `DeliveryStatus.send_pending_alerts` | The code deletes the saved alert. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Keep the alert with its SEND_ID until the state is confirmed. |
| `review_links/change_page.py:2875` | `send_to_staff` | KEPT and QUEUED return without an error, so the caller gets DeliveryConfirmed. | Return DeliveryUnconfirmed(kept=True) with SEND_ID for KEPT. |
| `review_links/change_page.py:2878` | `send_to_staff` | For purpose="alert", send_message returns None for KEPT, so the result is DeliveryConfirmed. For console words, KEPT gives DeliveryUnconfirmed. | Use one rule for both purposes: only confirmed gives DeliveryConfirmed. Carry SEND_ID in both result types. |
| `review_links/change_page.py:2889` | `send_to_staff` | KEPT and QUEUED give DeliveryUnconfirmed(kept=True). SENT and a proved SKIPPED give DeliveryConfirmed. FAILED, REFUSED, REPLACED, CLOSED and ABSENT raise FinalSendFailure. Each other result gives DeliveryUnconfirmed. | Map SEND_STATE to these results. Replace needs_staff_receipt with a check of the SEND_ID. Remove the refused options. |
| `review_links/change_page.py:2955` | `console_words_outcome` | send_result.handoff_wait finds a held copy, and the function returns UnprovedDelivery. A SKIPPED result needs a proof in its text (send.is_key_window_skip, send.is_once_accepted_skip). RELAY_FAILED raises FinalSendFailure. | SEND_STATE replaces the proof from the SKIPPED text. cargo-courier has no SKIPPED or QUEUED. Remove the import of send for these checks. |
| `review_links/change_page.py:2991` | `owned_words_outcome` | It returns the outcome with a fixed error text. For a fenced or stopped owner with a staff receipt, it makes a "skipped" outcome and sends nothing. | Use staff:<ID> in all cases. The staff receipt depends on --delivery-id, so it needs a new source. |
| `review_links/change_page.py:3010` | `send_message` | None means delivered, but KEPT also gives None. | Return "kept" with SEND_ID for a saved message. |
| `review_links/change_page.py:3018` | `send_message` | At line 3047, SENT, KEPT and QUEUED all return None for an alert. With on_handoff, KEPT also returns None, but the caller gets the wait. | Return a typed result with SEND_ID, SEND_STATE and SEND_ACTION. Do not return None for KEPT. |
| `review_links/change_page.py:3630` | `send_once` | It sorts the results: failures, held, kept and pending recipients. DeliveryConfirmed clears the delivery stop record. With confirm=True or needs_staff_receipt, a held copy is an UnconfirmedDelivery. A plain kept or pending result gives no failure. | Return the state and SEND_ID of each recipient in place of the optional sets. |
| `review_links/change_page.py:4083` | `deliver_review_question.send` | DeliveryUnconfirmed gives UNKNOWN, and DeliveryConfirmed gives SENT. A held result for a staff owner starts a receipt watch. An error gives a failure. | Keep the intent with its SEND_ID until the state is confirmed, for each owner type. |
| `review_links/change_page.py:4337` | `deliver_with_outcome` | A KEPT message with no other failure finishes the intent, so this code does not send it again. The kept set includes a LegacyOwner, and also a StaffOwner for a change verdict. | Do not finish the intent for KEPT. Save SEND_ID in the intent and finish it when the state is confirmed. |
| `review_links/change_page.py:4469` | `alert_delivery_failures` | reached=True tells the caller that a person has the alert. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Set reached only for the state confirmed. Give SEND_ID to the caller. |
| `review_links/change_page.py:5005` | `resend_submission_reply` | For a LegacyOwner, action_key is not used and the send has no key. KEPT then gives DeliveryConfirmed, and the command prints that it accepted the reply. It saves no record. | Return ReplyCommandPending with SEND_ID and SEND_ACTION for KEPT. |
| `review_links/images.py:1532` | `ImageAnswerDelivery.send` | KEPT gives DeliveryConfirmed and a wait. The recipient goes in "confirmed", but the page still shows the wait. | Give a separate saved result with SEND_ID. Do not return DeliveryConfirmed when the state is saved. |
| `review_links/images.py:1681` | `_send_image_alert` | The code deletes the alert text on DeliveryConfirmed. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Keep the alert file with SEND_ID until SEND_STATE is confirmed. |
| `review_links/images.py:1733` | `_deliver_answer` | A KEPT recipient goes in "confirmed", and the picture round closes. recover_answers (1832) keeps the retry open while a wait exists. | Put a saved message in a new state with its SEND_ID. Add the recipient to "confirmed" only after a confirmed state. |
| `review_links/new_item.py:993` | `_deliver_scheduled_notice` | It returns True for sent, queued and skipped. It prints an error and returns False for each other result. | Use staff:<ID> and no --recipient-kind. Return True only for the state confirmed, and save SEND_ID with the notice. |
| `review_links/new_item.py:996` | `_deliver_scheduled_notice` | It uses the same check as line 993: sent, queued and skipped return True (line 1002). | Use staff:<ID>, remove the refused options and save SEND_ID with the notice. |
| `review_links/receipt_alert.py:66` | `_notify` | A True result marks receipt_alert or approval_alert, and no later alert goes. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Return the SEND_ID and the state. Save the mark only when SEND_STATE is confirmed. Correct the LegacyOwner path in change_page.send_message. |
| `style/style_sync.py:1054` | `wake_waiters` | A KEPT message closes the saved wait. | Keep the duty open with SEND_ID until `confirmed`. |

## 2. Saved: 76 places

| File and line | Function | Result now | Change |
| --- | --- | --- | --- |
| `accounts/accounts.py:9874` | `_send_launch_warning` | `_deliver_launch_warnings` (lines 9921-9933) then sets reported=True or deletes the item. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `adhoc_review/simplify_report.py:69` | `send_message` | KEPT and QUEUED are success. The report ID is printed and the text is not saved elsewhere. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `agents/detached_runs.py:1382` | `_send_late_notice` | It saves late_notice=True in the run record. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `agents/shutdown.py:3840` | `report_unowned_group` | An accepted key includes a kept or queued notice. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `agents/shutdown.py:5895` | `rename_send_notice` | The caller (line 5886) removes the recipient from the pending list. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `agents/shutdown_failures.py:53` | `_sender_accepted` | Line 147 then sends nothing and marks the restart failure as accepted. Unknown: how send.py saves the key state of a KEPT push, because send.py is not a listed file. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `agents/stop_resume.py:5150` | `_send_test_notice` | shutdown_failures.deliver saves the failure notice as accepted. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `alerts/aws_reads.py:47` | `send_notice` | `deliver` (lines 159-172) deletes the saved notice text and records the delivery for each of these outcomes, KEPT included. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `alerts/github_sign_in.py:23` | `_send` | `refused` (lines 50-52) writes the state "sent" and sends no more until GitHub accepts a sign-in. KEPT and QUEUED count. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/aws_target.py:458` | `send_duty_notice` | The callers keep a notice pending only for False. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/aws_target.py:1315` | `deliver_service_restart` | The notice is then not pending, also for KEPT. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/launch_watch.py:329` | `send_notice` | _confirm_notice deletes pending_notice for each of these statuses. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/ledger.py:2670` | `send_read_failure_notice` | A returned address means that the notice is delivered (line 7359). | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/ledger.py:2704` | `_send_cost_notice` | Line 7319 saves ChargeReadNoticeDelivered. Line 5651 uses the same result. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/ledger.py:4589` | `send_limit_event` | record_limit_alert then closes the limit event. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `aws_target/ledger.py:5622` | `check_cost_read_overdue` | An accepted key includes a kept notice. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `bevy_upgrade/upgrade_schedule.py:67` | `tell_showrunner` | KEPT returns True, the same as SENT. The caller in bevy_upgrade.py (outside the list) gets True as "told". | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/admission_alerts.py:74` | `send_admission_alert` | Callers use True as delivered. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/admission_alerts.py:98` | `deliver_source_refusal` | A KEPT or QUEUED result closes the source alert. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/admission_service.py:570` | `AdmissionAlertSend.send` | True means exit 0 or 1. The callers below use it as delivered. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/admission_service.py:632` | `deliver_reading_alert` | A KEPT or QUEUED result closes the reading alert. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/admission_service.py:6357` | `_send_guest_cleanup_alert` | The watch (lines 6328-6330) sends no more alerts after True. True includes KEPT and QUEUED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `build_queue/head_stall.py:521` | `_send_alert` | `send_alert` (508-510) saves "alerted". `watch_space` (569-577) saves or removes the space alert record. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `buildlog/mac_idle.py:247` | `notify_build_queue` | The outage and repair notices count as sent for KEPT and QUEUED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `buildlog/machine_watch.py:662` | `send_session` | Lines 877-881 save sent=True for the outage. Lines 802 and 808 add the recipient to the "sent" list. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `buildlog/vault_pull.py:568` | `tell_owner` | KEPT and QUEUED become Done. The callers (676, 688) count only a refusal as a failure. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `herdr/pass_notices.py:361` | `_send` | `_deliver_held` reads this result as accepted for KEPT and QUEUED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `herdr/pass_notices.py:457` | `_deliver_held` | `_settle` closes the held notice, so it is not sent again. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `lint/sweep.py:3547` | `run_send` | DELIVERED includes KEPT. The floor record saves accepted results. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `lint/sweep.py:3570` | `send_holder_message` | send_floor_holder_messages lists the holder as told. send_floor_alert (callers 1283, 3197, 5222, 5600) saves a receipt or deletes the request file. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `lint/sweep.py:6377` | `send_sweep_keep` | The caller (6355-6365) then writes the told markers and deletes the rescue records. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `mac_test/mac_test.py:1020` | `send_message` | Its caller at 2292 uses True as sent. The callers at 1388, 2030 and 2299 ignore it. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `mac_test/mac_test.py:2292` | `full_settle` | KEPT and QUEUED close the owed message. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `maintenance/folder_size.py:124` | `_notify` | `_check_producers` (line 214) saves accepted=True, and no more notice goes out for this crossing. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `message/escalate.py:546` | `forward_review_hold` | Lines 587 and 622 clear review_reason after the success. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `message/failed_lookup.py:211` | `send_notice` | Line 257 then resets the count for the sender as DELIVERED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `message/notifier.sh:394` | `instance_tick` | A cleared NOTICE_ID means that the notice is not sent again. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `message/rca.py:305` | `send` | Exit 0 includes KEPT and SKIPPED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `message/rca.py:323` | `tell_owner` | A KEPT message closes the duty to tell the owner. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/after_merge_gate.py:73` | `run_gate` | The helper records the recipient as delivered on any exit 0, KEPT included. | Edit in the helper: scripts/production/checkpoint_gate.py:1467. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/after_merge_gate.py:81` | `run_gate` | The helper records the recipient in delivered_to on any exit 0. | Edit in the helper: scripts/production/checkpoint_gate.py:1467. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/after_merge_gate.py:142` | `retry_placement` | The helper records the recipient in delivered_to on any exit 0. | Edit in the helper: scripts/production/checkpoint_gate.py:1404. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/broadcast.py:374` | `send` | An empty string means "accepted", and it hides KEPT from the caller. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/checkpoint_gate.py:1442` | `send_result` | Exit 0, also for KEPT, records the recipient in delivered_to, and the notice never goes again. This function has the name send_result, but it is not the parser module. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/gate.py:3864` | `merge_checkpoint` | The helper saves the count as alerted for KEPT and QUEUED. | Edit in the helper: scripts/production/change_record_alert.py:115. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/gate.py:4467` | `_send_main_red_notice` | Any exit 0 becomes "told", and notice_delivered stops the notice. | Edit in the helper: scripts/production/showrunners.py:534. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/gate.py:4613` | `alert_main_red_unassigned` | Any exit 0 marks the alert as sent, so it does not repeat. | Edit in the helper: scripts/production/showrunners.py:534. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/land_queue.py:2004` | `send_merge_wake` | On any exit 0, _deliver_claim removes the claim notice. KEPT closes the duty. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/merge_checkpoint.py:2751` | `install` | The helper saves the count as alerted for KEPT and QUEUED. | Edit in the helper: scripts/production/change_record_alert.py:115. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/merge_checkpoint.py:2836` | `notify_style` | Exit 0 of style_sync.py writes the receipt file. style_sync.py accepts KEPT and also exits 0 after its own send failure. | Edit in the helper: scripts/style/style_sync.py:131. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/merge_checkpoint.py:3062` | `deliver_gate_result` | The helper records the recipient as delivered on any exit 0. | Edit in the helper: scripts/production/checkpoint_gate.py:1404. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/merge_checkpoint.py:6794` | `send_showrunner_message` | Any exit 0 writes the owner-notice receipt file, KEPT included. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/refused_actions.py:606` | `_send_notice_text` | Any exit 0, and QUEUED, marks the refusal as notified. KEPT and SKIPPED are not separated. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/showrunners.py:538` | `send_to_address` | Exit 0, also for KEPT and SKIPPED, gives "told <recipient>" and an empty failed list. Callers use failed to decide if the notice is done. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/showrunners.py:595` | `tell_others` | A KEPT result is not in failed, so the batch looks complete. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:1608` | `prompt_owner` | Any exit 0 records the owner as told. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2009` | `queue_top_priority_deliveries` | KEPT sets caller_sent, and the attempt file can then be removed. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2189` | `queue_permission_refusals` | Any exit 0 deletes the only saved refusal notice. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2234` | `delivery` | KEPT sets bump_sent or tell_sent, so the watcher stops the send. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2257` | `notice_handed_off` | KEPT and QUEUED count as handed off, and send_all then records the notice as sent. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2278` | `send_all` | Exit 0 records the notice as sent for each kind. It does not separate KEPT from SENT. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2704` | `checkpoint_send_confirmed` | KEPT returns True, and send_checkpoints saves reported=now. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:2805` | `send_checkpoints` | KEPT closes the checkpoint report. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/stall_watch.py:3303` | `main` | The helper records the owner as told on any exit 0. | Edit in the helper: scripts/message/rca.py:454. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/the_list.py:7365` | `remind_late_producers` | KEPT, and also QUEUED, HELD and PENDING, write the day receipt. The report then does not go again on that day. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/the_list.py:13633` | `_run_eta_move` | KEPT, and also QUEUED, HELD and PENDING, delete the request field. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/the_list.py:14161` | `_notify_question_asker` | KEPT writes the receipt with the key, and the notice does not go again. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/unrouted_alert.py:31` | `send_message` | A normal return means accepted. The function hides KEPT from its callers. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/unrouted_alert.py:157` | `_notify` | KEPT writes sent true, and the alert for this row and reason never goes again. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/worker_capacity.py:355` | `_send` | broadcast returns no failure for KEPT, so the digest is saved and the report stops. | Edit in the helper: scripts/production/broadcast.py:374. Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `production/worker_capacity.py:538` | `_send_account_notice` | KEPT deletes the saved notice. HELD, REFUSED and PENDING also delete it. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `review_links/change_page.py:2003` | `DeliveryStatus.notify_closeout_failure` | The entry in messages stops each later notice. For a staff row with no durable owner (LegacyOwner), KEPT becomes DeliveryConfirmed in send_to_staff. For a StaffOwner, KEPT becomes DeliveryUnconfirmed. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `settings/local_key_notices.py:89` | `deliver` | The history gets "accepted", and the notice is never sent again. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `style/style_sync.py:967` | `handoff_notice` | The function knows the difference. But both callers (1075, 1113) run ledger.handoff_send for "queued" also. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `whoami/five_hour.py:270` | `send_notice` | relay returns None for KEPT, SKIPPED and REPLACED. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |
| `whoami/quota_alert.py:1957` | `relay` | `blocked` (3576) prints "sent", and five_hour records the recipient as told. | Close at `saved`, `submitted` or `confirmed`. Save SEND_ID. Say “saved”. |

## 3. Report: 24 places

These places print a failure or return the result to a person. They close no duty on a wrong receipt.

| File and line | Function | Result now | Change |
| --- | --- | --- | --- |
| `agents/restart_support.py:151` | `send_message` | maps each outcome to its own kind | Print all result lines. Say “saved” for KEPT. |
| `agents/stop_resume.py:5246` | `_early_exit` | prints "told <name>" for exit 0 | Print all result lines. Say “saved” for KEPT. |
| `agents/stop_resume.py:7582` | `move_member` | prints "told <name>" for exit 0 | Print all result lines. Say “saved” for KEPT. |
| `aws_target/cloud_gate.py:97` | `alert_gate_fault` | prints when the outcome is not sent, kept, queued or skipped | Print all result lines. Say “saved” for KEPT. |
| `aws_target/ledger.py:2621` | `send_settled_changes` | True only for exit 0 and a SENT: or SKIPPED: line | Print all result lines. Say “saved” for KEPT. |
| `bevy_upgrade/upgrade_schedule.py:89` | `retire_message` | Exit 0 returns. A nonzero exit prints the failure. | cargo-courier send has no retire command and no --key. Retire by SEND_ID needs another command. |
| `build_hold/build_hold.py:759` | `send_holder_message` | exit 0 or 1 gives HolderMessageSent; the callers (2314, 2380) print only a failure | Print all result lines. Say “saved” for KEPT. |
| `build_queue/admission_service.py:7406` | `_send_mac_return_alert` | returned as a Future (line 5755); lines 7366-7368 clear pending_alert when the Future is done, for True and for False | Print all result lines. Say “saved” for KEPT. |
| `build_queue/kill_action.py:1432` | `deliver` | SENT, or SKIPPED with a confirmed delivery, gives SENT; QUEUED, KEPT and another SKIPPED give QUEUED; REFUSED, FAILED and HELD give FAILED; another result gives RetryNotice | Print all result lines. Say “saved” for KEPT. |
| `herdr/turn_end.py:755` | `_report_missing_worker` | sent, queued or skipped is quiet; another outcome goes to the hook log | Print all result lines. Say “saved” for KEPT. |
| `herdr/turn_end.py:779` | `_report_hook_failure` | sent, queued or skipped is quiet; another outcome goes to the hook log | Print all result lines. Say “saved” for KEPT. |
| `herdr/turn_end.py:1925` | `report_ended_turns` | sent, queued, kept or skipped is quiet; another outcome adds an anomaly line | Print all result lines. Say “saved” for KEPT. |
| `lib/main_sync.py:302` | `notify` | ignored | Print all result lines. Say “saved” for KEPT. |
| `lint/sweep.py:7177` | `sweep_unused_folders_all_machines` | a non-zero exit is printed | Print all result lines. Say “saved” for KEPT. |
| `maintenance/herdr_upkeep.py:136` | `_report_rules_change` | sent, kept, queued, skipped or replaced returns without text; another outcome prints to stderr | Print all result lines. Say “saved” for KEPT. |
| `production/broadcast.py:318` | `_send_message` | send_result.send_outcome reads the exit code and stdout. It also reads stderr for the client arrival, staff problems and BROADCAST_NOTICE. It returns SendAttempt with sent, kept, skipped, not reached or NOT sent. An announcement with KEPT gives "not reached". | cargo-courier refuses --announcement, --delivery-id, --broadcast-retry and --broadcast-notice, and it sends to one recipient at a time. Move these functions to broadcast.py or keep send.py here. Add SEND_ID to each delivery line. SEND_STATE can replace the stderr checks. |
| `production/cutover_proof.py:348` | `main` | due_notice (290-299) reads the outbox line of the test double. It checks the program name "send", one line, and the not-before key in the arguments. | Edit in the helper: scripts/production/the_list.py:14085. Change the patched script and the outbox check to cargo-courier. The check cannot use --key; it needs another mark, such as the message text. |
| `production/gate.py:709` | `tell_memory_stop` | A nonzero exit raises ValueError, and the gate prints that the memory stop message could not be sent. Exit 0 has no effect. | Print SEND_ID and SEND_STATE. Say that the message is only saved when the result is KEPT. |
| `production/gate.py:5809` | `tell_time_limit` | A nonzero exit prints the failure. Exit 0 prints stdout. | Send the report with --file, because a long report can exceed the argument size limit. Remove --key. Print SEND_ID and SEND_STATE. cargo-courier must accept codex: addresses. |
| `production/log_backup.py:532` | `alert_failure` | A nonzero exit prints to stderr. Exit 0 has no effect. | Remove --key and --repeat-minutes, and keep the repeat window in this program. Print SEND_ID and SEND_STATE. |
| `production/plan_write.py:144` | `_send_message` | No output, or a nonzero exit, raises ValueError. Exit 0 returns only the first result line to the model. | Return all result lines, so that the model sees SEND_ID, SEND_STATE and SEND_ACTION. Remove --recipient-kind. |
| `production/unit_phases.py:1964` | `send_anomalies` | A nonzero exit prints the anomaly. Exit 0 has no effect. | Remove --key and --repeat-minutes, and keep the repeat window in this program. Print SEND_ID and SEND_STATE. |
| `production/unrouted_alert.py:83` | `message_outcome` | It returns send_result.send_outcome and the error text. Exit 2 with empty stdout gives a confirmed refused outcome with the stderr text. A timeout in the List timer gives TimerSendStopped. | This is the central place to parse SEND_ID, SEND_STATE and SEND_ACTION. Remove the pass-through of refused options. Keep the case of exit 2 with text on stderr only if cargo-courier does the same. |
| `style/style_sync.py:133` | `sync_notice` | sent, skipped, kept or replaced returns; another outcome raises and is printed | Print all result lines. Say “saved” for KEPT. |

## 4. State: 19 places

These places read the saved files, keys or texts of `send.py`. They get no command output. For a transferred recipient they find nothing, so they need `cargo-courier status`.

| File and line | Function | Result now | Change |
| --- | --- | --- | --- |
| `agents/detached_runs.py:1723` | `_prune_finished_locked` | keeps run files that a waiting result still needs | Read the new result queue when the queue moves. |
| `agents/detached_runs.py:2952` | `waiting_worker_result` | returns True while a result waits | Read the new result queue when the queue moves. |
| `agents/shutdown.py:64` | `_release_live_director` | sent, queued, kept or skipped is a success; another outcome raises OSError | none for a direct send: it is mailbox work. It needs a new home before send.py is removed. |
| `herdr/pass_notices.py:314` | `_received` | reads the saved key state of send.py | Read SEND_STATE for the saved SEND_ID, because cargo-courier has no key state. |
| `hooks/stop-direct-continue.py:148` | `unit_work_state` | finds waiting mail | Read the new mailbox when the queue moves. |
| `message/switch_queue.py:73` | `without_received` | removes entries that the pane received | Use the confirmed SEND_STATE for entries that cargo-courier sends. |
| `message/waiting_notice.py:185` | `candidates` | reads the saved states of send.py to find kept messages with no receipt | Read SEND_STATE by SEND_ID for messages that cargo-courier sends. |
| `production/the_list.py:6916` | `_held_copies` | It asks if the sender still holds the copy for a notice key. _fire_scheduled_item (7228) skips a HELD notice while the copy waits. If the records are unreadable, it answers True. | cargo-courier does not write these key states. Read the state of the saved SEND_ID in place of the key. |
| `review_links/change_page.py:2946` | `relay_failed` | It compares an error text with the RELAY_FAILED text of the sender. True ends the retries. | Use SEND_STATE failed or uncertain in place of a text comparison. |
| `review_links/image_store.py:353` | `_delivery_progress` | It decodes the saved waits (resume, batch, held, queued) of each recipient into HandoffWait values. | Add a field for SEND_ID for each recipient. HandoffWait must accept the values that cargo-courier gives (resume and batch). |
| `review_links/images.py:866` | `WAIT_WORDS` | It gives the user one sentence for each wait value, and _wait_text (874) builds the text. | Use SEND_ACTION or SEND_STATE for the text. cargo-courier gives only resume and batch in SEND_HANDOFF. |
| `review_links/images.py:1436` | `_legacy_image_delivery_address` | It reads the roster match. A closed or stopped worker gives UnavailableImageRecipient. | Move matching_recipients to a module that stays when send.py goes away, or use the REFUSED result of cargo-courier. |
| `review_links/notice_alerts.py:67` | `former_owner_received` | It returns True if a transcript receipt proves that the message arrived. An error gives False. | Ask for the state of the saved SEND_ID. Only confirmed gives True. |
| `review_links/notice_alerts.py:96` | `active_rows` | It collects each active kept row from the queue files. | cargo-courier has its own store. Replace this read with its state for a SEND_ID. |
| `review_links/notice_alerts.py:128` | `stop_evidence` | It finds why a copy waits: pause, queue, group or none. It also finds if the sender already gave an alert. | SEND_HANDOFF and SEND_STATE replace pause, queue and group. The sender_alerted fact has no equal in cargo-courier. |
| `review_links/notice_alerts.py:184` | `apply` | It counts the stops of an unconfirmed delivery. It calls alert at the copy limit. A held or not_arrived result sets the count to 0. A true alert result saves the accepted state. | Move the copy limit to the List config. Use SEND_STATE in the failure type. |
| `review_links/receipt_alert.py:73` | `_sender_states` | It returns the key states, or an empty dict if they are unreadable. | cargo-courier writes no key states in this format. Read the delivery state by SEND_ID. |
| `review_links/receipt_alert.py:84` | `_sender_alerted` | It checks the key kept-handoff:<notice>. It returns True only if the alert is accepted, has a send time, is not pending and does not wait. | The kept-handoff alert is a function of send.py. Replace this check with the state of the saved SEND_ID. |
| `whoami/five_hour.py:181` | `cancel_outgoing_notices` | exit 0 deletes the saved notice | none for a direct send: this is a send.py subcommand that cargo-courier does not have. Keep send.py for it, or give the subcommand a new home before send.py is removed. |

## 5. Phone: 19 places

These places send to the phone of nate. cargo-courier refuses that address. They already treat a push that waits during quiet hours as sent. This audit does not change that.

| File and line | Function | Result now | Change |
| --- | --- | --- | --- |
| `accounts/login_sittings.py:349` | `send_push` | A kept push becomes PushSent. | None for the new lines. It stays with `send.py`. |
| `accounts/login_sittings.py:361` | `retire_push` | exit 0 returns ReminderRetired | None for the new lines. It stays with `send.py`. |
| `agents/stop_resume.py:5074` | `_send_move_push` | send_restart_failure (5181, 5183) uses the wide form and marks the restart failure as accepted. | None for the new lines. It stays with `send.py`. |
| `aws_target/aws_target.py:217` | `snapshot_failure_notice` | The caller (line 941) keeps the notice pending only for False, so KEPT counts as sent. | None for the new lines. It stays with `send.py`. |
| `backup/state_backup.py:431` | `run` | exit 0 deletes the alert-pending file | None for the new lines. It stays with `send.py`. |
| `build_queue/admission_client.py:2601` | `down_alert` | A kept push also reaches outage_alerts.delivered. | None for the new lines. It stays with `send.py`. |
| `buildlog/mac_idle.py:471` | `push_outage` | send_user_push returns True for each exit 0, KEPT included. | None for the new lines. It stays with `send.py`. |
| `buildlog/machine_watch.py:692` | `push_to_nate` | send_user_push returns True for each exit 0, KEPT included. | None for the new lines. It stays with `send.py`. |
| `lint/sweep.py:3628` | `send_phone_push` | The caller (5230) saves CrossingReceipt.ACCEPTED for a kept push. | None for the new lines. It stays with `send.py`. |
| `lint/sweep.py:3661` | `retire_floor_fall` | reads "dropped N kept push(es)" | None for the new lines. It stays with `send.py`. |
| `message/escalate.py:457` | `close` | exit 0 lets it delete the hold | None for the new lines. It stays with `send.py`. |
| `message/escalate.py:527` | `deliver` | `due` (line 627) records outcome "sent" for each exit 0, KEPT included. | None for the new lines. It stays with `send.py`. |
| `message/rca.py:346` | `retire_alert` | exit 0 means retired | None for the new lines. It stays with `send.py`. |
| `notify/push_texts.py:279` | `send_user_push` | Exit 0 includes KEPT and SKIPPED. machine_watch and mac_idle save the True result as "sent". | None for the new lines. It stays with `send.py`. |
| `production/gate.py:4194` | `push_nightly_result` | Any exit 0 saves the push as accepted, SKIPPED and KEPT included. | None for the new lines. It stays with `send.py`. |
| `production/nightly_run.py:60` | `send_push` | Exit 0, also for KEPT or SKIPPED, returns True. The comment at line 58 says that the gate then saves a receipt. | None for the new lines. It stays with `send.py`. |
| `production/stall_watch.py:1594` | `prompt_alert` | Any exit 0 stops the alert and opens the case. | None for the new lines. It stays with `send.py`. |
| `production/stall_watch.py:2015` | `queue_top_priority_deliveries` | Any exit 0 sets push_sent, and the attempt file can then be removed. | None for the new lines. It stays with `send.py`. |
| `whoami/quota_alert.py:2044` | `tell_user` | The callers (3168, 3299, 3317, 3743) save the push as delivered. | None for the new lines. It stays with `send.py`. |

## Not proved

- `agents/shutdown_failures.py:53`: how `send.py` saves the key of a kept message was not traced.
- `bevy_upgrade/upgrade_schedule.py:67`: the use of its result in `bevy_upgrade.py` was not read.
- `production/merge_checkpoint.py`, `file_mac_base_bugs`: it reaches `new_item.file_bug` through a server. That path was not followed.

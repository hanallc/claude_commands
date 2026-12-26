# Staff file accessors

This is the list of every place that reads or writes the staff file, `~/.local/state/staff/staff.json`.
Use it to find each place to change in a staff migration. The spec is `docs/plans/staff-lifecycle.md`.

The check in `scripts/production/test_staff_accessors.py` fails when this table omits an accessor. Before a migration, run the check and add each file it names.

The table excludes Python test modules.
`staff.py` owns reads and writes.
On natedev, each Python accessor reads `staff.json` in its own process.
On the Mac, `staff.py` asks natedev over SSH.

## Staff identity and kinds

`StaffRow` holds `id`, `kind`, `name`, `parent`, `current_session`, `worktree`, `doc`, `role`, `home`, `run`, `paused`, `exited`, and `unknown_fields`.
The fixed `id` identifies a member across session changes.
`parent` is `ReportsTo(id)` or `StaffRoot`.
`current_session` holds the native Claude session ID or Codex thread ID.
`run` holds `OpenRun(path)` or `NoRun`.
`set_run` stores the open run path.
`clear_run` clears pointers that match the supplied run path.

`StaffRow.duties` stores the known duties as a tuple of `Duty` values.
`StaffRow.unknown_duties` stores the unknown names.
The writer saves both in the JSON `duties` list: the known names first, then the unknown names.
The writer omits the key when the row has no duties.
The staff writer permits one current row per known duty. `staff.duty_holder` finds that row or returns `NoDutyHolder`.
`agents duty list` uses this lookup for each `Duty` value.
It lists each unknown duty and its holder after the known duties.
Retirement of a row with unknown duties requires a copy that recognizes those duties.
An exit keeps the duties on their current row. An exited row cannot receive duties.
`staff.can_take_duty(row, duties)` allows a unit, showrunner or producer. `DUTY_KINDS` names each duty that only one kind of staff can hold.

`DELIVERY_FAMILY` names the family of each delivery duty. `staff.can_take_duty` and `staff.move_duty` allow only a unit that runs on that family.
`models_registry.member_family` gives the family of the unit. An unknown family is refused.
The holder keeps its family. Each staff write that moves it to the other family is refused, and the model commands refuse before they stop a session.
A model change for all units leaves the holder out when it would change its family, and names it.
Each program change checks the duty before it starts. The fence checks it again in the same staff transaction, before the session stops. A refused change sets no fence. A fenced unit cannot take a delivery duty.
A start or a resume of the holder uses the family of the duty. A saved program change waits until the duty moves.
A change to an unknown family is also refused.
`agents exit` of a holder works and prints that urgent mail of the family waits.
The JSON row of a holder has the integer `delivery_generation`. The staff writer sets it in the same transaction as each staff edit.
The first holder gets 1. The number grows by 1 when the duty moves, or when the session, family, account home, machine or exit state of the holder changes.
Other changes keep the number. A row without a delivery duty has no `delivery_generation`.

After each staff transaction, the staff writer runs `cargo-courier staff-index build --staff <record>` in the staff lock.
A transaction with no change runs it also, so the next staff call repairs a stopped run. The writer searches the PATH, then `~/.local/bin` and `~/.cargo/bin`, because a service can have a shorter PATH.
If the program is absent and there is no index, nothing runs and no failure stays saved. If there is an index, an absent program is a failure. A private record (`STAFF_FILE`) gets no index.
A failure prints one line to stderr and keeps the staff write. `cargo-courier` refuses the old index as stale.
`staff.index.fault.json` beside the record keeps the failures in sequence. A good build removes the file. If the removal fails, the writer prints one line and counts no failure.
From the second failure in sequence, the writer or the scan starts `courier_index_notice.py`, which sends a notice to the holder of `message-owner-notices`.
The time of the first failure is the key of the notice. `send.py` accepts one notice for each key, so the holder gets one until a build is good.
A failure 600 s or more after the last start starts the process again. Thus a send that failed is tried again at most 6 times an hour. Errors of the send go to `staff.index.notice.log`.
A build has a limit of 5 s. After a build reached the limit, staff writes and scans do not start the program for 60 s. The index stays old until the first staff call or scan after that time.
The Mac copy runs the same command on the Mac after it replaces the record there. It searches the same folders.
If that build fails, its error text goes to `mac-copy.log` beside the record on natedev. The copy does not count this failure. If the Mac has an index, that index is then older than the record. A scan on the Mac builds it again, counts its own failures and sends the notice from the second one.

The staff writer starts `cargo-courier` for its members on this machine. `_find_courier_members` is the one rule for the wakes, the restore, their due files, their notices and the scan timer. A row of this machine is a member if it has the mailbox `cargo-courier`, or if the folder `pending` of one of its two mailboxes has a file. Such mail stays after `mailbox_transfer.py rollback`. A mailbox with the mark `taken` does not count, because `mailbox_transfer.py rollback <member> --take-mail` gave its mail to `send.py`. The marks are files in the folder `staff.courier.stopped` beside the record. If that folder is not readable, no mark counts. A row without a machine gets no start.
The folder is `cargo-courier/mailboxes/<mailbox>/pending` in the state home, and `courier_index.pending_folder` gives its path. Each file in it is one complete message. The temporary files are in the folder `tmp` of the mailbox. `cargo-courier` removes the file after it saves the receipt of the delivery. The file of a damaged message can stay in `pending` when the folder `damaged` is full.
Each use of the rule reads the names in the folder `mailboxes` one time and then reads only the mailboxes that exist. If the folder does not exist, the rule reads no mailbox. If the folder `mailboxes` is not readable, each use prints one line and counts each row of this machine as a member. If one mailbox is not readable, it prints one line and counts the row of that mailbox.
With 426 rows, one use takes 0.05 ms without the folder, 0.9 ms with one mailbox and 12 to 16 ms with one mailbox for each row. A staff transaction uses the rule about 6 times in the staff lock.
A row has two mailboxes: `staff-<id>`, and the mailbox of its current conversation. That is `session-<conversation id>` for Claude, or `codex-<conversation id>` for Codex. A row without a conversation has only `staff-<id>`.
Each start that is owed is a file in `staff.courier.due` beside the record. The name of a mailbox is for `cargo-courier wake --mailbox <name>`, and `restore` is for `cargo-courier restore`. Each mailbox has its own file and its own start, so a failure of one does not stop the other. The file holds its reason: the time when it became due and a unique word. Its change time is the time of the last start, and 0 before the first start. A new reason replaces the file.
A stored change that lets a member take mail again makes its two wakes due: a new session, the end of a pause or an exit, a new row, a move to this machine, or a change of the mailbox owner. The writer saves the files in the staff lock before the record. A member that is still paused or exited gets none.
`staff.recover_after_restart` makes the two wakes due and starts them when a session resumes with no row change. A paused or exited member gets none.
A boot identity that differs from `staff.courier.boot` beside the record makes a restore due. A machine without a readable boot identity (macOS) gets no restore.
After the release of the lock, each staff transaction starts the new wakes and each due file whose last start is 60 s ago or more. The process removes the file only after an end with 0, and only if the file still has the reason of that start. The writer removes the file of a mailbox that no member has, for example the mailbox of an old conversation. It keeps such a file while its reason is less than 60 s old, because another writer saves the file before the row. The first staff write after that time removes it. If no member is left, no staff write removes the last file. The scan removes it when it is 600 s old, without a notice. Nothing starts such a file, and it gives no notice.
The scan timer `director-group-retry-<platform>` calls `staff.check_courier_work` before it scans the director groups. It starts no wake and no restore, and it does not look at the boot. `cargo-courier` or a staff write starts them.
The call builds the index if `staff.index.fault.json` exists, or if the index is older than the record. If a staff writer holds the lock, that writer builds it.
Then it sends each owed notice and waits for the notice programs. The limit of this wait is 15 s in total, because systemd stops the programs at the end of the scan.
After a good send, the scan sets the change time of the due file to 2038 (`NOTICE_SENT`). Thus the scan sends no second notice. The next staff write starts the file at once. After a failed send, the scan saves the time of the try. The next try comes in the next period of 600 s. A failed notice moves the next start of a staff write by 60 s at most.
The scan also removes the file of a mailbox that no member has, if that file owes a notice. It gives a damaged file a new reason.
Without a staff write, the first notice starts about 695 s at most after the last reason, while the timer runs: the age of 600 s, an earlier scan of 60 s, an interval of 30 s and an index build of 5 s. A staff write does not make this time longer. The notices of the other due files come after it in the same scan, or in a later scan when the 15 s end.
Each session start on the machine that writes the staff record starts the timer if it is absent. A staff write does not start the timer. A session start on the Mac does this only if a row of the Mac is a member of `cargo-courier`.
The writer does not wait. A failure prints one line to stderr and keeps the staff write. Errors of the program go to `staff.courier.log` beside the record.
A due file owes a notice when its reason is 600 s old. It gets one try in each period of 600 s after that, at the first start of a staff write or at the first scan. `_owes_notice` decides this for the staff write and the scan. `courier_index_notice.py` sends the notice. It names the mailbox or the restore, the log and the command to run by hand.
The notice of the scan also names the cause: `cargo-courier` is not found, no start was made, or no start ended with 0. For the last cause it quotes the last line of `staff.courier.log` if the log is newer than the reason. All mailboxes write to this log.
The reason is the key of the notice, so `send.py` accepts it one time.
A private record (`STAFF_FILE`) starts nothing.

`StaffRow.mailbox_owner` reads the optional top-level field `mailbox` (List 6211). `set_mailbox_owner` writes or removes it in one staff transaction, and only on the staff authority.
`mailbox_transfer.py start <member>` is the command that writes the field, and `mailbox_transfer.py rollback <member>` removes it. With `--take-mail`, the rollback first takes the waiting mail out of a cargo-courier that does not work. `start` runs `cargo-courier move start` for the two mailboxes before it writes the field, and it refuses if one of them fails. A second run changes no field, and it completes an index build or a wake that a stopped run did not start. A second `start` first checks that the old mailbox is empty. No person writes the field by hand.
Both commands refuse the write if the session or the mailbox owner of the member changed after the check.
`start` refuses a worker, a paused member, an unknown value, a member of another machine, an absent cargo-courier, an open account move, a mailbox with mail in `send.py`, and a family whose route in `send.conf` (`courier.route.claude` or `courier.route.codex`) is not `on`.
`start` also refuses if, after the transfer, no holder of `MESSAGE_OWNER_NOTICES` or `UNROUTED_ALERTS` has a mailbox in `send.py`. No member could then read the notices of failed messages. The check runs under the message lock, so two starts cannot pass it together. The refusal says to give one of the two duties to a member whose mailbox stays with `send.py`. `rollback` does not have this check.
Before the first `start`, these programs must end if they loaded `send.py` without `mailbox_guard.py`: the release workers of `send.py`, the programs of `detached_runs.py`, and the detached account moves of `stop_resume.py`.
An absent field means `send.py`. The value `cargo-courier` means that cargo-courier owns the mail for `staff:<id>` of that row.
Another value gives `UnknownMailboxOwner`, and `session_send.send_argv` then selects `refused_send.py` for each send that cargo-courier could take. That program refuses the send and names the row.
If the program of cargo-courier is absent, `send_argv` selects `send.py`, which keeps the message in the outbox of the member. `send_argv` searches the same folders as the staff writer.
The holder of `MESSAGE_OWNER_NOTICES` gets one notice for each wrong value, and one notice each day (UTC) for each machine and name of an absent program. If the notice fails, the result of the send stays the same and stderr gives the cause.
`send.py` checks the field under the lock of the mailbox. This check covers the sends with an option that only `send.py` accepts.

Alert settings name duties. An unknown name causes a refusal that names the key and value.
Alerts with a console fallback go to the staff row in `console.conf` under `owner.default` when the duty has no holder.
The fallback message names the missing duty and gives the `agents duty move` command.
The Accounts fault alert requires a current duty holder.
If no one holds the save-faults duty, Review sends the Save failed alert to the console owner.
Review retries if neither recipient can receive the alert.

| Duty | Setting or use |
| --- | --- |
| `scratch-folder-cleaner` | No reader. The scratch sweep sends no notice since List 2858. |
| `simplify-reports` | `adhoc_review.conf` `simplify_report_recipient` |
| `aws-cost-changes` | `aws_target.conf` `cost_explorer_change_recipient` |
| `aws-notices` | `aws_target.conf` `notification_recipient` |
| `backup-alerts` | `production_backup.conf` `failure_alert_recipient` |
| `prompt-ledger-alerts` | `prompt_ledger.conf` `alert_to` |
| `unrouted-alerts` | `review_links.conf` `unrouted_alert_recipient` |
| `change-record-alerts` | `change_review.conf` `change_record_alert_recipient` |
| `account-faults` | Accounts fault alert 75 |
| `move-faults` | Move fault alert 82 |
| `save-faults` | Review and Studio save and load alert 79 |
| `kept-branches` | `worktrees.py finish` exit 3: the line names the holder, who decides about a pushed branch that is not on main (List 3016). The build folder sweep sends the saved commits of a retired unit to the holder when no live producer is on record. |
| `unit-anomalies` | `production.conf` `unit_anomalies_to` |
| `showrunner-faults` | `showrunners.conf` `faults_to` |
| `settings-key-notices` | `settings.conf` `local_key_notice_to` |
| `aws-spending-guard-alerts` | `send.conf` `failed_lookup_owners` entry for `aws-spending-guard` |
| `sample-alert-message-agent` | `push_samples`: the holder's name fills the agent values of push text examples (List 3021). Only a showrunner can hold it. |
| `missing-agent-questions` | A question, a Bug, an Investigation or a Proposal that nate sent from New item goes to the holder when its agent and that agent's producer are not available or give no answer (`the_list.question_route`). The holder also gets a notice when stall watch cannot refuse the permission prompt of another producer. An alert about a change whose producer has no current session also goes to the holder (`change_routing.StaffRouting.unrouted`). Only a producer can hold it. |
| `vault-save-alerts` | Vault save stops (`scripts/maintenance/vault_save.py`, Alerts row 78) |
| `account-launch-warnings` | Accounts page launch warnings |
| `build-folder-sweep-alerts` | Build folder notices and nightly sweep failures |
| `gate-alerts` | Gate memory stops |
| `template-fix-notices` | Push template review failures that need a fix |
| `quota-notices` | `showrunners.conf` `always` |
| `aws-gate-faults` | AWS gate faults and CPU gate image alerts |
| `build-queue-alerts` | Queue, admission, and Mac idle notices |
| `machine-outage-alerts` | Machine outages and memory stops |
| `disk-floor-alerts` | Disk floor and sweep alerts |
| `no-worker-mode-notices` | `accounts.conf` `no_worker_mode_fyi` |
| `go-copies` | Copies of List Go messages |
| `change-record-alerts` | Reserved for change record alerts |
| `claude-delivery` | The unit that delivers urgent messages to Claude sessions (List 6211). `agents delivery check` proves the holder, its family, its live process and its listener. `cargo-courier listen --check --session <id>` proves the listener. The present `cargo-courier` does not have this command yet, so Claude is "not ready". |
| `codex-delivery` | The unit that delivers urgent messages to Codex sessions (List 6211). `agents delivery check` proves the holder, its family and its live process, not a listener. |
| `build-reading-alerts` | The build queue alert for an unreadable memory reading |

`Kind` is `Literal["showrunner", "unit", "worker", "producer", "session"]`.
A session has `StaffRoot` as its parent.
Its `launch_folder` field records where it starts.
A unit can still own that folder as its worktree.
`create_session` adds a session and its account in one staff transaction.
A producer has `StaffRoot` as its parent.
It can hold both a worktree and a document.
It can start a staff path, such as `morty`.
`staff_sources` includes producers when it reads active root members.
Restart, shutdown selection, and message routing recognize the same kind.

`StaffRow.home` is `SessionHome(path)` or `HomeUnknown()`.
It records the account configuration folder.
A move can write the target home before start confirmation.
The home alone does not prove a successful start.
`member_account.repair_home` repairs it from a proved live process.

`StaffRow.role` is `KnownWorkerRole(value)` or `WorkerRoleUnknown()`.
`WorkerRole` accepts `impl`, `test`, `fix`, `review`, `astra-designer`, and `astra-reviewer`.
`ORDINARY_WORKER_ROLES` holds the first four. `worker.py add`, `worker.py assign` and `worker_panes.py start-or-resume` accept only these.
`astra-designer` and `astra-reviewer` are the saved values for a designer and a reviewer. `KnownWorkerRole.shown` gives the name that a person sees.
Live worker readers use this staff field without a role-history fallback.
Stored references keep the staff id and resolve current staff facts when used.

## Test-role routes

`is_test_kind` in `scripts/production/development_roles.py` checks the stored staff kind.
Live and test members use the same claim and recovery path for account moves.
`moves.is_profile_member` selects continuing members of either kind and excludes document workers.
`moves.is_test_profile_member` limits pilot role moves and scheduled moves to test members.
The registry uses the production name to distinguish live units with the same name.
A transfer or role change moves named settings with the director and affected units of the same kind.
A mixed group of live and test members keeps its registry rows unchanged.
A retry uses the saved operation and notice ID. A demotion restore also restores the saved settings.
A director with no named settings keeps the role default.
Resume finishes a pending profile publication on the receipt host before it forwards the launch.
Final retirement removes the member’s own model row and account pins.
A stop, pause, pane close or account move keeps the named profile.
A cleanup scan without selected members removes only test state.

A new child takes its test status from its parent's stored kind.
A test producer can start a root showrunner with `add_showrunner.py --production NAME --doc PATH`.
The root takes its test status from the producer's stored kind.
The `i1716-` prefix selects the test kind for a new producer without a parent.

| File | Function | Gate |
|---|---|---|
| `scripts/production/update_registration.py` | `register` | Accept `CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID` for each showrunner. Record the owner of a Codex showrunner. Store the kind of a test showrunner in the timer. |
| `scripts/hooks/staff_start.py` | `record_hook_start` | Collect start evidence for a test producer, including on Stop. |
| `scripts/production/staff.py` | `StaffRow.from_json`, `_resolve_owner` | Read and resolve ownership for test roles and live document workers. A live producer, showrunner or unit holds recorded ownership after a start on Codex and during a switch between Claude and Codex. Its unfenced row resolves to `LegacyOwner`. Preserve incomplete ownership fields on other live rows. |
| `scripts/production/staff.py` | `record_switch_source`, `fence_switch_owner`, `publish_switch_owner`, `end_live_switch` | Record the proved owner of a live producer, showrunner or unit at the start of a switch. Fence it, publish the new session, and remove the recorded ownership at the end. Refuse a live worker. |
| `scripts/production/staff.py` | `publish_owner` | Publish owner proof for a stored test kind. For a live producer, showrunner or unit, publish the family and host only for a start on Codex. |
| `scripts/production/staff.py` | `ensure`, `_ensure_row`, `admit_producer_clone`, `transfer_producer` | Use owner observations and probe for start evidence for test producers. |
| `scripts/production/staff.py` | `ensure`, `update_current_session` | Include `--recover-committed` in the peer command only when the caller supplies an expected owner and requests recovery. |
| `scripts/production/staff.py` | `_check_handoff_owner`, `_changed_native_session`, `_found_backends` | Use recorded proof to check handoffs, change generations, and select worker backends. Refuse a handoff if a test role or live document worker lacks owner proof. |
| `scripts/production/staff.py` | `_with_owner_receipt`, `record_start` | Save dated start evidence for test producers. |
| `scripts/production/staff.py` | `reserve_delivery` | Reserve a delivery only for a test role at the staff authority. |
| `scripts/production/staff.py` | `publish_document_job`, `bind_document_job`, `resolve_document_job`, `retire_document_job` | Bind a fresh test or live document job to a proved native worker generation. Resolve and retire that binding by its job and owner. |
| `scripts/production/staff.py` | `reserve_document_job_host`, `publish_document_job_reply` | Reserve a document job's writable paths across hosts. Allow a new job on those paths after the authority saves the reply. For a caller with no staff row, save its session address and accept the reply from the reserved launch host. |
| `scripts/production/staff.py` | `rename` | Keep the stored kind, recorded ownership, and delivery state when the name changes. |
| `scripts/agents/stop_resume.py` | `code_mode_opening`, `confirm_director_opening` | Save and check the observed owner for a test director. |
| `scripts/message/roster.py` | `_current_owner_entries` | Use resolved proof for recorded addresses, host checks, and parent links. |
| `scripts/message/send.py` | `_staff_recipient_match`, `_staff_delivery_owner`, `main` | Use the recorded owner for test delivery and scheduled target lookup. Use it for a live member only while a switch fences the row. |
| `scripts/message/send.py` | `send_once`, `_once_uses_staff_receipt` | Check a staff receipt after an accepted key only for a staff address, owner generation, delivery ID, or fixed lookup with owner proof. |
| `scripts/message/send.py` | `release_producer_batch`, `release_legacy_review`, `FixedStaffLookup.for_member` | Use the staff snapshot from the batch operation to qualify test owners. |
| `scripts/message/send.py` | `_send`, `_send_staff_owned`, `_send_reserved` | Use the owner generation and delivery ID to reserve and check a recorded delivery. |
| `scripts/message/send.py` | `_submit_codex_pane`, `_submit_codex_batch_pane`, `_save_transport_proof`, `_release_codex_pane_claim` | Save transport proof and classify a released claim by its staff reservation. |
| `scripts/message/notifier.sh` | `cmd_new`, `instance_tick`, `cmd_tick` | Store the test role and read its recorded owner at fire time. Start notice recovery for a pending live or test document job. |
| `scripts/production/broadcast.py` | `_recorded_test_recipient`, `_broadcast`, `_orchestrate`, `_remote_broadcast`, `_retry_delivery_id`, `main` | Use a delivery ID for recorded test recipients. Share it with the peer for a selected test recipient or a retry. |
| `scripts/accounts/accounts.py` | `_member_pin_command`, `move`, `quota_recovery_target` | Use the staff kind to select permitted accounts. Limit test pin expiry to test members. |
| `scripts/accounts/moves.py` | `move_member`, `development_move_member` | Read local staff on the authority. Use the stored kind for account routes, paused profile pins and test pin expiry. |
| `scripts/accounts/unit_watchdog.py` | `_sources`, `_restart` | Check the recorded owner. Match the native claim to the pending request for a live or test unit. Read the program with `conversation_family`. |
| `scripts/production/stall_watch.py` | `watched_staff_unit`, `_showrunner_route`, `showrunner_prompt_work`, `watch_showrunner_prompt`, `_watch_pass` | Track test stalls by the recorded owner generation. Check live Claude and Codex units. Skip a Codex pane that has no staff row. |
| `scripts/herdr/turn_end.py` | `_native_sender`, `_document_job_turn` | Check recorded sender evidence and the native owner of a live or test document job. |

`publish_owner` writes the proved owner and generation.
`reserve_delivery` and `start_delivery` write evidence before transmission.
`mark_delivery_proof`, `confirm_delivery`, and `release_delivery` settle that attempt.
The next reservation removes expired acceptance receipts.
`delivery_receipt_days` sets the retention period for those receipts.
An undated receipt expires because it has no acceptance time.
A started delivery stays pending until durable evidence resolves its transport outcome.

## Producer rows and commands

Each producer loads the common command and reads its job and current work from its README.

| Staff name | Kind | Command | Job contract |
|---|---|---|---|
| `morty` | `producer` | `/producer:produce`, then `docs/producer/list-producer.md` | Tracks the user's items and coordinates their showrunners. |
| `brain` | `producer` | `/producer:produce` | Does the Obsidian operations in the user's personal vault and in the hanadocs vault, and produces its List items for vault, security and accounts work. |
| `dwight` | `producer` | `/producer:produce` | Manages its assigned productions. |

The commands live in `commands/producer/`.
The List rules are in `docs/producer/list-producer.md`. Its operations document is `docs/producer/list-producer-operations.md`.
The Codex command sync names the common skill `producer-produce`.
`producer_folder_root` in `config/staff.conf` selects the document root, with default `~/rust/hanadocs`.
Each producer uses `<root>/<name>/README.md`.
The [shared resume path](shutdown-and-restart.md#producer-launch-and-admission) admits a first conversation through `staff.ensure`.
A producer's `worktree` is its launch folder and owns no path.
`by_worktree` skips producers, and two producers can record one folder.
`merge_checkpoint.branch_keep_reason` and `branch_page.list_branches` read no branch from a producer's folder.
`staff.transfer_producer(identity, session, home, folder)` sets `current_session`, `home`, and the launch folder in one transaction.
It refuses a row that is not a producer and a session that another row holds.
The hidden `transfer-producer` CLI verb sends the write to the owner machine.
`StaffRow.top_item` is `TopItem(number)` or `NoTopItem()`: one List item number, the producer's top priority item.
JSON stores it as the integer `top_item` on a producer row only.
`staff.set_producer_top_item(identity, top_item)` takes a `TopItem` and writes it for an active producer.
The hidden `set-producer-top-item` CLI verb requires `--number` and sends the write to the owner machine.
`the_list.make_top_priority` is its one caller. It checks that the item is open and, for a producer, that the item is its own.
No call clears the field: a reader treats a Closed or missing item as no top item.

## Backend and hold evidence

`StaffSnapshot` derives backend evidence from session records, transcripts, and live processes.
`ClaudeBackend.family` is `claude`.
`CodexBackend.family` is `codex`; its `codex_home` names the serving account.
The worker's recorded `SessionHome` supplies `codex_home` when that home contains its transcript.
A Codex transcript without a matching recorded home gives `BACKEND_UNAVAILABLE`, including when the row has no recorded home.
Shared session folders do not select an account, and these rows never become `ClaudeBackend`.
`BackendUnavailable` names unavailable backend evidence.
A live Claude session can supply backend evidence before its transcript exists.
A caller that already read the session registry sets `StaffSnapshot.running_sessions`, and `backends` then reads no registry.
When several Claude workers need transcript evidence, `backends` scans each projects root once.

`StaffRow.paused` is `Paused(since, by, why)` or `Active()`.
`StaffRow.exited` is `Exited(since, by, why)` or `Active()`.
JSON stores each hold field only when that hold is active.
`pause(reference, why)` and `exit(reference, why)` record the time, caller, and reason through `set_hold`.
`resume(reference)` removes both hold fields through `set_hold`.
These staff functions write the record. The `agents` program owns process control and continuation delivery.

`agents pause NAME --why TEXT` stops the workers and holds the director at its prompt.
`agents exit NAME --why TEXT` stops the director and workers.
`--finish-step` waits for the workers' current tasks first.
`agents resume NAME` sends a paused director one continuation or starts an exited director through the shared resume path.
Failed continuation delivery restores the pause. A failed start retains the exit record.
The production forms use `--production SHOWRUNNER` and accept repeated `--except UNIT` values for pause and exit.
An unmatched exclusion refuses the production command before any write.
Repeated holds keep the original metadata. Rename, move, and retirement of a live unit keep the hold fields.

Rows, locations, and hold records keep fields that the reader does not know in `unknown_fields`.
Writes preserve these fields unchanged. Row changes also preserve them.
The owner keeps an existing location's unknown fields when its path or state changes.
Changes from the Mac use the same owner setters.
A new hold record starts with no unknown fields.
Staff storage uses schema 2.
A change that old code cannot read safely requires a new schema number.
`staff_sources.live` emits observations with schema 3.
`WorkerObservation.identity` is `ClaudeSession`, `CodexThread`, or `BackendUnavailable`.

Run records identify workers through fixed staff references.
The [worker lifecycle](long-lived-workers.md#staff-membership-and-dispatch) defines their stored fields.
Its [admission boundary](long-lived-workers.md#staff-identity-and-admission) publishes the current runtime.

`set_worktree` compares an expected `PresentWorktree`, `RemovedWorktree`, or `WorktreeUnfilled` under the staff lock.
The comparison includes the machine and path when present.
A row lock protects one member during a worker change.
The process that takes the lock records its PID and command in the lock file.
It records its start time when the process read succeeds.
The process clears its record before it releases the lock.
A joined child leaves that record intact.
The busy-row error includes the PID and command when it can read the record.
`staff.child_environment` removes inherited row-lock proofs and the staff ID before an agent starts.
It also removes the [operation configuration](agent-registry.md#agent-environment-boundary).
Staff lock and remote waits read `operation_lock_seconds` and `remote_seconds` from `config/staff.conf` at use.
Each wait uses the smaller configured limit or remaining operation deadline.

## Production document lookup

`StaffSnapshot.by_doc(machine, path)` prefers an exact document path.
Otherwise, it compares the Git common directory and repository-relative document path.
`_document_checkout` reads `.git`, `gitdir:`, and `commondir` without a subprocess.
It returns `CheckoutDocument`, `OutsideGitCheckout`, or `UnreadableGitCheckout`.
A document outside Git matches only an exact path.
Unreadable metadata for the requested document raises `StaffRefused`.
Unreadable metadata for another candidate causes the lookup to skip that candidate.
Several repository matches raise `StaffRefused` with the matching staff ids.
Question writers resolve relative folders from the selected owner's document.
Each checkout therefore uses the same question store.

### Showrunner folders

`session_staff.showrunner_folder(document)` runs Git once in the resolved parent of the staff document.
It returns the Git top level or raises `production_doc.Refusal`.
The showrunner folder follows a staff document move.
`production_session_directory(document)` uses that folder.
Restart reads the session folder on the machine that holds the staff document.
For an enrolled production, the staff document is in the main checkout.
`showrunner_git(document)` reads the main checkout from the Git common directory.
It reads the current branch from Git in the showrunner folder.
The reader refuses a detached HEAD.
`Merge checkout` gives the path of an integration worktree in the same Git repository, or of the main checkout.
Git in that worktree supplies the branch that receives checkpoints.
The showrunner staff row stores `showrunner_log` as a relative path.
`session_staff.showrunner_log` resolves the path below the document's Git top level.
The log must be a separate file in that checkout.
`session_staff.showrunner_log_binding` gives the staff path, or the `<name>-log.md` default for a new row. It never reads the document.
`agents rename` renames the log and saves the new path with the staff name.
A rename to the same name repairs a `-log.md` log that carries another name, for example `natedev-log.md` to `linus-log.md`. A log with another file name, such as a handoff document, stays.
Worktree migration uses the staff document for live and wrapped showrunners.

The folder change updates these files.

- `commands/showrunner/style_report.md`, `commands/showrunner/units.md`
- `docs/as-built/showrunner-automation.md`, `docs/as-built/staff-accessors.md`, `docs/plans/builds-production-live.md`, `docs/plans/natedev-production.md`, `docs/plans/sdlc-production-live.md`, `docs/production_format.md`
- `scripts/agents/shutdown_record.py`, `scripts/agents/test_shutdown.py`, `scripts/agents/test_shutdown_cli*.py`, `scripts/agents/test_shutdown_record.py`, `scripts/agents/test_stop_resume.py`
- `scripts/bevy_upgrade/cli_test_support.py`, `scripts/bevy_upgrade/test_pins.py`, `scripts/bevy_upgrade/test_upgrade_record.py`, `scripts/bevy_upgrade/test_upgrade_report.py`
- `scripts/direct/phase_table.py`, `scripts/direct/test_phase_table.py`, `scripts/direct/test_progress_history.py`
- `scripts/lint/test_origin_deletion_guard.py`
- `scripts/message/test_notifier.py`, `scripts/message/test_roster.py`
- `scripts/production/add_showrunner.py`, `scripts/production/add_showrunner_test_support.py`, `scripts/production/add_unit.py`, `scripts/production/add_unit_test_support.py`, `scripts/production/bind_staff_test_support.py`, `scripts/production/change_review.py`, `scripts/production/checkpoint_run_test_support.py`, `scripts/production/gate_test_support.py`, `scripts/production/merge_checkpoint_test_support.py`, `scripts/production/production_admission.py`, `scripts/production/production_doc.py`, `scripts/production/production_lifecycle.py`, `scripts/production/production_lifecycle_test_support.py`, `scripts/production/promote_showrunner.py`, `scripts/production/rename_test_support.py`, `scripts/production/session_staff.py`, `scripts/production/staff_test_support.py`, `scripts/production/test_add_showrunner.py`, `scripts/production/test_add_unit.py`, `scripts/production/test_change_review.py`, `scripts/production/test_ci_points.py`, `scripts/production/test_demote_showrunner.py`, `scripts/production/test_footer_counts.py`, `scripts/production/test_gate_promotion.py`, `scripts/production/test_log_backup.py`, `scripts/production/test_merge_checkpoint.py`, `scripts/production/test_merge_checkpoint_batch.py`, `scripts/production/test_merge_checkpoint_promotion.py`, `scripts/production/test_production_doc.py`, `scripts/production/test_production_lifecycle.py`, `scripts/production/test_promote_showrunner.py`, `scripts/production/test_prune_phase_notes.py`, `scripts/production/test_session_staff.py`, `scripts/production/test_style_units.py`, `scripts/production/test_tidy_wrapped.py`, `scripts/production/test_unit_phases.py`, `scripts/production/test_waiting.py`, `scripts/production/transfer_unit_test_support.py`, `scripts/production/update_registration_test_support.py`
- `scripts/review_links/change_page.py`, `scripts/review_links/list_page_test_support.py`, `scripts/review_links/test_branch_page.py`, `scripts/review_links/test_change_page.py`, `scripts/review_links/test_list_page*.py`, `scripts/review_links/test_review_submissions.py`, `scripts/review_links/review_links_test_support.py`, `scripts/review_links/test_serve*.py`
- `scripts/style/add_style.py`, `scripts/style/ledger_test_support.py`, `scripts/style/style_config.py`, `scripts/style/style_plan_test_support.py`, `scripts/style/test_add_style.py`, `scripts/style/test_coverage_report.py`, `scripts/style/test_standing_checkpoint.py`, `scripts/style/test_style_config.py`, `scripts/style/test_style_proposals.py`, `scripts/style/test_style_sync.py`
- `scripts/worktree/test_worktrees*.py`, `scripts/worktree/worktrees.py`

## Accessor table

The write functions are `ensure`, `ensure_worker`, `move`, `rename`, `retire`, and `retire_pending`.
They also include `set_doc`, `set_worktree`, `update_current_session`, `set_hold`, `pause`, `exit`, and `resume`.
`set_worker_role` writes the last dispatch role.
`set_home` writes the selected or proved account home.
`set_mailbox_owner` writes the program that owns the mail of a member.
`set_home(..., only_unknown=True)` completes only an unknown home.
Its CLI form uses `--only-unknown`.
The setter checks the current row inside the staff transaction, so a stale receipt cannot overwrite a recorded home.
`progress_history.begin_dispatch` writes every dispatch role, including designer and reviewer policies.
The shared pane launch builder uses `set_home`.
`add_unit.ensure_staff_unit`, worker pane admission, and `staff_sources.ensure_staff_showrunner` complete earlier pane publications.

| File | Access | `staff` calls |
|---|---|---|
| `scripts/agents/shutdown_cli_test_support.py` | write | The retirement fixture reads `snapshot` and calls `set_worktree` on private staff records. |
| `scripts/build_queue/memory_feed_test_support.py` | read | The feed fixture builds `StaffSnapshot` values from test rows. |
| `scripts/copies/standing_copy_test_support.py` | write | The copy fixture calls `set_run` in a private staff file. |
| `scripts/worktree/worktree_lifecycle_test_support.py` | write | The worktree fixture reads and writes private records with `StaffSnapshot`. |
| `commands/plan/shrink.md` | read | runtime_id; unit_runs.open_run reads the run pointer |
| `commands/show_image.md` | read | staff.py get (shell) |
| `commands/showrunner/units.md` | write | agents pause, exit, resume (shell; staff writes through shutdown.py) |
| `docs/producer/list-producer-operations.md` | read | staff.json (shell) |
| `docs/as-built/showrunner-automation.md` | write | agents pause, exit, resume (shell; staff writes through shutdown.py) |
| `docs/as-built/session-notifier.md` | write | staff.py clear-run (documented shell command) |
| `docs/as-built/unit-rename.md` | write | staff.py add-former-name (documented shell command) |
| `docs/production_format.md` | read | staff.py get (shell) |
| `scripts/accounts/account_colors.py` | read | `StaffRow` supplies the role for the color. |
| `scripts/accounts/account_faults.py` | read | `duty_alert.recipient` with `Duty.ACCOUNT_FAULTS` |
| `scripts/accounts/accounts.py` | read | `local_snapshot`, `initial_snapshot`, and `authority_snapshot` supply staff rows for account operations. |
| `scripts/accounts/move_faults.py` | read | `duty_alert.recipient` with `Duty.MOVE_FAULTS` |
| `scripts/accounts/move_test_support.py` | read | StaffId (fixture type) |
| `scripts/accounts/moves.py` | read | native_id checks a saved move member reference |
| `scripts/accounts/pane_moves.py` | read | local_snapshot, WorkerName.parse |
| `scripts/accounts/refusal_watch.py` | read | initial_snapshot |
| `scripts/accounts/session_state.py` | read | StaffRow, Exited, Paused |
| `scripts/accounts/unit_watchdog.py` | read | active, initial_snapshot, snapshot |
| `scripts/adhoc_review/migrate_legacy.py` | read | `local_snapshot` supplies staff IDs and current session IDs for review file migration. |
| `scripts/adhoc_review/shared_review.py` | read | snapshot supplies the staff names and current sessions for join; lead_identity gives the session of the caller |
| `scripts/agents/codex_test_support.py` | read | CodexBackend (fixture) |
| `scripts/agents/delivery_check.py` | read | snapshot, duty_holder, require_delivery_holder, duty_move_command, authority_snapshot, record_path and the delivery duties; `herdr.read_conversation` proves the live process, and `courier_index.find_courier` gives the path of the program that proves the listener. |
| `scripts/agents/detached_results.py` | read | StaffRow and StaffId identify the worker for a finished result and its pass. |
| `scripts/agents/detached_runs.py` | read | local_snapshot, snapshot, runtime_id, session_started_at, WorkerName |
| `scripts/agents/models_conf_publish_test_support.py` | none | The registry fixture makes no staff calls. |
| `scripts/agents/restart_support.py` | read | Kind (type only); the continuation send names the recipient kind |
| `scripts/agents/staff_folders.py` | read | Reads published folders from the local replica for discovery. Requires a complete authority snapshot before removal. |
| `scripts/agents/staff_record.py` | read | Defines the default staff file path and validates staff rows. Retains the staff file contents during a guard read. |
| `scripts/agents/test_agent_exec.sh` | read | staff.json (shell) |
| `scripts/alerts/github_sign_in.py` | read | Uses `Duty.UNROUTED_ALERTS` and `duty_alert.recipient` to find the GitHub sign-in alert recipient. |
| `scripts/alerts/registry.py` | read | Duty names each alert receiver that the sender sets in code. |
| `scripts/astra/astra_review.py` | read and write | runtime_id, snapshot and reserve_document_job_host |
| `scripts/astra/astra_work.py` | read | record_path locates the private job journals beside the selected staff file. |
| `scripts/bevy_upgrade/bevy_upgrade.py` | read | snapshot |
| `scripts/bevy_upgrade/cli_test_support.py` | write | native_id, update_current_session |
| `scripts/bevy_upgrade/upgrade_schedule.py` | read | snapshot |
| `scripts/aws_target/aws_target.py` | read | Duty selects the AWS cost and gate fault notices. |
| `scripts/aws_target/cloud_gate.py` | read | Duty selects the AWS gate fault notices. |
| `scripts/aws_target/config.py` | read | Duty is the type of the alert recipient settings. |
| `scripts/build_targets/exempt_test_support.py` | read | StaffId, StaffRow and StaffSnapshot; the fixture patches local_snapshot with the lane exempt unit row |
| `scripts/build_targets/working_set.py` | read | local_snapshot |
| `scripts/build_hold/build_hold.py` | read | snapshot, initial_snapshot, by_id, by_member_reference, lead_identity; holder keys are fixed staff ids, and the current name, session and message address come from the row |
| `scripts/build_hold/owning_session.py` | read | local_snapshot, OpenRun; `run_resolution` matches the run folder to a row's open run and takes its current session; `lead_identity` selects the shell session |
| `scripts/buildlog/mac_idle.py` | read | Duty selects the Mac idle and repair notices. |
| `scripts/buildlog/mac_idle_test_support.py` | read | snapshot |
| `scripts/buildlog/machine_watch.py` | read | Duty selects the machine outage and idle block notices. |
| `scripts/buildlog/memory_stop.py` | read | Duty selects the memory stop notices; an agent pane or direct test stop with no session goes to the unrouted-alerts holder through duty_alert.recipient |
| `scripts/buildlog/vault_pull.py` | read | snapshot, showrunner_rows, StaffRoot, LiveDoc; a vault stop goes to the root showrunner whose production document is in this repository |
| `scripts/copies/copies.py` | read | `local_snapshot`, `caller_identity`, and `by_id` resolve copy owners. `snapshot` checks cleanup permission. `mirror_authority_snapshot` verifies the retirement receipt. |
| `scripts/copies/copy_order_test_support.py` | write | `caller_identity` identifies the caller. `fixture_member` calls `ensure` in the private staff file. |
| `scripts/copies/remote_copy_records.py` | read | `RetiredCopyCleanupRequest` records the staff row, retirement token, and machine for mirror removal. |
| `scripts/build_queue/build_move.py` | read | `local_snapshot` and `by_member_reference` give the staff id of the caller of a move and check the agent of a grant (List 408). |
| `scripts/build_queue/admission_alerts.py` | read | `Duty.BUILD_QUEUE_ALERTS` selects the recipient for a source refusal. |
| `scripts/build_queue/admission_records.py` | read | caller_identity; `land_runs.merge_unit` gives the current name of the lane exempt unit |
| `scripts/build_queue/admission_client.py` | read | snapshot, by_id, StaffId; resolve BUILDLOG_OWNER_STAFF_ID only when the caller has no session identity |
| `scripts/build_queue/admission_service.py` | read | `local_snapshot`, `by_member_reference`, `resolve_member_reference`, `unit_by_worktree`, and `by_worktree` resolve queue owners. `Duty` selects recipients for queue reading and placement alerts. |
| `scripts/build_queue/admission_state.py` | read | `StaffId` identifies the gate slot owner in a saved grant. |
| `scripts/build_queue/admission_test_support.py` | read | Duty, StaffId, StaffSnapshot and StaffRow; the fixture holders of the build reading alert and queue alert duties, and the fixture staff row that a machine permission test names (List 2602) |
| `scripts/build_queue/head_stall.py` | read | Duty selects the queue stall and space notices. |
| `scripts/build_queue/named_machines.py` | read | local_snapshot, by_current_session, native_id, StaffRow; the staff kind of the Claude session on a queue caller's process chain (List 845) |
| `scripts/build_queue/kill_action.py` | read | snapshot, by_current_session, parent_of. Find the run owner and the recipient for the Kill notice. |
| `scripts/build_queue/memory_feed.py` | read | `snapshot` and `supplied_snapshot` supply staff rows. `active` and `serving_merge_unit` identify the merge owner. |
| `scripts/build_queue/scheduled_runs.py` | read | local_snapshot, StaffId, by_id, qualified_name. Show the assigned unit for a failed nightly run. |
| `scripts/build_queue/snapshot_codec.py` | read | StaffSnapshot, StaffId, by_id; resolves a stored caller staff id to its current name from the snapshot a reader supplies |
| `scripts/direct/assign.py` | read and write | runtime_id, snapshot and reserve_document_job_host |
| `scripts/direct/assign_claude.py` | read | local_snapshot |
| `scripts/direct/assign_claude_test_support.py` | read | staff.json path |
| `scripts/direct/assign_launcher_test_support.py` | write | by_id, local_snapshot, rename, set_worktree |
| `scripts/direct/claude_worker.py` | read | runtime_id |
| `scripts/direct/end_old_phases.py` | read | initial_snapshot, StaffRow, OpenRun |
| `scripts/direct/end_session.sh` | write | clear-run (shell); reads the current pointer through unit_runs.open_run |
| `scripts/direct/item_steps.py` | read | list_keeper_id finds the List folder. StaffId names the keeper of a Working item. |
| `scripts/direct/move_to_unit_folder.py` | read and write | initial_snapshot, StaffRow, OpenRun, set_run |
| `scripts/direct/pass_record.py` | read | StaffRow, StaffSnapshot, StaffId, SessionHome, WorktreeUnfilled, ReportsTo, initial_snapshot, by_id |
| `scripts/direct/phase_reservation.py` | read | snapshot, caller_identity, lead_identity, WorktreeUnfilled |
| `scripts/direct/phase_reviewers.py` | read | local_snapshot, find; clear_phase_review.sh runs it |
| `scripts/direct/phase_table.py` | read | active, snapshot |
| `scripts/direct/phase_wait_holder.py` | read | snapshot, by_id, StaffId, StaffRow; verify.sh runs it through verify_helper |
| `scripts/direct/plan_history.py` | read | snapshot |
| `scripts/direct/plan_tool.py` | read | snapshot, local_snapshot, by_current_session, caller_identity, StaffId |
| `scripts/direct/prepare_run.py` | read | initial_snapshot, StaffRow, OpenRun |
| `scripts/direct/prepare_session.sh` | write | set-run (shell); stores the prepared run path |
| `scripts/direct/progress_history.py` | write | active, initial_snapshot, snapshot, set_worker_role, set_run, clear_run |
| `scripts/direct/recorder_fixture.py` | read | PresentWorktree |
| `scripts/direct/remove_workers.py` | read | local_snapshot, runtime_id |
| `scripts/direct/review.sh` | read | local_snapshot, StaffRow |
| `scripts/direct/review_launcher_test_support.py` | write | local_snapshot, native_id, update_current_session |
| `scripts/direct/verify_hold_wait_test_support.py` | read | caller_identity; fixture child runs keep the runner's session |
| `scripts/direct/verify_routing_test_support.py` | none | The routing fixture makes no staff calls. |
| `scripts/direct/verify_token_wait_test_support.py` | read | caller_identity; fixture child runs keep the runner's session |
| `scripts/direct/worker_state.py` | read | StaffRow |
| `scripts/direct/workers.py` | read | initial_snapshot, local_snapshot |
| `scripts/disks/cleanup_old_folders.py` | read | snapshot, StaffSnapshot, StaffRefused, PresentWorktree |
| `scripts/for_you/action.py` | read | snapshot, resolve_member_reference; resolve the requester and its aliases |
| `scripts/hana_shot/hana_shot.py` | read | local_snapshot, runtime_id |
| `scripts/herdr/herdr.py` | read | active, initial_snapshot |
| `scripts/herdr/pane_reader.py` | read | native_id, runtime_id, child_environment |
| `scripts/herdr/herdr_sessions.py` | read | initial_snapshot |
| `scripts/herdr/pane_launch.py` | write | initial_snapshot, local_snapshot, by_id, set_home |
| `scripts/herdr/pass_notices.py` | read | snapshot, by_id, backend, StaffId, StaffRefused, CodexBackend |
| `scripts/herdr/pane_end.py` | read | snapshot, by_member_reference, parent_of |
| `scripts/herdr/side_pane.py` | read | runtime_id |
| `scripts/herdr/turn_end.py` | write | snapshot, backend, native_id, runtime_id, retire; worker_admission.parent, find_worker, transcript_source, transcript_entries |
| `scripts/herdr/worker_panes.py` | write | snapshot, runtime_id, row_operation, slot_operation; worker_admission.publish |
| `scripts/hooks/conversation_pause.py` | read | local_by_current_session, lead_identity; StaffSnapshot, LiveDoc, WrappedDoc |
| `scripts/hooks/conversation_pause_test_support.py` | write | LiveDoc; fixture_member calls ensure |
| `scripts/hooks/goal_card.py` | read | Reads staff.json for the current session. StaffRow.from_json, StaffSnapshot, active |
| `scripts/hooks/herdr_tab_title.py` | read | snapshot |
| `scripts/hooks/hook_dispatch.py` | read | local_by_current_session, StaffSnapshot, Paused, OpenRun. Reads the director's pause and run state. The live Codex role hooks act only for a unit or a showrunner row. `codex_role_start` first gives the row a new thread of its pane through `staff_session_identity.py`. |
| `scripts/hooks/post-tool-use-sendmessage-miss.py` | read | snapshot |
| `scripts/hooks/post-tool-use-self-edit-watch.py` | read | local_snapshot selects a unit director or a showrunner. snapshot, by_current_session and producer_map find the producer that gets the message. |
| `scripts/berth/holders.py` | read | local_snapshot; `holder_name` gives the unit name of a reservation holder to the notices and to the command that shows all holders |
| `scripts/hooks/berth_edit_check.py` | read | caller_identity, local_snapshot, by_member_reference, owner_of, OpenRun |
| `scripts/hooks/review_hold_delivery.py` | read | StaffSnapshot (type), RetiredProducer; key_in gives a producer row its message group key |
| `scripts/hooks/session-start-review-hold.py` | read | local_snapshot, StaffSnapshot, recover_after_restart, needs_courier_scan; finds the current staff ID for review delivery and asks for the messages that a stopped process lost |
| `scripts/hooks/prompt_steps.py` | read | StaffSnapshot (type); its callers read the row |
| `scripts/hooks/session-start-pane-record.py` | write | runtime_id, native_id, session_staff.record_membership. On Claude startup, staff_start.record_hook_start records the staff start. |
| `scripts/hooks/session-start-direct-resume.py` | read | local_by_current_session, unit_command. The Codex role-start hook and the Claude hooks restore the current role and run instructions. |
| `scripts/hooks/showrunner-compaction.py` | read | showrunners.production_of selects the current production. Private hooks read the director hold through conversation_pause.director_turn. |
| `scripts/hooks/showrunner_footer.py` | read | snapshot |
| `scripts/hooks/staff_session_identity.py` | write | initial_snapshot, native_id, runtime_id, update_current_session. Gives a row the new conversation after `/clear` in Claude, and after `/new` or `/clear` in Codex. |
| `scripts/hooks/transcript_guard.py` | read | local_by_current_session, StaffUnreadable. memory_refusal reads the row kind only when a call names a memory folder (List 3192). |
| `scripts/hooks/staff_start.py` | write | local_snapshot, runtime_id, native_id, record_start |
| `scripts/hooks/stop-direct-continue.py` | read | local_by_current_session, unit_command, local_snapshot; active_dispatch reads the worker's fixed staff ID |
| `scripts/hooks/user-prompt-submit-conversation-pause.py` | read | conversation_pause.session_staff reads the row |
| `scripts/lib/build_copies.py` | read | local_snapshot, RemovedWorktree, StaffUnreadable |
| `scripts/lib/build_copies_test_support.py` | write | StaffSnapshot(()).encode() writes an empty private fixture. |
| `scripts/lib/checkout_test_support.py` | none | The fixture adds one import line to `staff.py` in a private copy of the code. It makes no staff calls. |
| `scripts/lib/conf_fixture.py` | read | None; the pinned `fast_track.conf` text names `staff.json` and `staff.py` in `refused_paths`. |
| `scripts/lib/finished_output.py` | read | initial_snapshot, by_id, StaffId; a build hold protects the folder of the holder's current session, also on Codex |
| `scripts/lib/models_registry.py` | read | active finds profile owners and unit namesakes. StaffSnapshot, StaffRow and KnownWorkerRole supply the owner and role. |
| `scripts/lib/origin_deletion.py` | read | operation_fds; retains the operation locks during the Git command |
| `scripts/lib/python_startup/sitecustomize.py` | read | `TEST_RUNNER_FILES` lists `staff.py` for the removal guard in test checkouts. |
| `scripts/lib/relaunch.py` | read | snapshot, by_current_session |
| `scripts/lib/removal_guard.py` | read | snapshot, all_rows, StaffRefused, PresentWorktree, RemovedWorktree; known_names reads unit and repository names |
| `scripts/lib/resume_message.py` | read | StaffId |
| `scripts/lib/scratch.py` | read | by_current_session, runtime_id, snapshot |
| `scripts/lib/session_move.py` | read | local_snapshot, by_current_session, by_member_reference, StaffSnapshot, StaffAbsent; finds the staff member that owns a moved session |
| `scripts/lib/session_folder.py` | read | local_snapshot, by_current_session, by_id, StaffRow and StaffSnapshot (types), ReportsTo; member_of names the folder of a staff session |
| `scripts/lib/tune.py` | read | caller_identity, by_current_session, StaffUnreadable; the Changed-By trailer names the agent that ran the change |
| `scripts/lib/unit_runs.py` | read | local_snapshot, local_by_current_session, record_path, OpenRun |
| `scripts/lint/astra_sweep.py` | read | StaffSnapshot, StaffRow; keeps the Astra reviews that a staff row names |
| `scripts/lint/memory_admit.py` | read | `snapshot` supplies the units of waiting sessions. |
| `scripts/lint/outside_sweep.py` | read | `snapshot`, `PresentWorktree`, `StaffRefused`; the worktree and the session folder of each staff row must stay |
| `scripts/lint/picture_sweep.py` | read | StaffRefused and StaffNotFound; a failed staff read during the search for picture names keeps the remaining pictures |
| `scripts/lint/scratch_references.py` | read | StaffId names the List keeper of an item file |
| `scripts/lint/session_sweep.py` | read | snapshot; rule A keeps a session folder whose record owner has a staff row |
| `scripts/lint/sweep.py` | read | local_snapshot, StaffSnapshot (type), StaffId; holder_sessions names the parent director of a detached worker run; snapshot, `producer_map.kept_branch_recipient` finds the receiver of a saved commit |
| `scripts/lint/tmp_sweep.py` | read | snapshot, StaffRow, StaffId; keeps the runs and sessions of staff rows |
| `scripts/list_copy/full_run.py` | read | local_snapshot, by_id, snapshot, list_keeper_id, StaffId, StaffRow, StaffSnapshot (type), OpenRun; reads the staff file of the sealed copy to find the owners to move, the test roles, the List producer and the name of the producer that gets the Go. Before the box starts, it reads the open runs in the staff file of this machine. |
| `scripts/list_copy/inside.py` | read | Uses `local_snapshot`, `list_keeper_row`, `active` and `parent_of` to select the List producer and a unit from the copy. |
| `scripts/list_copy/manifest.py` | read | `with_productions` uses `decode_authority_snapshot` on the copied staff file. It selects each local showrunner with a `LiveDoc`, including paused and exited rows. `production_merge_git` identifies each merge worktree and its branch. |
| `scripts/list_copy/proof.py` | read | `StaffId` identifies the keeper of the items that the seal proof makes. |
| `scripts/list_copy/validation.py` | read and write | local_snapshot, record_path, native_id, list_keeper_id, StaffId, StaffRow, ReportsTo; adds the test roles of a validation run to the staff file of the sealed copy only |
| `scripts/list_copy/validation_flow.py` | write | Uses the `set-hold` command of the staff tool to pause and resume a test unit in the staff file of the sealed copy only. |
| `scripts/list_copy/validation_work.py` | read | `StaffId` makes the path of the queue order of a test unit. It reads no staff file. |
| `scripts/maintenance/agent_notes_job.py` | read | snapshot |
| `scripts/maintenance/folder_size.py` | read | snapshot and active select producers. LiveDoc supplies the recorded path. StaffId identifies the notice recipient. |
| `scripts/maintenance/herdr_upkeep.py` | read | StaffRefused reports a staff read failure during the scheduled List check. |
| `scripts/maintenance/vault_save.py` | read | snapshot, LiveDoc and WrappedDoc; producer_folders names each producer document folder at the top of the vault for the first save. Duty.VAULT_SAVE_ALERTS and StaffRefused; duty_alert.recipient reads the snapshot for the duty holder. |
| `scripts/mac_test/leftover_alert.py` | read | Duty.UNROUTED_ALERTS and StaffRefused; duty_alert.recipient reads the snapshot for the duty holder. |
| `scripts/mac_test/mac_test.py` | read | initial_snapshot, by_id, StaffId; holder_name shows the current name of a fixed holder key, delivery_target sends to the staff id |
| `scripts/message/courier_unread.py` | read | snapshot, `Duty.MESSAGE_OWNER_NOTICES`, duty_holder and NoDutyHolder give the holder; record_path gives the folder of the marks of a moved mailbox |
| `scripts/message/escalate.py` | read | active, snapshot |
| `scripts/message/failed_lookup.py` | read | snapshot |
| `scripts/message/mailbox_guard.py` | read | MailboxOwner, UnknownMailboxOwner, StaffRow, StaffRefused, record_path, local_snapshot and local_recipient decide if send.py owns the mailbox of a member. |
| `scripts/message/review_hold.py` | read | StaffRow, StaffId; director_pause reads the pause and resume fields of a row |
| `scripts/message/list_keeper_identity.py` | read | snapshot; holder returns the current_session of the List producer row (`staff.list_keeper_id()`) |
| `scripts/message/mailbox_guard.py` | read | StaffRow.mailbox_owner, local_recipient, local_snapshot, record_path, session_member |
| `scripts/message/postmaster.py` | read | snapshot, StaffSnapshot, by_id |
| `scripts/message/rca.py` | read | active, snapshot |
| `scripts/message/recipient_test_support.py` | read | staff.json path |
| `scripts/message/roster.py` | read | initial_snapshot, runtime_id, supplied_snapshot |
| `scripts/message/send.py` | write | Resolves recipients and checks receipts. Reserves, starts, and settles test deliveries through the staff authority. |
| `scripts/message/send_test_support.py` | write | The fixture supplies staff snapshots, publishes a test owner, and checks delivery receipts in a private staff file. |
| `scripts/message/session_send.py` | read | local_recipient, MailboxOwner, UnknownMailboxOwner and UnresolvedStaffName select the sender program for a staff recipient. `courier_index.find_courier` gives the path of cargo-courier. |
| `scripts/message/sessions.py` | read | current_session_target |
| `scripts/message/unit_labels.py` | read | active, snapshot, local_snapshot, OpenRun |
| `scripts/nightly_review/candidates.py` | read | snapshot, caller_identity, by_current_session |
| `scripts/notify/push_samples.py` | read | duty_holder gives the sample-alert-message-agent holder name for push text examples |
| `scripts/notify/pushover.py` | read | snapshot finds the List producer and the open Go asks for a session.needs_go push |
| `scripts/production/add_showrunner.py` | write | by_id, cli_result, initial_snapshot, native_id, operation, update_current_session, set_home |
| `scripts/production/add_showrunner_test_support.py` | read | staff.json path |
| `scripts/production/add_unit.py` | write | cli_result, ensure, initial_snapshot, native_id, operation, row_operation, set_worktree |
| `scripts/production/add_unit_test_support.py` | write | find, native_id, record_production, set_worktree, update_current_session |
| `scripts/production/behavior_request.py` | read | StaffId identifies the List producer from the saved item path. |
| `scripts/production/behavior_review.py` | read | caller_identity identifies the requester. StaffId identifies the owner of the saved question. StaffRefused reports a staff refusal. |
| `scripts/production/bind_staff_test_support.py` | write | operation; LiveDoc and PresentWorktree; fixture_member calls ensure |
| `scripts/production/broadcast.py` | read | initial_snapshot supplies producer membership. StaffUnreadable reports a failure to read it. |
| `scripts/production/census.py` | read | StaffId |
| `scripts/production/change_move.py` | read | A staff snapshot identifies reply authors. A staff ID identifies the List keeper. |
| `scripts/production/change_record_alert.py` | read | snapshot gives the name of the duty holder for the Studio line. |
| `scripts/production/change_review.py` | read | snapshot |
| `scripts/production/change_review_test_support.py` | write | fixture_member calls ensure for the List producer |
| `scripts/production/change_routing.py` | read | duty_holder and resolve_member_reference select the document fallback. authority_snapshot checks if an alert is necessary. |
| `scripts/production/codex_hard_stop.py` | read | runtime_id identifies a Claude process's session to protect it during a move. |
| `scripts/production/completion_receipt.py` | read | native_id |
| `scripts/production/courier_index_notice.py` | read | `Duty.MESSAGE_OWNER_NOTICES`; duty_alert.recipient gives the receiver of the notice for a failed index build or a due start of cargo-courier that stays |
| `scripts/production/delegate.py` | read | `snapshot` and `by_current_session` identify the producer and target. `qualified_name` and `worktree_host` check the name and machine. |
| `scripts/production/delivery_state.py` | read | staff.json path |
| `scripts/production/demote_showrunner.py` | write | authority_snapshot, by_id, change_director, cli_result, initial_snapshot, move, operation, restore_profile_directors, snapshot |
| `scripts/production/document_job.py` | read and write | snapshot, resolve_owner, resolve_document_job, publish_document_job, publish_document_job_reply, retire_document_job, delivery_recorded |
| `scripts/production/duty_alert.py` | read | Duty, snapshot, duty_holder, resolve_member_reference, active |
| `scripts/production/exclusions_check.py` | read | snapshot, find |
| `scripts/production/fake_showrunner.py` | write | native_id, update_current_session |
| `scripts/production/fake_ssh.py` | read | staff.py command path; the fake ssh checks that a remote call runs the staff script |
| `scripts/production/fake_unit_host.py` | read | by_path |
| `scripts/production/footer_counts.py` | read | snapshot |
| `scripts/production/investigation.py` | read | snapshot, by_current_session and by_id find the caller and the owner of an investigation |
| `scripts/production/investigation_items.py` | read | snapshot routes each moved investigation to the owner of its List item |
| `scripts/production/land_queue.py` | read | StaffId identifies the keeper in a List item reference. |
| `scripts/production/list_destination.py` | read | `StaffId` identifies the keeper in a List destination. |
| `scripts/production/list_exchange.py` | read | StaffId and StaffSnapshot identify the participants in a List exchange. |
| `scripts/production/list_records.py` | read | `StaffId` identifies List producers, owners, producers, and recipients. `PriorityRequestKey` and `PriorityRequestOutcome` describe the saved priority request. |
| `scripts/production/list_settings.py` | read | `StaffId` names the owner whose work source setting is read or written. |
| `scripts/production/waiting_why.py` | read | snapshot supplies the filer name for missing Waiting reasons |
| `scripts/production/live_units.py` | read | snapshot |
| `scripts/production/producer_map.py` | read | snapshot, active, by_id, by_path and qualified_name resolve members, find the producer that each showrunner or unit reports to, and name the member to map; `Duty.KEPT_BRANCHES` gives the receiver of a kept branch without a live producer |
| `scripts/production/producer_wakeup.py` | read | snapshot and active select the current producers. StaffId identifies the recipient and the saved time. `Duty.MESSAGE_OWNER_NOTICES` selects the receiver of the failure notice through `duty_alert.recipient`. |
| `scripts/production/plan_write.py` | read | `snapshot`, `rows_by_id` and `active` check that a producer started the job, and find the recipient of a message. |
| `scripts/production/plan_approval.py` | read | `snapshot` and `resolve_member_reference` find the owner that a plan line names. |
| `scripts/production/plan_press.py` | read | StaffId identifies the List keeper for the approved text and the latest Plan press. |
| `scripts/production/plan_results.py` | read | StaffId identifies the List keeper. StaffSnapshot supplies the staff rows for the queue ranks in Plan results. |
| `scripts/production/plan_document.py` | read | Only the `StaffId` type is used, for the producer of the Plan. |
| `scripts/production/pause_tree.py` | read | `active` reads showrunners and units from the supplied snapshot. Row types and states identify which members belong to a pause or resume. |
| `scripts/production/owner_mapping.py` | read | local_snapshot, resolve_member_reference and by_path identify the owner. The staff row supplies the document and open run. |
| `scripts/production/owner_transfer.py` | read | local_snapshot, resolve_member_reference and by_path identify the owner. by_id and page_name identify members. caller_identity and by_current_session identify the author. |
| `scripts/production/owner_move.py` | read | snapshot, active, by_id, page_name and qualified_name read the holder of each item, resolve its unit field and the Owner cells, and name its producer |
| `scripts/production/cutover.py` | read | `list_keeper_id` selects the List folder for the model switch. |
| `scripts/production/owner_report.py` | read | snapshot, by_id, page_name, qualified_name and the row types find what the Unit value of each open item means |
| `scripts/production/not_before.py` | read | `snapshot` and `by_id` find the owner for the start notice. |
| `scripts/production/owner_work.py` | read | `by_id` checks the top priority of the producer. |
| `scripts/production/work_read.py` | read | none (StaffId type for the owner of the work) |
| `scripts/production/producer_names.py` | read | snapshot gives the current and former names of each producer for the end check (List 3016), and of each showrunner and unit for `--sessions` (List 3019); UNIT_TYPES marks a kind word |
| `scripts/production/producer_map_rows.py` | read | snapshot, active and by_id check each producer_map row that /tune saves; the row holds staff IDs and no name |
| `scripts/production/log_backup.py` | read | none (StaffRefused, StaffUnreadable exceptions) |
| `scripts/backup/state_backup_peer.py` | read and write | Read the test member, owner generation, receipt, open run, and delivery evidence from the staff record. Use `row_operation`, `fence_switch_owner`, and `publish_switch_owner` for managed recovery. |
| `scripts/backup/state_backup_test_support.py` | read | The recovery fixture calls `authority_snapshot`, `by_id`, and `parent_of` to find the worker and its owner. |
| `scripts/production/checkpoint_gate.py` | read | snapshot |
| `scripts/production/checkpoint_run_test_support.py` | write | `showrunner_owner`, `snapshot`, and `caller_identity` read staff data. `fixture_member` calls `ensure` in the private staff file. |
| `scripts/production/mailbox_transfer.py` | write | is_owner, local_recipient, local_snapshot, member_machine, same_worktree_host, snapshot, courier_mailboxes, set_mailbox_owner |
| `scripts/production/merge_checkpoint.py` | read | snapshot |
| `scripts/production/merge_checkpoint_test_support.py` | write | native_id, update_current_session |
| `scripts/production/merge_records.py` | read | `record_command` runs the command on the machine that owns the List |
| `scripts/production/after_merge_gate.py` | read | The gate uses the saved `owner_id`. |
| `scripts/production/ci_points.py` | read | Production.owner.id |
| `scripts/production/family_move.py` | read | snapshot gives the staff names for the moved question history; StaffId names the keeper of the List. |
| `scripts/production/family_move_proof.py` | read | StaffId names the keeper of the List in the sealed copy. |
| `scripts/production/check_changes_view.py` | read | snapshot gives the staff rows that route each change in the two views. |
| `scripts/production/proposal_move.py` | read | StaffId (type) names the keeper of the List for each moved proposal. |
| `scripts/production/proposal_move_proof.py` | read | snapshot and active select the showrunners for the proof in the sealed copy. |
| `scripts/production/efficiency_move.py` | read | snapshot finds the owner of a nightly finding; StaffId names the keeper of the List. |
| `scripts/production/efficiency_move_proof.py` | read | snapshot and active select a different showrunner for the proof in the sealed copy. |
| `scripts/production/item_changes.py` | read | StaffSnapshot routes a new change. StaffId names the owner and the requester. |
| `scripts/production/new_records.py` | read | StaffId (type) names the keeper, the owner, the producer and the author of a new record. |
| `scripts/production/cull_report.py` | read | `snapshot` supplies owner names for the cull report and the New list. |
| `scripts/production/fast_track.py` | read | copies.source_owner. `record_command` runs the record steps on the machine that owns the List. |
| `scripts/production/waiting.py` | read | `snapshot` supplies staff rows. `Production.owner.id` identifies the owner. |
| `scripts/production/gate.py` | read | snapshot, initial_snapshot, doc_owner |
| `scripts/production/land_runs.py` | read | local_snapshot, by_current_session, parent_of; `resolve_member_reference` resolves `lanes.exempt_unit` (a staff ID or a unique name) for `merge_unit` |
| `scripts/production/gate_test_support.py` | write | LiveDoc; fixture_member calls ensure |
| `scripts/production/goal.py` | read | StaffId type for the producer and List owner |
| `scripts/production/new_item_answer.py` | read | StaffId type for the List producer that the new item check passes on |
| `scripts/production/next_item.py` | read | snapshot |
| `scripts/production/obsolete_records.py` | read | `StaffId` types the List keeper and the owner of each Closed import item. |
| `scripts/production/old_changes.py` | read | StaffId type for the List producer whose finished items get old changes; `snapshot` for `producer_names.producer_names`, whose names mark a close note |
| `scripts/production/admission_test_support.py` | read | The admission fixture reads the document of a showrunner through `snapshot` and writes a legacy receipt. |
| `scripts/production/production_admission.py` | write | record_path, snapshot, authority_snapshot, set_doc; checks and records a change to the document binding |
| `scripts/production/production_doc.py` | read | StaffRow, StaffSnapshot, LiveDoc, WrappedDoc |
| `scripts/production/production_lifecycle.py` | write | defer_retire, operation, retire_pending, retire_unit, set_doc, snapshot |
| `scripts/production/production_lifecycle_test_support.py` | read | find, pane, register_production, session_transcript |
| `scripts/production/promote_showrunner.py` | write | authority_snapshot, by_id, by_path, cli_result, find, native_id, operation, parent_of, promote_unit, promotion_profiles, row_operation, snapshot |
| `scripts/production/promotion.py` | read | snapshot, LiveDoc; identifies the owner of the live document |
| `scripts/production/proposal_issue.py` | read | snapshot, StaffId |
| `scripts/production/proposals_folder.py` | read | initial_snapshot |
| `scripts/production/proposals_table.py` | read | lead_identity gives the calling session; StaffSnapshot type |
| `scripts/production/prune_phase_notes.py` | read | snapshot |
| `scripts/production/question_test_support.py` | read | none (StaffSnapshot type for the legacy question fixture) |
| `scripts/production/queue_move.py` | read | snapshot, for the rows of the owner queue |
| `scripts/production/queue_order.py` | read | none (StaffId type for the owner queue file) |
| `scripts/production/record_store.py` | read | `list_keeper_id` gives the List producer ID; `by_id`, `rows_by_id` and `pending_retire` find the active producer row for `list_keeper` and `list_keeper_row` (List 3016). |
| `scripts/production/removal_yes.py` | read | `snapshot`, `active` and `PresentWorktree` find the producer of a transcript for nate's typed yes, and check that the producer of a yes record is active. `StaffRefused` stops one notice. `Duty.BUILD_FOLDER_SWEEP_ALERTS` with `duty_alert.recipient` finds the receiver when the record gives no active producer. |
| `scripts/production/rename_test_support.py` | write | find, native_id, operation, set_worktree, update_current_session |
| `scripts/production/rename_unit_test_support.py` | read | snapshot |
| `scripts/production/repair_list_requesters.py` | read | `snapshot` maps each producer name to its staff ID; `caller_identity` and `by_current_session` verify the caller (List 3016). |
| `scripts/production/repair_move_history.py` | read | `caller_identity` and `by_current_session` verify that the caller is the List producer (List 6608). |
| `scripts/agents/producer_lifecycle.py` | read | initial_snapshot, slot_operation, validate_name, StaffRow, StaffSnapshot, LiveDoc, PresentWorktree. Retirement checks authority_snapshot, StaffCompleteness, by_id, all_rows, ProducerClone, WrappedDoc and RemovedWorktree before it removes test documents. require_list_producer_id blocks rename and retirement when page.list.owner names no producer row. add-producer checks the name and the free row before the first start. list_keeper_id names the List producer for the notice. |
| `scripts/production/session_labels.py` | read | snapshot |
| `scripts/production/session_pane.py` | read | authority_snapshot, resolve_owner, resolve_native_owner, require_current_owner |
| `scripts/production/session_staff.py` | read | active, snapshot |
| `scripts/production/session_work.py` | read | The pane hook supplies the StaffRow. The work text checks the role and pause state. `snapshot` and `by_id` find the row for a read from the Mac. |
| `scripts/production/refused_actions.py` | write | `snapshot` finds the unit and its showrunner. The scan removes handoff markers after it saves outgoing sessions. |
| `scripts/production/retired_units.py` | read | `retain_local_staff_read` and `authority_snapshot` supply current staff data. `by_id` checks retirement. `all_rows` and `retirement_cleanup` protect names that staff or open retirements hold. `ReportsTo` gives the showrunner that the record keeps. |
| `scripts/production/showrunner_parent.py` | write | cli_result, move, operation, snapshot |
| `scripts/production/showrunner_tree.py` | read | active, snapshot |
| `scripts/production/showrunners.py` | read | initial_snapshot, runtime_id, snapshot |
| `scripts/production/staff.py` | owner | Writes `staff.json` and retains outgoing sessions for the refusal scan. `lead_identity` gives the Codex thread of a producer, showrunner or unit, else the Claude session. A Codex worker and its child process can inherit the other ID. |
| `scripts/production/staff_rows_test_support.py` | read | none (StaffRow, StaffId, StaffRoot, ReportsTo and UnitDetails fixture types) |
| `scripts/production/staff_move.py` | write | cli_result, main, move, operation, snapshot |
| `scripts/production/staff_sources.py` | write | active, apply_seed, cli_result, ensure, initial_snapshot, native_id, operation, set_doc, snapshot |
| `scripts/production/staff_test_support.py` | write | ensure, ensure_worker, initial_snapshot, local_snapshot, move, native_id, operation, set_doc, set_run, set_worktree, snapshot, update_current_session |
| `scripts/production/stall_watch.py` | read | The snapshot shows the unit's showrunner and the destinations in the merge line. |
| `scripts/production/stall_watch_test_support.py` | fixture | Creates private staff records and updates unit worktrees and runs. |
| `scripts/production/store_owner.py` | read | snapshot |
| `scripts/production/stranded_checkpoints.py` | read | active, StaffRow, StaffSnapshot; finds the active showrunner of a checkpoint's unit |
| `scripts/production/style_units.py` | read | snapshot |
| `scripts/production/the_list.py` | write | `snapshot` and `by_current_session` identify the caller. `by_id` checks owners, Go teams, and Go targets. `set_producer_top_item`, `clear_producer_top_item`, and `settle_priority_request` save priority changes. |
| `scripts/production/tidy_wrapped.py` | read | initial_snapshot. `record_command` closes the records on the machine that owns the List. |
| `scripts/production/transfer_unit.py` | write | cli_result, move, operation, snapshot |
| `scripts/production/unit_command.py` | read | snapshot |
| `scripts/production/unit_config.py` | read | snapshot |
| `scripts/production/unit_config_test_support.py` | read | staff.json path |
| `scripts/production/unit_lookup.py` | read | snapshot |
| `scripts/production/unit_move.py` | write | native_id, row_operation, set_doc, set_worktree, snapshot |
| `scripts/production/unit_phases.py` | read | snapshot |
| `scripts/production/unit_queue.py` | read | local_snapshot, by_current_session, caller_identity, StaffId, StaffRow |
| `scripts/production/unit_queue_list.py` | read | active, local_snapshot, OpenRun, PresentWorktree, StaffRow, StaffSnapshot |
| `scripts/production/unit_queue_map.py` | read | StaffId |
| `scripts/production/unit_status.sh` | read | snapshot |
| `scripts/production/unit_status_test_support.py` | write | set_doc, set_worktree |
| `scripts/production/unrouted_alert.py` | read | StaffSnapshot supplies the current duty holder after the route check. |
| `scripts/production/update_registration.py` | write | Reads the staff row. `publish_owner` records ownership during Codex test-role registration. |
| `scripts/production/update_registration_test_support.py` | write | by_id, initial_snapshot, set_doc |
| `scripts/production/waits_on.py` | read | active, StaffRow, OpenRun |
| `scripts/production/worker.py` | write | backend, snapshot, runtime_id, row_operation, retire, delivery_recorded |
| `scripts/production/worker_admission.py` | write | by_current_session, ensure_worker, native_id, runtime_id, resolve_native_owner, snapshot, update_current_session |
| `scripts/production/worker_capacity.py` | read | snapshot, local_snapshot, WorkerName.parse, CodexBackend; staff writes go through restart.stop_row and worker_panes.close |
| `scripts/production/workflow_scan.py` | read | The `StaffId` type identifies the List keeper. The scan reads no staff row. |
| `scripts/production/workflow_scan_job.py` | read | `snapshot` supplies the List keeper and question identities. `by_id` finds the owner in `workflow_scan.owner`. |
| `scripts/review_links/accounts_page.py` | read | `local_snapshot`, `initial_snapshot`, `active`, `by_id`, `native_id`, and `row_activity` supply move and role evidence. `duty_holder` and `snapshot` resolve the Accounts fault duty holder. |
| `scripts/review_links/alerts_page.py` | write | `snapshot` supplies receiver names and eligible staff. `duty_holder` and `producer_map.producer_for` name the producer of a duty holder. `move_duty` saves the selected holder. |
| `scripts/production/worker_compaction_fixture.py` | read | snapshot; StaffId, StaffRow, StaffSnapshot and WorkerName types |
| `scripts/review_links/branch_page.py` | read | snapshot, worktree_machine, by_id, by_current_session, caller_identity; session_staff.RowResolver reads branches and production docs |
| `scripts/review_links/answer_sources.py` | read | snapshot and StaffSnapshot identify the owners of Review and List records. |
| `scripts/review_links/card_links.py` | read | StaffSnapshot and StaffId (types) name the staff rows and the List folder aliases for the links of one card. |
| `scripts/review_links/change_browser.py` | read | QuestionStaff.read resolves question answer recipients; the shared routing record supplies question owners |
| `scripts/review_links/change_page.py` | read | snapshot resolves Review owners; authority_snapshot finds an answering session that the Mac copy does not have; QuestionStaff.read resolves saved questions during delivery recovery and owner answers; source_name names each source |
| `scripts/review_links/console.py` | read | local_snapshot gives the staff rows for the page owner controls in the unavailable view; StaffRow (type) checks the shown owner |
| `scripts/review_links/console_watch.py` | read | `duty_alert.configured` finds the holder of the duty in `console_down.alert_recipient` when alert 81 goes out |
| `scripts/review_links/decision_items.py` | read | snapshot routes each moved record to its List owner and names the new owner in an Approve record |
| `scripts/review_links/for_you.py` | read | snapshot names each For you action owner and finds the open run of a waiting worker's unit |
| `scripts/review_links/for_you_rows.py` | read | Requesters resolves each sender through the staff snapshot and producer map. |
| `scripts/review_links/for_you_page.py` | read | The page uses the staff snapshot to show the sender and item on each card. |
| `scripts/review_links/go_check.py` | read | snapshot, by_current_session and caller_identity find the caller's staff id, which the Go check sends to the server |
| `scripts/review_links/go_ledger.py` | read | StaffId (type) names the List producer and each Go recipient in the ledger record |
| `scripts/review_links/images.py` | read | snapshot().by_id checks each image owner at register and names the owner on the Mockups page; `review_submissions.page_owner` gives the last route for an answer |
| `scripts/review_links/item_links.py` | read | StaffSnapshot and StaffId identify the main List producer and its folder aliases. |
| `scripts/review_links/new_item_dialog.py` | read | StaffId (type) identifies the selected recipient and the recipient in the scoped reply key. |
| `scripts/review_links/old_addresses.py` | read | StaffSnapshot and StaffRow (types) change an owner or producer name in an old address to a staff ID. |
| `scripts/review_links/page_frame.py` | read | StaffRow and StaffSnapshot (types) carry the page owner and the staff rows that name it in the owner control. |
| `scripts/review_links/page_question.py` | read | StaffId (type) identifies the question recipient. |
| `scripts/review_links/plan_panel.py` | read | StaffId identifies the List keeper. |
| `scripts/review_links/public_yes.py` | read | caller_identity gives the default session for a saved yes record |
| `scripts/review_links/question_answers.py` | read | StaffId (type) identifies the keeper of the question. |
| `scripts/review_links/question_record.py` | read | StaffId (type) identifies the saved recipient of a question. |
| `scripts/review_links/pause_actions.py` | read | `StaffRow` and `StaffSnapshot` (types) name the unit and the staff file. `member_machine` finds the machine of a stopped worker. |
| `scripts/review_links/picture_saves.py` | read | `snapshot` finds the item of a Review reply that gets a picture. `StaffId` names the recipient of a picture or of the alert for a missing picture. |
| `scripts/review_links/receipt_alert.py` | read | `delivery_recorded` checks each receipt. `snapshot`, `by_id` and `active` identify the producer or the duty holder for an alert. |
| `scripts/review_links/review_items.py` | read | snapshot, by_id and parent_of resolve the Review owner and source unit |
| `scripts/review_links/change_answer_test_support.py` | read | `snapshot` and `by_id` find the session of the agent that answers. StaffId (type) names it. |
| `scripts/review_links/review_links_test_support.py` | write | The Review fixtures read `snapshot`, create staff with `fixture_member`, and assign duties with `move_duty`. |
| `scripts/review_links/review_actions.py` | read | snapshot names the owner showrunner in a proposal or efficiency Approve outcome |
| `scripts/review_links/review_save_bug.py` | read | `duty_alert.recipient` routes alert 79. `staff.snapshot` supplies the recipient name at send time. |
| `scripts/review_links/review_page.py` | read | snapshot resolves the Review owner and source unit for the table and actions |
| `scripts/review_links/review_submissions.py` | read | snapshot and by_id find the active recipient and locate the saved record for retries and replies. |
| `scripts/review_links/new_item.py` | read | snapshot, active, by_current_session and caller_identity resolve the /new_item assignee and this session, name the active producers, and guess a name that is not known |
| `scripts/review_links/save_proof.py` | write | In a sealed copy, `set_doc` and `LiveDoc` give the List producer a document folder of the copy. |
| `scripts/review_links/save_receipts.py` | read | `snapshot`, `by_id` and `delivery_recorded` find the record and the owner message of a stored save. `StaffId` and `TopItem` (types) name the keeper and the top item. |
| `scripts/review_links/sequence_unlinks.py` | read | StaffId (type) names the keeper of the Sequence in a held unlink. |
| `scripts/review_links/unapplied_saves.py` | read | `snapshot` finds the destination and the reply target of words that did not apply. `StaffId` (type) names the keeper and the producer. |
| `scripts/review_links/item_details.py` | read | StaffId names the List folder of an item. |
| `scripts/review_links/serve.py` | read | snapshot supplies the recipients for the New item dialog. |
| `scripts/review_links/staff_names.py` | read | snapshot gives the staff rows; StaffRow kind and name pick each staff name's role color for the console pages |
| `scripts/review_links/list_draft.py` | read | StaffId identifies the List producer and the notice recipients. |
| `scripts/review_links/org_chart.py` | read | active gives the producers, showrunners and units of the Studio org chart; StaffRow retirement drops a retired producer. |
| `scripts/review_links/list_page.py` | read | The staff snapshot supplies owners, the alert showrunner, and the identities for count queries. `record_store.configured_list_producer` marks the List producer in the Go box. StaffRow top_item marks the top priority item. |
| `scripts/review_links/needs_me_items.py` | read | StaffId names the keeper of an item and the sender of an agent question. |
| `scripts/review_links/list_question_delivery.py` | read | snapshot gives ListQuestionRouting the staff that route a List question; StaffId names the keeper and the recipient. |
| `scripts/review_links/delivery_stops.py` | read | StaffId (type) names the recipient of each failed delivery. |
| `scripts/review_links/former_owner.py` | read | StaffId (type) names an owner who left the staff. |
| `scripts/review_links/notice_alerts.py` | read | StaffSnapshot, StaffRow and StaffId (types) name the person who misses a notice and the showrunner who gets the alert. |
| `scripts/message/switch_queue.py` | read | StaffId (type) names the member that keeps the unread messages of a Codex source. |
| `scripts/message/waiting_notice.py` | read | StaffRow (type), `member_machine` and `same_worktree_host` decide if a local session can still give a receipt for a notice. |
| `scripts/review_links/moved_saves.py` | read | snapshot and StaffId find the owner that gets the message of a moved record. |
| `scripts/review_links/unapplied_saves.py` | read | snapshot supplies the staff names. StaffId names the keeper and the producer of a saved note. |
| `scripts/review_links/move_question_history.py` | read | `local_snapshot` reads the staff file for the question history migration. |
| `scripts/review_links/prove_list_conversation.py` | read | `local_snapshot` resolves staff on the copied Question records. |
| `scripts/review_links/list_page_test_support.py` | write | StaffRow, StaffId, StaffRoot and StaffSnapshot build the List page fixture staff; snapshot reads it; set_producer_top_item, clear_producer_top_item and settle_priority_request change the private fixture staff file. |
| `scripts/review_links/studio_cache.py` | read | The kept Studio page stores the staff snapshot of its render; a changed snapshot renders the page again. |
| `scripts/review_links/machines_page.py` | read | snapshot supplies the staff to `record_store.list_keeper_row`, which finds the producer that receives the deploy Task. |
| `scripts/review_links/studio_page.py` | read | Active producers get Studio tabs. The snapshot comes from `list_page.render`. |
| `scripts/agents/cast.py` | read | Cast checks the native ID with `native_id` and reads the owner with `initial_snapshot`. It holds `row_operation` during stop and resume. `stop_resume` writes the producer record. |
| `scripts/agents/clone_session.py` | write | create_session adds the clone with its distinct native ID. |
| `scripts/agents/code_mode.py` | read | StaffRow supplies the member's CodeMode setting. SessionHome supplies the transcript location. CodeMode and NoCodeMode represent the resume mode. |
| `scripts/agents/inventory.py` | read | local_snapshot |
| `scripts/agents/launch_names.py` | read | initial_snapshot |
| `scripts/agents/member_account.py` | write | StaffRow, SessionHome, set_home; repairs the home from live process evidence |
| `scripts/agents/pane_record.py` | read | initial_snapshot |
| `scripts/agents/producer_creation.py` | read | authority_snapshot, is_owner, slot_operation, validate_name, producer_creation_registry; the staff owner reads and updates the creation marker |
| `scripts/agents/producer_transfer.py` | write | initial_snapshot, runtime_id, native_id, slot_operation, row_operation, transfer_producer |
| `scripts/agents/reboot.py` | read | initial_snapshot, StaffId, StaffRow. The reboot checks live sessions and identifies saved sessions that still need to start. |
| `scripts/agents/remote_control.py` | read | initial_snapshot |
| `scripts/agents/restart.py` | write | initial_snapshot, row_operation, set_home |
| `scripts/agents/session_types.py` | read | snapshot |
| `scripts/agents/status_entry.py` | read | The owner sends staff and roles to the peer. The peer validates the staff record with `decode_authority_snapshot`. |
| `scripts/agents/set_model.py` | read | `initial_snapshot` and `active` select members by role. `by_id` checks the conversation on the peer. Live changes apply during a turn or while idle. |
| `scripts/agents/profile_switch_journal.py` | read | StaffRow.from_json reads the saved source and rollback owner of a profile switch journal. |
| `scripts/agents/profile_switch_pane.py` | read | NativeFamily types the agent family of a saved pane. |
| `scripts/agents/member_launch.py` | read | local_snapshot finds the staff row for the requested session, staff ID or exact unit worktree. delivery_locks keeps a delivery holder on the family of its duty. |
| `scripts/agents/shutdown.py` | write | begin_resume, check_courier_work, confirm_retired_copy_cleanup, exit, finish_resume, finish_retired_copy_cleanup, finish_unit_retirement, pause, remove_retired_unit, remove_showrunner_for_retirement, remove_unit_for_retirement, rename, resume, set_hold |
| `scripts/agents/shutdown_record.py` | read | snapshot, read and write staff rows in a profile switch journal |
| `scripts/agents/unit_retirement.py` | read | StaffRow, WorktreeUnfilled, operation_fds |
| `scripts/agents/stop_results.py` | read | StaffRow and backend types (type check only) |
| `scripts/agents/stop_resume.py` | write | initial_snapshot, row_operation, slot_operation, ensure, native_id, set_home, resume, set_hold, child_environment, update_current_session, record_switch_source, fence_switch_owner, publish_switch_owner, end_live_switch, require_delivery_family |
| `scripts/agents/unit_staff_test_support.py` | read | staff.json path |
| `scripts/agents/worker_switch.py` | read | StaffRow, StaffSnapshot.parent_of, WorkerName, RecordedOwnership, backend; worker.dispatch_receipt, forget_session_receipts; worker_admission.transcript_source |
| `scripts/statusline/adhoc_items.py` | read | local_by_current_session; keys the open review count file by the staff ID |
| `scripts/statusline/counts_row.py` | read | record_path, by_id, parent_of, StaffId (StaffRefused exception) |
| `scripts/statusline/statusline.sh` | read | Passes the text of staff.json to statusline.jq, which finds the row of the session and its parent (shell, jq) |
| `scripts/statusline/statusline_test_support.py` | fixture | Creates StaffRow records and writes a private staff.json file. |
| `scripts/style/add_style.py` | read | snapshot, LiveDoc, WrappedDoc |
| `scripts/style/coverage_report.py` | read | snapshot |
| `scripts/style/ledger_test_support.py` | write | apply_seed, initial_snapshot, set_doc |
| `scripts/style/live_proposals.py` | read | none (`is_owner`, `owner_read` and `owner_path` select the machine of the List) |
| `scripts/style/moved_proposals_test_support.py` | read | snapshot, StaffId |
| `scripts/style/style_config.py` | read | StaffRow, StaffSnapshot.find, StaffSnapshot.parent_of, LiveDoc, WrappedDoc |
| `scripts/style/style_item.py` | read | local_snapshot |
| `scripts/style/style_ledger.py` | read | snapshot |
| `scripts/style/style_next_adapter.py` | read | none (`is_owner` selects the machine of the List) |
| `scripts/style/style_plan.py` | read | snapshot |
| `scripts/style/style_plan_test_support.py` | read | staff.json path |
| `scripts/style/style_proposals.py` | read | snapshot, caller_identity, by_current_session |
| `scripts/style/style_sync.py` | read | local_snapshot, caller_identity, doc_owner |
| `scripts/style/unit_files.py` | read | snapshot |
| `scripts/test_times/show.py` | read | snapshot and MemberSources.member select the showrunner document for module rankings. |
| `scripts/usage/agents_log.py` | read | local_snapshot, OpenRun |
| `scripts/usage/collect.py` | read | The collector uses `local_snapshot` to identify test sessions and dated producer receipts. It reads no Mac files. |
| `scripts/usage/outcomes.py` | read | snapshot |
| `scripts/usage/transcript_retention.py` | read | local_snapshot |
| `scripts/usage/usage_report.py` | read | snapshot |
| `scripts/whoami/five_hour.py` | read | snapshot |
| `scripts/whoami/quota_alert.py` | read | snapshot, local_snapshot, CodexBackend; send.staff_named |
| `scripts/whoami/quota_alert_test_support.py` | read | PresentWorktree, backend, ClaudeBackend, CodexBackend (fixture) |
| `scripts/worktree/finished_worktrees.py` | read | StaffSnapshot, PresentWorktree, StaffRefused; the snapshot comes from worktrees.staff_record. `snapshot`, `duty_holder` and `Duty.KEPT_BRANCHES` name the receiver of a kept branch line. |
| `scripts/worktree/tips.py` | read | caller_identity and local_snapshot identify the unit. authority_snapshot supplies branch protection, and finds the run and the receiver for a branch whose run ended. operation_fds retains Git operation locks. |
| `scripts/worktree/worktrees.py` | read | snapshot, StaffSnapshot, StaffAbsent, StaffRefused |
| `~/rust/cargo-liner-handler/crates/cargo-handler/src/census/hierarchy.rs` | read | StaffFileReader reads staff.json (Rust, direct) |

The table has 320 accessor rows (55 write, 259 read, 4 read and write, 1 owner, and 1 types).

## Approved copies

| Copy | Writer | Reader | Approved |
|---|---|---|---|
| `~/.local/state/staff/staff.json` on the Mac, read-only | `staff.py` on natedev, after each write (atomic rename) | cargo-handler on the Mac (`census/hierarchy.rs`) | the user, 2026-11-04 |

The `flock` process holds `mac-copy.lock` while SSH sends the staff record.
The shell opens the record after `flock` acquires the lock.
If the copier exits first, `flock` keeps the lock until its command ends.
At the standard remote time limit, `timeout` sends SIGKILL to SSH so `flock` releases the lock.
`agents delivery check` holds the same lock while it reads the Mac over SSH. The time limit of one read is 120 s (`remote.STANDARD_TIME_LIMIT`).
A copy can thus wait 120 s behind a read. After a difference, the check releases the lock for 1 s and reads one more time. The staff write does not wait.

After a timeout, a remote rename that paused on the Mac can still run and replace a newer copy.
The Mac can apply that rename without a revision check.

No other copy of the staff facts is allowed without the user's approval. Remake this list before any staff migration.

`Herdr.codex_client_session` reads the current thread for a bare Codex pane from its tab's staff row.
Both `Herdr._codex_launch` and `pane_record.seed` use this method.
`pane_record.py` still reads staff for saved launch references and resume operations.

An old staff record can contain a removed worktree with a `ParkedBranch` or `BranchUnrecorded`.
Production wrap saves the branch before it removes the worktree.
Wrap checks the showrunner and all units for duties before it removes worktrees or branches.
Wrap, deferred retirement, and demotion read branch names from the staff row, the wrap record, and the retirement journal.
Git checks the local ref and the fetch origin ref for each name.
The local merge tip or the published merge tip can prove that a branch is merged.
Wrap validates the push destination before cleanup and pins the exact push URL for branch deletion.
Deferred retirement and wrap retain the row if any named branch is unmerged or its state is unknown.
Demotion refuses known unmerged branches and reports unknown branch evidence.
Wrap removes the unit row after cleanup and the phase note archive when no worker rows remain.
Tidy uses the saved unit IDs to preserve open Review items and clean up copies after an interrupted wrap.
Deferred retirement checks that the unit has stopped and has no worker rows.
Deferred retirement removes the row when the checkout is absent and Git proves that all recorded branches are merged or absent.
Deferred retirement reports remote units as waiting on their worktree host.
Parked configuration files retain only the retirement date and session.

The staff authority binds the document job of a caller with a staff row to the temporary worker and its native owner generation.
The document job of a caller with a session address has no worker row.
The caller keeps the saved result after cleanup retires the worker.

Folder moves use the staff row lock.
Git stores the move lock at `<git-common-dir>/worktrees/<worktree-id>/locked`.
`unit_move._lock_move` writes `staff:<unit-id>` through `git worktree lock`.
`unit_move.move_locked` and `_recoverable_folder` read this fixed identity.
The file contains no folder, branch, destination, or requested name.
`_unlock_move` removes the lock after staff records the destination.
Recovery also checks the owner's Git repository before it adopts a destination.
After an interruption, staff can still name the absent source.
Several worktrees can share one Git repository.
Staff, disk, and the ordinary Git registration cannot then prove which unit owns the destination.
The native lock supplies this identity without a move journal.
`staff.folder_move_path` and the folder move journal are removed.

## List 2392 deployment cleanup

After deployment, run this command once on each host that used the old prompt hook.
The hook used the default state folder; give its absolute path.

```sh
rm -rf -- "$HOME/.local/state/conversation-pause/idle-update"
```

# Accounts and machine-local settings

The account tools separate provider identity from shared configuration and conversations.
Claude groups and Codex workers select numbered accounts through one role map.
Producers use the group account for their configured family.
Both machines use that map, but each machine keeps its own sign-in state.
Account moves preserve conversations and worker threads.
Git filters keep machine-local settings outside promoted configuration.

The [account guide](../accounts.md) describes commands and repairs.
This document describes the implementation and its constraints.

## Ownership and data flow

| Module | Responsibility |
| --- | --- |
| `scripts/accounts/accounts.py` | Account checks, preparation, launch selection, moves, trust, updates, and status. |
| `scripts/accounts/role_map.py` | The shared role map, its transport, cache, locks, and change history. |
| `scripts/accounts/next_moves.py` | Ordered moves, holds, positional edits, and validation. |
| `scripts/accounts/refusal_watch.py` | Refusal detection, login renewal, queued moves, and automatic group moves. |
| `scripts/accounts/login_sittings.py` | Scheduled and safety reminders from stored Claude login end dates. |
| `scripts/accounts/refusals.py` | Provider refusals and the freshness of usage readings. |
| `scripts/accounts/moves.py` | Move outcomes, waits, assignment routing, and replay evidence. |
| `scripts/accounts/unit_watchdog.py` | Recovery on the configured account of the unit's program, Claude or Codex, from fresh session liveness. |
| `scripts/accounts/outage_alerts.py` | Durable alert claims for retained record-driven restart paths. |
| `scripts/whoami/agent_accounts.py` | Account identity, Codex homes, worker selection, and credit policy. |
| `scripts/whoami/note_file.py` | Numbered account notes and the shared notes-folder resolver. |
| `scripts/whoami/quota_state.py` | The quota state file, the no-worker mode read, and the `NO_WORKER_START` refusal text. It is a leaf module. |
| `scripts/settings/settings_local_keys.sh` | Settings classification, local snapshots, and Git filter transformations. |
| `scripts/settings/local_key_notices.py` | Deferred notices for new machine-local keys. |
| `scripts/lib/conf.py` | Validated configuration reads and recovery. |

Shared whoami modules use canonical `scripts.whoami` imports.
Loading the same module under two names creates distinct runtime types and breaks state checks across callers.

The agent-notes job runs each part in a separate process.

1. Notes.
2. Quota alerts.
3. Refusal moves.
4. Unit recovery.
5. Login reminders.
6. Phase note pruning.
7. Producer folder size checks.
8. Vault commits.
9. Vault text saves (`vault_save`).

`scripts/maintenance/agent_notes_job.py` owns that job.
`config/agent_notes.conf` supplies its schedules and process limits.
An invalid schedule block fails its part. The other due parts still run.
Herdr upkeep handles producer recovery, layout saves and detection rules.
It reads its interval and process limit from `config/herdr_upkeep.conf`.
Neither job collects recovery snapshots or a desktop session note.

## Producer folder sizes

`Part.FOLDER_SIZE` checks active producers' recorded folders below `producer_folder_root`.
A recorded document file identifies its parent folder.
`parts.folder_size` sets a 3,600-second interval and a 60-second process limit.
Each check reads `producer_folder_limit_mb` from `staff.conf`. The limit is a whole number of at least one and defaults to 10 MB.
One MB is 1,000,000 bytes.
The check counts the bytes of every regular file, including media. It skips symlinks.
The size is an estimate. A folder change during the walk can cause one extra notice.
A missing or unreadable folder or a failed metadata read produces one log line. The check continues with the next producer.
The check measures every folder before it sends a notice. It writes each warning as soon as it occurs.
The job sends one notice to the staff ID when a measured size exceeds the limit.
The job saves each crossing in `agent-notes/job/folder-size.json` under the state directory.
A send has a 5-second delivery limit and a 10-second process limit. The job saves the crossing state after each attempt.
A retry uses the same message key. A queued notice counts as accepted.
The job sends notices with fewer attempts first on the next pass.
An interruption after Codex accepts a notice can cause a duplicate on retry.
A measurement at or below the limit clears the crossing and permits a new notice after the next crossing.

## Claude quota expiry pushes

Natedev sends the Claude low quota and expiry pushes.
The quota check uses saved weekly readings from `~/.local/state/agent-notes/readings.jsonl`.
`agent_notes.save_usage_refusal` adds each HTTP error of the Claude usage service to the same log.
A refusal record holds only `account`, `at`, `http_status` and `retry_after_seconds`, and the quota readers skip it.
It uses the write lock and the 8-day limit of the log.
The default log has a derived `readings.history-v1.json` cache with the decoded series.
The reader reuses it only when the open log has the same file identity, size, and times.
A missing or damaged cache causes a fresh log read.
It divides the remaining percentage by the hourly usage rate from `run_out.py`.
It adds that duration to the current time.
The rate includes valid spans before and after a weekly reset and skips the refill span.
The newest saved reading must be at most 15 minutes old.
The weekly balance used for the forecast must come from the current weekly window.
An in-use Claude account qualifies when its remaining weekly quota is at or below the threshold and the forecast falls before its weekly reset.
The quota check sends at most one expiry push per account per weekly period.
Both pushes stay silent when each Claude group on the account has a queued move to a target with capacity.
The capacity check applies to moves set at 0% and uses only target evidence.
The check includes producers, showrunners, and units.
The low quota push requires units or showrunners on the account.
Both checks read the current role selections after the due moves run.
They exclude roles that now select a different account, so a group with a running move gets no push for the old account.
A role with no selection keeps its push.
If the role map is unreadable, the checks log the error and send no push.
Role history removes consumed entries from coverage.
Both pushes stay silent when the move queue is unreadable.
The check reports unavailable role history and leaves recovery to the move runner.
It uses the target's login end time and quota from the usage store.
A target with an expired login or an applicable unresolved refusal does not cover the move.
A passed target reset counts as a full window.
The check starts no live quota read and changes no move.
When a target cannot accept the role, the push names the target and gives the reason.
The phone push title names the account, its roles, and the estimated time, for example `claude1 (units) runs out Mon 18:59`.
The roles use the Accounts page names and order.
The title shows the time alone for today and the weekday and time for later days.
Its action is “Move it on the Accounts page.” The push has no body.
The low quota push `quota.claude_next_move` uses the same title form and action, such as `claude3 (units) has 2% left with no move`.
Both pushes name only the groups with no queued move. A queued move that cannot run sends alert 82 and not a push.
The refusal watch sends alert 82 when the move is due.
The quota check sends it when the account is low or will run out, and the move is not due.
It also sends it for a due move that falls back to the present account, because the watch only removes that entry.
Both use the same key, and each reads the record of the other. One entry and one cause give one message.
The quota check saves the cause under `waiting_move_faults` after a confirmed send.
If the move history cannot be read, the quota check sends alert 82 once for the groups with a queue entry, for each such account.
The pushes name only the groups with no entry. A readable history ends that fault.
A silent phone does not hold alert 82.

`config/showrunners.conf` sets `claude_expiry.alert_percent=10`.
The threshold and its host overrides require whole numbers from 1 to 100.
The quota check skips expiry pushes during silence or when the Alerts switch is off.
The check saves no attempt for those skips.
An expiry check holds the account lock through reservation, delivery, and rollback.
A check skips the account if another check holds its lock.
Before sending, the check saves the attempt and its weekly reset under `claude_expiry`.
A confirmed send failure releases the attempt so the next check can retry.
If a previous attempt exists, the check restores it.
A timeout or output error after the sender starts keeps the attempt.
A new weekly period starts when the reported reset is at least half a week after the reset saved with the last attempt.
The expiry template needs a current approval and uses the approved text without live review.

## Preventive login reminders

The `Part.LOGINS` timer part calls `login_sittings.run` in its own child process.
It runs in parallel with the other independent parts.
In `config/agent_notes.conf`, `parts.logins.interval_seconds` sets a 120-second interval.
`parts.logins.timeout_seconds` sets a 45-second process limit.
The argument-free `agent_notes.main` path does not call this reminder.
The module reads dates and sends reminders only on `login_sitting_machine`.
It reads the current login in each numbered Claude settings file.
It uses the Accounts date reader to get that login's end date from stored usage.
It skips removed folders and logins with no stored date.
The timer uses stored usage and does not read credentials or scan Herdr panes.

`config/accounts.conf` supplies all reminder settings:

| Key | Current value | Meaning |
| --- | --- | --- |
| `login_sitting_machine` | `natedev` | The machine that checks login dates and sends reminders. |
| `login_sitting_first` | `2026-11-17T10:00:00-05:00` | The first sitting. |
| `login_sitting_interval_days` | `5` | The interval between sittings. |
| `login_safety_margin_days` | `3` | The immediate reminder margin. |

Each pass reads these settings through `conf.read`.
The earliest unreported end on natedev selects one account for a sitting.
The sitting push includes the unreported end for that account.
An accepted push marks its dates as reported.
When a login renews, the old end leaves the list and the new end takes its place in date order.
When all current dates are reported, the sitting sends no push.
The latest sitting replaces any missed sittings.
`next_login_request` selects the next batch and its due time for the timer and the Logins card.
The safety margin can make a batch due before the next sitting.
A due sitting takes precedence over a safety batch on the same pass.
Safety pushes include only accounts and end dates that no accepted push has named.
Only a safety push can name more than one account.
An unknown date never enters either list.

The atomic state file is `accounts_home()/.local/state/accounts/login_sittings.json`.
It holds the latest completed sitting, reported login dates, and the latest local dates.
It also holds the last observed end for each account and the key and dates of each accepted batch.
When an end moves later, it saves the observation time and the new end.
The difference gives the login lifetime from the observation time.
The probe attempt file `login_renewals.json` tracks attempts to recover expired or missing logins.
Each attempt is `renewed`, `failed`, `login_expired` or `expiry_retired`.
The reader skips a saved `refused` attempt, so the next pass can probe at once.
A generic probe failure leaves the login state unknown.
The page gives a login step when the stored login end has passed or a probe explicitly reports expiry.
An explicit probe expiry applies to the login that the probe checked.
The probe saves the previous login end for comparison.
Status retires a probe expiry when it sees a later login end that is still in the future.
It keeps the retry time.
The move check uses expiry evidence only for a move already blocked by a missing or expired token.
It compares the login end from the live sign-in check with the usage store and uses the later date.
It leaves the probe record unchanged.
If the probe failed and the stored login end has passed, the page still shows the login step.
After the weekly reset, the dot stays red and `read_ok` stays false until a new weekly reading arrives.
Status marks a failed read with `*`.
Status and the Accounts page show the last read time and the reason in the reading's time zone.
For an expired or missing Claude token, they show the next renewal time.
Renewal is due immediately after a reset that follows the last attempt, or if no attempt exists.
Otherwise, the next attempt uses `login_renewal_interval_minutes` from the last attempt.
A confirmed expiry takes priority and shows `login expired`.
Otherwise, a reset after the last attempt changes `login failed` to `login renewal due`.
A failure or refusal after the reset shows `login failed` again.
The **left** message extends across three empty cells. The dot label repeats the message.
Account pickers show a dash for the missing percentage.
An observation removes a reported date when the same account has a different known end date.
A missing date keeps the reported date.
The natedev Accounts page uses the timer's next request selector with local dates.
Each Logins row shows the account, machine, login end, and action.
The page hides the Logins card when no login is due.
**Read now** uses the Accounts POST action.
The action reads the latest saved usage on natedev under the timer lock.
A new login appears after natedev's next usage read.
In `config/agent_notes.conf`, `parts.notes.interval_seconds` sets the interval for scheduled notes updates, which read usage.
A busy lock causes the action to refuse the request.
The action updates the card in place when the read succeeds.
The button stays disabled during the read.
The server and browser use `accounts_page_seconds` as the deadline.
At the browser deadline, the button becomes available and the card shows a retry message.

The state contains account labels and dates.
`locked_history` holds the lock in `login_sittings/` beside the state file throughout each pass.
The lock covers state reads, local date reads, sends, retirements, and saves.
A busy pass performs no account reads, sends, or retirements.
The module records a sitting after an accepted push or an empty selection.
A failed push leaves its sitting and named dates unrecorded for another attempt.
The `accounts.login_sitting` catalog entry supplies both push kinds as normal notes.
The key uses the push kind and the machine, account, and end date for each entry in the batch.
A retry of the same batch uses the same key. Silence retains different batches under different keys.
The timer checks saved observations even if a date read fails.
It retires a batch when the saved end differs for every date in it.
It tries to retire an old Mac-only batch on the first pass.
It uses `send.py retire` with the batch key and the same sender as the push.
It removes the batch after successful retirement. A failed retirement keeps the batch for the next pass.
It keeps a batch with a current or unknown date.
Delivery uses `push_texts.user_send_argv` and checks `send_result.send_outcome`.
It never sets `--through-silence`.
The push formats dates in the user's zone.

## Account identity and storage

Claude account names have the form `claudeN`.
Codex account names have the form `codexN`.
The number identifies an account note, not necessarily the suffix of its current Codex home.
Legacy spaced labels remain valid input, but output uses compact labels.

`~/.claude` and `~/.codex` are shared configuration and conversation stores.
They are not the selected account after cutover.
Numbered homes retain private sign-in and runtime state.
Claude numbered homes link shared commands, skills, settings, transcripts, memory, and the session registry to `~/.claude`.
Codex homes link shared configuration, instructions, skills, session files, and history to `~/.codex`.
Codex authentication, app-server state, caches, logs, and SQLite databases remain private.
SQLite companion files remain private with their database.

Shared transcripts and registry paths let a conversation resume under another account.
The account homes use links rather than Git worktrees, so commands and hooks use the same promoted scripts.
Account checks detect broken or replaced shared links.
Preparation repairs safe shared links before launch.
It refuses an unknown conflicting file rather than deleting private data.

`NumberedAccountLabel` validates the tool and positive account number.
`NamedAccount` carries a Claude label and directory.
`CodexWorkersAccount` carries a Codex label and resolved home.
`PreparedAccount` carries the launch environment and variables to remove.
`AccountRefused` carries the reason a launch cannot proceed.
Launch preparation and preview refuse current weekly zero with credit use off.
The Claude exec paths apply the same check to the launch home when Claude starts a session.
Native staff restart and producer admission also check the launch home.
The refusal shows the reset in the user zone.
The check does not refuse the login renewal probe of a numbered account.
`prepare_claude_launch(checks_credit=False)` carries this choice from `exec_account`.
Claude move checks use the saved Claude balance only when credit use is on.
Fresh zero with an unknown reset blocks a move when credits cannot pay.
An expired weekly or 5-hour reading at zero no longer blocks a move on that evidence.
Directory checks distinguish logged-out, wrong-account, absent, unreadable, and broken-link states.
An unreadable identity is never an absent identity.

Codex identity resolution uses the account note's identity mapping.
It handles numbered homes and a legacy `~/.codex` home through the same resolver.
Status counts use that resolver too.
Setup and account checks detect duplicate sign-ins across homes.
Cutover journals preserve interrupted identity moves and support an explicit undo.
Setup waits for Codex to answer `initialize` before it reports success.
Shared session indexing can require up to twenty minutes.
Before the first Claude launch, a move writes trust once for each distinct member folder in the target home.
This lets new Claude processes read all the entries at startup.
A process that already runs there can still save an older file and erase entries.
The final launcher writes trust again for its current folder after account selection.

The [trust guide](../accounts.md#trusted-worktrees) describes configured project roots and guarded trust-file updates.

## Role map and launch selection

`named_account_environment` sets `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1` for named Claude accounts.
`ImplicitClaudeHome.environment` sets the same variable to `1` when Claude resumes on the main home without `CLAUDE_CONFIG_DIR`.
This prevents the account question from stopping a move (List 5819).
In tests with Claude Code 2.1.353, interactive resumes skipped the question and `claude -p` accepted a turn on the new account.
Both kept the same session ID.

Natedev owns the role map for both machines.
The map contains the Claude groups `units`, `showrunners`, and `producers`.
It also contains the Codex `workers` account and an optional timed Claude worker route.
Claude groups can share an account.
Codex showrunners, unit directors and producers use the workers account.
Claude producers use the producers account when it has a selection.
They use the showrunners account until the first producers selection.
The `producer` row in `[roles]` sets the producer default.

Claude normally resumes on the new account with the same session ID.
Herdr sets `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1` when it resumes a standalone staff session on the main Claude home.
This also covers sessions that last ran on a numbered account.
After a move resumes Claude, the move reads the visible pane once.
The move uses a fallback only when Claude still shows “This session belongs to another account”.
It sends Down once per option from the cursor to “Copy to <account> and continue”.
It sends Enter to confirm.
Herdr checks the target session and protects unsaved input before it sends the key.
The move checks the Claude registry for the new session ID without waiting for the copy.
Later move and resume checks can also detect a manual copy.
A copy leaves the old transcript on disk.
The [transcript retention rules](usage-ledger.md#transcript-retention) apply to the old file.

When an account move starts a Claude session, it uses the role window from `[compact_windows]`.
The Roles table shows each role's compaction point in whole thousands of tokens.
The tooltip shows the exact window and compaction point.
The pencil opens the max context editor.
The stepper moves in 25k steps from 200k to 950k.
The edit tooltip shows the window and compaction point for the draft.
Default sits beside Save and shows the role's default compaction point.
Default sets the draft to automatic and disables the button.
An explicit draft keeps Default enabled, even if both show the same number.
Save writes `auto` for a default draft, which lets Claude choose the window at launch.
For an explicit draft, Save adds the token reserve to the displayed value and writes the window to the model registry.
Save validates the complete section before it writes.
The reply and the page cache use the window from the saved registry.
A refresh uses one registry snapshot for the role windows and model aliases.
If the registry read fails, the page shows the error and keeps the last good windows, including confirmed saves.
A failed refresh keeps the server's last confirmed context, including automatic context.
The change takes effect at the next session start.
The unit session's recorded window takes precedence over its role setting.
An explicit move saves a group selection.
Status, launch, and preview reads never create a selection.

| State | Location |
| --- | --- |
| Claude groups | `~/.local/state/accounts/groups.json` |
| Worker selection and local cutovers | `~/.local/state/accounts/accounts.json` |
| Account state lock | `~/.local/state/accounts/accounts.lock` |
| Role change history | `~/.local/state/accounts/roles.jsonl` |
| Peer role-map cache | `~/.local/state/accounts/role_map_cache.json` |
| Ordered account moves | `~/.local/state/accounts/next_moves.json` |

All role readers and writers use `role_map.py`.
A command reuses one map observation.
A local command reads the map again when the account state path changes.
Mac writes use the shared SSH transport to natedev.

On each machine, `accounts.py migrate-accounts-state` moves the full local document under the old lock.
Run it after both machines update and restart the processes that read the account state.
Until the command publishes the new path, the old document and lock remain active.
The command creates an empty document when the old file is absent.
After publication, the command removes the old lock.
The authority locks the selection and history together.
A failed transaction restores the prior selection and history length.
A failed peer write never creates an independent local choice.

`RoleMap` carries selections and provenance.
`CurrentRoleMap`, `CachedAfterFetchFailure`, and `ExplicitStoredRoleMap` distinguish fresh, degraded, and stored observations.
A failed peer read may use a valid cache, with its observation time and failure shown.
Without a usable map, the operation refuses.
No reader invents a replacement account.

`account_for_group_launch()` resolves unit and showrunner launches.
A new worker, unit, or child showrunner uses its parent's kind to select the live or test route.
`accounts.py test-accounts submit` saves the test route. It refuses a Claude account that a live group uses, and an account of a live member pin.
The Codex test account can be the account of the live workers.
A saved unit launch checks the unit's kind, or its parent's kind before admission.
A repeat of an interrupted start of a live unit or showrunner never refuses because a role or an account setting changed.
If the start has a conversation or a process, the repeat continues it with the saved program, model and account.
This repeat needs no `--resume`. It also accepts `--resume` with the conversation of that start.
A Claude pane receives the saved model and account in a temporary file. The file ends with that start.
If the start has no conversation and no process, the repeat drops it, prints one line, and uses the current role and account.
The search for a conversation reads the folder of each Claude account.
The repeat closes the pane of a dropped Codex start only if the pane has the saved terminal. Otherwise, it prints the pane and leaves it open.
A new start also takes the staff row of a stopped Claude start that made no conversation.
An unknown process read refuses, because a second copy of a conversation can start.
A test member keeps the strict check of its saved profile and account.
Explicit account or directory arguments must agree with that selection.
A checked unit recovery can use its source account when the selected destination cannot launch.
The recovery records that fallback reason.
Unscoped Claude launches retain a valid caller account; otherwise, they use the configured showrunner account.
Claude print requests with neither a matching staff session nor `STAFF_ID` keep their launch settings and skip the worktree lookup.
A Claude worker uses its saved account first, then the active worker route, then the showrunner account.

`GroupNotConfigured`, `EarliestWeeklyReset`, `MostWeeklyQuotaLeft`, and `GroupNoRoom` preserve the selection result's meaning.
Readings rank eligible destinations; they do not silently replace a configured launch account.
Units and workers prefer the earliest weekly reset, then the most weekly allowance left.
Showrunners prefer the most weekly allowance left.
Labels provide a stable final ordering.
Recorded provider refusals block a destination until the refusal resolves.
`pick` and `placement` take the model family of the work to place.
A refusal for one model family blocks only work of that family.
When the family is not known, any unresolved family refusal blocks the destination.
`group_family()` reads a group's family from the staff model setting in `config/models.conf`.
It reads the `producer`, `unit`, `showrunner` and `worker` rows in `[roles]`. A worker row uses its first Claude profile.
A named role row uses `role.name`.
An unreadable setting gives an unknown family.
Fable work needs room in the all-model weekly window and the Fable weekly window.
This rule also applies to a group that launches Fable and other models.
The existing Claude usage reader saves the Fable entry of the `limits` list (`kind` `weekly_scoped`, `scope.model.display_name` `Fable`) as `weekly_fable`.
The picker checks the saved Fable window for the signed-in account.
The reading must meet the usage age limit.
An expired or unreadable Fable window blocks the candidate.
Automatic group moves, their next-move target checks and group completion use the group's family.
Codex selection also checks allowance and whether `codex_credit_accounts` lets the account spend credits.

`_exec_codex_account()` serves both `codex` and numbered Codex aliases.
It recognizes `update` before account admission.
The local update stays attached to the terminal and uses `accounts_home() / ".codex"`.
Version reads are captured.
The peer command directs update output to stderr and leaves only the version on stdout.
The caller discards peer stderr and rejects an empty version.
Each machine gets one summary line; success requires both updates and version reads.

The [launch environment](nix-shell-launch.md) describes shared Nix setup and account environment preparation.

### Swap Claude roles

`agents move ROLE ROLE` swaps the selected accounts of two distinct Claude roles.
The command accepts `units`, `showrunners`, and `producers`.
Natedev acquires each role's move lock in name order.
The swap uses the same quota check wait as a single move.
The Mac uses one held command for each role on natedev.
The authority registers both move batches when it saves the swap.
The command applies the normal group move checks to both destinations before it writes either selection.
The authority saves both history entries in an intent before it replaces `groups.json` in one write.
The next role map writer appends any missing entries for the published swap before it changes a selection.
Each member move uses its role's saved selection ID and target.
The batches run in parallel.
Each role releases its lock when its part of the swap ends.
When the caller belongs to a role in the swap, the command starts the other batch in the background first.

The initiating machine saves the unfinished members before it starts each role move.
The command uses a saved swap only while both selection IDs remain current.
A role keeps its saved retry list if the staff record or Claude session registry is unreadable.
A retry uses the saved targets and skips members that completed.
The command removes its retry record after both roles finish.
If a background batch finishes later, the next swap removes the settled record before it starts a new swap.

## Moves, refusals, and workers

The agent-notes refusals step checks Claude refusals and starts eligible account moves first.
It then reports Codex quota refusals and turns that ended without a reply.
Each report reads each linked run once and indexes the transcript folders by conversation ID.
The reports read the newest records first.
For a possible missing reply, the job verifies the dispatch receipt before it sends a notice to the director.
The next report reads new records and retries notices that failed.

Account moves use the shared stop and resume API.
Each recorded session attempt writes a request and one confirmed or failed outcome to `~/.local/state/accounts/moves.jsonl`.
If the request append fails, the batch reports the error and refuses that member before any stop.
Each attempt has its own move ID and cause.
The mover allows `start_seconds` (20 seconds) for Claude to register after the start command returns.
At that limit, the mover checks the foreground of the pane again.
Only proof of an empty shell causes the mover to report `never started` and record the start limit.
If a program runs or the pane gives no proof, the Moves card continues to show `starting`.
The member thread checks registration at half-second intervals.
It reads the pane every `resume_check_interval_seconds` (5 seconds).
An empty shell ends the wait immediately.
When Claude registers, the mover continues the move and sends the resume message itself.
The wait ends `resume_check_seconds` (180 seconds) after the start command returns or at the earlier operation deadline.
If registration remains unconfirmed, the mover tells the showrunner what the pane showed and gives the command to read it.
The mover does not request watchdog recovery for this timeout.
For an empty shell or a registration timeout, the mover saves the resume message with the session and move IDs.
When the session appears on the target, recovery changes the failed journal outcome to confirmed.
The periodic completion pass skips active batches. It claims the message under the progress lock and sends it once through the relay.
Page and status reads never send the message.
A session proved live on the target writes no request or outcome to the journal.
The batch progress record in `~/.local/state/accounts/move-progress/` starts with the selected members in queue order.
It records the initiator and a safe display reason once.
The CLI records target and live process refusals through the batch recorder.
Each result keeps the requested account before the row and process checks.
A failure keeps its diagnostic and a kind for an active move, a missing saved session, or another failure.
For older records, the reader recognizes the two saved diagnostics for an active move and a missing saved session.
The console uses the kind to display a message.
A member without a saved name appears as "unnamed session".
The timer records its rule's account and threshold apart from its initiator.
Each batch file has one writer. The parent can record a launch failure only after a confirmed refusal.
The child adopts the same file and keeps the roster and earlier results.
The batch stores elapsed seconds for trigger to admission, member discovery, and refusal owner lookup in `step_times`.
Trigger to admission starts when the command starts or when the watcher checks the trigger.
It ends when the group selection succeeds or the session move accepts its members.
Each member checks its own process and saves the recovery receipt before SIGTERM.
A shared signal fence permits concurrent member signals.
Stop Move closes the fence while it saves the stop request.
An admitted move holds a claim file for its member.
While the move runs, `moves.keep_member_move_claim_fresh` updates the file time at one third of `move.admitted_claim_lease_seconds` (600 seconds).
The claim is fresh until its file time plus that lease. A move that ends without a release leaves a claim that expires.
Recovery waits for a fresh claim and can continue after the claim expires.
A member that has received SIGTERM resumes on the admitted destination.
For an active Claude unit, the thread proves the destination process and account, then releases the row before it sends the resume message.
Claude moves with a resume message allow up to 90 seconds for submission.
After submission, the thread allows up to 90 seconds for the first answer or the start of compaction.
The move deadline can shorten this period.
The thread checks the process outside the row lock and fails the move if the process exits.
The thread checks the compaction marker and the transcript immediately and then once each second.
A Claude marker for this session counts the move immediately if compaction started after launch.
Compaction can start before submission returns.
After a copy, the thread checks the new session and ignores records from before launch.
Any message can start the turn, even if Claude still has the resume message in its queue.
The first assistant record with a model name counts the move immediately, except for synthetic records and API errors.
A separate process then checks that Claude stays active for 10 seconds.
Without either signal, the move fails and the pending move alert includes the member.
A live process alone cannot clear this failure.
The row records the opening message status separately from the move count.
Member step times include the wait for the signal and claim locks.
The batch records shared staff and label reads in `launch_names`.
Each member records seconds in `step_times` for the steps that run, even if the start fails.
Repeated preparation steps add their times.

| Step | Interval |
|---|---|
| `admission_to_stop` | Batch admission until the stop thread starts work for this member |
| `delivery_lock_wait` | Acquisition of the director message lock before the stop |
| `exit_to_submit` | Confirmed exit until the client calls Herdr with `pane run` |
| `exit_to_submit_gap` | Seconds between exit and submission that no step measures |
| `director_release` | Release of pending director messages and the delivery lock |
| `prompt_retire` | Retirement of the previous prompt |
| `resume_setup` | Selection of the resume policy and checks of the group owner and restart method |
| `shutdown_config_read` | Read and check the time limits for the resume and launch |
| `progress_lock_wait`, `progress_file_lock_wait` | Acquisition of the batch lock and the file lock for the stop report |
| `progress_publish` | Publication of the stop report, excluding both lock waits |
| `resume_claim_lock_wait`, `resume_reserve` | Acquisition of the group claim lock and the work inside it |
| `reboot_lock_wait`, `resume_row_lock_wait` | Acquisition of the Herdr reboot lock and the staff row lock |
| `pane_read` | Find the pane, check for a copied conversation and read the saved pane |
| `pane_open` | Open and find a replacement tab when the saved pane is absent |
| `pane_lock_wait` | Acquisition of the explicit pane lock for a resume in the same pane |
| `pane_write` | Write the pane record before launch |
| `registry_read` | Check Codex conversation release, live sessions and unit ownership before launch |
| `conversation_place` | Find and place the conversation |
| `launch_selection` | Read staff, models and account settings and prepare the launch folder and environment |
| `retitle` | Change the pane and tab titles, including the Herdr layout lock |
| `worker_recovery`, `opening_build` | Recover worker state and build the opening message |
| `command_build` | Build the pane command and environment, excluding Code Mode |
| `code_mode` | Select Code Mode and apply its settings |
| `transcript_offsets` | Find the end of existing transcript turns |
| `pane_proof` | Check the shell and prepare the Herdr call before submission |
| `pane_restore` | Complete publication of the saved pane after launch |

Pane reads, writes and restores include the locks that the shared publication functions take internally.
The `exit_to_submit` interval includes shell proof and excludes command execution and work after launch.
The gap subtracts only the time that the steps accumulate during this interval. Its minimum is zero.
The member also records source exit, command submission and native start.
The `native_proof` time measures the interval from command submission until the registry confirms the live process.
The count time starts when the batch begins its member work.
It ends when the member thread records the successful move.
Discovery includes both membership reads when the watcher needs a fresh read.
Each member stores elapsed seconds for the row operation, move request claim, and source read in its own `step_times`.
The member keeps the first row, claim and source times when the batch checks the row again.
The first signal time measures the stop attempt through successful SIGTERM.
The confirmed exit time measures from SIGTERM until the stop confirms exit.
A local scheduled group move also records the elapsed time from its trigger to each SIGTERM and confirmed exit.
Each member checks its latest move request again after source preparation.
Each member records the elapsed time for this check.
The batch records the time to read its saved progress and shutdown configuration.
The scheduled stops share one read of the shutdown configuration.
The next member can proceed when the wait for a signal ends.
A stop that exceeds this wait can still send its signal and restart its member.
A preparation failure affects only its member. The batch still restarts the members that it stopped.
The same monotonic clock measures these times across the batch handoff.
The writer uses its next progress write to save these times.
The clock is monotonic. A record can omit any step that the writer did not reach or measure.
The reader accepts records without `step_times`.
Each write replaces the file atomically. A failed write logs one line and the move continues.
No age or count limit removes an ended batch. It stays until nate clears it on the Accounts page.
`moves.clear_moves()` removes one ended batch, or every ended batch. It refuses a running batch with `ActiveMoveNotCleared`.
An interrupted batch has no live writer, so it is ended and can be cleared.
If an unended batch loses its writer, unfinished members show as interrupted.
The Accounts page starts a standard hand move of one failed member to its recorded destination.
The retry uses the same queue and wait limit as a hand move from a terminal.
A hand move on the target returns "already on" without stopping the member.
A failed live source read stops the move before it records a source or sends a signal.
The stop checks that the live source PID and process start time still match.
A Claude target needs a real account directory and a matching local sign-in.
A refresh token needs a future `refreshTokenExpiresAt`.
If only an access token is present, it needs a future `expiresAt`.
The watcher checks the sign-in when it selects a target and again before it changes the group account.
The [shutdown design](shutdown-and-restart.md) owns process identity, pane reuse, prompt delivery, and recovery details.
Each member resumes after its own source process exits.
Each session resumes its own conversation on the target account.
A selected caller delegates the batch to a detached process before any signal.
The notes timer delegates its moves through the same boundary before its part deadline can kill them.
The quota pass itself moves the Claude workers and waits for the result.
For Codex workers, the notes job writes the role and starts the moves in their own process.
The request stays pending until the detached process ends.
A later notes pass starts an unfinished move again; workers already on the target stay unchanged.
The detached process confirms registered requests for its final target, with the target home.
It fails registered requests for other targets with `superseded by <label>`.
Replay consumes the queued entry after either completion result.
The runner reports one result for each worker, including workers with nothing to move.
Worker refusals do not keep the group request open.
The next assign moves a refused or stopped worker to the selected account, so a lasting anomaly cannot cause endless group retries.
One `accounts-workers-move` unit serves every target.
The move and preview read the staff record, run folders and panes once per selection.
They skip pane operations for closed workers without an open task or a detached run.
They retain workers with uncertain evidence or a held lock.
The runner starts busy workers with open tasks first, then other workers with open tasks, then the remaining workers.
The setting `restart.start_parallel` in `config/shutdown.conf` limits concurrent worker moves.
A run lock permits one group move at a time, including the fallback without systemd.
The Accounts page starts a move of any group while a workers move runs. A move of any other group blocks each new group move from the page.
The runner reads the selected Codex role before each move.
Before completion, it checks the role and selects workers again.
It moves newly eligible workers and repeats moves that used a different target.
A Codex worker move skips a target that may not spend credits and whose stored reading has no included usage left. The worker stays, its row records the reason, and the group request fails with the same reason.
An account move ends an open switch between Claude and Codex before it moves the worker (`stop_resume.settle_worker_switch`):

- It clears a switch that did not fence the worker, when the target uses the program that the worker runs now. The saved request stays, so a repeat of the `set-model` command still changes the program.
- It continues that switch when the target uses the new program.
- It finishes each later step from the switch journal. A destination that already started needs no capacity check.
- It starts a destination that did not start yet on the target of the account move, when both use the same program. This also applies when the journal does not show the fence.
- A worker that ends on the other program stays on the account of the switch, and its move is complete.
- After a rollback, the old session moves to the target.
- It ends a switch without a saved request from the claim, the journal and the model row of the worker. The worker lock proves that no other process runs the switch.
  - The model row names the program that the worker gets. When the row names the old program before the switch finishes, the old session returns. A DONE that this session wrote before its stop is recorded first.
  - When the new program does not start, the old session returns and the row gets the old settings from the journal.
  - A switch that already failed ends with the reason in its journal. The move reports that reason, or continues when its target uses the old program.
  - The journal keeps the settings that the start of the old session uses. While that session runs, a later move checks it against these settings, also when the row changed again.
  - When the old session is proved stopped, a later move starts it with the present settings of the model row, if the row names the old program. The journal then keeps these settings.
  - A switch with no journal and no work file (`.work.json`) did not change the worker. The move clears it. When only the journal is missing, the move refuses.
- A switch that reserved a pane cannot continue until its account has quota.

A group move also selects a worker whose old session ended, because its row names no program until the switch ends.
For a worker that is not paused or exited, the move refuses when another process runs the switch, the switch journal is damaged, only the journal is missing, or a step fails.
Without a saved request, it also refuses when the switch needs its work file and that file is missing or damaged. A work file without `run` is damaged.
It also refuses the switch of a test worker when no saved request has the operation ID of its claim, because a group move of test workers releases the worker lock between two steps.
A group move of test workers with two or more directors gives such IDs. A repeat of its `set-model` request finishes the switch.
The refusal names the reason. It also names the command that finishes the switch, except in the cases below. Without a saved request, that command is `agents move <staff ID> <account>`. Its account is the pin of the worker, or the role account for the program of the model row.
The move of a paused or exited worker does not fail for these reasons. [Move of a paused or exited worker](#move-of-a-paused-or-exited-worker) describes it.
A `move` or `resume` command in a refusal names a worker by its staff ID (`staff.command_reference`). Workers of different directors can have the same name.
Without a saved request, the refusal names no command in these cases, and gives the reason that the switch cannot be read:

- The worker is a test worker.
- The journal is damaged, or only the journal is missing.
- The launch settings of the worker cannot be read.
- The switch needs its work file, and that file is damaged or missing.

`agents move <worker> <account>` uses the same worker move for a Codex target, an open switch, or a paused or exited worker (`accounts._move_pane_worker`).
It waits for the run lock. Then it reads the staff row and checks the program again.
For a Codex worker, the account must be the workers role. The command refuses a Claude worker with a Codex target and no open switch, and names `agents set-model`.
A group move of workers and a move of one worker each write one progress record of the group `workers` (`accounts._WorkerMoveProgress`).
The record of one worker has the scope `member` (`moves.MoveScope`). A record without a scope is a group move.
The Moves window shows each of its workers, as it shows the members of other group moves.
A worker that already runs on the target is in the record as already on the target.
A worker with nothing to move is not in the record. A move with nothing to move leaves no record.
A Codex session of the group keeps the record of its own session move.
A refusal carries its `MoveFailureKind`. The kinds `program change open` and `no usage` occur only for workers. Only old records have the kind `worker paused`. `accounts_page.move_failure_text` gives the words of each kind.
A worker whose new session did not start shows the account that it still runs on.
It shows **Did not start** only with proof that no session runs. Without that proof it shows **Not moved**.
A Codex worker that did not move shows as moved later only with two facts: its staff row names the target, and its newest pane record is a Codex process that started after the refusal (`moves._codex_starts`).
The move record keeps this result, because the pane record goes away when the pane closes.
Retry of a worker starts `accounts.py console-move-worker`, which runs the move of one worker. Its record names the first move in `retry_of`.
For a Claude worker that is not paused or exited, with a Claude target and no open switch, Retry and `agents move` use the session move.
The session move, also a detached one, checks the pause and the exit after it locks the row. If the worker paused or exited before that, the session move continues with the worker move.
The group record stays confirmed and saves each member that did not move, with its reason, in `unmoved`. `accounts.py --detail` prints them as `not moved: <name> (<reason>)`.
After a refusal, the group record of the Claude workers fails if a worker did not move.
Both direct preview and execution refuse a Codex target that differs from the workers role.
The refusal says `workers role is <role>; run accounts.py swap workers <codexN> to select it`.
The swap preview shares the worker preview helper and can show a new target without changing the role.
A move of all Claude workers takes the run lock and saves the Claude route for existing and new workers.
The role map host then clears the Claude pins of workers on both machines in one write.
If the staff record is incomplete, the host clears only the workers that the record identifies.
This includes Codex workers and paused or exited workers.
It keeps Codex pins and skips test workers, document workers and members with a staged paused profile move.
The runner keeps the lock while it selects workers and starts the moves.
The Accounts page holds the same lock for both writes and takes it again for restarts.
Workers with tasks save their accounts again during the move.
Only Codex moves read or complete pending group requests and their marker.
A short schedule lock protects startup, the pending marker, the final role check, and group completion.
Both locks use `file_lock.exclusive`.
The marker is `~/.local/state/accounts/workers_move.json`.
Startup writes the role and marker while it holds the schedule lock.
A new handoff during unit exit retains this marker for the next notes pass.
A failed start leaves the request pending; the existing blocked-entry notice reports the cause once.
Requests use each session's observed process account, including members outside their selected group account.
Blocked notices check the queue head and target again before delivery.
Quota recipients use one session address for both names and IDs.
Workers keep their threads when their Claude owner moves.
An assignment compares the process account home with the selected account home for Claude and Codex.
It uses one process environment read for this check and the run check.
An unreadable environment permits reuse only for a worker whose pass is active in the current run.
A different account follows the existing close checks, stop, and resume in the same pane.
The runner and preview omit sessions of the other program.
The preview shares the move decision and lists idle panes that would close, workers that would resume, paused or exited workers that would stay stopped, and refusals with each reason.
One line counts workers with no session to move now.
For a Claude move, it also names the account for their next task.
These include closed workers without an active dispatch that are not paused or exited, workers without a current session, and workers already on the target.

A group move validates the destination before it changes the selection for future launches.
`check_move_target` reads sign-in metadata from the local credential file or the macOS keychain.
If the target has no usable sign-in, the check blocks the move before any stop.
The refusal names the destination label and gives the sign-in command.
The watcher checks sign-in when it finds a destination for a due queue entry.
It checks again with the current time before it writes the new selection and removes the entry.
If no destination is ready, the watcher keeps the entry queued and sends alert 82 when the reason changes. A newer reading time or quota reset time of a destination is the same reason.
Alert 82 is one urgent message to the holder of the `move-faults` duty. With no holder, the console owner gets it.
It names the group, the account to leave, the next account, the sessions on the account and the cause.
It names the sessions only if the pass has read them.
A refused group with no destination sends the same alert.
The account to leave, the group selection and the refused windows identify that fault. A changed use number does not send it again.
With a test role set, only test staff can get alert 82.
The `quota-notices` holder and the showrunners get the account notice. The receiver of alert 82 gets no second message for the event.
A failed send tries again at the next check.
Staff rows define the group.
The live registry supplies each member's account.
A local row lock keeps an eligible member in the batch even without a local process or worktree.
The group passes stable staff references to the mover.
The mover resolves each staff reference to its native session before it saves the request.
The detached batch uses that native session and reads the current group selection under the session locks.
Moves and unit attachment take the native session lock before the staff row lock.
A failed live account read refuses that member before recording a source account or stopping its process.
The batch checks the PID and process start time from the live account read against the native stop proof.
A different process gets no request or signal under the old source account.
Each native session has one latest-request file, even when it gains or loses a staff row.
The file holds the request ID and the account or group.
The move checks each selected member under the native lock.
This check includes group members that appear to be on the target.
A member on the target clears its pending file.
The refusal watcher checks for a live local batch of the group while it holds the selection claim.
This check also covers a weekly refusal that triggers the next rule.
The watcher logs the running batch and leaves the group to that batch.
It records the existing selection for refusals on the source account.
A later pass completes remaining sessions on that account selection without repeating the refusal.
The completion pass checks for a live local batch with the same group and selection.
The process ID and start time identify the owner.
The completion pass logs the live owner once and leaves the members to that batch.
A later pass can complete remaining members after the owner exits, even without an end mark.
A manual move keeps priority over an automatic move.
The row deadline does not limit the total time of the batch.
An automatic move starts free rows first.
At `move.stuck_seconds` from `config/accounts.conf`, the mover checks the holder of each busy row.
The mover sends SIGTERM to a confirmed holder.
It sends SIGKILL if the same job still holds the row after the grace period.
Only automatic moves check the holder’s group progress before each signal.
The check matches the process ID and start time.
The automatic mover skips the signal if the group mover wrote progress within `move.stuck_seconds`.
It also skips the signal while a stopped member has no saved resume message.
Other jobs can still lose the row while they make progress.
After the holder exits, the new mover records each unfinished session as failed, including sessions outside the new batch.
It keeps the stop status and sends each pending resume message through the local relay once.
It records the relay result and keeps the command if the relay cannot confirm delivery.
A row that another move marks as moving can return **not moved** at once.
A user command waits for the row, and at its limit it prints a fresh `batch --target` command for an explicit target.
For a group request, it prints `batch --group` so the batch reads the current group target under the session lock.
`retry` can run only a saved request.
The detached child checks its request ID before it reports a member outcome.
If the launcher fails before startup, the parent records the failure for each unfinished member and ends the batch.
This includes a refusal from `systemd-run`.
If the launcher cannot confirm whether the child started, the parent leaves the record for the child.
The mover checks the request ID under the locks before stopping the member.
It removes its file after success and leaves it after failure.
A failed journal append restores the prior journal contents under the journal lock.
`stop_resume.py result` and `retry` check each member under the session locks.
They remove completed requests, including moves completed by `shutdown resume --to`.
They remove a missing session's request only after a fresh read proves absence.
If the registry cannot prove liveness because the process start is unreadable, both commands keep the request and report the cause.
Both commands name each file with a decode error and continue with valid files.
Legacy reports supply display data only.
Both commands show a fresh batch command for an off-target legacy member.
The command uses `--group` when the legacy report names a group.
`retry` starts a new move for each saved request that still needs a move.
It uses the current selection for a saved group.
A workers swap also selects active local Codex showrunners, unit directors and producers without a pause request.
The selector uses the recorded family and host.
For a legacy showrunner or unit, it uses the account home, then the launch settings. For a legacy producer, it uses the producer profile.
It also checks the local document and worktree locations of legacy rows.
Their move requests record group scope and retain the selected account for retry.
A producers group move selects only eligible Claude producers.
`eligible_producers` requires active, local, unpaused staff rows with valid settings for the requested family.
`producer_settings()` returns the `LaunchSettings` of all producers, or `InvalidProducerSettings`.
One `settings_report_scope` limits the invalid-settings warning to one per operation.
A repeated move selects a stopped producer even when its home already names the target.
Only proof that the producer runs on the target permits a skip.
Unreadable live account evidence prevents the stop, start, and home change.
The [producer launch contract](shutdown-and-restart.md#producer-launch-and-admission) defines the shared move and publication checks.
An empty group can still select its account.
The preview and move report an incomplete member list when the Claude registry is unreadable.
The move saves the group selection and limits session moves to members with live evidence.
Group discovery uses the staff and session records and skips board activity.
Source preparation reads the Herdr pane list once per preparation pass.
Each preparation pass reads the launch files once and indexes them by staff and session ID.
The pass shares a registry scan and checks the PID and start time for each source.
An incomplete scan still uses the targeted registry read.
Backend detection and the full pane scan share the pane list and socket replies.
A socket request has 0.5 seconds before the command-line fallback.
They reuse each Claude registry proof while the PID and start time match.
Pane matching refuses multiple proved panes for a single member.
The stop checks the current process, its start time, and its source again.
Each member has an independent result.
The group command prints moved, pending, and failed members by staff name.
A retry of the selected destination reuses the group transition ID.
The refusal watcher skips members whose staff rows are busy.
The watcher resolves refusing owners from the staff authority and live registry records.
The watcher reads the staff authority only if a refusing session has an account and stops if that read fails.
The owner lookup checks the PID and start time and skips the account inventory.
If a job takes a row lock after discovery, the automatic batch moves the free rows first.
It retries each busy row in the same batch when the job releases the lock.
The watcher uses one read of the move journal for all members.
The watcher keeps a member on a different account when its latest individual move was by hand and newer than the group selection.
It also keeps a member on the account of its current pin. If it cannot read the pin, the next pass reads it again.
Each new move request records a `scope` of `group` or `session`.
Worker group requests and requests for their worker panes use `group`.
The watcher treats legacy requests without `scope` as individual moves.
A group request keeps the member eligible for completion.
A selection without a time is older than any individual move by hand.
A later group selection lets the watcher complete the move for that member.
A pending refusal stays eligible until its move completes or a detached batch accepts it.
The refusal pass of the natedev notes timer completes the group members in the natedev session registry.
No Mac job completes an account move.
The move batch reads the group's current target again under the session row lock, so a later selection wins.
An in-progress result from another move keeps the refusal pending.
The watcher saves the decision ID before it requests the move.
A retry uses that decision ID when only some members still need to move.
A single-session move uses the explicit account.
If the group uses a different account, the command reports the return to that account at the next resume.
The move path creates no ready mark, conductor, follow command, or cancellation step.

`TranscriptRefusal`, `ProofRefusal`, and `NoSessionRefusal` distinguish provider evidence from a test assumption and absence.
Proof evidence stays with its selected session.
The watcher counts a transcript refusal only if its timestamp is at or after the known start of the current launch.
If the start time is unknown, the watcher skips the refusal for that pass.
The watcher saves the first refusal observation and suppresses repeated actions for that entry.
Known short five-hour resets can wait instead of moving.
The default wait boundary is strictly less than 20 minutes.
An unknown reset or the exact boundary does not qualify for that wait.
Failed continuation delivery retains the retry state.

A Claude refusal entry gives its limit type and reset in `apiErrorParams.rate_limit_info` or in `quotaLimits`.
`refusal_watch.claude_entry_refusal(entry, session_family, families)` reads one entry.
The caller supplies the family of the session's prior model and `families`, the key set of `[claude.families]`.
The prior model is the newest real assistant entry, even when its model is not a known family.
`five_hour` gives an all-model five-hour refusal.
A family name is a key of `[claude.families]` in `config/models.conf`; any other name is not a family.
`weekly_scoped`, `seven_day_fable`, or the text “Fable limit” gives a `weekly_fable` refusal for Fable.
“Fable limit” takes precedence over the generic `seven_day` and `weekly` types.
Those generic types otherwise give an all-model weekly refusal.
Other `seven_day_<family>` types give a weekly refusal for that model family.
Another `seven_day_` type gives an all-model weekly refusal.
`seven_day_overage_included` gives a weekly refusal for the family of the refused work.
The text "reached your <Name> limit" names that family.
Without a family in the text, the newest real assistant entry before the refusal names it: `message.model`, then `requestedModel`.
Without either, the refusal applies to all models.
The watcher uses an ungrouped session's own family for placement.
A member refusal can move its group when it blocks all models or the group's configured launch family.
An unknown launch family accepts every refusal as a reason to move.
If a refusal blocks only a different family, the member stays on the group account.
The watcher sends the staff parent one notice per refusal entry and records delivery in its state.
The notice names the refused family, the reset, the group's launch family, and the account.
The group selection and `roles.jsonl` keep the refusal's window.
A Fable weekly refusal records `weekly_fable`.
Readers still accept older `weekly` records.

`refusals.json` keeps one all-model record and one record for each model family for each account.
A family record has the key `tool:login:family` and a `family` field.
A newer refusal replaces only the record with the same key.
A refusal of a known window or of a model family resolves at its reset.
A family refusal without a known reset resolves 7 days after the refusal.
A refusal also resolves earlier when a fresh reading taken after it shows more than `threshold_percent` in `config/showrunners.conf` left.
The reset date of the reading has no effect.
The reading must show this for the refused window, or for each window of the account when the refused window is not known.
A Fable refusal uses the Fable reading of the account.
Without a Fable reading, and for each other family, only the time resolves the refusal.

Queued moves use group-local positions and stable internal identities.
Only the head of each group can run.
An unavailable target remains queued and blocks later entries.
The watcher checks for current weekly or 5-hour zero again before it records the destination.
An automatic target for a group that launches Fable also needs room in the saved Fable window.
If a required weekly reset has passed, the watcher claims a usage read for the checked target account.
Fable groups check both the all-model weekly reset and the Fable weekly reset.
The reader checks the sign-in before it claims usage.
It ignores optional fields that do not describe usage windows.
Each non-null reset in a usage window must parse as a timestamp with an offset.
A failed read keeps the last valid usage and resets.
Later groups can use the same claimed reading while it is valid at their decision time.
If that reading becomes stale or its required reset passes, the target waits for the next pass.
A held or failed read makes that target unavailable.
A dry run treats the expired reading as unavailable and makes no live read.
A changed head loses its old hold and notice state.
`FixedHold` carries a duration; `HalfPointHold` requests a pace-based duration.
`ResolvedHold` keeps the duration and its source.
The half-point hold uses the selected account's rate from the Accounts page.
The rate includes usage from all groups on that account.
It can use partial readings after a role moves to the account.
It can also use the last known rate from a moved role's prior account.
The default estimate is 40 minutes when no usable pace exists.
The duration stays with the started hold rather than changing on each pass.

The watcher removes a Claude group's head when its target matches the current group selection.
The rule applies before the head is due and uses the group selection as the completion condition.
The watcher takes the group lock inside the queue lock for the selection check and queue write.
It uses the same lock order for a match on a fallback account.
The hold check uses the account and transition ID from the same locked snapshot.
A new hold starts at the clock time of that snapshot.
Pending members keep their move results and retry command.
The watcher reports each removal after the queue write succeeds and before it saves the hold state.
This rule also applies during replay.
A failed removal report does not stop the move or the state save.
It evaluates the next head on a later pass.
An automatic move removes its own entry by ID after it saves the selection, including when it selects a fallback.
Replay checks retain a blocked entry when history is unreadable.
An incomplete final journal row is distinct from corruption between complete rows.
Queue edits and execution share locks on natedev.
The Mac forwards edits instead of maintaining a second queue.

On natedev, the first refusal of a live Claude worker can move all Claude workers to another Claude account.
The process must use the current named Claude account of the workers.
The refusal must follow the process start and the last known move to that account.
The watcher skips test workers, paused workers and exited workers.
Workers without a named Claude account follow the showrunners.

When the named Claude account determines the first workers entry, the watcher leaves the move to that entry.
The quota pass runs the entry at its weekly percentage.
A Codex entry that uses the Codex account for its trigger stays in the queue during a Claude refusal move.
The same rule applies to a Claude target with a Codex trigger.

The short five-hour wait holds all Claude workers until the continuation succeeds.
The watcher selects the Claude account with room for the worker models and the earliest weekly reset.
It excludes accounts with the refused login from the worker selection.
If no account has room, the watcher sends alert 82 once per route and refusal window.
Clearing move history does not repeat the alert.

The watcher tries the queue lock without waiting.
A busy queue delays only the worker request.
The watcher keeps an existing pending move.
It saves a new request in `pending_claude_workers_move` before it marks the refusal as handled.
The quota pass runs every 120 seconds.
It discards the request without an alert if the named route expires or changes account.
An interrupted move whose route already names the selected account continues.
Otherwise, it moves the Claude workers with cause `refusal` and initiator `automatic`.
The move saves the route and clears individual Claude pins.
It preserves worker programs, default profiles and queue entries.
A refused target, a failed start or a worker that could not move triggers alert 82.
The watcher does not repeat the group move for the same refusal.
A worker that missed the move uses the saved route for its next task.

Without a queued workers move, a Codex refusal can select another Codex account when the workers account cannot work.
Credit policy determines whether an exhausted account can continue.
The quota policy can move workers to another Codex account.
An operator can change the worker family and account now or queue the move.
The move journal records a move now and a queued move to Claude as `by hand`. It records a queued move to Codex as `auto`.
An owned workers refusal checks `codex_can_work` before it selects another Codex account.
Remaining allowance or a positive balance with credits on keeps the current account working.
Login faults and refusals from other homes cannot start no-worker mode.
No-worker mode requires exhaustion on the workers account and no alternate account from `accounts.pick`, except at weekly zero with credits off, where a failed move counts as no room.
Unknown capacity cannot confirm exhaustion.
The flag starts only on the workers-role host, `role_map.ROLE_MAP_HOST`.
The refusal handler sets this flag independently of the first `NoRoomMove` entry.
On the refusal path, a failed move does not start no-worker mode while another account has allowance or permitted credits. On the credits-off zero path, a failed move counts as no room and can start the mode.
The saved flag triggers one broadcast to showrunners and unit directors on both machines.
`config/accounts.conf` supplies `no_worker_mode_on` and `no_worker_mode_off`; `quota-alert` identifies the sender.
The `no_worker_mode_fyi` setting selects the `no-worker-mode-notices` duty. Its holder gets one copy of each notice through `send.py`.
The copy begins `FYI, no action:`. The holder gets the copy for information only.
The ON notice directs directors to write code, run tests, and do reviews without assigning workers.
Codex recovery clears the flag after the workers account can accept work.
The state context saves each flag change and releases the lock before it starts a separate broadcast unit.
When the flag goes on after a refusal, the same step starts `scripts/production/worker_capacity.py stop` as a second transient unit.
That command uses pane proof to stop the Codex workers of local parents.
It stops at most `worker.stop_parallel` workers at one time (`config/shutdown.conf`).
More stops at one time slowed the Herdr reads past each stop deadline, and then no stop was proved.
The stop keeps each staff row and Codex thread, ends each open pass as canceled and closes only the pane.
A closed worker gets a stop only when one of its runs has an open pass.
The stop reads each run of a parent once for all its closed workers, and reads only the dispatch links of those workers.
Its open-pass checks use the same run reads and the staff record of the pass, so a pass reads about 36 MB, not 416 MB.
A pass over 818 closed workers with no open pass took 1 s of CPU; a read per worker took 68 s.
An unreadable run of one parent makes only the closed workers of that parent faults.
While the flag stays on, the quota pass starts `worker_capacity.py stop --repeat` every `no_worker_stop_repeat_minutes` (`config/accounts.conf`).
Both stops use the unit name `codex-worker-stop`, so only one stop runs at a time.
`no_worker_stop_at` in the quota state records the last start; it is removed when the flag goes off.
A repeat stop sends a report to a director or to the fault reader only when the text changed in this flag episode.
A repeat stop whose faults did not change exits 0, so systemd records no failed unit each pass.
`worker-stop-reports.json` beside the quota state holds a digest of each sent report.
A stopped worker whose pass waits only for its DONE line, with no live detached run, loses its pane.
A dead process sends no DONE. The pass and its result records stay.
At weekly zero with credits off, the quota pass first checks if it can move the workers to an account with room.
Only natedev selects Codex accounts for a stop at weekly zero with credits off.
The quota pass holds the workers move run lock through each stop.
It skips the stop if it cannot take the lock without waiting.
The quota pass checks the current time and saved weekly reading under the state lock.
On Linux, the stop compares directory identity in the process root.
It selects Codex processes and their descendants with the matching `CODEX_HOME`.
It reads the parent of a wrapper with an empty command line to find the Codex ancestor.
It continues past an ancestor whose executable it cannot read due to permissions.
If the process omits `CODEX_HOME`, the stop uses that process's `$HOME/.codex`.
It scans the process table once and skips Claude processes and processes from other users.
It verifies each pinned process's account home, lifetime, and Codex tree before it sends any signals.
It sends SIGKILL to each verified process.
It reports each signal and each signal or exit check failure.
It reports unreadable processes (with the first PID) when account evidence matches or a Codex executable has an unreadable home.
One `kill_grace_seconds` deadline bounds the wait for exit after SIGKILL.
Before the first signal for an account, the quota pass checks eligibility again under the state lock.
It saves each leader's lifetime and any session from a writable rollout in `/proc`.
It resolves the account's sessions directory before checking the rollout path.
It records which leaders receive SIGKILL before it waits for exit.
natedev tracks the account until the local stop succeeds.
It retries an incomplete stop even with a stale reading until the weekly reset.
A shared Codex server's rollout does not identify a worker.
Before it sends SIGKILL, it saves the worker session, director, and open pass ID.
After it sends SIGKILL for all accounts, it checks leaders with unreadable sessions in Herdr with the state lock released.
The cleanup cancels only the saved pass ID.
It uses each available worker lock while it reads the worker and pass records.
It keeps requests for workers with busy locks.
The quota pass saves a separate record for each leader whose session it cannot read.
A later pass retries owner lookup even after credits return.
A worker gets exit checks only for its captured session.
New requests require a saved SIGKILL result for the leader. Cleanup keeps the first confirmed capture for each leader lifetime.
Legacy requests use the recorded worker evidence. All requests require confirmed exits for the recorded processes.
The cleanup uses pane proof and checks the account, session, and open pass under the worker lock.
An unread pane keeps the request open only when the worker launched it or it is in a tab of the worker's director.
An unread pane that the worker launched is named in one notice to the saved director at the first attempt.
An unread pane in a tab of the director is not named: the worker is not proved stopped.
An unread pane of another session in another tab is not tied to the worker and does not keep the request open.
An unknown backend or unreadable pass keeps that worker's request open for a later check.
The cleanup sends no signals.
After the worker check, cleanup queues a report for the saved director. It includes canceled passes and paths for continuing detached runs.
A kill-only notice uses a separate delivery key. Quota state retains notices if the report file write fails.
The message service accepts sent and queued notices. The quota pass retries failed reports separately from cleanup.
The cleanup records completion only when the worker cleanup returns zero.
A later quota pass retries a failed cleanup.
It ends a recorded pass as `canceled`, even when the worker's pane is already closed.
The Codex cleanup closes a stopped worker’s pane when the close checks permit. It leaves Claude sessions alone.
Each affected director gets one stop report.
The duty in `faults_to` receives alerts when a worker stop or pass cancellation remains unconfirmed.
A live detached run without the stopped account's `CODEX_HOME` can continue. The report names its result file and its log.
Its result goes to the director: `send.deliver_worker_text` sends the text for a stopped or closed worker to the holder and starts no worker.
No command starts workers when the flag goes off; the next assign of a director starts its worker.

An unresolved refusal does not block the return when credits are on for the selected account and a reading taken after the refusal shows a credit balance.
This rule is local to the return; `accounts.pick` and the next-move target check still treat that account as refused.
The start uses `systemd-run --user --collect --quiet --no-block` with the user manager's environment.
The unit uses the repository working directory and `scripts/lib/py` to run `scripts/production/broadcast.py`.
The quota pass waits only for the unit start, so slow peer delivery cannot consume its 30-second budget.
A failed unit start logs one failure line and has no retry.
The separate unit records later delivery output in its journal.
A refresh that clears the flag reports `notes refreshed; workers-back notice sent`.
The flag survives state reloads and suppresses repeated ON notices during the same episode.
`agent-notes.timer` starts `agent-notes.service` 30 seconds after the preceding service finishes, with one-second timer accuracy.
`scripts/maintenance/agent_notes_job.py` runs its quota part after the notes part.
`config/agent_notes.conf` sets the quota and notes intervals to 120 seconds.
Normal recovery takes about two to three minutes plus reading and broadcast time.
This interval is not a fixed reset-to-notice deadline; stale readings, failed moves, or interrupted jobs can delay OFF.
Pane workers move under their dispatch lock with fresh pane evidence.
A worker whose source account is the target returns `already on <target>` with exit 0; the move closes and starts nothing.
The launch gate reads the model and effort for the worker's role and current family.
The move retains the worker's launch policy, including the Codex service tier.
The destination and rollback use the same launch gate.
A rollback pins the former account before the gate starts the worker.
A new workers role selection ends a Codex rollback pin.
A retry to the current workers account also clears that worker's Codex pin.
An idle worker closes its pane through the shared `worker_panes.can_close` check.
`worker_panes.close` repeats that check under its worker lock before it closes the pane.
Held dispatch locks, live launchers, and unfinished submitted passes keep the pane open.
A live detached run never holds an account move.
The move stops and resumes its worker on the target account, even when the worker is idle.
The preview and resume text name each run, its result record, its log, and the command that reads them.
The detached run continues and delivers its result through the worker's stable staff ID.
A unit director's or showrunner's typed `copies.py run` and `verify.sh` calls detach in the same way (List 1079).
A move keeps those runs and their queue places, and the results reach the resumed session through its staff ID.
The normal delivery route uses the current session or its holder.
The new-assignment check still refuses a worker with a live run.
The preview prints `kept open: <reason>;` before its resume text.
A held worker lock instead prints `not moved: dispatch lock is held` and refuses the move.
Every finished pass needs its dispatch DONE at the end of the last transcript turn before its open pane can close.
This proof permits closure when herdr still reports a working agent.
Without a dispatch pass, the last transcript turn must end with the agent's final reply.
Unavailable transcript evidence keeps the pane open and reports its reason.
A later message removes that proof.
Unknown process identity keeps its pane and reports its reason.
Closing the idle pane writes no move journal row.
A page save or a hand move saves the account of an idle worker even without a pane.
If the worker already runs on the selected account, the save keeps the pane open and the task continues.
The save needs no new claim unless it replaces a move to another account.
In that case, it replaces the claim, saves the account and ends the new claim without a prompt.
A group move saves no account for an idle worker unless the worker has a pause or exit.
A move of all Claude workers clears the saved Claude accounts first. An idle worker then follows the Claude route, even without a pane.
An account that a later move saves for one idle worker takes precedence over the route at its next assignment.
A role restart with an operation ID takes a claim before it closes an idle pane.
Without a pane, the role restart saves no account for an idle worker that can run.
A worker without a saved account follows its group.
A Codex worker uses the selected workers account.
After the save, the move checks the worker again.
If a new task runs on the target account, the move sends no prompt and stops nothing.
The next assignment resumes the conversation only for the same run and phase.
A paused or exited worker stays stopped.
Without a live session, it needs a conversation to resume before the move can save its account.
A group move of a paused or exited worker takes a claim and saves the account even without a task or pane.
A save on the account of a live session keeps the session open and preserves the pause or exit.
Otherwise, a live session or an open task on a paused or exited worker requires a claim.
The move then stops the live session.
A busy worker or a kept worker uses `restart.stop_row` and `worker_panes.start_or_resume` to keep its conversation and pane.
A stopped worker with a held dispatch resumes in the same pane.
An active or refused pass receives resume text through the shared target check.
A worker with a live detached run also receives resume text when its pass has ended.
Single moves, group moves, swaps, refusal moves, and shutdown recovery use the same run context formatter.
The stop deadline adds `stop_grace_seconds` and `kill_grace_seconds` from `config/shutdown.conf` to `move.stop_margin_seconds` from `config/accounts.conf`.
The [quota guide](../quota_alerts.md) owns phone episodes, forecasts, routing notices, and delivery retries.

Login renewal uses named success and failure results.
`renew_login` reads usage after each probe that ran, unless the probe reports an expired login or `claude` is missing.
After an error status, the read outcomes `OK`, `HELD` and `RATE_LIMITED_429` make the renewal a success.
`claude_live` gives these outcomes only after it checks that the token is present and not expired.
Status treats a stored token failure as a held read while a successful renewal is newer than the stored read attempt.
On natedev, the quota pass calls `agent_notes.renew_logins` before it checks Claude reminders.
It reads the clock again to include usage that the probe saves during the pass.
The refusal watcher renews logins before it takes the watch lock.
It reads the clock again before it checks due moves.
No Mac job renews a login.
Both callers use `login_renewals.probe.lock` in the accounts state directory.
The lock permits one probe at a time on each machine.
Each caller reads usage and attempts after it takes the lock.
The hourly limit permits one attempt per account.
A failed or skipped renewal leaves the stale reading in place for the reminder check.

### Worker move results

The preview and the move use the same selection.
For Codex showrunners, unit directors and producers, `stop_resume.move_sessions` resumes the current thread on the target account.
Only workers use the worker pane commands.

`accounts.py move workers <target>` stops same-family workers and leaves their restart pending.
`assign.sh` cannot yet carry both the fixed staff ID and the destination account for this operation.
The result names the target account: `stopped, resume pending on <account>: <reason>`.

The preview uses the same family decision before it takes a row lock or stops a source.
A same-family worker prints `<name> (<id>): would stop; restart on <target> stays pending`.
A cross-family worker prints `<name> (<id>): not moved: cannot restart on <target> through assign.sh`.
Unavailable family evidence also refuses the restart.
The real refusal leaves the source running.

Source release preserves each stop reason and gives the next action.
The [family handoff](long-lived-workers.md#family-handoff-and-retry) defines its named results and native source evidence.
A session move's opening message selects only its [own worker children](shutdown-and-restart.md#worker-resume-results).

Each move batch shares one reader. A background task reads recorder files and plain transcripts while the units run.
It skips units that already stopped. No unit waits for the task.
After exit, the unit checks the device, inode, modification time in nanoseconds and size of each file.
It reads changed files again. It reuses a transcript receipt only for the same path and pass.
It checks legacy launchers, compressed transcripts and recorded events after exit.
Only work after exit counts toward `worker_recovery`. The batch discards the reader when it ends.

### Move of a paused or exited worker

An account move does not start a paused or exited worker. This applies to a group move, `agents move`, a Retry, an automatic move and a `set-model` save that moves the account.
This rule does not apply to a document worker.
The pause or the exit, the open task and the saved session stay as they are.
The move reads the pause and the exit from the staff owner each time it gets the worker lock, and again after it stops a session (`pane_moves._with_current_hold`).

- It saves the target as the account of the worker, as for a worker that it starts. Then it closes its claim and sends no prompt.
- If the session still runs on another account, the move stops the session and does not start it again. The conversation stays saved.
- If the session already runs on the target, the session stays open. A page save or a hand move stores the account.
- It closes the claim of an earlier move that did not finish.
- If the new session of a move does not start and the worker paused or exited in that time, the old session does not start. The move fails with the reason of the start.
- If the move cannot read the pause and the exit after it stopped a session, the old session starts again. If the second read also fails, the worker stays stopped, and the move fails with the first reason.

The move prints `<staff ID>: not started: ` and the `agents resume` command, and its exit code is 0 (`stop_results.WorkerKeptStopped`).
A session move, also a detached one, stops nothing for such a worker. It releases the row, and then runs the worker move (`accounts.move_held_worker`). The result of the worker move is its result.
The worker move then writes no progress record. The row of the worker in the record of the session move shows its progress and its failure.
If the worker resumed before the worker move and has no work, the move starts nothing and exits 0. The line then gives only the reason, for example `not started: nothing to move`.
After a move that started nothing, the progress record does not show the worker. A record without members is removed.
A retry with its own record keeps the row and saves the worker as already on the target. If the retry did not start the worker, it is also saved as kept stopped (`MemberAlreadyOnTarget.kept_stopped`) in these cases:

- The worker is paused or exited, and the move saved its account.
- The worker has no work, and the move closed its idle pane.
- The worker has no work, and the move found nothing to move.
- The worker has no work, and the move found its stopped pane on the target.

If the retry finds the session of a worker without an open switch on the target, the worker is not saved as kept stopped.
A paused or exited worker with an open switch and a saved account is kept stopped, also if its session still runs.
A Retry from the Moves window always has its own record. This result replaces the failed row of the first move. A retry that continues the first record removes the row.
Such a move can follow a failed move of the same worker. `moves.settle_failed_rows` then saves the older failed row as moved and kept stopped, with the account of the later move. It does this only when the move saved that account.
The row keeps its time. No other row changes, and the record stays until nate clears it.
For a move that has retries, only the newest attempt changes, because the Moves window shows only that attempt.
A batch that still runs keeps the changed row when it writes its record again (`moves.write_move_progress`).
If another task held the row of a paused or exited worker, or the move ended before it reached that row, the worker can already have the target account. The page then shows the worker as moved and kept stopped (`moves._settle_held_rows`). A Codex worker also needs a start after the refusal.
For a Claude worker, each read of the page checks the pause and the exit again, until the page finds its session on the target. For a Codex worker, the record keeps the first result after its later start.
If the move of a paused or exited worker did not save its target, a retry with its own record shows the worker as not moved (`stop_results.NoAccountSaved`). The page gives no reason. The causes are:

- An open switch that does not use the target.
- A finished switch to the other program.
- No conversation to resume.

If only the last step of the worker move is unconfirmed, the progress record shows the worker as moved and kept stopped. The line gives the reason, and the exit code is 1.
The dry run says that the worker would stay stopped. For an open switch, it says that the worker would not start and that its switch stays open. A `set-model` save reports the worker as `scheduled`.
`agents resume <staff ID>` ends the pause or the exit and starts the saved session on the saved account with the same task.
For Claude, this account is the pin of the worker. For Codex, it is the workers role. All accounts of a program share the conversations.

An open switch of such a worker stays open and starts nothing:

- A new session that did not start yet gets the target of the move, when both use the same program. The next resume starts it there.
- In each other case, the resume finishes the switch on the account of the switch. The printed line names that account.
- A finished switch is closed. Then the move continues as above.
- If another process runs the switch or the switch cannot be read, the switch does not change. The printed line gives the reason.

A group move does not name a closed worker that has no task.

### Move test world

`MoveWorld` in `scripts/accounts/move_test_support.py` runs whole account moves on made-up accounts and sessions.
`world_home` makes its temporary home, configuration and login. `RefusalWatchTests.setUp` uses the same builder.

These parts are real: the refusal watch, the session registry reader, `accounts.move_group`, `stop_resume.move_sessions`, `_run_moves`, `_move_now`, `_stop`, the move journal and admission, the move batch record and the Moves list.

These parts are fake:

- A made-up pid table stands in for processes, registry liveness (`os.kill` signal 0) and messaging sockets.
- A made-up Herdr has no workspaces, tabs or panes. Any Herdr call other than a list fails the test.
- `stop_resume._unit_restart_refusals` grants the unit restart proof, because the world has no panes.
- `pane_reader.native_process` and `herdr.check_native_target` prove the conversation of a made-up pid.
- `stop_resume._signal_process` ends the made-up process. A member with `stops=False` refuses the signal, so its stop fails.
- `stop_resume._resume_move` starts each stopped member: a new pid on the target and a new registry record without `updatedAt`. A member with `starts=False` raises an error.
- `WorldTime` is the one clock for the watch, the move and the readings.
- `subprocess.run`, `subprocess.Popen`, a real signal, ssh and the network fail the test.

The fake start replaces `_resume_move`, so the stay check after a start is not part of the world.

To write a move test:

1. Open `with MoveWorld() as world:`.
2. Make the accounts with `world.account`, the groups with `world.groups` and the sessions with `world.session`.
3. Act with `world.limit`, `world.advance`, `world.move_group`, `world.settle` and `world.watch`.
4. Read the result from `world.move_record()`: the batch progress and its end mark.
5. Use `world.moves_list()` only for page facts, such as the Stop move button.

`scripts/accounts/test_move_world.py` holds the Dec 16 cases.

## Recovery and alert ownership

The unit watchdog reads current names, parents, sessions, and folders from staff.
It checks whether the unit still runs.
If the native claim and the pending request have the same ID, the watchdog uses the account in the claim.
The watchdog can also restore a shared request unless a newer local request exists.
If the watchdog cannot continue the move, a fresh claim keeps recovery pending.
After the lease expires, the watchdog uses normal recovery or quota recovery.
It keeps the claim for the next move or profile switch retry.
Without a recovery request, the watchdog uses the configured account.
A unit start that fails during a move starts its recovery at once, with no grace pass.
It saves pending jobs before it starts detached recovery services.
Each child resolves the current staff session before resume.
The watchdog skips a member while an account move holds its row lock.
A move stops no live unit when the current pane evidence cannot prove its later absence. The unit keeps running and the move reports the reason.
A unit that stays down after a failed move start sends one alert.
A queued recovery holds the same row lock through its liveness check and resume.
Historical jobs remain keyed by session id.
Account notes count sessions from the local roster only. Historical rows stay in the notes.
A failed roster read reports one anomaly and sets the derived count to zero.
Recovery keeps its grace period, dispatch limit, and result until a fresh observation confirms the session state.
The watchdog sends one alert for a failed restart, through `stop_resume.send_restart_failure`.
After an account move, the alert goes to the `move-faults` duty holder and names the target of the move. Without a known move, it is a phone push.
The watchdog sends no showrunner notice and no message to a live session.

Retained record-driven restart paths share a durable alert ledger.
The [shutdown design](shutdown-and-restart.md#outage-alert-ledger) describes claims, delivery, leases, machine ownership, and observation-scoped clearing.
The ledger survives shutdown-record archival.
Claim ownership prevents concurrent sends and stale updates.
A second outage or five-hour delivery caller prints `already claimed by <id>` and does not repeat delivery.
Its delivered state means a successful push, not an unfinished send claim.

Config publication uses a blocking `fcntl.flock` with no time limit or retry settings.
The kernel releases the lock when its holder exits.
The usage schedule has a separate lock.
A second usage caller prints `already claimed by <id>` and exits with code 0.

## Status, counts, and notes

`StatusReading` separates stored facts from their display.
`StatusDocument` carries account rows, the board, problems, and session input paths.
The `board` comes from `accounts.status_board()`.
The console uses its cells to build the Accounts and Roles tables.
`accounts.models_board()` groups the same role counts by full model ID and effort.
Herdr upkeep saves the account and session observations for the Accounts page.
The page reads current quota, role assignments, move progress, and settings with the saved observations.
If the local observation is missing or unreadable, the page shows that it is unavailable.
The render does not inspect credentials, account identity files, process environments, or transcripts.
The live footer supplies the model and effort when it shows both values.
`SessionModelReader` finds the pane of a session in the pane list of the shared herdr session.
If the pane list has no session ID for a worker, the reader uses the pane that the staff scan matches to that worker.
For a resumed Codex session without a reported ID, the reader checks the pane from the process environment.
The foreground session ID, process ID and process start must match before the reader uses that pane.
`Herdr.footer()` reads the lines below the composer on that screen.
`scripts/lib/session_footer.py` parses the footer.
`set_model` and `clone_session` use the same parser.
If a Codex footer shows no model, `codex_pane_models` uses the pair from the rollout of the live process (List 6051).
The conversation, process ID, process start and Codex home must match before and after the read.
Account moves, model changes, clones and family switches use this function.
A Claude footer shows the model name and the effort. The full model ID is `claude-` and the model key.
A Codex footer shows the model ID or its display name. The Codex models cache of the account gives the model ID.
Herdr upkeep saves confirmed model and effort pairs in `worker_models.json` under the Accounts state folder.
Upkeep reads complete transcript records from the end of the file.
For Claude, upkeep uses the model and effort from the latest complete assistant turn from the current launch.
For Codex, a later record with a missing value keeps the last confirmed pair if its other values agree.
When the footer is unavailable, upkeep uses a transcript pair for the same account, conversation, and process start.
For Claude, the account folder, session ID, process ID and process start must match the saved pair.
If a Codex footer shows multiple models, the reader reports `unknown`.
Codex producers, showrunners and units use a verified rollout for the same process when the footer shows no model.
This rule also applies to test directors.
Workers and Codex directors use the launch arguments if upkeep has no matching pair.
The Models table counts the pair in the same row regardless of its source (List 2408).
The reader verifies the conversation before it uses either source.
The Accounts page uses the model, effort, and session counts from the last successful upkeep pass.
A sign-in, session, model, or effort change appears after upkeep saves the change.
Herdr upkeep runs every 120 seconds by default.
CLI status reads can still inspect the live sessions and footers.
The Accounts page reads the saved observations at each refresh.
`page_refresh_seconds` in `config/review_links.conf` sets the refresh to 15 seconds.
A session gives `unknown` when the available evidence lacks a full model ID or a known effort.
A session with a saved exit in its staff row and no process gives `exited`.
A session with no process and no saved exit gives `unknown`. A paused session with no process also gives `unknown`.
The Models table uses local role counts, model counts, and session names.
The Models table counts these exits in the `exited` row. The row shows only when it has a count.
It puts the remainder of each role count in the `unknown` row. These two rows stay after the models in a sort by model or effort.
Hover over a positive count or focus it to see the session names in order.
The tooltip uses the staff name or the Claude registry name.
If neither name is available, the tooltip uses the first eight characters of the session ID.
`config/statusline.conf` holds each account color under `account.<label>`.
`ROLE_COLOR_KEYS` maps each role group to its color key:

1. Units use `role.unit-director`.
2. Showrunners use `role.showrunner`.
3. Workers use `role.worker`.
4. Producers use `role.producer`.

The producers role has a separate row under each account it uses.
Producer rows follow the other role rows for that account.
`account_details_in_row_order` accepts the complete rows in display order.
It shows account details only on the first row of each consecutive account run.
The account details include the dot, label, swatch, allowance, reset, credits, and credits setting.
A separated row shows the account details again.
A lone producer row shows all account details.
The helper preserves the complete input rows for later sorts.
The Accounts page shows a Lucide warning triangle or urgent octagon beside the weekly percentage.
`accounts_quota_warning_percent` and `accounts_quota_urgent_percent` in `config/review_links.conf` start at 10 and 5.
The warning value must be greater than the urgent value.
The **left** and **Fable left** columns use the same two settings for their colors.
The urgent boundary counts as yellow in these columns.
The status board and the **empty at** forecast use the same bands for the stored weekly percentage.
They show the blend range in yellow.
The Accounts entry shows the most urgent active icon during the console count refresh.
The row, the sidebar and Clear use stored weekly readings for accounts that are currently signed in.
Select a row icon to read the alert and clear it for that account.
Clear keeps the percentage color and stores the cleared level and reset time on the server.
A cleared warning can return as urgent. A cleared urgent alert hides both levels.
The page, sidebar, and Clear use the same rule to identify a weekly window.
Two reset times name the same window when they differ by less than `accounts_quota_same_window_seconds`.
The setting starts at 3600 seconds in `config/review_links.conf`.
The clear record survives a page refresh and a server restart.
After the weekly reset, a low reading in the new window can show an alert again.
If a reading has no reset time, Clear keeps the last reset time in the account's clear record.
The server keeps the clear records in `console/.accounts-quota-cleared.json` under the review root.
If the file is malformed, the table shows the problem, the sidebar hides the icon and Clear refuses to write.
The Accounts table shows the account, quota, usage rate, run-out time, role, next move, weekly reset, available resets, and credit settings.
The **resets** column shows the saved normal reset count for Claude and the available reset credits for Codex.
The **Fable resets** column shows the saved Fable reset count for Claude and a dash for Codex.
Both columns align the counts to the right and sort them as numbers.
A dash indicates an unavailable count. A zero indicates a known count of zero.
The Claude usage request includes `cedar_ember=1`.
The reader sums `resets_left` for grants of type `weekly` to get the normal count.
It sums `resets_left` for grants of type `full` to get the Fable count.
A grant without a recognized type makes both counts unavailable.
An empty grant list gives two zero counts.
An invalid count for a recognized type makes only that count unavailable.
The usage report carries both counts. The store omits each unavailable count.
Older readings contain only the Fable count.
The Enabled column has a switch for each numbered Claude or Codex account.
The Claude switch changes `claude_credit_accounts` in `config/accounts.conf`.
With credits off, natedev uses only its own fresh weekly reading to decide when to move or stop Claude.
At zero, natedev checks prepared group moves before it stops Claude.
The quota pass claims only the groups whose selection, or the source of a prepared move, is an empty account.
It holds those claims during the local stop on natedev.
Linux uses the same pinned process stop as Codex and matches Claude by `CLAUDE_CONFIG_DIR` or its default directory.
The scan excludes processes that no longer exist or belong to another user.
For an unreadable process, the scan uses the executable link to identify Claude or another program.
If the link is unreadable or identifies Node, the scan checks the command line.
The fallback identifies `node` or `nodejs` as Claude when the script's file name is `claude`.
If the required command line is also unreadable, the identity is unknown.
The scan excludes processes that it identifies as another program.
For Claude or an unknown identity, the scan reports the process as unverified if its home matches or the home check fails.
An unreadable or invalid environment also causes the scan to count the process as unverified.
A readable environment with no home excludes the process.
The bare launcher and stop use the settings file for the same configuration layout.
An explicit `CLAUDE_CONFIG_DIR` equal to `~/.claude` uses `~/.claude/.claude.json`.
The implicit home uses `~/.claude.json`.
Both check for the presence of override variables before they enforce the weekly limit.
The stop saves process lifetimes before it sends signals and checks that each signaled process exits.
The setting `all` keeps the existing behavior.
The default `all` enables every Claude account.
When you disable one account under `all`, the save lists the remaining local Claude labels.
Use `none` for an empty list.
The Credits column shows Claude's reported credit use and USD amounts.
If a successful response omits credit data, the column shows an unknown state with the new read time.
A failed request keeps the previous credit reading until it expires.
It shows `off` if Claude reports that credit use is off.
It shows `on · cannot pay` if credit use is on and Claude reports that credits cannot pay.
When Claude reports spend, the column shows `on · $<spent> spent`.
When Claude reports a balance, the column adds `$<balance> left` after `on`.
When Claude reports a limit, the column adds `of $<limit>` after the spend.
When Claude supplies neither a balance nor spend, the column shows `on` for enabled credit use.
It shows a dash if credit use is unknown or no credit reading is available.
The cell title gives the weekly usage check time in the user's time zone.
The Credits column sorts by balance when available, then uses spend for accounts without a balance.
Select the switch or press Space or Enter when it has focus to change credit use.
The switch shows the requested state while the save runs.
If a save fails, the switch shows the live state when the server can read it.
The page status shows the reason for the failure.
Each role on an account has a row with its color swatch.
When rows for one account are next to each other, the first row shows the account details.
When sorting separates those rows, the account details appear at the start of each group.
An account without a role has an empty role cell.
The page uses the remaining quota from the displayed weekly reading.
The readings writer saves `readings.page-history-v1` for the Accounts page.
The snapshot keeps the forecast windows and the readings needed at their boundaries.
The page checks the log metadata and uses only the snapshot when it matches and covers the requested window.
If the snapshot is missing, stale, or unreadable, the page uses its current readings without saved history.
The next readings write rebuilds the snapshot.
The key `rate.lookback_minutes` in `config/accounts.conf` sets the lookback to 60 minutes by default.
The page measures from the start of the lookback or the latest role move in the lookback.
The role history sets the move time even if the role has no members or all restarts fail.
A separate member move does not change the role move time.
When a role moves, the page excludes restart costs from the destination account’s rate.
The delay starts when the last moved session restarts.
The key `rate.restart_usage_report_delay_minutes` in `config/accounts.conf` sets the delay to 5 minutes by default.
The page uses the first weekly reading at or after the end of the delay as the baseline.
The rate includes valid spans before and after a weekly reset.
When the role map knows the source label, it writes `source_account` in `roles.jsonl`.
The move reason supplies the source label when it names a numbered account.
Otherwise, the role map uses the previous selection, including a resolved legacy Claude selection.
The group selection also stores the source label for history recovery.
Recovery uses the original selection time when the group selection has it.
The page uses the journal's source label first.
For an older entry with no source label, the page checks the journal's move reason for the source account.
Then it checks the first valid source account from a matching batch.
The batch must start at or after the selection and before the next selection of the same role.
Otherwise, the previous role selection supplies the source account.
For the first explicit producers selection, the fallback is the showrunners account before that journal entry.
An unknown prior account supplies no rate.

The **used / hour** tooltip shows the source of the rate:

- **Whole last hour** lists the first and last readings that count in the lookback.
- **No rise in the last hour** applies when the whole-window rate finds no rise. Weekly readings rise in whole points, so a slow account can hold no rise for a full hour. The rate then counts from the reading before the last rise to the newest reading. The tooltip lists those two readings. The search stops at a gap over 15 minutes, at an excluded span such as a weekly reset, or at `rate.last_rise_reach_minutes` (180), so an idle account keeps no rate. A rise inside the lookback keeps the whole-window rate.
- **Partial data** lists the minutes that count since the move. The page can mix this rate with the last known good rate.
- **Last known good** lists the prior account, rate, and move time for each role with a known rate.

The weight of the measured rate is the minutes that count divided by the lookback.
The last known good rate is the sum of the rates on the accounts that recent roles left.
Each prior rate uses the lookback that ends at the move.
The prior rate also includes valid spans on both sides of a weekly reset.
The page carries rates only between accounts of the same tool.
The page excludes refills, gaps over 15 minutes, spans that start at 100% used, and spans with two readings at 0% used.
An otherwise valid span can end at 100% used.
When the latest role change in the lookback is a departure, the rate uses only readings strictly after that departure.
The page shows a dash until two distinct checks show use.
A later arrival can still use the prior rate from the source account.
The whole-window rate needs a reading at or before the lookback start and a newest reading at most 15 minutes old.
Saved reading pairs can supply a partial rate when the weekly balance is stale.
The last known good rate can appear while the current weekly balance is unavailable.
The **empty at** cell needs a current weekly balance and uses the displayed rate.
Both **empty at** and **weekly reset** show the time today, the weekday and time within six days, or the day and month.
A weekly reset time rounds to the nearest minute, so the table, the move dialog and the Next text show the same time for one reset.
The **empty at** value uses the **left** percentage color from the same row.
The **empty at** and **weekly reset** headers and values are right-aligned.
For Codex with paid credits enabled and a current weekly balance of 0%, both forecast columns use credits.
The credit rate includes the balance from the usage store at its recorded time.
A zero Codex credit balance shows a dash and the tooltip **The paid credits are used up.**
For Claude with both switches on, the empty-time title explains when credits pay for work.
With enough spend history, the date includes the time to use the reported balance, capped by the remaining limit.
If Claude supplies no balance, the forecast uses the remaining limit.
If the weekly allowance lasts until reset, the page keeps the weekly forecast and its reset explanation.
If the forecast uses weekly quota and that balance is zero, the tooltip says **The weekly quota is used up.**
If the rate is missing, both cells show a dash with an explanation.
If the forecast reaches or passes the weekly reset, the tooltip says which balance lasts until the reset.
The page shows times in the user's time zone.
The Claude expiry push uses the same rule for valid spans in the whole lookback.

The Roles table has one row per role.
It shows the selected account for each role.
Each role has a color swatch and a line of its busy sessions over the last 24 hours.
`scripts/accounts/role_activity.py` keeps those samples: the time and the busy count of each role.
`role_activity.sample()` records one sample from the notes job's stored-usage status read, and the file keeps 24 hours.
A gap longer than `role_activity.SAMPLE_GAP` (10 minutes) breaks the line. The notes job samples about every 2 minutes.
The busy, idle, and total columns show counts for each role.
A warning icon after the total names the paused and exited sessions of the role.
The code mode column follows total.
It counts live local sessions in Code Mode for each role and for all roles in the total row.
The count shows the real mode of each conversation: `code_mode.live_mode()` reads the environment of its live process, or its launch record when that read fails. A conversation that left Code Mode starts without that variable, so the count leaves it out.
The staff mark and the role setting give the mode of the next start, so they add no session to the count.
Focus or hover on a nonzero count to see the names in the same tooltip style as the warning icon.
`StatusRow.named_sessions_by_role` gives the name, activity, and code mode status of each local session of a role.
It is filled only for local sessions, and only when the read uses `include_models=True`.
The count tooltip lists counts by account when any observed sessions run outside the selected account.
The tooltip also lists accounts outside the selected account when their counts are unknown.
If the role has no selected account, the tooltip lists the count for each observed account.
If a role has no selected account, the account cell shows muted `no account` text.
A test role row shows the saved test route account for each family with sessions of that role.
If none of those families has a saved route, the cell shows muted `no account` text.
Only the Accounts table has the `next` column and its control for the next move.
The total row stays last, including when the account list is empty.

The Models table groups session counts by model ID and effort.

Each named header has a sort control.
The Accounts table starts in account order. The Roles table starts in role order.
The quota, rate, run-out time, and reset sort from the smallest or earliest value.
Credits sort from the largest balance. An unlimited balance comes first.
Enabled accounts come first when you sort by the credits setting.
The role column sorts by role name without regard to letter case.
The next column sorts by its text without regard to letter case.
`auto`, `none` and `unavailable` sort as words. Rows with no next move stay last.
Role counts sort by the sum for the role, largest first.
The busy line column has no sort.
Missing values stay last in both directions.
Select the active header again to reverse the order.
Press Enter or Space to sort by a focused header.
The sort arrow uses the gap beside its label.
Browser storage keeps the sort for each table through refreshes and page visits.
A failed storage read or an unknown saved column uses the default sort.
A failed storage write keeps the current choice for the open page.
The shipped value of `role.producer` is `pink`.
`role_colors` reads the current settings for the Accounts board and the console name renderer.
`staff_role_color` maps a staff row through those keys and `account_color`.
Unknown or invalid colors use the normal text color.
The value accepts a color name or a six-digit hex color.
A board span with a valid configured color carries its key as `color_key`.
Configured accounts and role groups have a color swatch on the console Accounts page.
The swatch opens a color chooser with Try, Save, and Cancel.
Try changes every label and swatch of that key locally without a request.
Cancel or Escape restores the saved color.
Save makes the color live through this checkout's `scripts/lib/tune.py` and refreshes the board; the row waits for main.
Save records the value and its order in the settings journal before it writes the live value.
Natedev issues the orders from a persistent counter. The published commit carries them in `config/settings-orders.json`.
Each pull holds the journal lock from the ancestry check through restore.
The Mac accepts an SSH live write only when its order is greater than the accepted order.
The journal retains the accepted order after the tree includes that order and the pending value clears.
Restore changes only the keys with pending values in the live files.
The move marker records the plan before Git changes the checkout and records each completed Git step.
At the source commit, recovery reverses the recorded changes and keeps separate staged edits.
At the target commit, recovery completes the planned writes if the files still match their recorded versions.
If recovery cannot account for a change, it keeps the marker and gives the command to inspect the file.
When you remove a key by hand in Git, keep its entry in `config/settings-orders.json`.
A peer commit with the saved value and no order still needs a commit that records the order.
A host added later whose name matches a model ID suffix makes that model's color key a host override.
The page pauses refresh while the chooser is open.
A board line of a selected Claude group carries its account and group.
The Accounts table shows each next move beside its role.
Sorting keeps each next move with its role.
A selected Claude group shows its first target, or `none`, and an arrow button opens its move dialog.
A reset entry adds a muted `at reset`; the hover text gives the reset time.
The first profile in `[roles] worker` sets the default program for the `workers` row in Roles.
A Codex default keeps the Codex selection even when the role map names a Claude account.
For a Claude default or an unreadable registry, `_read_status` checks the named Claude route.
It selects that account if it exists and the route has not expired.
Otherwise, it keeps the Codex selection.
The page and `accounts status` count running workers on their actual accounts.
When no worker account has capacity, the Accounts page shows zero worker sessions, but `accounts status` still counts running workers.
The selected Codex workers row shows its first target or `auto`.
Its arrow button opens the move dialog.
While it shows `auto`, each spare Codex line also shows `auto`; together these lines are the codex pair.
`background.codex-pair` in `config/statusline.conf` tints the pair rows on the Accounts page.
Other assignments show a minus icon.
`StatusReading.first_next_moves` contains each group's first entry or the reason the read failed.
One queue read supplies those entries and the upcoming list for the text and JSON status output.
The first entries are unavailable off the role-map host.
The dialog reads the target, threshold, and quota measure, or the reset time, from the group's first queued entry.
With no queued move, the **Percent left** input uses `move.next_percent` from `config/accounts.conf`.
The default is 0%. The move becomes due when the source account has 0% left.
Save keeps the hold mode, fallback accounts, and queue position.
A reset save sets a fixed hold of 0 and removes the fallback accounts.
A change to the target, percent, or measure gives the rule a new ID.
A change to the group, target, percent, or measure makes an old timer ineligible.
The timer records these settings, the source account, and the selection ID.
If a save stops after writing the queue, the watcher starts a new timer for the new rule.
The watcher and list keep a matching hold's start and duration.
The entry ID, hold mode, source account, selection ID, and percent must match.
A hold without a saved target or measure matches only an all-models entry.
The `measure` field in each Claude entry is `all-models` or `fable`.
An older entry with no measure uses `all-models`.
For a new percent move, the Accounts editor uses the configured `move.next_percent`.
It selects Fable if the group launches Fable. Other groups start with all models.
The percent choice for a saved reset move uses the same defaults.
A saved percent move keeps its threshold and measure.
Use `accounts.py next add <group> <percent> <account> --measure fable` for a Fable threshold.
The text list shows the measure only for a Fable entry.
A reset entry stores `at_reset`, an ISO 8601 time with a zone, and moves when the target's weekly quota resets.
It has percent 0, the all-models measure, a fixed hold of 0 and no fallback accounts. Workers entries cannot use it.
The text list and the watcher lines show its trigger as `<target> reset <time>` in the user's zone.
The watcher does not start the move before that time.
After it, the target must have more than 0% left of all models; a group with Fable models also needs Fable room.
The watcher reads the target again after a passed reset, as for a percent entry.
A blocked reset entry stays queued, and each pass tries it again with no limit.
The move gives `<target> reset` as its reason.
Claude calls the asynchronous `StopFailure` hook for a `rate_limit` error.
On both machines, the hook reads only the event and starts a detached job.
On the Mac, the job forwards the same command to natedev.
On natedev, the job skips the refusal pass if another job holds the schedule lock.
Otherwise, it runs the refusal pass immediately and records a successful pass in the usual schedule.
The watcher checks the transcript and the group account before it starts a move.
For units, showrunners and producers, the first valid "hit your weekly limit" refusal on the current group account starts the head percent rule.
The watcher starts the group batch before it records the next member’s refusal.
Later refusals in the same group do not start another rule in that pass.
The trigger does not require a fresh source reading or a completed hold.
The watcher uses the same target checks and fallbacks, and writes no wait for the triggering session.
The watcher starts the weekly-limit move before it refreshes usage for other work in the same pass.
It uses the stored target reading when the reading passes the age and quota checks.
During target selection, the watcher requests usage for that target only if its reading is missing or stale.
At admission, the watcher checks target sign-in and applies the quota check to any fresh stored reading.
A reset rule at the head retains its queue position and trigger.
For a Fable threshold, the watcher checks the Fable weekly percent left on both accounts.
If the source reading is unavailable, it reports `cannot read the Fable weekly window` and leaves the entry queued.
The **now** choice starts the hand group move and leaves the next-move log unchanged.
The page checks active moves before launch.
The role-map authority takes the same group claim for console, terminal, and watcher selections.
A move on the authority keeps the claim while it requests its members.
The authority also takes the claim when it receives a selection from the Mac.
The claim covers the selection change on natedev. The Mac member requests run after the claim ends.
Each claim holder writes its name into the lock file: `the quota check` for the quota pass, `a move` for all others.
A hand move refuses with **Another move is in progress. Try again when it ends.** when a move holds the claim, or a console or hand move of the group is active.
When the quota check holds the claim and no move is active, the hand move waits with no time limit, then starts.
For a console **Move now** request, the detached Mac command checks the latest local quota before it requests approval.
The authority checks its quota after it claims the group.
If the target has no quota for the group's model, the check refuses the move.
The authority checks both new selections and reused selections.
If the write reply times out, the Mac reads the move ID from the authority and reports that the move is unconfirmed.
The Mac reports if the authority recorded the selection and records no refusal for the timeout.
A lock file with no name gets ten more reads, 50 ms apart, before the hand move refuses.
While it waits, its progress record has one request row in the `waiting` state with the holder's name.
The Moves card shows **Waits for the quota check to end.** for that row.
The record goes when the wait ends; the move then writes its own record.
A hand move from the Mac sends its selection to natedev, which cannot wait inside the ssh call.
For a `by hand` selection, natedev refuses with **The quota check holds the group. The move tries again when it ends.** when the quota check holds the claim and no move is active.
The Mac move then writes its own `waiting` record, prints `<group>: waits for the quota check to end.`, and sends the selection again.
`role_map_busy_retry_seconds` in `config/accounts.conf` sets the pause between tries (1 second). The tries have no limit.
Any other refusal from natedev gives the Mac move the **Another move is in progress** refusal.
The Moves card shows the refusal message for a refused console request.
A watcher keeps its pending rule or refusal and tries again on its next pass.
The watcher compares the account and transition under the claim before it writes a group decision.
The claim does not yet cover inherited selections, member request admission, or the reset refresh.
If either changed during the check, the watcher skips the decision and keeps the rule queued.
Local completion checks the selection under the claim before it requests member moves.
The member requests use the current account under the session row lock.
An admitted hand move moves the group at once and restarts the last work.
A later watcher pass can remove the first entry if its target is now the current account.
Its `stale_at` is the next local midnight, when its reset text changes.
The text table appends `Login ends` in the user's zone, with the same date format as `Weekly resets`.
Each JSON account exports `login_ends_at` as an ISO 8601 UTC string, or null for an unknown date or Codex.
`Report` distinguishes `LoginEndKnown` from `LoginEndUnknown`.
The usage reader takes the date from `claudeAiOauth.refreshTokenExpiresAt` in the metadata it already loads.
Both live paths use this source, so the disk identity shortcut still avoids a Claude process start.
The usage store and the timer cache preserve the date without storing other credential fields.
An accepted reading without a date removes the stored date.
The Accounts board prefers a newer weekly observation from the shared account note.
The observation must match the local login and describe an open weekly window.
The notes writer records the exact reset in `weekly_usage_resets_at` beside the observation.
The writer preserves fractional seconds in the observation time.
If the shared note lacks an exact reset, the board uses the local reading.
The shared observation supplies the weekly percent, reset, and read time.
The Claude launch credit check uses the local reading.
The local store and probe results supply login evidence.
Both renderers use the same problem lines from `StatusReading.notes`, including shared-home repairs.
JSON `problems` matches the text board's problem lines, with only the `* ` footnote prefix removed.
Each account row exports `sessions` beside `role_counts`.
Each entry has a native `session` ID and a classified `state`: `busy`, `idle`, `paused`, or `exited`.
The list reuses local count observations and reads no pane again.
The session list and assigned role counts contain local members only.
Named problem causes and repair steps preserve the subject, fault, evidence, and action.
Status attributes a session to its account independently of the current role selection.
This preserves visible off-target members during a move.

Local role counts read the registry, staff, pane launches, and worker records without writing state.
`session_state.classify` supplies the shared unit status for the accounts board and the units table.
A pause record gives `paused`, even if the session runs.
Live activity takes precedence over a saved exit.
A busy or starting pane gives `busy`. A background shell or live detached work also gives `busy`.
On Linux, live detached work comes from one /proc scan for `detached_wait.sh` and legacy supervisors.
The scan reads the records these processes name and the indexed records for commands that outlive their waiter.
Without /proc, it reads each record.
Without a live session, a saved exit gives `exited`.
A missing session with no live detached work also gives `exited`.
Other live activity gives `idle`.
The native Claude and Codex SessionStart hooks use `staff_start.py` to check the staff row for an exit.
The Claude Stop dispatcher repeats the check if startup ran before staff bound the session.
`staff.record_start()` checks the process generation and clears an older exit for the current session under the row lock.
A resume in the current pane clears the exit before exec and restores it if exec fails.
A confirmed producer resume or bulk restart also clears the producer's exit.
An active producer records a dated start from a native hook only when its staff kind is `test_producer`.
The Claude takeover checks the saved owner generation only for a test director.
For a live director, confirmation updates the staff row only when the current session changes.

A save for one idle worker needs no new claim unless it replaces a move to another account on an open pane.
A move that needs a claim saves it in `member-move-claims/<native_row_key>` beside the role map.
Each latest request includes a `generation`. The reader uses an empty string if the value is absent or is not text.
The claim records `hand_move` for a native hand move.
A later hand move ends an earlier hand request.
A hand move starts at once. It saves an admitted group request for Retry before it replaces the current request.
Clear keeps the request ID when the native claim matches the batch.
Retry uses the saved destination and the current selection revision.
It clears the saved request after the member resumes.
A successful worker prompt confirms delivery at once.
If the prompt returns an error, the claim stays at `SUBMITTED`.
Before it resends the prompt, the move removes spaces and empty lines from both ends of each user entry and checks for an exact match.
For Claude only, the move also checks the text inside a paste tag that encloses the whole prompt.

In `groups.json`, each live member has one entry under `member_pins`, by staff ID.
Its `families` map holds a pin for each family.
The flat fields `group`, `selection` and `label` show the last pin or the remaining pin after a clear.
An older reader uses those fields. If an entry has no `families`, the reader uses the label to identify the family.
An individual write updates only that member. A clear normally removes the entry when no pins remain.
The Claude group clear keeps an empty family map if removal would restore an old Codex profile pin.
A configured launch uses the family pin while its group selection matches. A change to that selection ends the pin.
A resume of a live producer, showrunner or unit uses the pin under the same rule. A live worker resumes with its program’s pin or worker route, with the showrunner account as the Claude fallback.
A clear of the Codex pin also removes an older Codex profile pin for that member.
Test members use the test account of each family and store pins under `test_member_pins`.
A separate process expires test pins after a group move releases its lock.

The Mac sends `member-pin-read` and `member-pin-write` to natedev over SSH.
The wire word `test-role` selects the claim form for any staff member.
The authority reads the staff kind. A test member must use the test account for its family.
It also accepts the base commands. The peer uses `member-move-claim` to read, recover or finish a claim.
An older authority can refuse a command with `accounts: invalid member pin request` or `accounts: invalid member move claim request`.
For a live member, the peer then uses the base pin command without an authority claim.
A test pin write cannot use the base command.

Role counts are `busy`, `idle`, `paused`, `exited` and `total`.
The accounts board has no activity column, the same as the cargo-handler accounts table.
The activity of each session shows only in the cargo-handler tiles, from `cargo-handler census --json`.
The page checks the live Claude sessions first.
For each remaining local producer, showrunner and unit, the page checks the current Codex thread.
A live Codex member counts under its role on the account from its process environment.
An unreadable Claude registry does not hide a live Codex member.
The page omits a live Codex member if it cannot read the process environment.
Exited units, showrunners and Claude producers count on the account of their group.
Exited Codex producers count on their recorded home or the selected workers account.
Claude producers use the producers move group.
Codex producers retain their workers move group.
The board uses local counts for each assigned role and for the total.
Only an unreadable local Claude registry makes the Claude roles and the total unknown.
The JSON field `role_counts_by_machine` uses the local key for each assigned role.
The spare count cells stay blank.

`status --stored` reads saved usage and role maps.
Local session counts still use current local registry evidence.
The count reads detached command records from each owner's open run, worker fallback run, and dispatch links.
It also checks older run folders that contain a `detached_runs` entry.
The count does not rank worker passes because it uses every candidate folder.
The [console Accounts page](review-links.md#accounts-page) defines the display and refresh behavior.

Pane scans keep proved startup quiet within the configured start limit.
Worker panes use `direct.pane_agent_start_seconds`.
Other panes use `shutdown.start_seconds`.
When Codex still has no session identity at the limit, the scan reports unknown pane evidence and retains placement.

Accounts records unknown row pane evidence and incomplete worker pane evidence from status diagnostics.
It also recognizes the earlier row startup message.

These pane placement warnings do not appear in Accounts Problems.
A failed pane list still appears as a read warning.
`~/.local/state/accounts/launch_warnings.json` records the first example, first and last capture times, and read count for each warning kind.
An example includes the fixed warning text and a validated pane or process identifier when one is available.
The local record also keeps a fixed reason for unknown pane evidence when the reason is recognized.
For a pane scan timeout, the record keeps the step, its time limit, and the elapsed scan time.
It uses the time available when the scan starts for an inherited deadline.
It uses the query limit when a pane list or process query times out.
A captured timeout takes priority over other reasons for the same kind and UTC day.
Each read counts each kind at most once.
The first read of a new UTC day starts a new count.
Existing reports keep their saved dates and delivery keys.
The stream saves each warning under an fcntl lock as it captures it.
A detached sender reports the first example of each kind to the `account-launch-warnings` duty holder once per UTC day.
Each report includes the kind's read count at send time.
The report includes the saved timeout reason when available.
The Accounts page does not show the timing.
The report shows the first capture time in the user's configured zone with its zone label.
Delivery or durable acceptance clears a pending report.
The sender writes failures to `launch_warnings.log` next to the record.
If a saved time cannot be formatted, the sender keeps that report pending and sends the other reports.
A read moves a corrupt record to a file with a timestamp and a `.corrupt` suffix.

Account notes use numbered filenames.
Each note shows its roles and live session count.
Existing session rows remain as history and supply no current staff facts.
Unchanged notes are not rewritten.
Usage reads retain account identity and reading outcome; a failed read never becomes a zero-percent reading.
The notes timer subtracts two `parts.notes.interval_seconds` intervals from the `usage_stale_minutes` limit in `config/accounts.conf`.
It reuses a reading only while its age is below that limit after subtraction.
A reused reading never becomes stale before the next normal pass.
The quota part uses the full age limit.
The notes timer also checks `usage.fast_read_percent` in `config/agent_notes.conf` before reuse.
A queued move raises the threshold for the selected account if the move percentage exceeds the low quota limit.
The timer starts one Codex app-server per numbered home on a live read.

## Machine-local settings and promotion

The settings clean filter classifies top-level keys against `git show HEAD:settings.json`.
The fixed local list contains `model`, `effortLevel`, `modelSettings`, `extraKnownMarketplaces`, `theme`, and `voice`.
A new key absent from the committed baseline is also local.
An unreadable or invalid baseline refuses the operation; it never means an empty baseline.
The hook and plugin mergers preserve their shared portions and known local additions separately.

The clean filter saves local values in `settings.local-keys.json` and omits them from Git's shared representation.
It captures stdin once, so snapshot and clean use the same document.
An empty snapshot retains saved keys that remain local.
Smudge restores saved local values without replacing incoming shared keys.
A key that arrives through committed settings becomes shared unless the fixed list keeps it local.
Unknown keys on one machine therefore do not block promotion on another machine.

`NoticeHistory` stores `pending` or `accepted` per machine and key in `settings.local-key-notices.json`.
`settings.conf` names the duty for local settings notices in `local_key_notice_to`.
The filter records a pending notice but sends nothing.
The normal refresh sends the notice later to the destination in `config/settings.conf`.
Only the machine and key name enter the notice; the setting value stays local.
A stable sender key suppresses duplicates.
Successful, skipped, or durably queued delivery marks acceptance.
A failed send leaves the notice pending.
The sender holds no ledger lock during delivery.

The index refresh hashes one file copy before and after cleaning.
It refreshes only when the clean hash matches the staged blob.
The guarded refresh checks the same input and staged hashes under Git's index lock.
It preserves concurrent edits, staged content, unmerged entries, and executable-mode changes.
A clean failure stops refresh and writes its diagnostic to the local error log.
On both machines, promotion and `main_sync` merge `settings.json` and `.claude/settings.local.json` without stopping for different values.
The merge compares each key with the previous commit and recurses into dictionaries.
It preserves local values that the clean filter removes.
If any version contains invalid JSON or lacks a top-level object, the update keeps the live file, logs the reason, and continues.

1. If only one side changed a key, the merge takes that change.
2. If both sides changed a single value, the live value wins. The log shows the file and key path once.
3. If both sides changed a list, the merge starts with the update list.
   It removes entries that Nate removed from the previous list.
   It appends entries that Nate added if the update does not already contain them.

The merge compares whole list entries.
If Nate and the update change the same hook group, the result contains both groups.

## Runtime configuration and constraints

`config/accounts.conf` supplies account timeouts, ages, limits, sizes, holds, leases, and path roots.
Each pass takes one `conf.read("accounts")` and shares its `ConfigRead` with its helpers.
The read supplies `whole`, `number`, and `text` methods.
Session loops reuse a value read for that call instead of reading configuration for each session.
Paths with `~` expand through `HOME`, so scratch homes remain isolated.
A configuration change needs no build.

`CONF_DIR` selects an authoritative configuration folder.
Without that override, an absent file or key can use the repository's matching `config/<stem>.conf`.
That default lookup precedes Git recovery.
An invalid present value still uses validated Git recovery, rather than an unrelated repository default.
Explicit folders have no repository fallback.
`ConfigRead.origin(key, convert)` applies the same rules and distinguishes live, recovered, and unavailable values.
The [shared configuration contract](showrunner-automation.md#shared-runtime-configuration) defines reads, limits, and publication.

`note_file.notes_dir()` gives `AGENT_NOTES_DIR` and an explicit `AGENTS_DIR` override precedence.
Its private cached helper reads `notes_directory` again only when the accounts configuration file stamp changes.
Account creation, identity resolution, and missing-note instructions use that same helper.
A later call in the same process sees a changed notes-folder setting.

The default usage age is ten minutes.
Codex alert readings use the same `usage_stale_minutes` setting.
The quota relay limit defaults to 40 seconds, and the registry editor limit defaults to 30 seconds.
Account commands and Claude usage HTTP requests each default to 15 seconds.
The Codex account server has three seconds to stop after termination.
The role-map transport has a five-second connection limit and a twenty-second command limit.
The outage claim lease is fifteen minutes, longer than the normal send deadline.
These values live in configuration; their values are not independent code defaults.
Maintenance schedules and recovery dispatch limits remain in their owning TOML configuration files.

Account and role changes preserve these boundaries:

1. Keep private identity files outside shared links.
2. Use the authoritative role map for every machine.
3. Keep unknown evidence distinct from absence or exhausted allowance.
4. Validate the destination before a destructive move step.
5. Preserve conversation identity and worker threads across account changes.
6. Keep status reads independent of the background counts fetch.
7. Mark an alert delivered only after successful delivery.
8. Clear only alerts that precede the observation of a live session.
9. Preserve shared settings and concurrent edits during local-key filtering.

## GitHub access

The **GitHub access** card appears above the Accounts table.
The GitHub access, Moves, and Logins cards have the same width.
The card has one line for each machine that needs attention.
The natedev notes timer saves each local observation in `~/.local/state/github-unlock/<machine>.json`.
The file name uses the configured workstation name.
If another timer holds the publish lock, the timer skips this publish without waiting.
It records the unlock time and checks the SSH cache without starting gpg-agent.
A missing agent counts as locked. A warm cache with a missing unlock time has an unknown end.

On the Mac, the `account-usage` job saves the Mac observation once in each `github_unlock_remote_read_minutes`.
The job then reads natedev. `<machine>.unanswered` marks a read that has no answer.
After five minutes the job saves the Mac observation and repeats that read. It removes the mark when it saves the answer.
The command `scripts.whoami.github_unlock publish` does the same work as the job.

The timer uses SSH to run `scripts.whoami.github_unlock observe` on the other machine and save its observation locally.
The timer uses `github_unlock_remote_read_minutes` in `config/accounts.conf` while the saved check shows a current unlock.
The setting accepts 1 to 1440 whole minutes. The default is five minutes.
For a locked, unknown or late check, the timer uses the shorter of five minutes and the configured interval.
An unlock that reaches its end counts as locked.
A new or updated GitHub access step requests a check on the next timer pass.
If a peer read fails, the timer keeps the last saved observation and reports one line.
The page reads the local workstation first and the peer second.

The page ignores files for other names.
The page accepts a check time up to 60 seconds after its own time.
Each saved check supplies the age for its machine.
The natedev timer checks natedev on each pass. On the natedev page, the natedev check is late after 15 minutes.
Each other check is late after three configured intervals.
The server renders the card on each refresh.
For a late check, the card shows its age and marks access as unknown.
The **GitHub unlock** card in Settings uses the same limit for each machine.
The console and `github-warm-status` calculate the end from the last warm-up plus `github_unlock_days`.
The setting accepts 1 to 90 whole days. The default is 30 days.
Go saves the setting and updates the dates.
`github-warm-status` reports warm credentials with an unavailable end if it cannot calculate the time.
The agent has a fixed 91-day cache ceiling, one day above the largest setting value.
Both machines run `github-relock` every five minutes.
At the end, the job reloads the agent unless both credentials are confirmed cold.
An unreadable token file also causes a reload at the end.
The job exits 1 if it cannot read the setting or the reload fails.

The `github_unlock_notice_days` key in `config/accounts.conf` sets when an unlocked machine first appears.
The default is seven days.
The card shows the end in the user's time zone and the days left.
It uses the warning color with one day or less left.
For a current locked check, the card shows the warm-up instruction in the error color.
Run `github-warmup` in a terminal on the named machine.
The card omits missing or unusable checks and warm machines outside the notice period.
The page hides the card when it has no lines.

## Moves card and dialog

The Moves card on the Accounts page shows running moves first, then finished moves.
Each group shows the newest move first.
Below each progress bar, the card lists session names in alphabetical order under **waiting**, **stopping** and **starting**.
The card omits empty lists and requests.
A name leaves the list when the session runs on the destination account.
The Moves dialog keeps the earlier results.

The card and the dialog show one entry per selection ID.
A batch without a selection ID keeps its own entry.
An entry starts at the first batch start and stays live while any batch runs.
It ends at the last batch end.

The page counts each member once. It uses the latest member timestamp across all batches.
A later observation on the same account preserves the resume message receipt.
The card and dialog read the delivery result from the saved move record.
They count each running session once, whether the receipt arrives on time or late.
A worker that the move kept stopped on the target of the row is not in the running count or the bar. The worker is paused or exited, or it has no work. The card and the dialog show `<worker> moved.` for each one.
The number of members in the heading includes this worker.
A saved result without `kept_stopped` counts as running.
Only an unknown delivery result adds a message to the attention table.

**Move again** keeps the original card. The latest retry replaces only its session line in the card and dialog.
Older retries without an original batch ID or selection ID stay on separate lines.
The card names the job that holds a session. The line shows **moved** after the session reaches the destination.
The card uses neutral text and counts during the move. Only an ended move can show a red start failure.

A later success replaces the failed count and line. An older session read cannot reverse that result.

For a group, the card uses the previous completed selection with the same cause, group and machine.
It excludes the current selection, retries, moves of one worker, stopped batches and batches whose writer died.
Only batches that ended by the start of this move qualify.
The time budget is the full time of that selection, from the start of its first batch to its last successful result.
The card counts members already on the target and excludes later recoveries.
The number of members does not change the budget, because members move at the same time.
Without a sample, the whole group gets `move.start_default_seconds` from `config/accounts.conf`.
The card divides this budget equally among the members.
It shows the smaller of the unfinished members’ share and the budget minus the time since the first batch started.
It rounds up to seconds and shows minutes and seconds above 90 seconds.
When the budget expires, the card shows **Taking longer than expected** until all members finish.

For one member or a linked retry, the card uses the longest successful start for this group on this machine before the move or latest retry.
Without a sample, it uses `move.start_default_seconds`.
It subtracts each row's elapsed time and shows the largest time left.
While a row waits, the status line omits the time left. The row shows the expected start duration after the job ends.
A late row shows how much longer it takes than usual.

The heading and attention table use the group name. Each count uses its own singular or plural form.

The card and dialog read the same move progress records during each refresh.
The Moves icon shows an accent dot and the title `Moves: N running` while moves run.
Each running row's result cell shows **Show** and a compact progress bar.
While a move waits for the quota check, the card and row show the same wait message.
For a role swap, the wait record closes when the quota wait ends.
**Close** hides the card in the open page. **Show** opens the card for that move again.
The page keeps the card closed across refreshes.
When the move ends, the dialog replaces progress with the result and enables **Clear**.
Each finished move stays for `accounts_moves_shown_after_end_minutes` after its own end.
The default is 1 minute. A value of 0 shows only running moves.
The browser updates **goes away in** each second without a server request.
At zero, the browser removes the entry and removes the card if no entries remain.

### Role profiles

Accounts and `?view=move-form` show the same Role profiles table.
Select **Move** beside a member to change its account, model or effort.
**Move** opens the current member or role settings with **Now**.
A failure or pending message opens the window only when the message is a button.
**Save** closes an unchanged member or live role window without a request.
If the current account of a running Codex worker has no capacity, **Save** needs a selection.
On a test role row, **Move** shows the saved **Next** setting when it uses the program of that role.
The message beside **Next** of the workers opens the **Next** window.
If you select the target of an open member move, the browser reuses its request ID and preview ID.
**Retry removal** repeats the removal. **Next** keeps its queued target.
If a failed save opens the same window again, the window keeps your changes.
A live member moves immediately. The move does not wait for the running step.
**Model** lists the Claude and Codex models for each producer, showrunner, unit and worker.
A model of the other program starts the [program change](shutdown-and-restart.md#program-change).
A live worker with no open task changes its account or its program at its next assignment.
Its open pane takes a new model or effort of the same program at once.
An account change alone is also saved for a worker that has no open pane.
After an interrupted worker **Save**, the page compares stored settings without changing the receipt.
A Claude account change requires the worker's pin. A test worker uses the configured test account.
Matching settings give **Saved** even if the receipt has a reason.
Otherwise, **Not moved** shows that reason or “The save did not finish. Select Move and save again.”
A live owner, a fresh claim, a queue entry, a staged publication or a read error keeps the row **Pending**.
A new account **Save** can replace an expired account claim for an idle worker.
For a change that waits, the window does not show **When**.
Below the choices, it shows: "NAME has no task now. Save makes the change, and its next task starts with it."
When **Save** is unavailable, the Move window shows the short reason above **Save**.
Hold the pointer over the short reason to see the full reason.
For a live worker, the window does not show **When** and does not say "now" in these cases:

- The selection has no change or is not ready.
- The preview fails, or the worker cannot move.
- The server cannot read the worker.
- The worker is paused or exited.
- The selection changes the program while a different move of the worker is open.
- The selection changes the account while a program change of the worker is open.

For a live worker, the window keeps **When** or the line of the last preview while the next preview loads.

The window shows only the accounts of the selected program.
When you select the other program, the window selects the account that the role uses for that program.
You can select any account in the selected program with capacity for the model.
With a Codex model, a live worker can move only to the configured workers account.
**Keep current account** allows a model change in the same program if the current account has capacity for that model.
This also applies when the workers account has no capacity.
Keep saves no account pin. A paused worker saves only the profile.
Use `accounts.py move workers <label>` to move workers of that program. A Claude target also sets the route for new workers.
The table shows each live worker as `parent/worker`.
For a live member, Accounts uses the recorded family, then the account home, then the profile.
For a test member, Accounts reads the assigned profile and shows the recorded family or, if absent, the profile family.
The preview checks capacity for the current model on an account-only move.
The machine that runs a unit moves it and checks its new account and model.
A program change runs only on the machine of the member. On a different machine, the row shows the command to run there.
A refused move keeps the previous account pin.
If the group changes before resume, resume publishes the profile and discards the pending pin.
The member then follows the group.
For a worker with a closed pane, **Keep current account** leaves the launch selection unchanged.
The scheduled result shows the account that the next launch would use.
A test member must use the test account for its family.

An account move keeps the profile.
A new Claude account for a worker role changes the route and clears worker pins as a group move does.
An idle Codex worker that changes to Claude uses the new route at its next task.
If you save the same account, idle workers keep their saved accounts.
If you repeat an interrupted **Save** for all Claude workers, it can replace a later account choice for one worker.
A model or effort change saves a named profile.
A role default change leaves that profile in effect.
**Remove** deletes the named profile and restores the role default.
If the role default uses the other program, a live member changes its program.
Retirement removes the selected member’s pins and unshared named profile.
A document job keeps its saved profile and has no member row.

### Move

**Move** on the designer or reviewer row changes the model and effort for the next job.
**Save** checks the preview and compares the role default under the registry lock.
If the preview expires after a catalog change, select the model again.
For these two rows, **Role moves** shows a result only after **Save** finishes.
The log shows the old and new profiles and leaves the account blank.
A repeat returns the recorded result.
After an interruption without a receipt, **Save** checks the registry again.
If the requested default already matches, **Save** reports publication without rewriting the row.

**Move** on a producer, showrunner, unit or worker role changes the default of that role.
The window has the model, the effort, the accounts of the selected program and the three times: **Now**, a reset or a percent.
It names each live session that restarts. A session with its own profile is not named and does not change.
The window keeps its initial height. For a role with live sessions, it shows **0 sessions restart** until you make a change.
It keeps space for up to two names so the hint and **Save** stay in place. Scroll to see more names.
**Save** does these steps:

1. It saves the role default one time.
2. If the account changes, it selects that account for the role.
3. It restarts each live session that uses the role default at that time.
   Each session stops one time and continues its conversation.

The list in the window is a preview. The sessions of the role can change while the window is open.
**Save** uses the current preview or waits for it.
After a preview fails, a press of **Save** asks for one new preview.
**Save** is active as soon as the choice is complete, also before the preview comes.
A press closes the window at once and the row shows **Moving**. The move starts when the preview comes.
If the preview fails or gives no answer in its time limit, the row shows "Not moved:" and the reason.
A new workers account applies to all workers. A named worker with its own profile then moves to that account and keeps its profile.
**Save** refuses only if the selected model or account is not valid at that time.
The page, the command and a scheduled move use the same rule.
A session without work now uses the default at its next start. New sessions of the role also use it.
An account move of a role with a live session on its own profile pins that session to its current account.
Group completion leaves the pinned session there until a later group selection.
If the role account does not change, a session with its own account restarts on its own account.
All worker roles use one account for each program, so an account change in one worker window applies to all four worker rows.
Claude workers without pins use the showrunner account when no worker route applies.
**Save** with a Claude model gives the workers their own account, also when both accounts are the same.
The workers then do not follow a later move of the showrunners.
The window then says that the account changes for all four rows, and it names every worker in work on that program.
That list includes workers with their own profile and Codex producers. They keep their profile.
Without an account change, only the workers of that role restart.
A worker of the role with an open task on the other program changes its program now and keeps that task.
It uses the [program change of a worker](shutdown-and-restart.md#program-change-of-a-worker). The window names it.
A worker with no open task changes at its next task.
A Codex producer uses the workers account. A different Codex account in the producer window applies only to the sessions that restart.

If a restart in the same program fails, the role row shows the reason, and the session uses the default at its next start.
If a change of program fails, the session returns to its old profile and keeps it as its own profile.
If a session does not confirm its restart, the role row shows **Pending:** with the session and the reason.
For a parked local worker, **Save** checks the conversation and profile in the saved launch and the account in the staff record.
A repeat of **Save** or the command continues the latest role move only if it remains open and the target matches. It restarts only the sessions that did not start again.
A new **Save** on a role ends the older open moves of that role. Their sessions that did not start again use the default at their next start.
An older move with an open program change stays open.
Sessions on the Mac and sessions that Accounts cannot read do not restart. They use the default at their next start.
`agents set-model ROLE MODEL EFFORT --account ACCOUNT` does the same move.
Without `--account`, the command changes the model in the open sessions and does not restart them.

### Profile pilot

Set `ACCOUNTS_PROFILE_PILOT_REGISTRY` to the absolute path of the active registry to change the defaults of test members.
With the installed registry, the same window and requests change the live roles.

**Next** in the Accounts table and **Move** on the Role profiles line open the same dialog for a pilot group of test members.
When the roster has no group members, **Next** opens the account form.
The Role profiles **Move** control still opens the shared dialog with an empty member list.
For groups outside the pilot, including groups with live members, **Next** opens the account form immediately.
If Accounts cannot read the pilot data, **Next** opens the account form and shows the read error inside it.

For test members, **Move to** lists the Claude and Codex destinations together.
Search **Model** across both families and select an effort.
The Effort list goes from least to most: low, medium, high, xhigh, max, ultra, persistent. An effort that `MODEL_EFFORTS` does not name goes to the end.
If a new model does not have the selected effort, the window selects **high**, or the first effort if the model has no **high**.
The model determines the family. The dialog has no **Family** field.
With the current profile selected, choosing an account in the other family selects a profile for that family.
For a profile change set to **Now**, the dialog disables accounts that cannot run the selected model.
The available accounts include the account that the picker selects as a fallback.
If the selected account becomes unavailable, the dialog clears that selection.
For a scheduled profile change, accounts in the model's family remain selectable even if they have no capacity now.
Fable rows show the percent left in the Fable weekly window.

Keep the current profile and select an account in the same family for an account-only move.
A Claude group moving to a Claude account uses the existing account form timing and requests.
The aggregate workers group also uses those requests for account-only moves.
These controls can also clear the first scheduled account move.
A Codex group outside the aggregate workers group offers only **Now** for an account-only move.
A scoped account move includes test members in the destination family. Each member keeps its profile, including any override.
Restoring the current profile restores the account and timing choices.

A test profile change can run **Now**, at the destination account's weekly reset, or at a quota percent.
A percent trigger uses the group's current account or the selected member's current account.
The **Fable** measure requires a Claude trigger account. The account-only workers queue uses **all models**.
The first workers entry uses the weekly quota of the named Claude account when both conditions apply.

1. The first default worker profile uses Claude.
2. The workers have a named Claude account with an end time after the current time.

Otherwise, the entry uses the weekly quota of the selected Codex account.
Only a Codex trigger requires a future weekly reset for a move to Claude.
The notes timer checks the same trigger account.
When a Claude trigger has a blocked target, the duty holder receives alert 82 once per cause.
Other recipients receive the usual notice.
The profile queue can schedule either family for a pilot group.

The pilot role preview shows live members in muted text. Only test members count and move.
A role default applies to test members that inherit it.
The named designer and reviewer controls set the profile for the next job.

The preview binds the member IDs, registry revision, and destination.
Accounts stores the original request and result in `profile-move-requests` beside the move journal.
A second listener can read the publication record to recover the request.
The `profile_publication.peer_timeout_seconds` setting limits that read to five seconds by default.
If the server does not answer a scheduled save, the row keeps **Saving** and the browser repeats the same request.
A repeat of a saved request changes nothing. If the server refuses the save, the row shows **Not moved:** and the reason.
A new Accounts page shows a save that still waits.
If a different page gets the refusal, the next Accounts page shows it one time.
The browser also keeps and repeats **Cancel move**, **Clear** in **Earlier moves**, and **Save** of a group's next move.
It also keeps and repeats a **Now** move of a group, **Stop move**, **Move back** and **Move <unit> again**.
It also keeps and repeats a **Now** move from the profile window of a role or member.
The server does each action of a group or a move one time. If the server stops during the action, it does not run the action again.
It answers 409, and the page shows **The console did not finish this action. Read the page, then try again if it is necessary.**
If one of these actions or **Clear** of a group's next move fails, the 409 reply has `"fault": true`. The page then sends one report to the `save-faults` duty.
A refusal, such as no capacity or a move in progress, has no `fault` and sends no report.
The server knows a repeat of these actions, **Clear** or a group save by its request ID. It keeps that mark for `save.result_keep_days` (30 days). A repeat of **Cancel move** changes nothing.
**Resume** finishes publication when the receipt is on the local host and names the same registry.
**Resume** uses the action in the staged pin and starts the member with the new profile after publication.
If the receipt is missing, is on another host, or names a different registry, the member stays paused.

The queue saves the registry host and path with each scheduled profile move.
The registry host uses the same controller as **Now** when the move is due.
The refusal watcher starts the `accounts-queued-profile-moves` systemd user service for due moves.
If `systemd-run` is unavailable, the watcher starts a detached process.
For a reset trigger, the controller waits for a quota reading from after the reset before it checks capacity.
A lack of capacity or a busy staff row leaves the move pending for retry.
This includes quota loss at the launch check.
The profile queue uses the account queue's destination checks.
An account note read error leaves the move pending for retry.
A Claude profile move checks the selected note again for read errors during sign-in validation.
Sign-in validation refuses a destination when the login resolves to a different account.
A lasting destination error, such as a removed account note, ends the move before it starts.
**Queued profile moves** shows the pending reason or final refusal. **Cancel move** is available before the controller accepts the request.
The queue saves the last nonempty line from a failed pass.
A successful pass, a pass with no error text, or cancellation clears the reason.
The queue runs and cancels each scope separately when profile requests share an ID.
The queue sets aside invalid profile rows and repeated profile rows with the same ID and scope.
Each machine reports a set-aside row once during ordinary queue reads.
`next add` skips set-aside warnings.
The list shows the warning on each request, including requests from the other machine.
The decoder can change the order of set-aside rows in `accounts.py next list`.
Use `accounts.py next remove profile-moves <key>` to remove a set-aside row.
Each key is a hash of the row contents.
Identical rows share a key. Each removal deletes one row.
The removal also clears one notice marker for that key on the queue host.
An account move retains its ID if a profile move uses the same ID.

### Role moves

The **Role moves** button opens a separate log beside **Moves**.
The button shows a mark and a count when requests are pending.
The move data response includes the log and the member receipts for the **Role profiles** table.
The log shows one row for each readable request in `profile-move-requests` until you clear it.
The log shows pending requests first, then finished requests in reverse order of completion.
The log and the **Role profiles** table use the same state and reason for an interrupted worker **Save**.
The controller keeps the receipt open until it records a final result.
A final result without proof shows **Not confirmed.** with the reason and a **Clear** button.
**Saved** means the stored settings match the request or the controller confirmed the save.
**Moved** means the observed account, profile and revision match the receipt for each member.
A failure shows **Not moved.** and the reason.
For a group, the row gives the number and names of the members that failed.
Point to the row to read the full reason.
For an interrupted **Save** that shows **Saved** or **Not moved**, the log uses the file modification time.
The page leaves the receipt unchanged until you clear the row.
`record_document_save` and `finish_profile_submission` record `ended_ns` with the result.
For older results, the log reads the file modification time without changing the file.

The page removes the row at the press of **Clear**.
If the save fails, the page restores the row and shows the error.
The `clear_moves` form sends `role:` and the file stem for one request.
**Clear all** sends `role:all:` and the end time of the newest finished row in nanoseconds.
The server clears only rows with an end time at or before that time.
Both Clear actions use the completion time from the log.
**Clear all** skips unreadable files.
Under the claim lock, Clear saves the original file modification time in `cleared_order_ns`.
This field hides the row and preserves the request order.
The queue and repeated requests can still read the receipt.
Clear checks the state again and skips pending requests.

## Token end dates

The Tokens table appears below Models on the Accounts page.
It shows each token's purpose, end date, days left, and state.
The page uses the user's time zone and shows the renewal steps below the table.
Each **Renew `<name>`** section starts closed.
A click on the summary opens the steps.
Set a GitHub token's end date with `/tune showrunners token_expiry.<name>.ends <YYYY-MM-DD>`.
The page warns during a reminder window and marks expired tokens as errors.
The table includes the token that registers the Hana Linux CI runners.
It also includes the token that checks runner availability for optional Hana macOS CI.

The Linux renewal step runs `hana_runner_token.py reseal` from a plain natedev terminal.
The helper authenticates with sudo before it reads the token from 1Password.
It keeps the token in memory and atomically replaces the live credential with the sealed file.
Ctrl+C before publication exits with status 130 and keeps the live credential.
After publication starts, the helper replaces the credential or removes the temporary file on failure.

### Mac fallback token

The `mac_token.account` key in `config/showrunners.conf` selects the numbered Claude account for renewal.
The command refuses a blank or invalid account label.

The relay puts the decoded value in its Claude child environment.
The selected account folder remains in `CLAUDE_CONFIG_DIR`.
The relay removes inherited credential, provider, endpoint, proxy, and TLS overrides.
It tells Claude Code to ignore provider and endpoint overrides from settings files.
Settings stored in the account folder can still select another credential, such as a gateway sign-in or an `apiKeyHelper`.
See https://code.claude.com/docs/en/authentication#authentication-precedence and https://code.claude.com/docs/en/network-config.


In a plain Terminal or iTerm window, not in a herdr pane, run `mac-token-renew`.
The zsh alias runs this command.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/whoami/mac_fallback_token.py renew
```

1. Approve browser access while signed in to the configured account.
2. Copy the token that `setup-token` shows.
3. Paste the token at the hidden prompt.
4. Press Enter.

The command refuses in these conditions.

- Standard input or standard output is not a terminal, or `CLAUDECODE` is set.
- `TERM_PROGRAM` is neither `Apple_Terminal` nor `iTerm.app`, or `SSH_CONNECTION`, `TMUX`, or `HERDR_ENV` is set.
- `mac_token.gpg_recipient` is missing or has an invalid fingerprint.

The command runs `setup-token` for the configured account.
It passes the pasted token to GPG through standard input.
GPG uses the 40-digit hexadecimal fingerprint in `mac_token.gpg_recipient`.
GPG encrypts the token in a private temporary file.
The command replaces `~/.config/claude/oauth-token.gpg` with one rename.
After `setup-token` starts, the command clears the terminal screen, scrollback, and system clipboard when the command exits.
The `pbcopy` utility clears only the system clipboard.
If a clipboard history app or Universal Clipboard holds the token, clear it there too.
The command prints the account and the estimated end date in the user's time zone.
It estimates 365 days from the encrypted file's modification time.

The relay child holds `CLAUDE_CODE_OAUTH_TOKEN` in its environment.
Any process that runs as the same user can read the variable.

## Account faults

`StatusReading.hand_steps` holds the notes whose cause kind is in `accounts.HAND_STEP_KINDS`: a login, a sign-in, a home or an account note.
The Accounts page shows only the hand steps.
The notes job uses its one stored-usage status read for the Roles samples and for `account_faults.run()`.
Only natedev runs the fault watch.
`account_faults.fault_key()` keeps the words and account names of a note and replaces each other number with `#`, so claude3 and claude5 have different keys.
`~/.local/state/accounts/account_faults.json` holds the time of the last pass (`checked`).
It also holds each fault key with its first read, last read, read count, last alert time, clean read count, and first failed usage attempt.
Alert 75, **Accounts fault**, appears under **Accounts and keys** on the Alerts page.
A fault must stay for `fault_bug.after_minutes` (10 minutes) before the watch alerts the `account-faults` duty holder.
If the usage service is busy, refuses the read, or the read fails, the first alert also needs a later failed attempt.
The alert gives the fault, machine, and start time in the configured time zone.
It tells the holder to check for an open List item titled `Accounts page: <words> on <machine>`.
The holder adds the read to an open item or makes and assigns one item if none exists.
The watch repeats the alert every `fault_bug.repeat_minutes` (1440 minutes) while the fault stays.
A repeat tells the holder to use the same List item.
A hand step for the same cause interrupts the count of clean reads.
After `fault_bug.clean_reads_to_close` clean reads (3), the watch sends one alert with the time the fault went away.
The alert stays active on the Alerts page until all the faults that sent alerts clear.
The watch sends alerts only. The duty holder owns List changes.
If a cleared fault returns, the hold starts again.
Proven login expiry has the cause kind `signed out`, so it is a hand step.
Its step says `Run <label> login in a terminal.`
The status reader sets `StatusNote.login_state_unknown` (`scripts/accounts/status_note.py`, a module with no imports) when a generic probe failure leaves the login state unknown.
The fault watch skips these notes. It also recognizes the old wording in notes without this field.
A note that names the Mac makes no fault while `mac_test.machine_switched_off("mac")` is true.
`account_faults.active()` gives the faults whose last time equals `checked`, for the Accounts page Active faults dialog.
The dialog reads the fault file and shows the last alert time or the time when the hold ends.

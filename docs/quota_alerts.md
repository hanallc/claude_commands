# Quota alerts: the receiver's protocol

Natedev's agent-notes job checks Claude and Codex weekly readings.
`config/agent_notes.conf` sets separate process limits for the notes and quota parts.
The quota part uses the readings that the notes part saved.
Account notes have numbered labels, role lists, live session counts and a `## Live sessions` table.
An account is in use when it has a role or a live session.

## Claude: what happens next

Use the Accounts page's `next` control to set the next move for a Claude group.
The page uses the ordered move log on natedev.
See `docs/accounts.md` for the CLI, holds, and groups with more than one move.

At 2% weekly or below, an in-use Claude account with an uncovered group sends one phone reminder per episode.
For example, the title is “claude3 (units) has 2% left with no move”.
Both next-move reminders use the full account labels and show positive quota below 1% as `<1%`.
The action is “Move it on the Accounts page.”
The reminder has no body.
Only entries that target another account and have readable role history count as coverage.
Entries that cover every group on the account suppress the reminder.
Accounts with only ungrouped sessions send no reminder.
A failed delivery retries at the next check.
A successful delivery ends retries for the episode.
Missing readings preserve the episode.
A known recovery or reset closes it silently.

Natedev sends both Claude quota pushes.
The quota check forecasts when each in-use Claude account will run out of weekly usage.
It divides the weekly percentage left by the hourly usage rate and adds that duration to the current time.
The rate divides the total usage rise by the observed hours in the lookback.
The setting `rate.lookback_minutes` defaults to 60 minutes.
The lookback ends at the current time.
The rate needs a reading at or before the lookback start and a newest reading at most 15 minutes old.
The reading at or before the lookback start can be any age.
The rate includes valid spans on both sides of a weekly reset.
It skips refills and gaps over 15 minutes, including gaps that cross the lookback start.
It also skips spans that start at 100% used or have two readings at 0% used.
The alert needs a positive rate and a known future reset.
The weekly balance used for the forecast must come from the current weekly window.
The quota check sends `quota.claude_expiry` at or below `claude_expiry.alert_percent` if the forecast is before the weekly reset.
The threshold defaults to 10% in `config/showrunners.conf`.
The quota check sends at most one expiry push per account per weekly period.
Scheduled moves suppress the push when they cover every group on that account.
Consumed moves give no coverage.
The push title is `<account> (<roles>) runs out <time>`.
The forecast uses the user's time zone.
The title shows the time alone for today and the weekday and time for later days.
Its action is “Move it on the Accounts page.” The push has no body.
The quota check skips the expiry push during silence or when the Alerts switch is off.
The check saves no attempt for those skips.
An expiry check holds the account lock through reservation, delivery, and rollback.
A check skips the account if another check holds its lock.
A confirmed send failure releases the attempt so the next check can retry.
If a previous attempt exists, the check restores it.
A timeout or output error after the sender starts keeps the attempt.
A new weekly period starts when the reported reset is at least half a week after the reset saved with the last attempt.
A missing reading or a forecast at or after the reset leaves the push available for a later check.
The expiry template requires current approval before sending.

Claude sends no weekly session alert, 30-minute repeat, showrunner relay, `Quota restored:` notice or instruction to start no new work. `/quota_ack` and its acknowledgement state are removed. `/quota_refresh` still refreshes readings when the user reports a reset; routing restoration is recorded in the moves journal without a session notice. A scheduled move consumes its entry when its group selection is recorded, keeps the usual safe shutdown/showrunner notices, and sends no phone alert.

When `claude_credit_accounts` excludes an account, the quota pass checks its current weekly reading.
Numbered account launch preparation uses the same weekly check as the stop.
Native staff restart, producer admission, and both Claude exec paths also use that check.
The bare launcher and the natedev stop read `~/.claude/.claude.json` when `CLAUDE_CONFIG_DIR` explicitly selects `~/.claude`.
The implicit home uses `~/.claude.json`.
If an alternate `HOME` links `.claude` to a numbered directory, the natedev stop checks the alternate home's `.claude.json`.
The launch and its preview report a refusal with the reset in the user zone.
A stale or missing reading permits launch preparation.
Credit use on also permits launch preparation.
The bare launcher skips the quota check when a credential or provider override variable is present.

A zero reading for a known future reset triggers the prepared move check for its groups on natedev.
The move keeps the configured order, hold, and target checks.
A current weekly or 5-hour zero blocks a destination when paid credits cannot cover the move.
A fresh zero also blocks the move when the reset time is unknown and credits cannot pay.
The move check uses the saved Claude balance only when credit use is on.
The queued move stays in place if this check refuses the destination before the selection changes.

natedev uses Accounts stored status to read the Mac's saved weekly readings by login.
It validates each account and weekly window independently.
It uses the newest fresh reading for both the prepared move check and the stop decision.
When observation times match, a reading above zero prevents a stop.
If the Mac usage read fails, natedev uses its local readings and defers Mac stops.
natedev stops verified Claude processes on the exhausted account unless a move covers them.
natedev stops its local processes first.
It sends the Mac the account home, login, zero reading time, and protected sessions through the account command transport.
Both machines need the request format that includes the zero reading time.
A committed selection away from the exhausted account protects the Mac members of that group.
An active move claim also protects its members.
The Mac checks the home and applies the stop. It returns a JSON report.
Before each signal, the Mac reads the saved weekly usage for that login.
A newer reading with weekly allowance causes the Mac to refuse the signal and report the reason.
The Mac uses the Accounts transport rules to validate each window and check its age.
If the Mac gives no confirmation, natedev records the stop as incomplete and retries on the next eligible pass.
Both stops skip processes with an authentication, provider, or network override.
They use the same variable names as the Mac token relay, including `CLAUDE_CODE_USE_FOUNDRY`.
They check only whether each variable is present.

natedev holds the group selection claims until the SSH process for the request exits.
At the local time limit, natedev ends and reaps SSH before it releases the claims.
If a group move holds its lock, the pass defers that group's members while the move can publish its claims.
If the staff record is unreadable, the pass reports the failure once and defers processes with uncertain move coverage.
natedev checks the credit policy again before each stop request.
Each machine checks the login before it sends signals.
Both systems check `CLAUDE_CONFIG_DIR` or the process's default `$HOME/.claude`.
Linux pins the process with a pidfd.
Linux excludes processes that no longer exist or belong to another user.
For an unreadable process, Linux uses the executable link to identify Claude or another program.
If the link is unreadable or identifies Node, Linux checks the command line.
The fallback identifies `node` or `nodejs` as Claude when the script's file name is `claude`.
If the required command line is also unreadable, the identity is unknown.
Linux excludes processes that it identifies as another program.
For Claude or an unknown identity, Linux reports the process as unverified if its home matches or the home check fails.
An unreadable or invalid environment also causes Linux to report the process as unverified.
A readable environment with no home excludes the process.
The Mac verifies the executable with `proc_pidpath` and rejects a full `KERN_PROCARGS2` buffer.
For Node-based Claude, the Mac resolves the script path in the process arguments.
That path must match a verified Claude Code script.
The Mac checks executable candidates from `CLAUDE_BIN`, `~/.local/bin`, each PATH directory, and global npm locations.
The same resolver checks candidates in launch order when a worker starts.
The Mac checks the start time and signals the verified PID version.
The local pass records the process lifetimes before it sends SIGKILL.
Before each signal, the Mac checks its SSH input for EOF without a wait.
natedev logs each reported signal.
The Mac uses kqueue to confirm each exit.
natedev retains unresolved local lifetimes for a later pass.
Claude stops do not start Codex worker cleanup.

Accepted limits for linked implicit homes

- The stop cannot detect a separate mount of `.claude.json` in the process.
- The stop skips a session if its alternate `.claude.json` names a different login from the linked directory.
  Restart refuses that layout, and no tool creates it.

Accepted limits for Mac stops

- A Node process with the matching account home can pass the check if its script symlink now resolves to Claude.
- A move can claim a member during the SSH EOF delay or between the EOF check and the signal.
- The Mac stop misses workers that use an assignment-only `CLAUDE_BIN` outside known install locations.
  The natedev stop and launch refusal still apply.
- The Mac can stop an unrelated Node script at the Claude package path if it uses the account's config home.
  Only our tools write to that path and home.
- If the Mac clock moves backward after it saves a positive reading, the Mac discards it as future-dated.
  natedev can stop workers based on the older zero.
  Both clocks use NTP.

## Claude login reminders

The notes timer checks stored Claude login end dates on natedev and the Mac.
`login_sitting_interval_days` sets the interval between sittings.
Each sitting selects the account with the earliest unreported end.
The push names that account and its unreported ends.
An accepted push marks those dates as reported.
Renewal replaces the old end with a later end in date order.
The timer records when it first sees the later end.
Only the safety reminder can name several accounts.
It covers unreported login ends within three days.
Both reminders respect notification silence. Silence retains each batch under its own key.

## Token notices

The quota check sends one `quota.token_expiry` reminder per token in each configured window.
The default windows start 30 and 7 days before the end date in the user's time zone.
The key `token_expiry.lead_days` in `config/showrunners.conf` contains the day counts as a space-separated list.
Each `token_expiry.<name>.ends` key supplies a token's end date as `YYYY-MM-DD`.
The Mac fallback token gets its estimated end date from its metadata.
If a check misses a window, it uses the current window.
A missing or invalid date adds an anomaly to the log and leaves other reminders due.
Saved Mac expiry attempts still apply to the same token and window.
If two saved attempts refer to the same reminder, the quota check keeps the delivered attempt.

A Mac relay login rejection sends the separate `quota.mac_token_login` reminder.
A later successful relay suppresses the reminder for an earlier rejection.
For the same token, a new reminder requires a successful relay after the claimed rejection.
A check for an older token keeps the claim for a newer token.
Both reminders say “Read the Accounts page.”
Both Mac reminders require a Mac observation from the last 24 hours.

During silence, the quota check skips these reminders and saves no attempt.
The phone sender refuses these reminders if silence begins after the quota check.
The first quota check after silence uses current data.
A clear send failure removes the attempt so the next check can retry.
An unconfirmed attempt can retry after 24 hours if the reminder is still due.
Confirmed delivery ends retries for that window or login rejection.
Each template requires current approval.

## Codex notices

The Accounts page shows the next move for Codex workers.
Use `accounts.py next` to edit the workers queue.
Workers entries have no hold in minutes.
A move to Claude holds until the source account's weekly reset, even if Codex has room earlier.
Entries run once in log order and leave the log after a recorded move.
A refused move keeps its entry.
The workers queue uses the Codex target report from the current pass.
It treats a weekly reset at or before the check time as an unavailable reading.

Above 0% and at or below 2%, Codex can send one phone reminder per episode.
The first pending workers entry suppresses this reminder, even when it targets the current account.
An open scheduled Claude hold also suppresses this reminder.
At 0%, the pass runs the zero-quota check and sends no low-quota reminder.
A pending workers entry or an open Claude hold can stop the default move.
A delivered reminder stays delivered across zero and later readings until the weekly reset.
If the move journal is unreadable, the first workers entry still suppresses this reminder.
The line gives the remaining quota and the default outcome.
For example, “codex2 has 2% left; codex1 next” means workers move to codex1.
It names paid credits only when the account allows them and no other Codex account has room.
With no paid credits and no Codex account with room, the line ends “units work alone next”: no-worker mode starts at 0%.
The reminder is one line (`one_line`): the phone shows the app name as the title and the line as the whole message.
It has no “No action needed.” line and no body.

A pane worker's proved quota refusal marks its pass refused and keeps it open for redispatch after the account move.
The move preserves its native conversation, pane, and terminal.
The launcher reads the transcript before another submission.

The refusal sends one relay to the director of the stopped worker after the refusal is routed.
The relay names the outcome when it is known and tells the director not to rerun the assign command.
The pass stays open, except when no-worker mode started: then the stop of the Codex workers ends it as canceled.
The outcome is one of these: workers moved to an account, workers wait for a reset time, or no-worker mode started.
The caller supplies `--stopped <session id> <worker>`.
Unknown directors receive no message; a waiting follow keeps its continuation.

Zero quota, credits forecasts, Codex-to-Codex moves and unknown-account refusals write log lines without session delivery.
The alert pass still sends phone pushes and the natedev prompt notice and writes move journal rows.
The alert pass records restoration only in `moves.jsonl` as `routed back` or `routing not restored`.
`/quota_refresh` sends no notices.
Showrunners keep no held quota-alert list.
`always` adds recipients to the running showrunners for Claude five-hour notices, Claude no-room notices, and blocked account move notices.

The Codex `5-hour limit:` notice from `five_hour.py` writes one log line per low spell, with its back-above line also logged. The Claude five-hour notice is unchanged: tell the user in one line and change nothing else. Escalation goes to the phone unless the user types in a terminal within 15 minutes.

A Codex notice gives the reported credits and limit-reset count.
Without an account move entry, low quota above zero switches nothing.
At weekly zero, credits on moves workers to included Codex usage before paid credits.
With credits off, workers may also move to another account using its own credits.
A quota refusal requests a move only when the workers account cannot use its allowance or permitted credits.
Login faults and refusals from other homes never route workers to Claude or start no-worker mode.
Their existing notices stay unchanged.
The launcher reports the serving account, refusal time and known window through `agent_notes.py blocked --window weekly|five_hour|unknown --refused-at <aware ISO time>`.
A later reading identifies the window only when exactly one window is at zero.
The refusal record stays saved when the current allowance or permitted credits keep workers running.

A known 5-hour refusal waits when its reset is in the future and less than 20 minutes away.
One log line says `workers wait for <label>'s 5-hour reset at <time>`.
Exactly 20 minutes, a passed reset, or an unknown window or reset causes a move.
The picker excludes the refusing home and chooses the Codex account with room whose weekly reset is soonest, including credits.
The workers role changes through `swap workers`.
A pane move stops a live agent, then resumes its conversation in the same pane.
An active or refused pass receives one resume message; an idle worker receives no text.
The log says `workers moved from <old> to <new>: <old> refused (<window> limit until <reset>)`.
That follow starts `Continue where you stopped.` before held messages when the new home becomes available or its wait ends.
An exited command leaves its rerun to the director.

When no other Codex account has room, the existing Claude fallback changes assignments and its notice names the earliest reset. A failed move to the picked home also opens that fallback; the notice names the failed move and its cause. Owed assignments return when the selected Codex account can work and its refusal has resolved; assignments changed by the user meanwhile stay as chosen. A refusal from an outgoing account changes no role or assignments. A refusal creates no weekly episode. The natedev session shows fallback changes on the user's next prompt.

Each Codex pass fixes one worker selection, identity and checked home's live reading with its observation time. Spare accounts raise no low alert; making one spare preserves its episode until its own quota recovers or resets. Unknown identity preserves episodes and pending holds.

Codex move advice names its account and says `workers move to <picked> when Codex refuses work`, or `no other Codex account has room until <earliest reset>`. Above zero it uses the picker for advice; at zero the account’s credits setting decides whether workers stay or move.

Codex five-hour markers belong to a home's signed-in account and suppress repeated log lines during a low spell. Cleanup still retires queued Codex relays and escalation holds from older versions when the account changes, including when the selected account has no usage window. Unknown identity leaves that state alone. Claude notices continue independently.

A proved turn refusal carries the account that served the native conversation.
An unknown refusing identity opens no fallback.
A release failure or failed reviewer preparation command is not a provider refusal.
Fallback state distinguishes no fallback, an account-owned fallback, and a legacy fallback with an unknown owner.

`~/.local/state/accounts/moves.jsonl` records each transition under an append lock.
Entries share the time, tool, subject, and stable move id.
A workers role write records `requested`; a proved destination resume records success for that worker.
Pane moves record the request, confirmation, or failure by worker staff id and move id.
The request includes the retained terminal.
Failures, waits, wait completion, no room, and renewed room have separate entries.
Readers skip malformed lines, including during duplicate confirmation checks.
Requests omit an unknown `reset`; waits carry a known reset.
Refusal state stays in `refusals.json`, with one all-model record and one record for each model family for each account.
The watcher records “Fable limit” as `weekly_fable`, even when the provider reports a generic weekly rate type.
A Fable account pick or automatic group destination requires room in both weekly windows.
The existing Claude usage response supplies the Fable window as the `limits` list entry with `kind` `weekly_scoped` and `scope.model.display_name` `Fable`.
The usage store saves it beside the all-model weekly and five-hour readings.
The picker skips the account when that window is unavailable or expired.
The watcher claims a fresh read for an automatic Fable move if either weekly window has reset.
Later groups can use that reading if it is fresh and the required windows are current at their decision time.
A usage store failure writes a log line without preventing alerts.
Advice reads the saved store.

`~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py burn --since <ISO> [--until <ISO>]` reports points spent per observed day for each account and the roles it served. It reads `~/.local/state/agent-notes/readings.jsonl` and `~/.local/state/accounts/roles.jsonl`; before 2026-10-13 00:00 UTC, the login in `~/.claude`'s note label identifies historical showrunner usage. From that cutover onward, readings are labeled by account alone, with no role attribution. Historical unit directory selections resolve to the note label of that directory's login before matching readings. An unreadable historical identity refuses the report; it never picks a note label without one. Role changes split the report, including when unit directors share the account in `~/.claude`. Decreases between paired readings measure spend; an increase in remaining allowance starts a new span, so a weekly refill never becomes negative spend. Window edges and role changes within an observation interval divide its spend in proportion to elapsed time. Unobserved time and the interval across a refill contribute neither spend nor observed days. One reading alone gives no rate. `--until` defaults to now; an ISO timestamp without an offset is interpreted in the user's zone, set in `~/.claude/config/user_zone.conf`. The command reads local data and launches nothing.

## Automatic move to Claude

`codex_workers.move_to_claude` in `config/accounts.conf` selects the policy for Codex workers.

| Value | Policy |
| --- | --- |
| Absent | Disable automatic fallback to Claude. |
| `off` | Disable automatic fallback to Claude. This is the shipped default. |
| `on` | Restore the previous automatic move to Claude for live roles. |

The quota pass uses the same setting with both model registry formats.
The config reader warns about an invalid value and tries to recover a committed value.
If recovery fails, the quota pass uses `off`.

`QUOTA_TEST_ROLE` isolates test delivery and child processes for a test role with private `HOME` and quota state.
A role with this marker keeps manual family selection with either setting.

### Manual family selection

An operator request can change the saved family.
With the setting off, an account move queued on the Accounts page still runs, including a move to Claude.
Quota refusal, credits-off exhaustion and recovery keep the saved family.
The pass records and closes each pending legacy family change once.
It keeps the current family, including an operator edit after the legacy change.
The next worker launch reads the saved family.

The account picker can still move Codex workers to another Codex account.
Queued account moves and known reset times remain part of its advice.
When no Codex account has room, no-worker mode starts on the worker account host and the user receives a push.

The phone credit forecast gives the balance and run-out information.
The log can also name an eligible Codex account, a queued move or a known reset time.
The refusal notice names the account that refused work and reports the current work state.
Its action tells the user where to add credits for that account.

The credits-off notice reports the observed wait or pause.
The notice names no destination, because a receipt does not record the account.
A retry checks the current worker and queue state before it sends the notice.

`/quota_refresh` reports the observed account state without sending a notice when the key is `off`.
It keeps the saved family.

## Codex weekly usage at zero

`codex_credit_accounts` in `config/accounts.conf` names the Codex accounts that may spend paid credits. Every other Codex account uses only its included usage. The setting follows the account label, including a numbered account held in `~/.codex`.

At 0% weekly with a future refill, the workers' selected account opens one zero episode. The catalog text is logged once and sent to the phone. A failed phone delivery retries every pass; sessions receive no copy. The separate low reminder remains one phone push per episode; it has no session alert or repeat. A scheduled move to Claude holds until its source reset and prevents the zero policy from undoing the move. A refill, fresh positive reading or selection of another account closes the zero episode silently.

With a workers entry queued, the paid credit title says that the account uses credits until the move.
A known refusal reset makes the workers wait on the current account until that reset.
Retries use the current queue state.

With credits on and no queued workers entry, workers move only to a Codex account with included usage in each window.
A missing 5-hour window means it has not been used.
A weekly window with usage left needs no reset time.
That move sends no alert or move note.
Without included room, workers spend their current account's paid credits.
Each pass checks for included usage; available room causes a move and closes the paid episode without an alert.
A queued move or open Claude fallback keeps control.
The opening notice shows the balance in the title.
With credits off, workers prefer included usage in both windows and the soonest weekly refill.
Only when no account has weekly room can they move to another account's paid credits.
The title of `quota.codex_workers_moved` names the exhausted account and the account that takes the work.
If the target spends paid credits, the title says so.
The pane move stops the live agent before it resumes the conversation.
The request records `cause: credits off`, separately from provider refusal.
Without room, or after a failed move, the pass routes Codex assignments to Claude.
A row whose function has no Claude set stays on Codex and starts no switch.
The Claude workers route file gets a write only when its stored values change.
The pass checks every Codex account at weekly zero with credits off.
The quota pass takes the workers move run lock without waiting.
It skips the stop if the move holds the lock.
It holds the lock until the stop completes.
After it takes the state lock, the pass checks the current time, account, credits setting, and saved weekly reading.
On Linux, the quota pass compares the device and inode of the account home with those of `CODEX_HOME` in the process root.
If the process omits `CODEX_HOME`, the pass uses that process's `$HOME/.codex`.
The process must run Codex or descend from a Codex process on that account.
The ancestry check follows the parent of a wrapper with an empty command line.
It continues past an ancestor whose executable it cannot read due to permissions.
The quota pass scans the process table once.
It pins each match by pidfd and verifies its account home, lifetime, and Codex tree.
It reads the native session identity once per leader for the ownership check.
It skips Claude processes and processes from other users.
It checks all pinned matches before it sends SIGKILL to each verified process.
It reports unreadable processes (with the first PID) when account evidence matches or a Codex executable has an unreadable home.
It reports each signal and each signal or exit check failure.
One `kill_grace_seconds` deadline bounds the wait for exit after SIGKILL.
Each eligible quota pass retries the stop.
Before the first signal for an account, the quota pass checks eligibility again under the state lock.
It saves each leader's lifetime and any session from a writable rollout in `/proc`.
It resolves the account's sessions directory before checking the rollout path.
It records which leaders receive SIGKILL before it waits for exit.
A shared Codex server's rollout does not identify a worker.
Before it sends SIGKILL, it saves the worker session, director, and open pass ID.
After it sends SIGKILL for all accounts, it checks leaders with unreadable sessions in Herdr with the state lock released.
The cleanup cancels only the saved pass ID.
It uses each available worker lock while it reads the worker and pass records.
It keeps requests for workers with busy locks.
The quota pass retains one exit record for each leader whose session it cannot read.
A later pass retries owner lookup even after credits return.
Each worker request tracks exits for its captured session.
New requests require a saved SIGKILL result for the leader. Cleanup keeps the first confirmed capture for each leader lifetime.
Legacy requests use the recorded worker evidence. All requests require confirmed exits for the recorded processes.
The cleanup verifies each worker's account, session, and open pass under the worker lock.
It checks pane evidence for the recorded worker.
An unknown pane keeps the request open. The first attempt sends the saved director one notice that names the pane.
An unknown backend or unreadable pass keeps that worker's request open for a later check.
After the worker check, cleanup queues a report for the saved director.
The notice includes canceled passes and the result and log paths for continuing detached runs.
A kill-only notice uses a separate delivery key.
Quota state retains notices if the report file write fails.
Report delivery starts only after the retry restores all saved notices for that report.
The message service accepts each notice once. A sent or queued notice ends its report retry.
The quota pass retries failed reports separately from cleanup.
Only a zero cleanup result records completion.
The quota pass retries a failed cleanup.
A failed move counts as no room. It writes its `failed` record and no `no room` record.
Assignment changes are live in the same pass, even while a landing holds main. Main gets them at the next notes pass that finds main free.
The notice `quota.codex_workers_stay` is one line: `<account> is empty; we're in self-actualize mode; worker work moves to <units>`.
`<units>` is the Claude account of the units group in the role map.
When the role map cannot be read or has no units account, the line says `the units account`.
With credits off and a workers entry queued, the stop also applies at weekly zero.
A queued entry can leave a worker running and spending credits before the move.
The entry stays queued and the line is `<account> is empty; workers wait for their queued move`.
A failed switch to Claude can send `quota.codex_refused`.
The picker must find no Codex account that can take work before the sender attempts this push.
The existing Claude hold and retry rules still apply.
An episode saved with the older values (`reset`, `reason`, `fallback`) renders with only its account and outcome.
Old outcome words change to the new ones: “work moves to Claude” becomes the self-actualize line, “workers wait for their next entry” becomes “workers wait for their queued move”, and “work could not move” sends `quota.codex_refused`.
The fallback remains until that refill or the selected account recovers.
Turning credits on permits recovery when the selected account can work.
An account with credits off cannot buy room from its credit balance.

While credits are on, an hourly forecast is logged; only the first hourly forecast also goes to the phone, with phone-only retries on failure. It uses decreases in numeric balances from `agent-notes/readings.jsonl`, skips purchases and divides usage by the observed interval. Less than 30 minutes of observation or a newest reading older than 10 minutes makes usage unknown. Whole-credit rounding may report zero use; a missing observation never means zero use. Unlimited and unknown balances are stated explicitly.

The paid-credits opening notice uses `quota.paid_credits`.
While a workers move is queued, every send and retry uses `quota.paid_credits_queued`.
Workers spend credits until the move runs, or wait if credits run out or are turned off.
The episode saves the ordinary notice.
If the queue empties before a retry, the retry uses `quota.paid_credits` again.
The alert rebuilds old notices from the current account reading.
Both notices give the `/tune accounts codex_credit_accounts` command to run in a natedev Claude session.
The command lists the other credit accounts from the live config. If the list is empty, it uses `none`.
Each alert pass reads the current setting.
The first on-to-off change requests the credits-off move once, stops forecasts and repeats no opening alert.
No-worker mode starts only when the workers account is exhausted and `accounts.pick` finds no other account with allowance or permitted credits, except at weekly zero with credits off, where a failed move counts as no room.
Unknown capacity cannot confirm exhaustion.
At weekly zero with credits off, a failed move counts as no room, so it can start the mode.
On the refusal path, a failed move alone does not start the mode.
Starting the mode sends the no-capacity notice.
The weekly-zero path starts its account stop before the notice. Other paths start the worker stop with the notice.
Capacity recovery ends the mode without a timer or delay.
An off-to-on change is recorded in the episode, so a later on-to-off change acts again.


Replay checks defer entries when their journal cannot be read or decoded. An undecodable final line with no trailing newline is skipped with a log naming the file; an undecodable middle line still blocks. Rows are appended as complete encoded lines. See `docs/accounts.md` for the engine guards and install order.

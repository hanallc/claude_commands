# Claude and Codex accounts

## Which account am I on?

The status line's first row shows its current staff assignment and path; its second row shows this session's account label. To print it:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/whoami/account.py
```

`/whoami` shows Claude accounts used by local live sessions, omitting unused Claude accounts. Before this machine cuts over, its legacy `~/.claude` login is also included. It also shows every Codex home; with multiple homes, the home in use is marked `(workers)`. It does not identify this session's account.

## Preventive login sittings

The first sitting is Tuesday, November 17, 2026, at 07:00 PST.
`login_sitting_interval_days` in `config/accounts.conf` sets the interval between sittings.
Each sitting selects the account with the earliest unreported login end on natedev.
The reminder includes only the unreported end dates for that account.
When all stored ends are reported or no dates are available, the sitting sends no reminder.
If the timer misses a sitting, it processes only the latest sitting.

For the selected account, follow these steps.

1. Sign out of claude.ai in the browser.
2. Sign in as that account.
3. On natedev, run `/login` in a Claude session on that account.
4. On the natedev Accounts page, select **Read now** to read the latest stored dates.

A new login appears after natedev's next usage read.
In `config/agent_notes.conf`, `parts.notes.interval_seconds` sets the interval for scheduled notes updates, which read usage.
The Logins card shows the account, machine, login end, and action for each reported date.
A renewed login leaves the Logins card. The page hides the card when no login is due.

A token refresh does not extend the server end date.
The timer records when it first sees a later stored end on natedev.
The new end enters the reminder list in date order.
The time from the observation to the new end gives the remaining login lifetime at observation.

The safety push covers unreported ends within `login_safety_margin_days` of expiry.
Only the safety push can name more than one account.
Both reminder types respect notification silence. Silence retains each batch under its own key.
The timer retires a reminder batch when every end date in it has changed.
It keeps a batch with a date that still needs a reminder.
Natedev runs the login reminder checks and sends the reminders.

## Trusted worktrees

Run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py trust` to trust the configured folders in all Claude homes.
`trust.folders` in `config/accounts.conf` defaults to `~/worktrees`.
Separate paths with a colon. Leave the value empty for no folders.
New account seeds use the same list. The command preserves other settings and permissions.
It reports each home independently and leaves trusted files unchanged.
It uses the account home lock and a blocking kernel lock for config publication.
The publication lock has no time limit or retry settings.
The kernel releases the lock when its holder exits.
The command acquires the publication lock once for each home.
Reading, preparation, publication, sync, and cleanup run under that lock.
The command rebuilds a changed file before publication.
It never opens a session.
`copies.py clone` inherits source trust from any Claude home and records trust in every existing account file.
Clone removal deletes the complete project entry for its exact recorded folder key in every account file.

## Every account in one table

Open Hana console, Accounts to see the accounts board.
The page refreshes every 15 seconds.
The **GitHub access** card shows machines that need attention.
If a current check shows that a machine is locked, run `github-warmup` in a terminal on that machine.
If a check is late, the card shows its age and marks access as unknown.
A local check is late after 15 minutes.
A check on the other machine is late after three configured intervals.
The timer checks the other machine at the configured interval while the saved check shows a current unlock.
Otherwise, the timer waits at most five minutes between attempts.
If access ends soon, the card shows the end time and days left.
The board's `next` column shows the first queued account for each group.
The terminal table shows upcoming moves under the table and before the problems.
It uses the exact group text from `accounts.py next list`.
An empty queue shows `Upcoming moves: none`.
On the Mac, the role-map reply supplies the list and saves it in the role-map cache.
Stored and offline reads use the saved list without another SSH call.
Without a saved list, the terminal shows `Upcoming moves: unavailable; natedev unreachable`, and the `next` column shows unavailable.
Run account operations in a terminal with `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py`.

Open Accounts with `?view=move-form` to use the profile pilot.
Set `ACCOUNTS_PROFILE_PILOT_REGISTRY` to the absolute path of the pilot listener's registry to change the defaults of test members only.
On the designer or reviewer row, select **Move** to change the default model and effort.
The model sets the family. The next job uses the new default. A running job keeps its model.
**Role moves** shows the result and any publication warning.
A pilot save changes only the pilot registry.

For roles with a group, **Move** on the installed registry restarts each live session that uses the role default.
Select **Next** in the Accounts table or **Move** on the matching Role profiles line.
For a group of test members, both controls open the same form after the pilot data loads.
When the roster has no group members, **Next** opens the account form.
The Role profiles **Move** control still opens the shared form with an empty member list.
If the pilot data is unavailable, **Next** shows the read error and opens the account controls.
If a group has a live member, **Next** opens the account form immediately.
On the pilot registry, a request from the Role profiles line applies only to test members.
Select **Move** on a test member line to move that member.
Search **Model** for a Claude or Codex model and select the effort.
The form dims accounts that cannot run the selected model.
If the selected account cannot run the model, select a compatible account before you save.
Selecting an account in the other family selects that family's default profile.
For Fable, the list shows the Fable percent left.
Keep the current profile and select an account in the same family to move only the account.
A profile move saves the family, model, effort, and destination account together.
Choose Now, the destination account's weekly reset, or a percent of the all models or Fable quota.
For a scheduled move, the account list offers destinations that the account queue accepts.
The queue checks capacity when the move is due.
A temporary lack of capacity, a busy staff row, or an account note read error keeps the move pending.
A lasting destination error, such as a removed account note, ends the move before it starts.
After a destination reset, the queue refreshes that account's quota before it checks capacity.
The move stays pending until a reading from after the reset is available.
The reading can omit the next reset time. A reading for an expired window does not qualify.
A group percent trigger reads the account selected for the group.
A member percent trigger reads the member's current account.
Fable timing is available only when the source account is Claude.
The queue can store a profile move to a Codex account for any pilot group.
The queue host saves the registry host and path with the request.
The registry host runs the **Now** controller with that registry when the move is due.
The refusal watcher starts a separate systemd user service for due profile moves.
The service continues after the watcher job ends.
The watcher skips the start if the service is active.
If `systemd-run` is absent, the watcher starts a detached process.
The next watcher pass reads the receipt and marks the move complete.
Open **Queued profile moves** to see pending requests and terminal refusals after a restart.
The row shows the reason when a move remains pending.
Select **Cancel move** before the controller accepts the request.
Cancellation clears the pending reason.
Run `accounts.py next list` to find the keys for set-aside profile rows.
Use `accounts.py next remove profile-moves <key>` to remove one of these rows.
**Move** shows the current model, effort and account. The start time is **Now**.
A failure or pending message opens the window only when the message is a button.
When **Save** is unavailable, the Move window shows the short reason above **Save**.
Hold the pointer over the short reason to see the full reason.
**Save** closes an unchanged member window without a request.
If the current account of a running Codex worker has no capacity, **Save** needs a selection.
On a test role row, **Move** shows the saved **Next** setting when it uses the program of that role.
The message beside **Next** of the workers opens the **Next** window.
Select the same values to continue an open move.
For a same-family move, the controller verifies the destination account before it publishes the new profile.
An open request can resume publication from the verified account.
After an interrupted worker **Save**, **Saved** means the stored settings match the request.
The row columns show the current session. **Not moved** includes the reason.
A new **Save** leaves an idle worker stopped. An open move with an unconfirmed continuation can cause **Save** to resume the worker.
A paused member stays paused while the controller publishes the profile and account pin.
**Resume** finishes publication when the receipt is on the local host and names the same registry.
After publication, **Resume** starts the member with the new profile.
If the receipt is missing, is on another host, or names a different registry, the member stays paused.
If you restore the original profile, the form restores your account and timing choices.
Review the test members and select **Save**.
The role preview also lists live members of the selected role. The profile move applies to test members.
For a scoped account move, each member keeps its own profile.
Accounts marks a saved override on its member line and shows **Remove** on that line.
A saved profile supplies settings for the next start.
Select **Role moves** beside **Moves** to see one line for each request.
The window shows pending moves first, then the latest results.
A second move of the same role has its own line.
A repeat of a pending request keeps the same line.
Select **Clear** to remove one finished request from the log.
Select **Clear all** to remove the finished requests that the window shows.
The **Role profiles** table shows the current status for each row.
The `profile_publication.peer_timeout_seconds` setting limits the time to read a profile publication from the other listener.

The terminal status table lists the numbered Claude and Codex accounts.
The table includes accounts without a login.
`~/.claude` is the shared config home and has no account row.
The legacy `~/.codex` has a row only while it holds a login.
An empty numbered Codex home has no row when `~/.codex` holds its note's login.
Usage reads use the home that holds the login.
A noted account without a usable home has a `not set up` row when no home holds its login.
Each role has a separate row.
The first role row shows the account's values.
Later rows show only the role and its counts.
The text table puts counts in the Role cell, such as `units ✓ 21 (busy 5, idle 15, paused 0, exited 1)`.
A role appears on each account where its members run.
`✓` marks its selected account, including when it has zero members.
An account with one role or no role keeps its existing row.

Hover over **used / hour** to see where the rate comes from.
The tooltip shows **Whole last hour**, **No rise in the last hour**, **Partial data**, or **Last known good**.
**No rise in the last hour** means that a slow account had no whole-point rise in the last hour. The rate then counts from its last rise.
After a role changes accounts, the page can use the last known rate from the previous account.
As readings arrive, the page gives more weight to the measured rate.
The **empty at** cell uses the displayed rate and a current weekly balance.
The cell uses the time format of **weekly reset** and the color of **left** in its row.
When paid credits are enabled and Codex has a current weekly balance of 0%, both forecast columns use credits.
If the forecast reaches or passes the weekly reset, the tooltip says which balance lasts until the reset.
A forecast for today shows only the time, even after the weekly reset time.

In a terminal:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py status
```

| Column | Shows |
| --- | --- |
| Folder | The account folder. |
| Label | The account's label. A named Claude folder keeps its own label; a Codex home shows the label of its login's note. |
| Role | One observed role per row, with activity counts. `✓` marks its selected account. |
| Weekly left | Percent of the weekly window left. A dash when the account has no weekly window. |
| Weekly resets | When the weekly window resets. |
| On credits | Codex only: `yes` when a window is used up and the account's credits now pay for the work. |
| Credits left | Codex only: the credit balance, or `unlimited`. |
| Read | When those numbers were read. |
| Login ends | The Claude login's server time limit in the user's zone. A dash means unknown or Codex. |

The `workers` row shows the Codex account when Codex is the default program for workers.
When Claude is the default, the row shows the named Claude account if the route remains valid and the account exists.
Otherwise, the row keeps the Codex selection.
The session counts include workers that still run on other accounts.
When no worker account has capacity, the Accounts page shows zero worker sessions, but `accounts status` still counts running workers.

Each Codex account can stay signed in in its own home. The shared role map on natedev selects the Codex account for workers. An unset workers role refuses the launch. It does not select `~/.codex` as a fallback. A caller's `CODEX_HOME` does not change the `workers` role. Signed-in spares get usage readings too; their notes stay inactive and raise no quota alerts. Freestanding Codex sessions keep their own process home.

Times are in the user's zone setting (`config/user_zone.conf`). The numbers are each account's last good reading: the usage service refuses many reads, so the two-minute updater saves each one it gets, and an account with none in the last 10 minutes is read once more. `unavailable` means no reading is held for a window that is still open. Credits older than ten minutes show `stale since <time>` rather than a balance. The board fetches stale Codex readings itself on both Linux and the Mac; `--stored` makes no live usage request. Each Codex login has one row, even when two homes hold it; duplicate-home problems still name the homes. The Read cell shows the last good read. A `*` marks a failed latest attempt. An old read also shows its month and day, such as `10-17 20:15 EDT*`. One footnote per failed account gives the cause and the next step. Its reading time includes the month and day when it is not from today. It names the last usage attempt time, or says "the attempt time is not recorded". It does not promise when another read will run. A good read clears the star and footnote. The default table shows accounts and upcoming moves; `--detail` also shows unknown entries. Lines under the table name failed checks and MCP servers that differ from `~/.claude`.

`status --json` prints `{"accounts": [...], "upcoming_moves": [...], "problems": [...]}` from the same readings as the table, in the same account order.
JSON `problems` matches the text board's problem lines, including shared-home repair lines.
JSON removes only the `* ` footnote prefix.
`upcoming_moves` contains the rendered upcoming move lines, including the heading.

Each account has `label`, `tool`, `roles`, `selected_roles`, `role_counts`, `sessions`, `weekly_left_percent`, `resets_at`, `login_ends_at`, `credits`, `use_credits` and `read_at`.
`login_ends_at` is an ISO 8601 UTC string, or null for an unknown date or a Codex row.
`Login ends` uses the same date format as `Weekly resets`.
The usage reader takes this date from `claudeAiOauth.refreshTokenExpiresAt` in the metadata it already loads.
Claude Code reports the same value as `loginExpiresAt`.
A token refresh does not extend this server time limit.
`tool` is `claude` or `codex`.
Roles include observed members and selected roles with zero members.
`selected_roles` identifies the selected account independently.
Codex roles are `workers` or `spare`.
Each `role_counts` entry gives the local count for the role at the same index, as `{busy, idle, paused, exited, total}`.
`sessions` lists each locally observed member once as `{"session": "<native session id>", "state": "busy|idle|paused|exited"}`.
The list uses the same classified results as the local role counts, without another pane read.
Claude sessions use their session-record state for busy and idle counts.
A unit or showrunner without a live session counts as exited on its selected role account.
Absent units use the units account; absent showrunners use the showrunners account.
`agents status` supplies no separate paused or exited state for these rows. Paused therefore stays 0.
Native Codex workers use the shared conversation snapshot and one herdr agent status read.
Each process supplies its account through CODEX_HOME.
Absent Codex workers do not count.
Workers count only while live; paused and exited stay 0, and total equals busy plus idle.
A role with no reported members has zero counts; `spare` has a null entry.
Missing readings are null.
Reset and read times are ISO 8601 UTC strings.
Credits are a number, `"unlimited"`, or null.
Claude has null credits and `use_credits: false`.
Codex `use_credits` is true only when `codex_credit_accounts` in `config/accounts.conf` names the account.

On the console Accounts page, Claude credits show the reported credit use and any available USD balance, spend, and limit.
The **resets** column shows available Fable resets for Claude and available reset credits for Codex.
A dash means the count is unknown.
Set `claude_credit_accounts` in `config/accounts.conf` to `all` or to a space-separated list of labels.
The default is `all`. Use `none` for an empty list.
Use `all` and `none` alone. Saves reject mixed or invalid values.
If the live value is invalid, the reader reports it and leaves credit use on for every account.
The Enabled switch changes this setting for one account.
When you disable one account under `all`, the switch saves only the remaining local Claude labels.

The JSON has no login or folder fields. `--json` cannot be combined with `--detail`.

The accounts board orders its columns as account, left, role, busy, idle, paused, exited, total, resets, credits, enabled.
The Models card below the accounts board counts the same sessions by full model ID, effort and role.
The Models card uses the model and effort from the visible Claude footer first.
If the footer is hidden, Herdr upkeep uses the last complete answer from the same Claude session and process.
The `unknown` row counts sessions with missing model or effort evidence.
Select a Models header to sort its rows.
Use a model swatch to add or change its `model.<id>` color in `config/statusline.conf`.
Each role has a separate row with counts from the machine that reads status.
The first role row includes all account values.
Later rows show only the role and its counts.
For example, `units` can have a busy count of `3`, followed by `showrunners` with `2`.
Spare counts are blank.
Running Claude session records supply `busy` during a turn.
A record with the `shell` state also counts as busy.
Claude Code writes `shell` when the turn has ended and a background command still runs.
Other running Claude sessions count as idle.
A missing messaging socket does not make a running Claude session count as exited.
A unit or showrunner without a live session counts as exited on its selected role account.
Live process account settings take precedence over saved launch accounts.
The Mac reads those settings through the kernel, without a subprocess for each member.
A live member with an unreadable account remains unattributed.
The detail view uses the same count snapshot as the main table.
Missing activity counts as idle only when native evidence proves that the session runs.
Worker displays read staff rows and panes through `worker_panes.observe` with one staff snapshot.
Open workers show their panes and status; stopped and closed workers retain those states.
Unknown process evidence keeps its pane and reason; incomplete observations keep their reasons.
Neither state proves that a worker stopped or disappeared.
An unreadable staff record produces a problem, not an empty worker list.
Codex shell counts remain unknown and blank.
The last row sums the local counts across all accounts and roles.
An unreadable local Claude registry makes the Claude counts and the total `unknown`.
Narrow panes preserve the order and the total row.
JSON retains `credits_in_use`, `read_at`, and `read_ok` for other consumers.
The board has no `in use` or `read` column or fact.
Failed reads and old readings appear in Problems.
The dot stays red until the account has a current reading without a read failure.

The board, `status`, and `status --stored` count only local sessions.
Each read checks local session records, saved launches, staff membership, and worker observations once.
The reader does not save the counts.

For each JSON account, `role_counts_by_machine` uses the local machine name as its only key.
That key maps each assigned role with known counts to `busy`, `idle`, `paused`, `exited`, and `total`, in that order.
The map omits `spare` and roles with unknown counts.
The board and text table use `role_counts` in role order.
For `spare`, `role_counts` contains `null` and the table leaves the count cells blank.

The JSON field `session_inputs` lists the files and directories that the board watches.
The board checks local processes every ten seconds.
A dead process disappears from local counts even when no file changes.
The reader skips damaged launch entries and retains valid entries.
A failed refresh retains its watches and retries on the next tick.
An unavailable local staff record supplies no group membership.


Each problem below the table uses this form: `<home or account>: <what is wrong>; <cause>; <step to fix it>`.
Accounts Problems hides pane launch warnings.
The record at `~/.local/state/accounts/launch_warnings.json` shows the first time, last time, and number of reads for each warning kind that day.
A detached sender reports each warning kind to the `account-launch-warnings` duty holder once per UTC day.
The sender formats the time in the user's configured zone.
Each status read retries pending reports, including reports from earlier days.
An MCP server difference uses one line for each account, server, and direction.
It counts only projects that differ from the same project in `~/.claude`.
For example:

```text
claude2 turns brp off in 3 projects where ~/.claude does not: ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py mcp-repair claude2 brp
```

The home scope counts as the project `~`.
Both files use the same `~/.claude` project as the baseline.
The final command makes that server match the baseline in every differing project.
It writes atomically and preserves the file mode.
It keeps a `.claude.json.mcp-backup-<time>` beside the account file.
It preserves other servers and account settings.
The read-only `mcp-projects <account> <server> <off|on>` command shows those paths before a repair.
JSON `problems` matches the text board's problem lines, including shared-home repairs.
JSON removes only the `* ` footnote prefix.
A direct folder or sign-in check replaces the empty-row summary for that cause.

A login with no account note has one line that names the missing note. The line asks for the account's login. Problem lines use account labels and never print a login.

A reserved test-domain login has its own cause. For example: `~/.codex: test sign-in is stored; a test wrote ~/.codex/auth.json at 2026-10-29 01:14 UTC; delete ~/.codex/auth.json`. The time is the file's modification time in the user's zone. Reserved domains include `.invalid`, `.test`, `.example`, `.localhost`, `example.com`, `example.net` and `example.org`, including subdomains. Status prints no account-note step for a test sign-in. It deletes nothing.

Each Claude group with no account has a note: `units: not configured; the role map selects no account; run accounts.py move units <claudeN>` (or `showrunners`). A configured group has no such note; its account has the group in the Role column. The JSON `problems` list has the same notes.

`status --stored`, with or without `--json`, skips live usage requests and network or host discovery.
Session counts use local session records, saved launches, staff membership, and worker observations.
The command uses local process checks and shows saved readings regardless of age.
`read_at` records the reading time.
Natedev reads the local role map; other machines read `role_map_cache.json` without SSH or a cache write.
Stored mode reports no problem for a usable cached map.
Without a usable cache, roles are empty and `problems` names the missing map.
Other commands keep their role-map fetch and cache behavior.

Without `--stored`, a role map that cannot be fetched or read from cache refuses status with an error on stderr and exit 1, for both the table and JSON.

No Mac job reads account use, renews a Claude login or completes an account move.
On the Mac, the `account-usage` launchd user agent runs `agent_notes.py usage-only` at login and every 30 seconds.
Each run saves the GitHub unlock state of the Mac when `github_unlock_remote_read_minutes` has passed since the last save.
After a failed read of natedev, the job saves the state and reads natedev again when five minutes have passed.
The command `scripts.whoami.github_unlock publish` does the same work.
Natedev owns the account notes, quota alerts, login renewal and account moves.
A command that you type on the Mac still works. It gives the same text as on natedev.

A process that cannot reach login credentials reports `credentials unavailable
in this session`. This is not a failed usage read: it keeps the last good
reading, its time and its outcome. An SSH read cannot turn a good account's
Read cell into a failed attempt. With no previous reading, usage stays
unavailable until a logged-in desktop refresh can read it.
A readable credential entry without a token requires a session or manual login.

Natedev's `agent-notes` job runs `scripts/maintenance/agent_notes_job.py`.
Notes, quota warnings, refusal moves, crash recovery, phase-note
pruning, login renewal reminders and the vault commit each run in a separate process.
The job reads each interval and time limit from `config/agent_notes.conf` on every run.
The other parts continue when one part runs slowly or fails.
The quota check reads the notes after the notes process exits.
The vault commit runs after the writers exit.
The job retries failed parts and normally waits for each successful part's next interval.
Each 30-second check reads the saved weekly windows in `usage.json`.
A weekly reset makes the notes and quota parts due once each.
If the job cannot read the file, it uses the normal intervals.
A failed or timed-out part fails the job.
Completion times and the job lock live in `~/.local/state/agent-notes/job/`.

The notes part reads only numbered Codex homes such as `~/.codex1`.
It starts no app-server for `~/.codex` and saves no report for that home.
The shared sessions directory stays under `~/.codex`.

The notes timer keeps the original reading times.
Each pass counts sessions from the local roster only.
The timer saves reports without credentials in `~/.local/state/agent-notes/timer-usage.json`.

The notes timer subtracts two `parts.notes.interval_seconds` intervals from the `usage_stale_minutes` limit in `config/accounts.conf`.
It reuses a reading only while its age is below that limit after subtraction.
A reused reading never becomes stale before the next normal pass.
The quota part uses the full age limit.
The timer reads live usage on every pass if the notes limit is zero or less.
The setting `usage.fast_read_percent` in `config/agent_notes.conf` sets the low quota threshold. The default is 10%.

A weekly reset after the last reading requires fresh usage even for an inactive account above the low threshold.
The reset ends the normal wait after a completed Claude read.
The timer keeps the delay after HTTP 429 and protects reads in progress.
The timer reads live usage when an active account has weekly or five-hour quota at or below the low threshold.
For each queued move, it checks the selected account against the higher of the low threshold and the move percentage.
Claude moves use the weekly quota for all models or Fable, as the entry specifies.
The timer uses the named Claude account for workers when the route is active and the first default profile uses Claude.
Otherwise, it checks the selected Codex account.
An unknown source or reading, an unreadable queue, or a due reset requires a live read.
The timer also reads live usage after a login or selection change, on explicit refresh, or when the cache is missing, damaged or expired.

A new Claude refusal refreshes usage
before placement when a new refusal needs a decision. It does not repeat the notes pass.
An unchanged refusal already requested, cancelled, continued or assigned to a group
does not refresh usage. A failed refusal refresh reports one line and keeps placement
and the watchdog running with stored readings.
The Codex blocked-command path keeps its own immediate live read.

For a readable Claude directory with a stored subscription type, the live usage pass
uses its on-disk login and plan and sends the stored OAuth token to the usage endpoint.
It skips `claude auth status`. A missing identity or subscription type keeps the CLI
check, so plan labels stay the same in `/whoami` and the notes. Standalone account status reads keep their
auth-status check. Each Codex home keeps one app-server for its
initialize, account and usage requests during a live pass; no server starts on a
reused pass.

## Starting a session

Run these in a terminal:

| Command | Account |
| --- | --- |
| `claude` | The configured showrunners account, through `accounts.py exec showrunners`. `accounts.py exec claude` starts the default `~/.claude` home. |
| `claude1` | claude1 |
| `claude2` | claude2 |
| `claude3` | claude3 |
| `claude4` | claude4 |
| `codex` | Use the configured workers account through `accounts.py exec workers`. `codex update` updates the shared install on both machines. |
| `codex1` | Use codex1. `codex1 update` updates the shared install on both machines. |
| `codex2` | Use codex2. `codex2 update` updates the shared install on both machines. |

The shell commands `codex`, `codex1`, and `codex2` start interactive Codex without the background program.
`codex queue` and `codex remote-control` cannot reach these sessions.
Outside Herdr, these local sessions have no pane report or daemon thread.
The roster cannot list them, and `send.py` cannot reach them.
Even `codex1 resume <id>` gives the roster no delivery route outside Herdr.
A start with `--remote` keeps its server.

In a shell without these aliases, use the commands below.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude3
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec showrunners
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec codex1
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec codex2
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec workers
```

Every `accounts.py exec` loads the launch folder's shell through `scripts/lib/nix_env.py` before it starts the agent or terminal supervisor.
The helper finds the nearest `.envrc` at or above the current directory.
With no `.envrc`, the caller's environment stays in use.
If the helper returns no usable environment, the command prints one anomaly and uses the caller's environment.
If the helper cannot import, the exec command reports the error and exits 1.

The launcher finds the executable on the loaded shell's PATH, then in `~/.local/bin`.
The search skips scripts that invoke `nix_env.py` or `lib.nix_env`.
If the search finds only wrappers, the launch fails.
The launcher restores the caller's `HOME` after the shell loads.
It then applies account variables, so the folder cannot change the selected account.
Claude labels and groups pass arguments to `claude`.
Numbered labels set `CLAUDE_CONFIG_DIR` to their numbered folder.
Launch preparation refuses a numbered account with credit use off and a fresh weekly reading of 0% for the current window.
The refusal names the account and shows the weekly reset in the user zone.
A stale or missing reading allows the launch. Credit use on also allows the launch.
Run `claudeN login` to sign in to that account without the credit check, which applies only to model starts.
Native staff restart and producer admission check the selected Claude home before Herdr starts it.
`exec claude` uses `~/.claude` and removes inherited account, remote-memory and OAuth-token overrides.
It does not select a group.
`exec --bare claude` keeps the caller's Claude home.
Both exec paths apply the same refusal when the home maps to a numbered account.
Put `--probe` before the label: `accounts.py exec --probe claude3 -n check-idle` sets `CLAUDE_PROBE_SESSION=1` for a probe session.
Its shutdown record has `probe: true` and `alerts: "none"`.
Restart and move preserve the marker.
A direct `send.py --to user` from that session sends no phone push.
The weekly credit check does not refuse a probe on a numbered account, because login renewal needs that start.
Thus `accounts.py exec --probe claudeN` starts at 0%, also from `scripts/accounts/hello.sh`.
It still refuses `exec --probe claude`, which uses the default home.

`scripts/accounts/hello.sh <claudeN>` starts a throwaway probe session on that account, sends hello, prints the reply and exits. It needs no prompt; an allow rule covers it.

For `codexN` or `workers`, normal launches pass arguments to `codex` and set `CODEX_HOME` to the account's home. The shell aliases use these launchers. The `codex` alias uses `exec workers`. `--probe` applies only to Claude accounts.

When the first argument is `update`, the launcher uses the shared `~/.codex` install without account checks. The local update uses the terminal and receives the remaining arguments. It then updates the other machine through SSH with a 600-second limit. Each machine gets one version or failure summary line. An unreachable machine shows `unreachable; run codex update there`. The command returns zero only when both updates and version reads succeed.

Configured groups select accounts for Claude unit, showrunner, and producer launches.
Until the producers group has a selection, Claude producers use the showrunners account.
Codex showrunners, unit directors and producers use the workers account.
Set a group with `agents move units|showrunners|producers claudeN`.
An unconfigured group refuses with that command.
Explicit launch overrides must name the configured account.
New launches retain the selected account and model in herdr pane launch records.
A resumed Claude unit, showrunner or producer uses the account that `--to` names, and keeps it until its group moves.
Without `--to`, it uses the account that it keeps, or its group account.
Each selected account uses its resolved account folder and the shared memory directory at `~/.claude`.
The launch removes an inherited OAuth token.
Commands accept numbered accounts and launch groups; `default` refuses.

### Memory on a named account

A session on `~/.claudeN` starts with two variables: `CLAUDE_CONFIG_DIR=~/.claudeN` and `CLAUDE_CODE_REMOTE_MEMORY_DIR=~/.claude`.
The aliases, unit launches, and `/agents restart` set both variables.

The second one is why memory writes do not ask. Claude Code saves a memory file without asking only when no link sits in the file's path, and `~/.claudeN/projects` is a link to `~/.claude/projects`. With the variable, the session uses `~/.claude/projects/<project>/memory/` itself, the folder every account shares.

- A session with `CLAUDE_CONFIG_DIR` alone requests permission for each memory write ("… which is a sensitive file").
  This check runs before allow rules.
  Restart the session through an alias or `/agents restart`.
- A session started before this change keeps asking until it is restarted.
- The variable is not in Claude Code's public documentation. After a Claude Code update that brings the prompt back, check it first: in a scratch folder run `claude3 -p --permission-mode default` and ask it to write one `.md` file into the memory folder its prompt names.
- Memory that a custom subagent keeps in its `local` scope is stored under `~/.claude/projects/<project>/agent-memory-local/` in these sessions, not in the project's `.claude/`.

## Log out and in

Each directory holds one login. `/login` or `/logout` inside a session changes it for every session using that directory.

`~/.claude` stores shared configuration and projects, rather than an account. Renew a login inside its numbered folder. `$HOME/.claude.json` remains the seed for new folders and the MCP baseline; setup copies project trust entries without the login.

To renew or fix a named account, start its alias, then `/login` as that account. For claude3:

```sh
claude3
```

```text
/login
```

A logout in a unit director's session stops every unit on that account.
After login, use Hana console, Accounts to check that every directory matches its label.

Historical `default`, `~/.claude` or `~/.codex` records use their own login or a dated cutover entry in `~/.local/state/accounts/accounts.json`.
A cutover applies to earlier records for the same tool on that machine.
These records stay unresolved until they have evidence from the same period.
A resolved resume uses the numbered account's folder.

## Move a session

In this terminal:

```sh
agents move <session-id-or-exact-name> <claudeN> [--dry-run] [--why "<text>"]
agents move <worker> <codexN> [--dry-run] [--why "<text>"]
agents move units|showrunners|producers <claudeN> [--dry-run] [--why "<text>"]
agents move <Claude-role> <Claude-role> [--dry-run] [--why "<text>"]
agents stop-move <units|showrunners|producers>
```

A move stops the selected session and resumes its conversation in its herdr pane on the target account.
The resume message explains the move and the retained workers.
For a Codex worker, name the Codex account of the `workers` role.
For a worker with an open change between Claude and Codex, name an account of the new program. The move finishes the change on that account.
Worker account moves use the pane procedure below.
Only local tabs are in scope; run the command on the other machine for its sessions.

Each member prints one result line with its resumed account and pane, or its failure.
`agents move` delegates to `accounts.py move` and returns its result unchanged.

A single session is found by id, then exact name.
A move outside the group account prints that the member returns to the group account at its next resume or restart.
Ambiguous or unknown sessions return an error.
A session already on the target returns success.
When another operation holds its row, the session skips the quota check and the move waits for the row.
A group move selects its account for future launches, then moves each live member on another account once.
The `producers` move also resumes eligible stopped Claude producers.
An empty group still selects its account.
Missing showrunner registrations are named with their repair command.

Use `agents move units showrunners` to swap the accounts of two Claude roles.
The same command also accepts `producers` as either role.
Both accounts must pass the normal group move checks.
The command saves both selections before it moves any member.
The roles move in parallel.
The swap releases any role locks it holds before it waits for a quota check.
Each role releases its lock when its part of the swap ends.
Use `agents stop-move ROLE` to stop either role as soon as the host saves the swap.
The other role can continue if its own selection and move batch remain current.
It prints the source and target account for each completed role.
If the command hands a member move to a background process, it reports the move as active.
If a member move fails or the member list is incomplete, both selections stay in place.
Repeat the command on the same machine while both selections are current to retry unfinished members.
Wait for any active move to finish before you retry.
After both roles finish, the next swap starts a new move.
If the host reply is lost, the command checks both selections before it reports the result.

The Accounts page shows a Moves card while a move runs.
Use **Close** on the card to hide it. The move continues.
The Moves icon shows a dot and the number of running moves in its title.
Open the Moves dialog to see each running move's progress in the result column.
Use **Show** in that row to open the full card again.
When the move ends, its row shows the result and **Clear**.
The card expires 10 minutes after the move ends.

Use `agents stop-move GROUP` or the **Stop move** button in the Accounts page Moves view.
Both stop the running moves for the group.
Only moves for a group selection can stop this way.
Members admitted before the stop finish their move and resume.
The command waits up to `group_stop_drain_seconds` in `config/accounts.conf` for batch results.
The command reports members that have yet to resume as still resuming.
If the Mac batch is still running, its result appears on the Moves page when it ends.
The Mac renews its host registration until it reports the result.
The host expires an inactive registration after `remote_group_registration_expiry_seconds`.
If the Mac process ends before it reports the result, Stop can report it.
The command restores the prior group selection if the move still owns the current selection.
Stop pauses automatic completion until a new selection.
Stop removes a canceled scheduled move from the queue.
The Moves view lists the members that moved and the account of each member that stayed.
Use **Move the N back to ACCOUNT** to move the members that completed the stopped move.
**Move again** starts the retry on the machine that ran the batch.

A fresh exhausted weekly or 5-hour window refuses the move when credit use is off or the target has no usable credit balance.
A missing or stale usage reading permits the move with a notice.

`--dry-run` changes nothing. It uses the lightweight session listing and prints each selected name/id, source account and planned target. It starts no stop or resume.

## Picking an account

Automatic moves choose an account with room.
The ranking chooses the soonest weekly reset, then the most weekly allowance left, then the account label.
A caller can keep the current account while it has room.
Run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py placement --explain` to see each account's readings and selection reason.

Claude accounts have room until they have an unresolved provider refusal for the work's model family. A model family refusal (for example Fable) blocks only work of that family; work of an unknown family treats it as a block. The `producer`, `unit`, and `showrunner` rows in `[roles]` set the default families in `config/models.conf`. Without an account move entry, low and zero percentages do not move a group or remove room. Readings rank accounts: units use the soonest weekly reset, breaking ties by most weekly left; showrunners use most weekly left. A group with an account move entry waits for its head; refusal fallback runs only when that group has no entry. Completing off-target members onto its already-selected account still runs; if fallback finds no destination with room, the group keeps its account and the existing no-room notice names the earliest reset. Codex still uses fresh allowance and credits.

natedev holds the role map for both machines.
Under `~/.local/state/accounts/`, `groups.json` holds Claude groups, `accounts.json` holds worker selection, and `roles.jsonl` records changes.
On the Mac, `write_role_map(change)` sends writes to natedev through SSH with the reason, cause, and move ID.
A refused write leaves the local selections in place.
On the Mac, `read_role_map()` fetches the map once per command and saves it in `~/.local/state/accounts/role_map_cache.json`.
When natedev is unreachable, the command uses the saved map and reports its time in the user's zone.
The command refuses when it has no usable saved map.

`groups.json` stores explicitly selected group accounts. A manual group move, a refusal move or an account move entry writes it; selecting one group leaves the other unconfigured. Both groups may use the same account. Changes append `{at, group, label, why}` to `roles.jsonl`; historical burn skips these group entries. Launches, status, `accounts.py placement --explain` and the refusal watcher never initialize missing selections. Status and previews print `not configured`, and the watcher moves no member of an unconfigured group.

`exec unit`, `env unit` and `role unit` use the units account; `role showrunner` and new showrunner launches use the showrunners account. The legacy `unit` configuration key is ignored; `set-role unit` and `swap unit` refuse. Codex workers retain their own role.

New units and showrunners retain account and model information in their herdr pane launch records.
Group launch resolution accepts `--account` or `--config-dir` only when it agrees with the selected account.
Promoting a unit uses the configured showrunners account.
The watchdog resumes a Claude unit on the units group account.
It resumes a Codex unit on its pinned account, or on the workers account when it has no pin.
A record-driven unit recovery can use its source account when the selected destination cannot launch.
The recovery records the fallback reason.

## Adding an account

The wizard sets up natedev only. Run one command in a terminal on natedev.

```text
new-account claude8
new-account codex3 <login>
```

If the command is unavailable, run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/new_account.py claude8`.
Use `new-account --dry-run claude8` to preview the steps without questions, sign-in or changes.
Run the same command without `--dry-run` to continue at the first open step.
If a commit or push fails, the wizard stops and gives the reason.
If the GitHub keys are cold, run `github-warmup`, then run the wizard again.

### Claude on natedev

1. **Folders** — The wizard prepares `~/.claudeN`.
2. **Browser** — Sign out of claude.ai. Sign in with the new account. Press Enter.
3. **Log in** — The wizard runs `claude auth login` with `CLAUDE_CONFIG_DIR` set to the new folder.
   It stops if another home or note has that login or another home changes its login.
4. **Account note** — The wizard writes the login to the account note for the footer.
5. **Settings** — Approve the missing permissions in `~/.claude/settings.json`. The wizard commits the changes and pushes main.
6. **Config** — The wizard adds the footer color to `config/statusline.conf`, commits the change and pushes main.
7. **Rebuild** — Approve the aliases in `modules/linux/shell.nix`. The wizard commits and pushes the changes. Approve the rebuild on natedev.
8. **Check** — The wizard checks the account directory. Check the account row in Hana console under Accounts.

### Codex on natedev

1. **Account note** — The wizard uses the login from the command.
2. **Folders** — The wizard prepares `~/.codexN`.
3. **Log in** — Sign in to chatgpt.com with the new account. Press Enter to start `codex login`.
4. **Rebuild** — Approve the Linux aliases and the rebuild on natedev.
5. **Check** — The wizard checks the Codex home.

The wizard never shows a token or a secret. A step that the user refuses stays open; the wizard does not do it another way.

A new Codex account stays spare until you run `accounts.py swap workers codexN`.

### Manual setup on a Mac

Use a terminal on the Mac. Replace the example label with your account label throughout.
For Codex, make sure the account note is available on the Mac first.

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup <label>` with the actual label.
2. Sign in to claude.ai or chatgpt.com in the browser with the new account.
3. Run the matching command in the Mac terminal.

   ```sh
   env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR="$HOME/.claude8" claude auth login
   env CODEX_HOME="$HOME/.codex3" codex login
   ```

4. Add the matching alias to `modules/darwin/shell.nix` in the nixos checkout.

   ```nix
   claude8 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec claude8";
   codex3 = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec codex3";
   ```

5. Run `rebuild` on the Mac.

## Setting up a new directory

For claude3, run in a terminal:

```text
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup claude3
```

1. Start `claude3` in a terminal.
2. Run `/login` as claude3.
3. Check Hana console, Accounts.

Setup links shared content to `~/.claude`.
It reports existing real files or directories and keeps them.
Login stays separate for each directory.

## Setting up a Codex home

Create an account note with its login first (`~/rust/hanadocs/agents/codexN.md`). For codex1:

```text
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup codex1
```

Setup creates `~/.codex1` with mode 0700 and links existing shared entries to `~/.codex`: configuration, hooks, instructions, skills, rules, plugins, sessions, archived sessions, the session index, history and the model cache. It reports real files or directories that prevent a link. Sign-in and Codex's home state stay separate; setup never links or copies `auth.json`.

Setup refuses without changing files or printing a sign-in command when another home already holds the account's login, because two homes on one login break token refresh.

Before printing the command, setup waits for Codex to finish indexing the shared sessions and answer its startup request. An interrupted first start can block later starts for 15 minutes, followed by the remaining index work; setup retries servers that exit unanswered and waits up to 20 minutes. If the limit is reached, rerun setup. A table row saying Codex did not start names the same repair command.

Run the printed command in a terminal and sign in as codex1:

```sh
env CODEX_HOME="$HOME/.codex1" codex login
```

Keep `env CODEX_HOME` on that command so it runs the binary directly and the login stays in the numbered home; workers always use their mapped account. Do not sign in to the shared `~/.codex` home.

Open Hana console, Accounts to see the new home's row.
It shows `spare` until selected for workers.
Run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py check codex1` to check the home directly.
Problems name missing or broken shared links, the wrong login, or a login held by another home.
Terminal status with `--detail` also lists unknown entries.
Keep each login in one home; two homes on one login break token refresh.

The repository's hook installer keeps a linked `hooks.json` and adds missing hooks to its target, so numbered homes continue to share `~/.codex`'s hooks.

## Swapping the Codex workers account

One account serves every unit's Codex workers, including the `codex exec` fallback.
The updater, 5-hour watcher, `/whoami`, and accounts board follow that role.
Run `~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py role workers` to read it.

```text
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py swap workers codex1 --dry-run
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py swap workers codex1
~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py swap workers codex2
```

A swap reads both usage windows and the credits before it changes the role.
An unknown usage reading prints one anomaly and permits the move.
A Codex swap also moves active local Codex showrunners, unit directors and producers unless they are paused.
Each session resumes the same thread on the target account.
Pane workers move under their worker locks.
A worker already on the target account is not moved, and its pane stays as it is.
A move changes only the account. The worker keeps its family and the model, effort and tier of its saved launch.
An idle worker closes its pane only when the shared close check allows it.
The check keeps the pane open for a held dispatch lock or a live launcher.
An account move stops and resumes a worker with a live detached run on the target account, including an idle worker.
The detached run continues without interruption.
The preview and resume text name each run, its result record, its log, and the command that reads them.
Result delivery follows the worker's stable staff ID to its current session.
If the worker cannot receive the result, delivery uses its holder.
A live detached run still prevents a new assignment.
It also keeps the pane open while a submitted pass awaits completion.
Every finished pass needs its dispatch DONE at the end of the last transcript turn before its open pane can close.
This proof permits closure when herdr still reports a working agent.
Without a dispatch pass, the last transcript turn must end with the agent's final reply.
Unavailable transcript evidence keeps the pane open and reports its reason.
A later message removes that proof.
Closing the idle pane writes no move journal row.
The next assign starts the worker on the group account. It resumes the conversation only for the same run and phase.
A busy worker or a kept worker stops at the shell before its conversation resumes on the target account in the same terminal.
A stopped worker with a held dispatch keeps its terminal.
A closed worker with an active dispatch resumes its conversation in a new pane.
An active or refused pass receives one resume message.
A group move has nothing to do for a closed worker without an active dispatch.
A move of one such worker from Accounts saves the account for its next assignment.
The last dispatch supplies the role; a missing role prints its reason and starts no replacement.
A held worker lock or unknown evidence leaves that worker unchanged; unrelated proved moves continue.
The preview and the move both refuse a held worker lock with `dispatch lock is held`.

A failed target resume permits one source resume only after fresh evidence proves that no target process owns the conversation.
The output reports the failed step and the source resume result.
An already running target stays running; the move starts no source beside it.
A completed rerun prints one `unchanged` line, exits 0, and sends no restart notice.

A swap prints `Workers moving <source> → <target>:` and one showrunner · unit · worker → target line per worker.
A worker interrupted during its turn adds `, interrupted and resumed`.
Each failure keeps its worker name and reason; other workers continue and the selected role stays changed.
`swap workers --dry-run` uses `Workers would move` without stopping workers or changing roles and history.
`move workers <target> --dry-run` lists idle panes that would close, workers that would resume, and refusals with each reason.
The preview lists each eligible Codex showrunner, unit director and producer with its target account.
A kept pane adds `kept open: <reason>;` before its resume preview.
It adds one count line for workers with nothing to move.
For Codex, both preview and move require the target to match the workers role.
A different target refuses with `workers role is <role>; run accounts.py swap workers <codexN> to select it`.
The swap preview can show a new target without changing the role.
Claude worker moves keep the requested Claude label.
In a group move, a closed worker without an active dispatch and a worker without a current session have nothing to move.
A worker already on the target also needs no move.
Moves and previews omit workers of the other family.
An assignment reuses an open worker only when its process uses the selected account home.
The check uses `CODEX_HOME` for Codex and `CLAUDE_CONFIG_DIR` for Claude.
An unreadable environment permits reuse only for a worker whose pass is active in the current run.
A different account follows the existing close checks, stop, and resume in the same pane.
`set-role workers codexN` selects future launches without the swap's usage check or notices.
Role writes preserve other selections; `unit` and `workers` history share `~/.local/state/accounts/roles.jsonl`.

### Account availability

An account with no usage or credits needs a different target, credits, or its reset.
Unknown or expired usage needs a fresh reading.

## Automatic Codex moves

A workers next entry blocks provider-refusal and credits-off fallback moves.
Without a workers entry, a provider quota refusal moves workers to the selected Codex account with room.
Low quota above zero changes nothing; weekly zero on an account that may not spend credits also requests a move.
A known 5-hour reset less than 20 minutes away waits once, with its reset time in the notice.
An unknown window or reset, a passed reset, or exactly 20 minutes remaining causes a move.
The selected home becomes the `workers` role through the `swap workers` path.
Pane workers resume their conversation and active or refused pass on that account.
The notes job writes the role and starts worker moves in their own process before it returns.
The request stays pending until that process ends.
If the process stops early, a later notes pass starts it again.
An already running target stays unchanged during a retry.
The process confirms requests for its final target and marks other requests `failed` with `superseded by <label>`.
Each worker row records its own move result.
A worker refusal does not keep the group request open.
The next assign moves a refused or stopped worker to the selected account, so a lasting anomaly cannot cause endless group retries.
One detached unit handles all targets without overlapping moves.
Direct Codex worker moves use the same runner and read the selected role before each worker.
A Codex worker move skips a target that may not spend credits and whose stored reading has no included usage left. The worker stays, its row records the reason, and the group request fails with the same reason.
Claude worker moves use the same run lock and retain the requested Claude label.
It reads the selected role before each worker and checks it again before it ends.
A role change causes another pass over workers that need the new account.
Pending work survives a role change while that unit exits.
A failed start leaves the request pending for the next notes pass and sends the existing blocked-entry notice once.

Codex workers never move to Claude by themselves. Only a workers move that nate sets changes the family.
When no Codex account has room, the workers stay on Codex, no-worker mode goes on, and the notice names the earliest reset.
A failed move to the selected home also starts no-worker mode. The notice names the failed move and its cause.
A failed pane move during a workers move to Claude is recorded, and the next quota pass still runs. The notice says the family changed and names the workers that did not move.
Recorded refusals override saved percentages.
The moves journal at `~/.local/state/accounts/moves.jsonl` separates a requested role change from each worker's confirmed resume.
It also records waits, failures, and renewed room.

## Automatic group rules

The Accounts page shows the next move for each selected group.
Use its `next` control to set the first move for a Claude group.
Natedev stores the ordered moves for Claude groups and Codex workers in `~/.local/state/accounts/next_moves.json`.
Use `accounts.py next` for workers, holds, and changes to later entries.

```sh
accounts.py next add units 1 claude4 --hold-minutes 30
accounts.py next add units 1 claude2 --hold-minutes 30
accounts.py next add showrunners 1 claude4 --hold-minutes 30
accounts.py next add showrunners 0 claude2 --else claude4
accounts.py next add workers 1 codex2
accounts.py next add workers 1 claude
accounts.py next list
accounts.py next move showrunners 1 2
accounts.py next remove units 2
accounts.py next add units 1 claude3 --at 1
accounts.py next add units 1 claude2 --hold half-point
accounts.py next hold units 1 half-point --expect 1 claude4
```

The list shows showrunners, units, producers, and workers in that order. Positions start at 1 within each group. Position 1 runs next; an empty log prints “nothing set up”. `move GROUP N M` moves position N to M, `remove GROUP N` removes it, and `add … --at N` inserts at positions 1 through the group’s size plus 1 (omission appends). Edits preserve other groups’ order and internal entry identities; ids are never shown or accepted in these commands. The Mac forwards group positions to natedev, which resolves and edits them under the watch and log locks; install both machines together. A head change immediately clears the displaced head’s hold and notice keys, so the new head starts its own hold on a later pass; an unchanged head keeps its hold.

Only the Accounts table has a `next` column after the role color swatch.
Selected Claude groups show their first target, or `none` when the group has no entry.
Press the arrow button on a selected Claude group line to choose its next account.
The menu marks the current target.
Choose **No next move** to remove the first entry and show the next queued target, or `none`.
The choice replaces the group's first entry or adds one.
For a new entry, the dialog reads `move.next_percent` from `config/accounts.conf`.
The default is 0%, with no hold.
Selected Codex workers show their first target, or `auto` when no entry exists.
Use the arrow button on the selected workers row to edit the move.
Other lines show a gray minus icon.
Selected lines show `unavailable` when the next moves cannot be read.

`agent-notes` considers only the first entry per group.
Later entries wait until it records and removes the first entry.
A later pass can then process the next entry.
Later Claude entries keep no hold during that wait.
Use `--else claude4` to try claude4 when the first target cannot run.
Repeat `--else` to add more targets in order.
The list shows `showrunners 1: at 0% → claude2, else claude4`.
The move uses the first target with room and records the entry as done.
A due first entry stays queued when none of its targets can run.
It tells showrunners once when the blocking reason changes.
Blocking reasons include missing or stale readings, low quota, and unresolved quota refusals.
The current account counts as usable, even with low quota.
A due Claude entry that chooses the current account prints `unchanged` and leaves the queue.
The example holds units at 1% for 30 minutes, then moves them to claude4.
It holds them again when claude4 reads low, then moves them to claude2.
Both groups can use the same account.
The table shows `units` and `showrunners` on separate rows for that account.

`--hold-minutes N` accepts a finite, nonnegative duration.
An omitted duration or zero moves the group immediately.
`--hold half-point` estimates the time to use another 0.5 percentage point on the selected account.
The hold uses the rate shown on the Accounts page. The rate includes usage from all groups on the account.
The key `rate.lookback_minutes` in `config/accounts.conf` sets the window to 60 minutes by default.
The window ends at the current time.
The rate includes valid spans before and after a weekly reset. It excludes the refill span.
The destination account’s rate excludes restart costs until `rate.restart_usage_report_delay_minutes` (5 minutes by default) after the last moved session restarts.
For a role that moved recently, the rate can use the last known rate from its prior account.
The Accounts page can combine these two rates.
The Claude expiry push uses the same rule for valid spans in the whole lookback.
The hold uses the 40-minute default when no positive rate is available.
One point per hour gives a 30-minute hold. The estimate rounds up to whole minutes.
The list can show `showrunners 1: at 0% → claude2, hold half a point (≈30 min)`.
With no pace history, it shows `hold half a point (40 min default: no pace history)`.
The Mac uses the list that natedev renders from its selection and readings.
`next-read` returns JSON.

The first fresh low reading starts an aware clock and stores its resolved duration and source with `account`, `at`, `move_id` and `percent` in `refusal_watch.json`’s `auto_move_holds`. Restarts and later pace readings leave that duration fixed. A fresh high reading clears it, while stale or missing readings leave it alone. A selection change (including away and back) or percent change clears the clock. Legacy holds without a duration resolve from their entry’s fixed minutes and retain their original start time. Legacy reset progress is ignored and dropped on the next state write.

Once started, the list shows those stored minutes and their source: “hold half a point (34 min at 0.9 points/hour, 12 min left)”, “hold half a point (40 min default: no pace history, 12 min left)” or “hold 30 min (12 min left)”. Time left rounds up to whole minutes; after expiry it reads “hold over” until the runner can move. Unstarted, stale, legacy or non-head entries show the current estimate instead: “hold half a point (≈30 min)”, the 40-minute default above, or “hold 30 min”. Both machines print natedev’s rows; the list after `next add` and the `next hold` reply use the same forms.

An empty list does not read watch state. If that state cannot be read or parsed, the command reports one anomaly and shows the unstarted rows.

`next hold GROUP N half-point|MINUTES [--expect PERCENT TARGET]` changes only that entry’s hold mode, preserving its identity and position. A different mode clears its started hold under the watch and log locks before writing the list; the same mode keeps it, so retrying after a lost Mac reply preserves elapsed time. Other entries keep their holds. With `--expect`, a shifted entry refuses without changing either the log or holds. Always run `next list` immediately before a guarded update and copy its percent and target: listed percentages read back exactly to their stored values on both machines. On refusal re-list, and never recreate an already-consumed entry. Do not undo a mode change with another `next hold`: its cleared elapsed hold cannot be restored. Install natedev and the Mac together before writing any half-point entry. Workers refuse both hold modes.

The quota pass and the refusal watcher on natedev check local Claude accounts.
One lock permits one probe at a time on each machine.
Each caller reads saved usage and attempts after it takes the lock.
They normally wait an hour between quiet probes for a missing or expired login token on each account.
A weekly reset after the last attempt permits one early probe.
A stale login leaves the last weekly reset time in `usage.json`.
The probe has a 120 s limit.
After a probe that ran, the same pass reads and saves usage, also when the probe ended with an error status.
A probe at the weekly limit ends with an error status but renews the token.
The renewal is a success if the usage read then finds a current token.
A good reading, a held read and a read refused with status 429 each show this.
The pass does not read usage when the probe reports an expired login or when the `claude` program is missing.
On natedev, the quota pass reads the clock again after renewal and checks the saved usage before it sends Claude reminders.
The refusal watcher reads the clock again after renewal and checks due moves in the same pass.
Test roles and dry runs skip probes.
Both callers store attempts in `~/.local/state/accounts/login_renewals.json`.
If a probe fails and blocks a move, the usual relay sends the blocked line to the showrunners.

Status asks you to start a session when the login token is missing or expired and no probe result is available.
It does not ask this while a successful renewal is newer than the last read attempt.
A generic probe failure shows the probe time and leaves the login state unknown.
The unknown login state is excluded from the fault count.
Status and the Accounts page show `Run <label> login in a terminal.` for a past login end or an explicit probe expiry.
Status retires an earlier probe expiry when it sees a later login end that is still in the future.
A queued move refreshes the target after its usage reset under the usual rules.
If a missing or expired token already blocks the move, the notice shows a login step only when expiry is confirmed.
The move check uses the login end from the live sign-in check as evidence and leaves the probe record unchanged.
Each HTTP error of the Claude usage service adds one record to `~/.local/state/agent-notes/readings.jsonl`.
The record holds the time, the account label, the HTTP status and the wait time from `Retry-After` in seconds.
`retry_after_seconds` is `null` when the answer gave no usable wait time.
The label is `unknown` when no account note has the login.
No code uses the saved wait time.

The Accounts page and launch check can use a newer weekly reading from the shared account note.
They require an exact reset time in `weekly_usage_resets_at` to tell if the weekly window is still open.
The shared note keeps fractional seconds in the observation time.

Account launches and renewal probes find Claude on PATH, then in `~/.local/bin`, and start its full path, including terminal relaunches; Codex account launches use the same search.

Entries require fresh readings, room above the first entry's threshold, and no unresolved target quota refusal for the group's model family.
The watcher also checks the destination's current weekly and 5-hour usage before it records the choice.
The entry stays queued if included usage is gone and the destination cannot use paid credits.
A group that already moved this pass waits.
Recording the group choice removes its entry under the log lock.
Recorded `auto: <id>` history prevents a repeated move after an interrupted queue write.
Each member uses the shared stop and resume path, with one result line.
`refusal_watch.py --dry-run` changes no homes, choices, log, or hold state.

Workers entries target `codexN`, `claudeN`, or bare `claude`, without `hold_minutes`.
A numbered Claude target sets the account for new registry workers on both machines.
The role map keeps the target until another move changes it.
The Mac uses its last saved map when natedev is offline.
A launch reports an error when no usable map exists.
Bare `claude` keeps the caller or showrunners account.
An enrolled showrunner uses the worker account for read-only helpers.
Before enrollment, built-in Claude helpers use the parent session's account.
Only the first workers entry runs on natedev, before the zero policy.
The selected account needs a fresh reading at or below the entry's percentage.
A move to a different Codex account needs a fresh reading above the threshold and no unresolved quota refusal.
A move from Claude can return to the selected Codex account. The swap checks its live capacity.
A failure before the selection changes keeps the entry queued.
A Claude pane move failure after selection records the failure and lets later entries run.
The watcher tells showrunners once when the failure reason changes.
Automatic queue moves for units, showrunners and producers record cause `auto` and reason `auto: <id>`.
A Claude worker refusal move records cause `refusal` and initiator `automatic`.
Each session attempt has its own `move_id`, with a request and one confirmed or failed outcome.
The request uses the session process account as its source.
Saved launch settings cannot replace the requested destination account.
The notes timer delegates moves to a detached batch before it stops any session.
The quota pass itself moves the Claude workers and waits for the result.
Each session moves at once, even if it owns a live build step, a queued run, or a verify call.
A typed `copies.py run` or `verify.sh` call of a staff session is detached, so it keeps running and keeps its queue place (List 1079).
The resumed session must do its other interrupted work again.
The batch records each outcome when its resume and existing stay observation finish.
A failed resume uses the existing move failure report to tell the showrunners.
Blocked notices use the current queue head and target at delivery.
Each notice addresses a session once, even when its name and ID both select it.
A blocked or unfinished group move also sends one urgent message, alert 82, to the `move-faults` duty holder. The phone gets no alert.
For units, showrunners and producers, a queued move that waits for its trigger sends alert 82 too, if it cannot run and its account becomes low.
Alert 82 goes out once for each queued entry while its cause stays the same. If the cause changes and comes back after `move.alert_repeat_minutes`, alert 82 goes out again.
It names the sessions only if the pass has read them.

The named Claude account determines the workers entry when the first default worker profile uses Claude and the account selection remains active.
Otherwise, the selected Codex account determines the entry.
Only a Codex trigger requires a known future weekly reset for a move to Claude.
After a queued move to Claude, the default stays Claude until the next operator move.
Status detail shows the queued move to Claude with cause `by hand`.

If no entry uses the named Claude account as its trigger, a refusal on that account can move all Claude workers.
The watcher selects the Claude account with room and the earliest weekly reset.
It keeps the default profiles and any entry with a Codex trigger.
If no account has room, the duty holder receives alert 82 once per cause.

A workers entry delays automatic Codex moves for quota, provider refusals and credits.
Without an entry, the workers first move to included Codex usage at weekly zero when available.
With credits on and no included room, the workers stay and spend their paid credits.
With credits off or after a Codex refusal, the workers use the Codex account with room and the earliest weekly reset.
If no Codex account has room, no-worker mode stops Codex workers and prevents new workers from starting.
Each director does the work itself.

If the journal append fails, the pass saves the move result for retry. A refused workers swap saves its failure before attempting the journal append; pending rows must reach the journal before replay checks can consume entries.

Both engines read recorded entry IDs before they run entries.
An unreadable workers move history preserves the queued workers entry and the workers role.
The Claude engine reports an unreadable move history and continues.
Journal writers append each complete row with one write and retry a short write.

Install this version on both natedev and the Mac before adding the first workers entry: older readers reject a log containing workers entries. Verify rollout with a scratch home.

A move checks the target's usage before it selects the account or stops a session.
Stop and resume failures print one reason.
Account preparation anomalies print one line and do not block the move.

The watchdog reads current unit names, parents, sessions, and folders from staff.
It checks the liveness of the unit's program, Claude or Codex, before recovery.
Recovery starts after one observation pass.
Unknown liveness prevents a second session copy.
The watchdog saves the pending job before it starts a detached recovery service.
The child reads the current staff session before it calls `stop_resume.resume`.
The child keeps the program of the unit, Claude or Codex, and uses the configured account for that program.
A later pass reads the result and reports a failed resume.
The watchdog keeps the result until a fresh observation confirms the session state.
Live sessions receive nothing.
The watchdog sends no showrunner notices.
A failed restart after an account move sends alert 82 to the `move-faults` duty holder. Its command names the target of the move. A failed restart without a known move sends one phone push.
Historical jobs remain keyed by session id in `~/.local/state/accounts/unit_watchdog.json`.

## Automatic Claude moves

Watcher inventories read live sessions and `staff.json` membership. They neither collect nor read a desktop snapshot. Maintenance now runs through the separate agent-notes job; a `--dry-run` still writes nothing.

The refusal watch checks the latest local transcripts of top-level sessions and Claude workers.
The first queue entry controls moves for units, showrunners and producers.
Without an entry, a refusal can move the group.
An ungrouped session moves alone in its local Herdr tab.

On natedev, the watch can request a move for all Claude workers on their named account.
A queue entry with a Claude trigger controls that move.
An entry with a Codex trigger stays in the queue.
The watch saves the request for the next quota pass, which runs every 120 seconds.
The pass discards the request if the workers use another account, except after an interrupted move to the selected account.
If a move fails or misses a worker, the duty holder receives alert 82.

The board and group moves share one staff member list. Each live member uses its process account. Timer registrations do not decide membership. Absent registration targets are checked separately.

The watcher waits once per session and reset when a five-hour reset is less than 20 minutes away.
The worker group waits until the continuation succeeds.
For units, showrunners and producers with a queued entry, the watcher waits for any known refusal reset.
After the reset, it continues the session on its current account.
With an unknown reset, the group waits for the entry.
Without an entry, the watcher moves the group through the same stop and resume procedure as a manual move.
If no account has room, these groups receive one notice until a reading changes.
The duty holder also receives alert 82 once per account, refused window and group selection.

`scripts/accounts/refusal_watch.py --dry-run` reports decisions without changing anything. For a live proof, `--assume-refused '<session id or name>' weekly|five-hour [--reset-in <minutes>]` holds a refusal in memory for that owner and runs once. The proof changes neither the account refusal nor other sessions’ picks. The optional reset affects its wait decision, not stored account usage. Add `--proof-group <probe id>…` to move exactly those probes together, without touching real groups. The stop-and-resume API returns the resumed account and pane, or one failure reason.

Account status with `--detail` shows session accounts, the workers account, pending continuations, and the last ten move entries.
Each entry shows its outcome and its `refusal`, `credits off`, `auto` or `by hand` cause.
Hand moves never inherit a stored refusal.
Group selections keep their transition and reason across member retries.
Each session attempt has its own `move_id` and cause.
A session already on the target writes no move entry.
`Codex work routing:` lists historical assignment routes from the move journal.
The first line names both groups.
Table role cells show their selected accounts.
A member still on its old account shows as `moving`.

## Low-quota alerts

When an in-use Claude account reaches 2% weekly and a group on it has no account move entry, the phone receives one reminder per episode: set up what happens next with natedev. Each queued entry covers its group while its replay history is readable, also when the queued move cannot run. If entries cover every group on it, nothing is sent. Failed phone delivery retries; successful delivery never repeats until recovery or reset opens a new episode. Claude sends no session quota alert, restoration notice or instruction to stop starting work. `/quota_ack` is removed; `/quota_refresh` still refreshes readings. Codex also gets one phone reminder per low episode above 0% and at or below 2% when no workers entry targets another account. At 0%, the default move is handled in the same pass and no reminder is sent. A reminder already delivered stays delivered across zero and subsequent readings until that weekly reset. An unreadable move journal makes coverage empty. Codex sends one relay to the unit director whose worker stopped for quota, even if the phone alert fails. The relay says that the pass stays open, names the outcome when it is known, and tells the director not to rerun the assign command. An unknown director receives none. Waiting follows keep their continuation and receive no message. Zero, forecast, five-hour warnings and other refusal details are logged without session delivery. Phone pushes and the natedev prompt notice remain.

Readings and refusals rank move destinations; they never replace a configured launch account. A launch with no configured group refuses without writing the group file.

## Codex account numbers and credits

A Codex number names the home that holds its login, which can be `~/.codex`.
The account note identifies that login.
A home with no named note is shown by its folder.
Both tools accept only numbered account names.
Legacy stored `default` values read as numbers on their next normal write.
Historical move entries use evidence recorded at the time, or show `home account unresolved`.
Setup creates `~/.codexN` when no home holds that account.

`codex_credit_accounts` in `config/accounts.conf` names the Codex accounts that may spend paid credits. Every other Codex account is off. A `/tune accounts codex_credit_accounts` change is live on both machines at once, before main has it, and starts the quota pass at once; a refused main change keeps the new value live and says so. With off, an exhausted weekly or 5-hour window makes the account unavailable even with credits. At weekly 0%, workers first move to another Codex account with room when no workers entry is queued. With credits on, workers move only to included usage, and that move sends no alert. When no account has included usage left, workers use paid credits, with one phone notice and hourly forecasts. Each pass checks for included usage again. A move to that usage closes the paid episode with no alert. With credits off, workers prefer included usage, then another account using its own credits. When neither is available, the workers stay on Codex until the earliest refill, no-worker mode goes on, and the Codex workers stop. When an account has room but the move fails, no-worker mode goes on, as with no room. When the setting names the account again and it has a credit balance, no-worker mode goes off. Only the first forecast goes to the phone. See `docs/quota_alerts.md` for delivery retries and unknown forecasts.

Account notes use numbered filenames such as `claude1.md` and `codex2.md`.
Each note has a `role` list and a `sessions` count from the local roster.
A failed roster read reports one anomaly and sets the derived count to zero.
Existing session rows remain under `## Session history`.
The updater does not read them as current staff facts.
Legacy spaced labels remain accepted as input.
Notes list by tool and account number.


The account picker does not select a numbered home without a matching account note.
Status names the folder and missing note.
An explicit Claude launch does not require an account note.

### brp registration at login

The `claude-brp-mcp` login job registers brp only at local scope in existing `~/rust/hana`, `~/rust/nateroids` and `~/rust/bevy_brp` checkouts, for the shared Claude home and each numbered home. It removes user-scope brp registrations so other projects do not inherit the server. The setup check verifies those same local registrations. A correct registration is left untouched.

## Account configuration

`config/accounts.conf` defines the account limits, timeouts, sizes, ages, and hold durations.
The scripts read each value when they use it through `scripts/lib/conf.py`.
Install the file in `~/.claude/config`, or select a folder with `CONF_DIR`.
A configuration change needs no build.
An explicit `CONF_DIR` is authoritative and has no repository fallback.
Without `CONF_DIR`, a missing file or key uses the repository's `config/accounts.conf` before Git recovery.
An invalid present value retains the validated Git recovery path.
The file also defines the default notes folder and the home NixOS repository.
A leading `~` uses `HOME`; `AGENT_NOTES_DIR` still overrides the notes folder.
Account creation and account checks use the same notes-folder helper.
Each process reads the configured notes folder once.
Start a new process after a notes-folder change.
Missing-note instructions name that folder.
The refusal pass reads the usage age once and passes it through account selection.

See the [account design](as-built/accounts.md) for types, invariants, shared settings, and machine-local settings.

### Published settings order

`config/settings-orders.json` records the save order of settings published to `main`.
Each top-level key names a `config/*.conf` file without its extension.
Each nested key names a setting in that file.
Its value is a positive integer sequence number.
A missing entry has order zero.
The publisher uses these numbers to keep an older pending save from replacing a newer published save.

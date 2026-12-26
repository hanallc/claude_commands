# Shutdown and restart

## Process-group signals

`scripts/lib/process_group.py` owns process-group signal validation.
`check_process_group(pid)` requires an integer greater than one and refuses the caller's own group.
It also refuses booleans and mock values.
`send_process_group(pid, signum)` validates before the sole raw `os.killpg` call.
Callers handle `ProcessLookupError` when the group has ended.
Shell callers use their checkout's helper through `scripts/lib/py`.
The helper returns exit 3 for a missing group and exit 2 for refusal or failure.
`test_process_group.unguarded_group_signals` checks Python references, embedded scripts, and shell commands for unguarded signals.
`run_process_group(command, timeout=..., cwd=..., env=...)` runs a command in its own group and returns its text output.
It waits up to the timeout for the command to exit, then stops the whole group.
After a timeout it stops the group and raises `subprocess.TimeoutExpired` with the output.
In a `deferred_stops` region, a signal ends the wait, but it does not interrupt the start or the stop of the group.
On macOS, a group that holds only its exited leader gives a permission error, which the stop accepts.
Output goes to temporary files, so a helper process that keeps the output open cannot delay the result.
Bytes that are not UTF-8 decode as replacement characters.
`stop_process_group(process)` sends TERM, then KILL, to the group of a `start_new_session` child and closes its pipes.
Every headless Firefox and Chrome run starts with `run_process_group`, or with `Popen(start_new_session=True)` and ends with `stop_process_group`.
On macOS the gate has no subreaper, and its group kill does not reach a browser group when it stops a module during a browser run.
The Node proof `memory_page_proof.mjs` uses the Chrome of its test class.
Without such a Chrome, one Python process (`hold_proof_chrome`) starts it in its own session and ends it when the proof ends.
A browser leaves helper processes after its own exit or a timeout, and a plain `subprocess.run` stops only the leader.

## Session commands

The `/agents` skill uses the `agents` program.
`agents` and `agents help` print the same usage and return status 0.
The public commands include `help`, `status`, `pause`, `exit`, `resume`, `clone`, `restart`, and `stop`.
`agents status [ACCOUNT] [--json] [--here]` reports live sessions.
`agents stop SESSION` stops the selected session and its workers.
A Codex stop requires the client process to exit and a fresh conversation read to return `StoppedConversation`.
At the end of the scan, Codex excludes unknown processes only when the system confirms their exit.
Linux checks the process's own `stat` file. macOS checks the process identity.
A missing session leader or an unreadable process keeps the conversation unknown.
A process with `--no-daemon` gets one read without a wait.
A daemon client gets a read window from the first signal.
The window includes `stop_grace_seconds`, `kill_grace_seconds` and the 60 s Codex default for `thread_unload_delay_secs`.
An earlier operation deadline limits the window.
The stop checks the conversation at least once and repeats the check every 0.1 s.
The first read that proves the thread absent ends the wait, even if that read finishes after the deadline.
The stop prints this line once when it starts to wait for the daemon.

> Codex keeps the conversation for about 60 s after its session ends.

These rules apply to staff and hand sessions for stop, stop --all, restart, restart-one, reboot and cast.
`restart-one` reserves the extra 60 s until it identifies the process.
It keeps the extra time only for a daemon client.
If Codex still lists the thread at the deadline, the stop returns `StopUnproved` with this message.

> Codex still holds the conversation: another Codex session has it open, or a message started a turn. Close the other session if there is one, then run the command again.

SESSION is a staff id, a session id, a unique name, or a staff path.
A staff path is the full path, such as `hana/assembly/fix2`, or a path under a showrunner, such as `assembly/fix2`.
A unit path stops the unit and its workers.
A path that matches no staff row goes to the native session stop, which can match a saved session name such as `review/x`.
A path that matches more than one staff row stops nothing and returns status 2 with the matching paths.
Add `--dry-run` to print their names without stopping them.
`agents` runs `scripts/agents/shutdown.py`.
All lifecycle scripts use `scripts/agents/`.

`agents clone NAME NEW_NAME` forks a live conversation on the source machine.
Use a staff name, saved launch name, staff ID, or native session ID.
The command refuses a saved launch name that matches multiple sessions on this machine.
The command requires one proved pane and opens the clone after its source tab on the same Herdr server.
The live pane must show the current model and effort.
For Codex, show Model with Reasoning in the status line.
Claude uses `--resume --fork-session`.
Codex uses `codex fork`.
The first prompt names both sessions and asks the clone to wait for a request addressed to it.
The command refuses occupied names and reserved message addresses.
The fork uses the source account environment for a live producer or a standalone session.
A producer clone inherits the stored kind of its source.
A test producer clone uses the saved test route for the source backend.
A fork on the source account preserves an absent `CLAUDE_CONFIG_DIR`.
Resume and restart keep the saved implicit Claude home unless an explicit account is selected.
The command verifies the fork before it saves the launch and adds a staff row.
It saves the launch before the staff write.
A definite refusal closes only the fork terminal.
The staff owner checks the name and ID together before it creates the row.
The row stores the launch folder and account for ordinary restart and resume.
Messages to each name resolve to that session's native ID.

`agents pause NAME [--keep-workers] --why TEXT` pauses a unit or a producer or showrunner tree.
Each director finishes its current turn and holds at the prompt.
The staff hierarchy defines the showrunner tree. The producer map defines the producer tree.
A split showrunner continues when a producer pauses. Its units mapped to that producer pause.
Use `agents resume NAME` with the parent of a paused tree to resume its members.
By default, pause stops the workers.
With `--keep-workers`, the workers continue their current work.
The command refuses `--keep-workers` for Codex directors and offers the default pause.
Codex support needs a runtime check that proves the hook through the worker result route.
It reports each refusal and pauses the other selected directors.
`agents exit NAME --why TEXT` stops the director and its workers.
Both commands preserve the staff rows, tabs, and shells.
Add `--finish-step` to wait for the workers' current tasks before stopping them.
The staff row records the time, caller, and reason under `paused` or `exited`.
The board shows that state.
The pause record includes `keep_workers` when pause keeps the workers.
`agents status` names the kept workers with open agent panes.
JSON status lists the names under `kept_workers`.
`agents pause --production SHOWRUNNER [--except UNIT ...] [--keep-workers] --why TEXT` selects units within one production.
`agents resume --production SHOWRUNNER` resumes its units.
It reports each held row and its holder when known.
It resumes the available rows and returns exit 2 if a row lock blocks a resume.
The receiving machine uses one pause lock per unit, showrunner, or producer for hold changes.
Director deliveries, queue drains, and producer batch releases use the same lock.
1. Resume takes the staff row operation lock. Each hold change then takes the pause lock before the staff record lock.
2. A keyed send takes its delivery lock before the pause lock. It takes the message state lock to save delivery evidence.
3. An ordinary send takes the pause lock before it reads or writes message state.
4. A producer batch release takes the pause lock before it reserves the batch.

If the Mac is the remote receiving machine, the staff CLI forwards the hold change to it.
The Mac takes the pause lock, then asks the owner to write the staff record.
The hold commands use the staff record lock and bypass the staff operation lock.
The hold saves normal messages, urgent messages, and worker results in one open file per director.
Queue drains and producer batch releases transfer waiting reports to the same file.
Both queue drains use the message's saved ID to prevent a second copy in the hold after an interrupted drain.
A printed queue drain delivers at least once. A stop after output and before row removal can print a row twice. Only older senders queue continuations for this path.
If the native queue drain cannot read the staff record, it raises the read error and leaves its rows in place.
The sender releases the pause lock before it sends a failed lookup notice.
Resume omits socket replies with a delivery receipt and leaves unconfirmed replies for the socket drain to archive.
The sender reports the file path with `KEPT`.
The pause notice can reach a paused director.
The keyed continuation and follow-up require an active director. The sender delivers both directly.
Resume of a live paused director saves the pending message and clears the pause in one staff write.
The command then calls the sender.
The sender moves queued reports and due producer batches into the hold under the pause lock.
It seals the batch before delivery and names the sealed file in the continuation.
The director stays held until the continuation has an acceptance receipt, including after a crash before transport.
After acceptance, the sender uses a second key to send one notice for reports that arrived after the seal.
The sender also seals the follow-up before delivery.
Each snapshot carries the IDs of the groups it contains.
For a queued group, the continuation record lists its batch key in `paused_batches`.
The `resume` event uses the original batch key only after an accepted snapshot contains the matching marker.
A retry checks each receipt against its own snapshot and settles the groups in that snapshot.
A read error keeps the transfer for a retry.
Resume matches a saved transfer by staff ID and continuation key before it seals the file.
A required transfer write failure keeps the continuation pending.
Before resume removes the open hold, it saves any group outside both accepted snapshots for retry under its original receipt.
Resume verifies the retry timer before it removes the open hold.
An older snapshot can prove a group with the saved markers for all its messages.
A retry recovers the pending continuation even when the director is active.
When the required messages have acceptance receipts, resume clears its pending record.
A remote send saves its destination before delivery.
A retry checks the remote receipt before it looks for a live director.
A lost reply keeps the resume pending until the sender can confirm acceptance.
A retry can reclaim a relay if its owner exits before the relay records `relay-unconfirmed`.
Resume skips worker restoration for a director paused with `--keep-workers`.
A paused director on the other machine gets the continuation message without a local liveness read.
The machine comes from its worktree or its showrunner document.
Resume starts a stopped paused director and keeps the pause record.
A Codex showrunner or unit starts on the current workers account, also when `--to` names a different account.
Only an account move starts a paused Codex director on a named account.
It opens the saved conversation with a pause notice and leaves held messages in place.
The notice gives the start reason and the pause reason.
It tells the director to start no work until the pause ends.
Claude checks pending messages with `send.py pending`.
Codex checks pending messages with `send.py pending "codex:$CODEX_THREAD_ID"`.
Messages held for the pause stay held.
Resume creates no pending continuation. You can start the director from its own pane.
An account move also keeps a director's pause and sends the pause notice.
An account move keeps the pending groups and both sealed snapshots.
Resume the live director to clear the pause and send the continuation.
For a pause with `--keep-workers`, the continuation requires a live staff recipient.
If the socket is unavailable, the send fails.
Definite continuation failure restores the same pause record.
The next continuation includes the held messages and any messages saved after the pause returns.
Uncertain delivery keeps the pending resume for a retry.
A new pause keeps the key and file for a sealed continuation that still needs a receipt or a follow-up.
The next resume uses the same key.
A manual pause clear or an exit saves a pending continuation when the director has held messages.
The command starts the exited director before it sends that continuation.
Start an exited director with held messages from another pane.
A failed start leaves the hold record in place.
The prompt hook records the producer's typed input even when the pause lock is busy.

#### Continuation crash limits

If Claude Code cannot confirm a keyed input write, the sender keeps the continuation or follow-up pending.

1. A retry after `relay-unconfirmed` keeps the notice pending. A stopped relay can retry before it records uncertainty for the final part of the frame.
2. A director can move after the sender saves a remote destination and before it runs SSH. The resume stays pending at the saved destination.

A pending resume exits non-zero and keeps its record.

### Saved groups during retirement

Retirement recovers saved groups after the staff authority confirms removal.
It tries the original conversation for a group with no receipt.
It tries supervisors in reporting order after a confirmed miss.
For an unread group in the staff mailbox, it tries the supervisors directly.
An uncertain delivery leaves the group at its attempted destination and keeps the cleanup journal.
The director's timer uses the local retirement journal to retry group delivery.
Resume starts an exited director through the shared role-account path and removes its exit record after success.
The Claude prompt hook adds the hold instruction to prompts that reach a paused director, including the pause notice.
An own-pane resume resolves the agent executable before it removes the exit record.
It executes that path directly. A missing executable retains the exit record.
The stop hook skips the automatic continuation for that director.
Stop does not save or restore composer drafts.

Stop, resume and account move use `scripts/agents/stop_resume.py`.

`stop(session)` ends only the selected local session's process.
It reads the session identity, pid, and start time before TERM.
It checks the current conversation before each signal.
It checks exit every 0.1 seconds and sends KILL after two seconds when the conversation proof remains valid.
Registry loss after TERM is quiet.
Stop waits up to five more seconds with the saved pid and birth proof.
Other read errors print an anomaly.
It waits up to five seconds after KILL.
Registry removal alone does not prove exit.
A surviving process returns `StopFailed` and does not resume.
After exit, `stall_watch.retire_session_prompt(session_id)` publishes only `{session_id, at}`.
It takes no watcher lock and sends no message.
Stall-watch retires the saved prompt keys on its next pass, even after launch deletion.
A cancellation error prints a separate warning and does not change the stop result.
Workers keep their threads.
Staff membership selects worker children for stop and restart.
A retained worker pane at its shell or a closed pane still needs proof that the conversation stopped.
An incomplete conversation read returns `StopUnproved`.
These operations do not read a transport pin.

`release_source(row, backend)` uses the current native conversation evidence.
A confirmed exit or `NotRunning` gives `SourceReleased`.
An unresolved staff reference gives `SourceUnresolved`.
Unknown process evidence or an unproved stop gives `SourceReleaseUnknown`.
A family switch preserves its source when release remains unproved.

`agents resume NAME [--why TEXT] [--to ACCOUNT]` works from any directory.
The short form is `resume NAME`, through `scripts/agents/resume`.
The wrapper uses the shared Python launcher and locates `shutdown.py` beside the wrapper.

The lookup accepts a staff name, a staff id, a launch reference, or a native session id.
A Codex thread name is display text and selects no conversation.
Unknown names return status 1.
They list up to five close names from local units and showrunners when available.
Ambiguous names return status 1 with up to five matching members.
The command forwards a remote staff row to its configured workstation over SSH.
The command returns status 1 when the row's machine is unknown or unreachable.
A running session returns status 0 with an `unchanged` line that names its current account.
Resume does not stop or move a running session.
Unknown Codex process evidence prints an anomaly and does not block resume.
A pane with the session id and a foreground program counts as already running.
Without process evidence, its account remains unknown.
Unknown process evidence without a pane that reports the id can allow a second process on the same conversation.
A unit pane at its shell permits resume when no remaining process blocks it.
Direct resume and watchdog recovery use the same wait while non-agent processes block the pane.
`holder_exit_seconds` in `config/shutdown.conf` allows 5 seconds by default.
A live agent in the holder list causes an immediate refusal.
The `no foreground agent` refusal lists each blocking command and its position relative to the shell tree.
The default reason is `resumed by name`.

The shared resume path keeps the conversation ID and folder.
The one exception is a unit or showrunner that changes to Code Mode: it starts a new conversation on the same staff row.
`member_launch.configured_launch` reads the model and effort from `config/models.conf`.
A showrunner or unit director keeps the program of its conversation, also when its role default names the other program.
If its model rows have no model for that program, `saved_launch_settings` supplies the model and effort of the saved launch.
The same rule applies to restarts, account moves and quota recovery.
Only a [program change](#program-change) gives the member the other program.
`configured_launch` reads the account from the member pin or the current group selection.
Staff resumes, restarts and pane restores use these settings.
An explicit account move records a member pin before the stop.
The next move of the group ends that pin.
Standalone sessions retain the account selection on their normal resume path.
Use `/set_model` to change the configured model or effort.
The command also updates live sessions during a turn or while idle.
A new process reads the current configuration at launch.
The Herdr Claude helper sends its prepared environment to the Accounts exec gate.
The Nix helper also sends the Codex shell launch through this gate.
The background Claude worker uses this gate with the configured role.
The worker launcher holds the session folder until Claude reports its startup.
Explicit pane restore restores a closed tab when a saved launch exists.
Producer upkeep uses shared resume and selects the current family account.
An explicit CLI resume can restore an intentionally stopped session.
Unit watchdog recovery preserves an intentional stop.
Producer upkeep excludes paused and exited rows, but it can resume an otherwise active producer after a process stop.
A separate terminal starts the account command in the target pane.
The action check confirms the session before signals or pane input.
The command changes to the saved folder before the account launch.
The pane receives one opening message after identity confirmation.

Resume, restart and account moves start a session in its own pane.
Each start of a producer, a showrunner or a unit on Codex sets `STAFF_ID` for the process. This includes a resume that a member runs in its own pane, and a program change.
The first start of a new member does not set it, because the staff row takes its id from the thread that the start makes. `agents cast --attach` does not set it before the next start.
The own pane is a pane that runs the member, else the newest pane whose launch record names the member and no other member runs in.
`herdr.saved_row_tab` waits within `own_pane_shell_seconds` (`config/shutdown.conf`) for that pane to reach the shell, then reuses it.
When the wait ends first, the start is refused with one line.
The line names the session, its own pane and `agents resume <name>`, and the session stays stopped.
A new tab opens only for a session with no own pane.
A producer whose own pane is outside `producer_workspace`, or shares its tab, gets a new tab in that workspace with no wait.
A restart never splits a pane beside a worker.
`stop_resume._resume_once` and `restart.start_row` use `herdr.row_workspace` for new tabs.
Producers use `producer_workspace` from `config/staff.conf`, normally `producers`.
Other rows use their parent showrunner's workspace, the entry name, or the shared session.
A role account change does not update an existing pane shell's `resume` alias.
Each agent launch prepares the pane aliases through `herdr.agent_alias_script(kind)` for its selected family.

`resume_message.py` builds every opening message.
The restore paths use these causes:

1. A named resume uses `resumed by name` unless `--why` supplies another reason.
2. An account move uses its supplied reason and the source and target accounts.
3. A refusal-watch move uses the refusal-watch reason through the shared account move.
4. A folder move uses `the session folder moved`.
5. A herdr server restore resumes the saved conversation without a generated prompt.
6. A relaunch with no known cause uses `you were stopped and resumed`.

The relaunch supervisor preserves explicit prompts.
The pane path marks prompt delivery as `pane` to prevent a second automatic prompt.
Before launch, the prompt cursor skips complete old rows without parsing JSON.
Owner scans retain runs with idle workers.
Owner scans print no missing-owner anomaly for ended runs or runs without an active dispatch.

`ClaudeUp` means the registry reports a live Claude within 20 seconds.
Resume makes one attempt.
A detached check watches its pid and start generation for ten seconds.
The watchdog owns later recovery.
A missing tab or unreadable liveness returns a named error.
A full restart finishes every stop before any resume.
Pane input waits up to ten seconds for the target shell to finish its startup work.
Launch seeding reads process information only for selected panes.

The shared session registry reader skips a file that vanishes during the scan. It retries a transient unreadable file up to three times, 50 milliseconds apart. Other unreadable evidence remains visible.
Worker stop uses the backend in the staff snapshot for both native checks when that backend is available.
Full restart and full stop require complete Claude registry discovery before they act.

`agents move SESSION_OR_GROUP ACCOUNT [--dry-run] [--why TEXT]` delegates to the accounts move command.
It normalizes the account label and preserves the result and output.

`move_sessions` writes each session request before the stops, then records its confirmed or failed outcome in the accounts moves log.
Each attempt has its own move ID and cause.
Delegated callers and sessions proved live on the target write nothing.

Each move member stops and resumes independently.
After its source exits, the member publishes a prompt retirement request and starts its resume.
Stall-watch compares the retirement time with the prompt observation start.
It can retire a prompt observed before the stop and preserves a prompt first observed after the stop.
Stall-watch retries a failed retirement.
A move reuses the prepared launch and pane when they identify the same live unit.
Before launch, Herdr checks that the selected pane contains its empty shell.
Before each Ctrl-G, Herdr turns off both extended key modes on the shell terminal: the Kitty keyboard protocol and xterm `modifyOtherKeys`.
It writes both resets and a random title together.
It waits for the pane to report that title, then restores the printable characters of the previous title.
If the terminal lookup or write fails, Herdr prints a warning and sends Ctrl-G.
Ctrl-G clears unfinished shell input.
If the last line ends in `3;5u` or `103~`, Herdr repeats the reset and Ctrl-G.
For a continuation prompt, Herdr reads the screen again without another Ctrl-G.
If the title or a clean prompt does not appear before the deadline, Herdr sends no command.
The error names the missing step.
A selected caller hands off the batch before any signal.
Linux uses a user systemd service.
macOS uses a detached process.
An optional warning lasts for the requested duration.
The detached batch clears `CODEX_THREAD_ID` and `CLAUDE_CODE_SESSION_ID` to prevent another handoff.
The shutdown state folder's `logs` directory stores one final line per member.

A move changes an ordinary conversation of a unit or showrunner on Claude to Code Mode, as a restart does.
It starts a new conversation on the target account, and the opening names the old session and its transcript.
A move checks for a pending Code Mode takeover for each director, regardless of pause state.
If the replacement is live and the source is stopped, the resume uses the replacement on its current account.
The source stays stopped.
A paused director's source pane can use a live replacement.
For a pending takeover without a live replacement, start the move from another pane.
New takeover openings for paused directors end with the pause notice.
The restart reports worker restore failures separately after it confirms a takeover.
If the replacement runs on a different account from the target, the move records the failure and the current account.
Stopping the group move retains the replacement's account and creates no recovery request for it.

A move without a pending takeover starts the paused director on the target account and leaves its workers in place.
The first prompt gives the move reason, the source and target accounts, and the pause notice.
The prompt omits the account sentence when the labels match.
A move uses the source account that it proves from the live session.
A child move uses the source account that its parent proved.
A move from the Accounts page uses the source account that the page saw in the live inventory.
When no session proves a source account, the move uses the current home if it is neither the saved source nor the saved target.
When the current home is on the target and the saved request has no source account, the move uses the current home.
Otherwise it uses the source account from the saved move request.
The move saves the proved source account before it stops the director.
A retry gives the reason `retry account move`.
A retry that times out on a busy row keeps the saved move request, so a later retry can still send the notice.
A busy retry that passes to a child process keeps the saved request when the child times out.
After a busy timeout of a saved retry, the logged command is `retry <request id> <native session id>`.
That command retries only that session's saved request, so a second timeout still keeps the request.
It stops when the request is gone or a newer request replaced it.
`retry` refuses an empty native session id.
After a busy timeout of an Accounts retry, the logged command is the `batch` command with `--why "retry account move"`.
That command starts a new move with the retry reason.
When the native session id is unknown, the log reports the move as pending with its reason and gives no command.
Start the move from a different pane. The same-pane rule for a pending takeover still applies.
If Herdr refuses the Codex pause notice, the move stays pending.
If the paused director is live on the target account, each retry sends the notice to that session.
The retry uses the live process even if the director already received the notice.

For a Claude move, the start window ends when the registry proves the process is live. The `opening_prompt_seconds` window covers the native identity check and resume prompt submission. If Herdr confirms that it sent no prompt, the move sends the message through `send.py` to the session ID. Normal delivery uses the session's messaging socket when it can.

The move checks the operation deadline before it parses the send options and again before it starts the send. If the deadline expires or the send proves nondelivery, the move saves the message for `send.py pending`. The move saves one copy under the native session ID and skips the staff lookup. If the send might have delivered or saved a copy, the move logs the failure without saving another copy.

The batch reads its setting before it saves the message. A failed read proves nondelivery. The relay counts recipient bytes for the move's unkeyed send. A zero-byte failure permits one queue copy. A partial write prevents that copy. An ordinary relay uses `sendall` and keeps its claim once the final write starts. If the sender lookup refuses the sender ID, the move saves the message with an unavailable sender.

For an active Claude unit, the batch proves the destination process generation and account before it counts the move.
The member thread releases the row and sends the resume message after launch, even if the account check fails.
A separate stay check watches the process and records an early exit for watchdog recovery.
A failed account check does not prove that the process stopped.

The member row records the resume message separately from the move count.
The unit starts its opening prompt after the move deadline scope ends.
The native identity check and the first submission share `opening_prompt_seconds`.
An earlier deadline in the member thread shortens this window.
If Herdr reports `not_sent` or `unknown`, the move sends the message once through `_deliver_move_prompt`.
The move looks for a first answer while it delivers the resume message.
If another message makes the session answer first, the move counts the unit at once. The resume message still follows, and the row records its result.
After submission, the move allows up to `opening_prompt_seconds` for a real answer or the start of compaction.
The move deadline can shorten this wait.
The move checks the destination session's compaction marker and transcript immediately and then once each second.
Compaction that starts after launch counts immediately, even if submission has not yet returned.
The row records whether the relay sent or queued the message or could not confirm delivery.
If delivery remains unconfirmed, the move prints the manual `send.py` command to stderr.
The row keeps the manual `send.py` command in `resume_command` while delivery is pending or unconfirmed.
After an interruption, check the transcript before you use that command.
A confirmed or queued delivery clears the command.

Other moves use `_confirm_move_start`. They include workers, showrunners, plain sessions, test units, paused units and Codex sessions.
The batch checks that the session stays live before it records the result.
Confirmation starts a fresh registry window within the caller's deadline.
If a read remains incomplete, the batch reads the registry again at the deadline.
The process check has until that deadline plus `registry_delay_seconds`.
If the batch already proved the target process live, an unknown confirmation preserves the move and logs an anomaly.
An unknown stay check or an expired stay deadline also preserves the move.
If the start time is unavailable, the stay check can use the PID to prove absence before the deadline.
A proved early exit still records a failure.

A resume in the same pane skips the source close check.
A resume in a different pane checks that the source contains no other work before it closes the source.
A layout scan retains a pane without a notice when a new Claude process in its foreground group lacks arguments during `start_seconds`.
If the arguments stay unreadable after that period, the next scan reports unknown evidence once per scan run.

The notes timer delegates account moves to this detached batch before any stop.
The refusal part and the quota part both do this, so a part time limit never ends a move.
A move stops each session at once, even during a build step, a queued run, a verify call, or a Bash tool shell.
The stop ends each command in the session's Bash tool shells.
A `copies.py run` or `verify.sh` call that a staff session types detaches first (List 1079).
`detached_runs.py` runs it outside the session, so it keeps running and keeps its queue place.
Its result reaches the resumed session as a message.
The resumed session must do its other interrupted work again.
A later group account selection applies to the next stop attempt.
The batch writes its output to its move log.
The supervisor needs a restart request; an exited child alone does not cause a restart.
While Claude runs, the supervisor is the Bash of `scripts/lib/relaunch_wait.sh` with the pid of `relaunch.py run`.
Python replaces itself with that Bash, which starts Claude as its direct child and waits.
Its memory stays below `wait_memory_limit_kb` in `config/waits.conf`.
When Claude ends with a restart request or a hold, Bash replaces itself with `relaunch.py run`, which reads it.
Without them, Bash ends with the exit code of Claude.
A failed start of Claude follows the same rule: a restart request or a hold still applies, because the next start can succeed.
Claude gets the environment and the signal state of a start without this Bash.
A saved launch keeps its conversation marks but cannot replace an explicit destination account.
A failed unit stay observation names the unit by its full staff name.
The batch marks progress ended in its final write.
The Accounts page can save a recovered Claude result after that mark or proof that the writer process is gone.

Each move and unit attachment acquires the native session lock first.
If the session has a staff row, the operation also acquires that row lock.
The move holds both locks through its stop and resume.
Attachment refuses while a move holds either lock.
The batch verifies each reference and reads the current conversation while it holds the locks.
References to the same member share one move and receive the same result.
Only a user command sets the user-command flag:

- `accounts.py move <session>`
- `accounts.py move <group> <claudeN>`
- `accounts.py move workers <label>` without `--follow-role`
- `accounts.py swap`
- `stop_resume.py retry`, the retry command of a pending move
- the batch command that a user command gives at its limit; it carries `--user-command`

A detached `move workers --follow-role` run gets the cause and the flag of the swap that started it.
The move cause is only a label for the move journal; it does not set the flag.
The move record names the job that holds the row. It omits the path and arguments.
The same member changes from waiting to moving and keeps the job name in its result.

A user command takes a row that another operation holds:

1. The command moves the free rows at once, and keeps no lock on a held row.
2. A row is held when another process holds its row lock, or when it is in the restart record while a restart is active.
3. The command joins the row's queue at its first try. The queue records its PID and process start.
4. The first hand move in the queue can claim a held row. A later hand move waits for it.
5. An automatic move checks its claim before the stop. If a hand move replaced it, the automatic move skips the row.
6. The command tries the held rows after each poll and moves a row when it becomes free.

Automatic moves also keep rows that another job locks. They start the free members first.
The scheduled move checks the remaining rows while the free members start. Each free row keeps its original batch.
A hand claim still has priority.
At `move.stuck_seconds`, both hand and automatic moves end the job that holds the row.
They send SIGTERM even if the job still makes progress. The check of the session tabs can lose a producer start this way.
They send SIGKILL if the same job still holds the row after `kill_grace_seconds`.
After the wait, the scheduled move reads the panes and session registry again.
A free member publishes its result and releases its row before the batch ends.
The watchdog can recover a stopped unit while another member waits.
The move sends pending alerts for completed members during the wait. It skips those alerts at the end.
The batch ends when all members have results.

A user claim is live while the process that wrote it lives, or while that process cannot be read.
A command that cannot read its own process start after two reads records no start.
Such a claim is live while its pid exists.
An automatic move never takes a row while a live user claim is current.
It drops that row as `not moved: a newer move ran` at once and does not wait.
The claim of a killed command does not stop an automatic move.
Each check and write of a request file holds the `latest-requests.lock` file beside the request folder.
Plain reads, such as the ownership check of the detached child and the list of pending moves, do not take the lock.
The `latest-requests.lock` file also protects changes to the hand move queue.
An automatic move cannot replace a live hand move claim or pass a live hand move in the queue.

The restart record check keeps the move out of the gap between the stop and the start of a restart.
The restart record is the shared list of rows to restart, and it can keep rows that an earlier stop saved.
While any restart is active, a user command waits for each row in the record, and an automatic move reports it as busy.
Each move starts its `move.stuck_seconds` timer from `config/accounts.conf` when it first records a held row. The default is 60 seconds.
A detached hand move requires the parent's monotonic deadline from `--move-deadline`.
If the parent finds no held row, it sets the deadline at handoff.
A detached automatic move starts its own timer when it first records a held row.
The child takes transferred hand move claims before it confirms readiness.
The parent cleans up untaken hand move claims if the handoff fails.
A local scheduled group move hands off the batch before it takes member locks or claims.
The child takes the batch record before it confirms readiness.
It locks and claims one member, then checks its source and sends SIGTERM before it takes the next member.
A member that cannot stop does not delay other members.
Each admitted member starts its resume after its own source exits.
On the Mac, the child waits for the parent to acknowledge readiness before it starts a move.
If a move includes a held row and the caller, the parent transfers the batch before it reads source accounts.
An automatic move writes a request for a held row before transfer when the caller belongs to the batch or requests a detached move.
Otherwise it writes the request when it takes the row.
A recovery error after a confirmed start can skip the resume message, journal result, request removal and group admission completion.
The child starts the watch when it records a held row. A hand move keeps the parent's deadline.
A separate deadline check can prove and signal holders while the move prepares or starts a free row.
The watch drops a row as soon as the move takes it.
Before each signal, the watch checks that the move still waits for the row.
The row lock record and the restart holder record include the PID, command, and process start.
The move can signal a restart only if it has a valid holder record and still holds the selected row.
Between stop and start, the restart holds a separate lock for each row it stopped. It releases that lock when it takes or refuses the row for start.
A holder record error reports one anomaly. The restart continues.
On Linux, the move checks the lock file's device and inode, write access, and the `flock` entry in `/proc`.
Linux sends each signal through a pidfd.
On the Mac, the move checks the descriptor with `lsof`. It needs a matching live record when `lsof` gives no lock state.
On the Mac, a short gap remains between the process start check and the signal.
The move excludes its own process and descendants. Readers and processes that only wait for the lock do not qualify.
The move sends `SIGTERM` to all proved holders before one wait of `kill_grace_seconds`.
After the wait, the move sends `SIGKILL` only to a process that still holds a proved lock.
If it sends no `SIGKILL`, the move checks the same process for exit again.
Each confirmed holder exit lets the move retry that row for up to `upkeep_row_wait_seconds`.
The move retries recovered rows one at a time. The holder check can continue while a recovered row starts.
The batch saves the confirmed start before it removes the restart entry under the row lock.
A cleanup error leaves the session result and the progress record marked as moved.
This includes a row that was already on the target account.
If removal fails, the move reports the row and the restart record path.
If the move cannot end a proved holder or take the row, it reports the holder when known and gives a retry command.
A retry keeps the pending request and gives the retry command.
When the command ends, it ends each of its claims, also after an interrupt in the first pass:

- It removes the claim of each row that it never took.
- A successful move removes its request.
- It keeps any other request as a plain request for a retry, for example after a stop failure or a refused destination.
  A plain request does not stop an automatic move.
- After a failed handoff, it keeps each request as a plain request for a retry.

When the caller is in the batch, the detached child takes the held rows with the same rules.
The parent waits up to 15 seconds for the child to confirm its start.
Before the child confirms, it writes its own pid and process start into each claim of its parent.
So each claim stays live through the handoff.
An automatic move waits for the job that holds a row lock. A live hand move has priority.
The batch reports an existing move to the same account as in progress.
A background completion with the cause "by hand" still reports a busy row at once.
Each attempt reads the member's live account while it holds the row lock.
If the read fails, the batch leaves the request file and writes no journal request.
For a live source, the stop must prove the same PID and start time before it records the request.
If the request append fails, the batch refuses that member before sending a stop signal.
The batch reads the current role map for a group move.
A single-session move uses the explicit account.
The batch keeps a member running when its live account matches the target.
The batch validates the Claude destination again after the warning and before launch preparation.
A Claude destination needs a real account directory and a matching local sign-in.
The sign-in needs an unexpired refresh token or an unexpired access token if only that token is present.
A refused destination leaves the members running and keeps their request files.
A user command keeps them as plain requests.
The handoff carries the request ID, target, and native session references.
Before a stop or handoff, the parent writes the new request ID and target under the session locks.
It writes one file per native session in `latest-requests` beside the move journal.
The key stays the same when a session gains or loses a staff row.
The mover checks the request ID under the locks before it stops the member.
A detached child checks that it owns the request before it reports a member outcome.
A superseded move reports `not moved: a newer move ran`.
Success removes the move's own file under the locks.
Failure leaves the file for retry.
Each explicit group request checks all members, including members that appear to be on the target.
If the live account matches the target, the request clears the earlier file under the native lock.
At `move.stuck_seconds`, an automatic move sends SIGTERM to the confirmed holder, even if the job still makes progress.
It sends SIGKILL if the job still holds the row after the grace period.
A user command waits for the row, and at its limit it prints a fresh `batch --target` command for an explicit target.
For a group request, it prints `batch --group` so the batch reads the current group target under the session lock.
The batch creates the default `move.log` directory and its parents before it opens the log.
`retry` can run only a saved request.
`result` and `retry` check live accounts under the session locks.
When another operation holds the row, `result` reports the busy row, and `retry` waits for the row like any user command.
They remove requests for members already on their target, including after `shutdown resume --to`.
They remove a missing session's request only when a fresh read proves absence.
Unknown liveness keeps the request and reports the cause.
Both commands name each file with a decode error and continue with valid files.
Legacy reports supply display data only.
Both commands show a fresh batch command for an off-target legacy member.
The command uses `--group` when the legacy report names a group.
`retry` starts a new move for each saved request that still needs a move.
The journal writer rolls back an incomplete append before it releases the journal lock.
The refusal watcher reads the row lock, and the unit watchdog holds it through recovery.

The batch keeps the showrunner notices and sends alert 82 for members that still need help.
Alert 82 is one urgent message to the holder of the `move-faults` duty. The phone gets no alert.
The message shows the group, the account to leave, the next account, the qualified names, the cause and the command to retry pending moves.
A scheduled move can send an alert during a wait. It retries unconfirmed alerts at the end.
An alert error does not stop the move.
The group, the target, the pending sessions and their causes identify the message for repeat suppression.
The batch ID is not in the key, because each automatic retry makes a new batch.
`move.alert_repeat_minutes` in `config/accounts.conf` sets the repeat window to 1,440 minutes by default.
If the move program dies before each session has a result, it sends no alert. The next refusal watch pass then sends alert 82 for each session of that move that does not run.
These sessions get no such alert: a paused or exited session, a worker with no task, a session of a move that the user stopped, a session with a newer move request, and a session that a restart or another operation holds.
The batch ID is the key of this alert, because this pass makes no retry.
No automatic start uses an account with 0% of its weekly usage left and no paid credits.
The producer upkeep, the unit watchdog and the start of a parked worker for a run result read `accounts.exhausted_account`.
An unreadable usage reading does not stop a start. A resume, move or restore command has no such check.
A start that fails after an account move sends alert 82 to the `move-faults` duty holder and no phone push.
The stay check that a move starts names its batch. Without that name, an unfinished move request of the session is the proof.
The target of the request must be the account of the failure. With no such record, the failure has no known move.
The next account and the resume command name the target of the move. The session can come up on another account.
A failure that was already delivered causes no staff read and no request read.
A resume failure without a known move uses a keyed `accounts.restart_failed` push.
If the account has 0% left, that push is `accounts.restart_waits_for_quota`. It names the reset time and the move to another account.
A session of a test kind or with a test name sends no phone push, for a failed start or for a pending move.
One message from `accounts` goes to the holder of the `account-faults` duty.
For a failed start, it names the session, the account and the reset time if the account has 0% left.
For a pending move, it names the test sessions, the target and the retry command.
Standalone failures, watchdog recovery, and manual retries share one active failure ID per session, on each account.
The removal of the session deletes its entry in `restart-failures.json`.
One outage of a session sends one phone message, whatever the number of starts.
The alert key uses that ID. Once the sender accepts the alert, retries skip delivery even after the repeat window ends.
The watchdog keeps the ID when it removes the outage.
The watchdog keeps one notice per failure ID while the outage stays open.
If recovery finishes and the unit stays down, the watchdog attempts each pending notice and keeps any failed delivery pending.
The launch observer checks the same process at its `shutdown.stay_seconds` deadline and closes only the ID it captured.
A standalone start keeps the ID until its early-exit window ends.
If the account has 0% left at that deadline, the ID stays active until the reset of the account.
The move check observes the process for `stay_seconds` from the start of the move check.
If the process exits early, the ID stays active. If the process start time is unavailable, the check measures the stay from observation.
A failure after a confirmed stay gets a new ID and can send within the previous alert's repeat window.
An upgrade starts with an empty failure store if the store does not exist.
The first retry of a failure that started before the upgrade can send one extra alert.
Each completed member records its outcome without waiting for other resumes.
An early exit or failed resume uses the existing showrunner failure report.
Each detached `stay` command holds a session lock from the start of its check until it closes the log.
A second `stay` command for the same session can confirm its own failure ID without reporting an early exit.

Retirement, checkout moves, running-session attach, and nix-shell healing use this API.
Each staff member can hold a set of duties. See `staff-accessors.md` for the duty names.
`agents duty list` prints the holder's name and staff ID for each duty. It prints `no holder` for an unassigned duty.
`agents duty move DUTY --to STAFF` moves the selected duty in one staff write.
Supply the staff ID or unique name of an active unit, showrunner, or producer. An exited member cannot receive duties.
Use `agents retire NAME --duty-to STAFF` to retire a holder.
Without `--duty-to`, retirement names the duties, lists eligible staff, and gives the command to run.
Retirement moves all duties to `STAFF` before it continues. A retry after all moves can omit `--duty-to`.
Use `--duty-to DUTY=STAFF` for one duty, and give the option again for each other duty. `DUTY=STAFF` wins over `STAFF`.
Retirement checks each recipient before the first move. If one recipient is refused, no duty moves.
A change of the staff between this check and a later move can still refuse that move. The earlier duties then stay with their new holders.
If no member can hold all duties, the text lists the eligible staff for each duty.
For producer retirement, `--to PRODUCER` selects the recipient of open List items.

Retirement reads process facts on the worktree host.
Active retirement saves the pane address and terminal ID in a cleanup journal before it removes the staff rows.
Before active unit retirement removes the staff rows, it moves the unit's List items in every state to its showrunner.
Retirement removes the account pins and model rows of the selected live members.
If neither the live registry nor local main has a row for them, retirement skips registry publication.
If cleanup fails, run `agents retire STAFF_ID` with the ID in the error message.
For an individual worker or an old unit without a journal, the command reads the saved cleanup rows on the same machine.

When staff removes a test unit, it records the model keys for the unit's current and former names.
`agents prune-test-state` checks current owners and pilot reservations before it removes those overrides.
Prune keeps a named unit override when its only test evidence is a name prefix.
The move keeps each item in its List and adds one `agents retire` log entry.
Retirement also moves the unit's change-review rows to its showrunner before staff removal.
It changes the Producer cell in both review tables and makes both moves on natedev.
A retry uses the journal to finish checkout and pane cleanup.
Retirement checks other local tabs before it removes the staff rows and the checkout. This check closes nothing.
Cleanup finds the tabs again and closes an empty tab just before it removes the checkout.
It verifies these facts again at closure.

- The shell works in the checkout or one of its folders.
- No program runs in the foreground.
- The shell has no child process, including a stopped job.
- No agent runs in the tab.
- The last visible line shows only the prompt.

An empty prompt ends with `%`, `$`, `#` or `❯` alone or directly after the prompt text, as in `natedev .claude%`.
Retirement keeps the tab if the prompt has another form or a fact is unknown.
For an unexplained process, the refusal names the tab, gives the reason and shows `agents retire STAFF_ID` for a retry.
If a program runs in the foreground of the tab, the reason names the program and its process.
A program that starts between the last check and closure stops with the tab.
Cleanup excludes the recorded idle shell from the process check.
It closes the recorded idle pane last on the pane's machine.
Foreground work inside the worktree prevents checkout removal.
Foreground work outside the worktree keeps the pane open and produces a cleanup report.
If a new terminal uses the saved pane ID, cleanup keeps the new terminal and its launch record.
Cleanup continues when it proves that the saved shell is gone.
If shell identity is uncertain, the journal stays for retry.
A confirmed close removes the saved pane launch record.

After staff removes the unit and clears the cleanup receipt, the worktree host saves proof before it removes the journal.
A forwarding host also saves proof after the worktree host confirms completion.
Each host writes `retired_units/<staff-id>.json` beside the `retire-worktrees` folder under `SHUTDOWN_STATE_DIR` (default `~/.local/state/shutdown`).
The file records the staff ID, unit name, former names and retirement time in nanoseconds since the Unix epoch.
A write failure leaves the journal for retry.
A retry keeps the record unless it adds a name for the same staff ID.
If it adds a name, the host records the current name, all other known names and the new retirement time.
The record proves retirement even when the unit kept work. It cannot prove that a name remains free.
Test units, showrunners, workers, pauses, exits, restarts and renames produce no record.

Retirement removes folders only for a test unit when it keeps no work.
The journal saves the verified build output path before checkout removal.
After retirement clears the staff receipt, it checks the path again.
Retirement takes the build folder lock without a wait if the lock file has the build lock mark.
Before each removal, retirement checks the parent, the lock file, its link count, and its mark.
If another process holds the lock or the first check fails, retirement keeps both folders and reports the reason.
Otherwise, retirement removes the empty output folder.
If the second check fails, retirement keeps the parent and reports the reason.
It removes the parent if the parent is empty or contains only the free, marked lock file with one link.
If retirement cannot verify the output, it reports the reason and keeps the output.

Before it removes the checkout, retirement saves each branch tip that the local `origin/main` history does not contain.
It prints the restore command of each saved tip. If the save fails, retirement keeps the checkout and the branches.
[Saved commits](worktrees.md#saved-commits) describes the hidden ref.

Retirement also checks the checkout parent, even without a verified output.
It removes the empty parent only if it matches the workspace folder for the production repository and unit name.
If retirement cannot read the repository name, it reports the reason and keeps the folder.
Retirement keeps and reports folders with other files, active staff homes, open retirement claims, or unresolved publications or unit moves.
If removal fails, the journal stays.
Run `agents retire STAFF_ID` again to finish the removal.
Live units keep their build and workspace folders.

`agents resume NAME` refuses a retired unit before dispatch and gives `agents retire STAFF_ID` to remove its record.
`agents retire STAFF_ID` removes a retired unit record only when its local and origin branch tips are merged or absent.
Removal of an old staff record preserves files and Git refs.
Before removal, the command saves the retired unit's current and former names and the staff ID of its showrunner in its retirement record.
The staff row and the copy cleanup receipt protect the names during removal.
An old journal alone contains no unit names. If no proof exists, the command reports this and keeps the build folders.
If a replacement terminal uses the saved pane address, the command reports an anomaly and keeps that terminal open.
The staff authority checks checkout absence and compares the origin tip immediately before it publishes the staff change.
These checks share half the staff operation lock wait limit.
If a check fails or a member lock is busy, retirement keeps the rows and gives the retry command.
The staff write removes the unit and worker rows and records a copy cleanup receipt.
The receipt reserves the removed staff IDs and native session IDs.
The worktree host locks the removed members' slots and confirms the receipt with the authority before it removes copies.
Copy publication uses the same slots to check the staff record before it writes a copy record.
The copy registry routes removal for registered remote mirrors with the receipt token.
The command clears the receipt after all removals succeed.
If a copy is busy or removal is unconfirmed, the command reports cleanup pending and gives the retry command.
A retry by staff ID resumes the receipt without a journal or a production checkout.
A request with an older token reports that it was superseded and keeps the current receipt.
A retry with no receipt reports current absence and can remove a remaining old journal.
Showrunner retirement completes pending copy cleanup for its retired units before it removes the showrunner.

`agents retire NAME` retires a showrunner when no active unit or child showrunner reports to it.
The command names each unit to retire or transfer and each child showrunner to detach or retire.
Use a staff ID when a unit and a showrunner have the same name.
The command removes old retired unit records before it removes their showrunner.
It checks the branch tips for each old record and keeps the Git refs and folders.
A failed check keeps the showrunner and names the old unit.
The staff writer removes the showrunner and its direct workers in the same transaction that records the cleanup receipt.
The receipt records the session host. The command refuses if it cannot identify the host.
Before removing the staff rows, the session host checks the live process in each pane.
For a worker, the publication must match the live process PID and start.
If ownership is unclear, the command names the panes to close before retirement can proceed.
The journal saves each proved terminal ID, shell identity, and original publication.
The session host stops those conversations and finds each saved terminal on its Herdr server.
It closes each matching idle shell, including one at a new pane address.
It reports each replacement terminal and leaves it open.
An unreadable pane list or unproved shell keeps the journal and receipt.
The journal records the stop's exact publication before the stop writes it.
After closure or proved absence, cleanup removes the original publication or a matching stop publication.
Cleanup keeps a publication that a replacement writes.
Cleanup removes the restart entries outside the staff write transaction.
Cleanup clears the receipt after it removes the restart entries and update timer.
Retry with the showrunner's staff ID to continue cleanup on its session host.
The command keeps the production document, merge branch, and conversation files.

Unit rename retains the director pane and the worker panes.
Copies with a saved snapshot retain their build queue place and finish in their copy.
Checkout moves stop before moving files and resume afterward.
The checkout coordinator excludes only its own pid from cwd holders.
Other holders still refuse.
Attach keeps its process and prompt-submission proofs.

Watchdog recovery uses the retained pane launch and staff row.
An ended pane launch keeps an intentionally stopped session down.
A unit with no pane launch record stays down.
The watchdog does not read shutdown session records.
A reported exit after a move or a manual resume starts recovery at once when the unit has no hold.
An early exit after a watchdog resume records a hold for that session.
The watchdog reports the hold once and stops new recovery attempts while the target account and installed Git revision match.
An unreadable Git revision does not release the hold.
A change to the target account or Git revision releases the hold.
A confirmed live session clears the hold.
Unit recovery writes its completion receipt and discards the parked facts before it restores workers.
It returns the worker restore exit code.
A completed recovery rerun restores the workers again.

### Pane closure after a stop

Before a profile switch stops the source, it saves the Herdr session, pane ID, and terminal ID when it can identify the pane.
If the native scan cannot identify one pane, the switch checks the member’s launch records, including ended records.
It saves the terminal if exactly one recorded pane exists in Herdr.
A retry closes only panes with saved terminal IDs.
After the continuation succeeds, Herdr sets the tab title to the member name.
The saved terminal identifies a new pane with a temporary title even when the native ID is unavailable.
Workers keep their worker pane names.
A saved terminal ID permits closure even if the switch cannot read the launch record.
If the source resumes after a failed switch, the switch also closes the failed destination pane.
Herdr keeps the other panes in a shared tab.
Closure requires the same terminal, an idle shell without children, and an empty prompt.
Herdr refuses continuation prompts that contain `>`.
A retry repeats the title and closure checks without changing the confirmed result.

Producer retirement and transfer wait for the shell to take the foreground before Herdr checks the close target.
`agents remove-stray` waits for the shell after it checks the saved tab ID.
Promotion waits for the director's shell in the same way.
The wait uses `stop_grace_seconds` plus `kill_grace_seconds` from `shutdown.conf`.
An earlier operation deadline limits the wait.
If the pane disappears, Herdr proceeds to the usual close checks.
If the wait expires, Herdr names the pane and its foreground programs and leaves the pane open.
Producer retirement keeps the staff row on failure.
If the wait expires, `agents remove-stray` keeps the cleanup record and retries the pane step on the next run.
Promotion reports the error on one anomaly line and continues.

### Program change

A producer, showrunner or unit director changes between Claude and Codex through `stop_resume.switch_profile`.
`agents set-model --member` and `agents resume` use this path. Test workers and live workers use it too. See [Program change of a worker](#program-change-of-a-worker).

1. Check the model, the account and its capacity.
2. Prove the source session and take the move claim.
3. Record the owner on the staff row. Save the switch journal, the open run and the restart hold.
4. Publish the model row and any selected account pin.
5. Fence the staff row. For a Codex source, save the [unread messages](message-clarity.md) of its queue.
6. Stop the source session. For a producer, check the start record against the source program before saving it. The change does not wait for the end of a turn.
7. Start the new session in a new tab and prove it.
8. Publish the new session and the account home on the staff row.
9. Send the first prompt.
10. Close the old tab, remove the recorded owner of a live row and close the claim.

The staff ID, name, parent, run, worktree, phase reservations and workers do not change.
The first prompt tells the member to read the old conversation with `catch_up.py`, run its role command and continue its work.
Timers and background shell tasks of the old session do not move. The prompt tells the member to start the necessary ones again.
Detached runs use the staff ID and continue.

On a definite start failure, the switch restores the old model row and starts the old session again.
This way back ends when the old session runs and the staff row names it. It does not wait for proof of the first prompt.
If that proof is missing, the result says that the first prompt is not confirmed.
An uncertain result stays pending with an open claim. The same command continues it.
If a different move is open, the command refuses and prints the command that finishes the open move.

A paused member does not start. The command saves the model row and the account, and reports `scheduled`.
The next `agents resume` changes the program from the stopped session and closes the saved move.
`--to ACCOUNT` can select the account for a change that has not started.

`restart.source_code_mode` reads the Code Mode of the source: the mark, the running process, or the saved launch or transcript of a stopped session.
If a showrunner or unit director runs in Code Mode, step 8 also writes its `code_mode` mark. The mark has no effect on Codex.
A later change to Claude starts in Code Mode from this mark or from the role setting. The way back starts the old session in its own mode.

### Program change of a worker

A live worker uses the steps of [Program change](#program-change) with these differences. `worker_switch.py` holds them.

- **Lock.** The switch holds the worker lock that the dispatch and the end-of-turn hook use.
  If another command holds the lock for `worker_publish_lock_seconds`, the result is `pending` and the worker does not change.
- **No open task.** The command saves the model row and the account. The worker starts on the new program at its next assignment.
- **Early result.** After the stop, the switch reads the old transcript for a `DONE` line that the hook did not record.
  A recorded result closes the pass, and the new session gets no task.
- **Pane.** The new session starts in the pane of the old session. If that pane is closed or in use, it opens in a split beside the director.
  The worker keeps its agent name and its variables, for example `UNIT_TEAM_ROLE`, `UNIT_RUN_DIR` and `TMPDIR`.
- **Task.** The open pass keeps its ID and names the new session. The first prompt contains the instruction to read the old conversation,
  the state of each detached run and the saved task line.
  The dispatch receipt of the new session prevents a second copy of the task. Its `DONE` counts one time.
  If the transcript of the new session is incomplete, the result is `pending` and the switch sends no task.
- **Way back.** On a definite start failure, the pass names the old session again and that session continues its task.

A retry of the assignment ignores a saved model of the other program.
A paused worker does not start. If it has an open task, `agents resume <worker>` ends the pause and does this change.

If a change stopped before its end, `worker.restore` finishes it from the switch journal before it reads a transcript. The cases below are exceptions.
It does this for an open pane also, because the new session can wait there for its task.
It can also finish a switch that has no saved request, from the claim, the journal and the model row, as the account move does (`accounts.md`).
The restore holds the worker lock, which proves that no other process runs this switch. The open task of the worker stays.
If the model row names the old program again before the switch finishes, the old session returns on its old account.
If the switch also did not change the worker, the restore clears the switch and continues as for a worker with no open change.
If the switch already finished and the worker has no open pane, the restore closes the switch. It then checks the holds and starts the session of the worker, as for a worker with no open change.
The restore does the same when the worker started a new conversation after the switch gave it the new session.
After a finished way back, this is the old session.
A finished switch does not return to the old program. If the model row names the other program, the start refuses, exits 2 and starts nothing. Correct the row with `agents set-model`, then resume the worker.
The checks use the program and the account that the change starts, because the model row can still name the old program.
On the way back, this is the old program and its account.
The same checks apply to a change that is scheduled and has not started.
The result of a detached run does not start the old session of a worker with an open or a scheduled change.
The result stays in the queue, and the worker gets it after the change.
These cases keep the change open:

- The worker is paused or exited, and the restore is not `agents resume <worker>`.
- No-worker mode is on and the change starts Codex.
- A hold on worker starts applies to the program or the account that the change starts.
- The switch has no saved request and cannot be read. The restore exits 8 and prints the reason.
- The switch has no saved request and did not stop the old session of an active worker. That session runs, or its state is unknown.
  Only `agents resume <staff ID>` or `agents move <staff ID> <account>` finishes this switch. Another restore continues as for a worker with no open change.
  For a fenced worker, it exits 8 and prints `worker transcript backend is unavailable`.
- The process of the Move still runs. The restore changes nothing, exits 8 and names `agents resume <staff ID>` for a later time.

A group move keeps the claim of each finished worker until the group ends. In that time, a restore handles this worker as a worker with no open change, also if its pane stopped.
A restore also handles a test worker as a worker with no open change when no saved request matches its switch.

#### Paused or exited worker

Of the restores, only `agents resume <worker>` starts a paused or exited worker.
Each other restore exits 0 if there is no other fault, and it reports the worker as skipped.
It prints `<worker>: The worker is paused and stays stopped.` and the resume command with the staff ID.
The report of `agents restart` names the worker only if the worker is one of its targets. The report of `agents reboot` does not name it.
The pause or the exit, the open task and a program change stay as they are.
If the session stopped after its `DONE` and before its end-of-turn hook, the restore delivers the finished reply to the director.
It does not do this for a worker with an open program change.
If the restore cannot read whether a finished reply exists, it adds the reason to the printed line and exits 0.
If the delivery cannot close the pane, the restore exits 8. The next restore tries the close again.
If the assignment ends the worker, the delivery removes the worker. The restore says this and gives no resume command.
If the session still runs, the restore says so. It sends no prompt and does not stop the session.
The result of a detached run stays in the queue until the worker resumes.
An account move also does not start a paused or exited worker. The next `agents resume <worker>` starts it on the new account. An open switch can keep its own account. `accounts.md` describes this move.

`agents resume <worker>` prints the worker result. A remote parent returns the same result.
The command also lists finished dispatches and reply paths for that worker.
It reports detached runs that it reaps and prints anomalies.

- The command reports `up` for an open worker or a confirmed program switch.
  The line gives the session, program, account and pane.
  After a switch, the command wakes pending results and removes the restart entry before it scans the worker once.
  If the expected session runs, the line gives its current pane.
  If the scan confirms that the session does not run, the command reports `session did not start` and exits 8.
  If the scan fails or gives no clear result, the command uses the confirmed switch result.
  A restart record error prints an anomaly and preserves the running result.
- An idle worker can stay closed. The command ends its pause or exit, prints `closed; its next assign starts it` and exits 0.

When the worker needs a start, the command checks no-worker mode and the holds on worker starts.
Then it ends the pause or exit and starts the worker.
This order also applies to a program change or a start for a detached run.
The saved command of an open pass repeats only after the pause or the exit ends, because an assignment refuses a paused or exited worker.
If one of these checks refuses the start, the pause or the exit stays, and the command prints the reason and exits 2.
A change that starts and then fails can leave the pause ended.

## Producer launch and admission

`resume <producer name>` uses `stop_resume.resume`.
Account moves and restart share the same resume arguments, account selection, and pane launch code.
Each producer uses its own tab in the `producers` workspace of the shared herdr session.
`config/staff.conf` supplies the workspace through `producer_workspace`.
`restart.producer_launch(row)` resumes `row.current_session` with the producer profile.
`restart.producer_resume(row, entry)` preserves saved launch options through `pane_record.configured_resume_arguments`.
It takes the family, model, and effort from the current producer profile.
`pane_launch` reads `--effort` and `--autocompact` as options with a value.

Claude launches read the role window from `[compact_windows]` in `config/models.conf`.
The role window applies on start, restart, account move, relaunch, transfer, and resume.
The unit session's recorded window takes precedence over its role setting.
An absent key or the value `auto` leaves the window to Claude.
The context hook reads the nearest Claude ancestor's window first.
It then checks `CLAUDE_CODE_AUTO_COMPACT_WINDOW` and `autoCompactWindow` in `settings.json`, in that order.

When the configured family matches the current session, a named resume uses that session.
When the family changes, `stop_resume._resume_once` uses the [program change](#program-change).
If the staff row does not identify the current family, the saved producer binding supplies it.
A repeated resume continues the open claim and its switch journal.
On a way back, the producer gets a model row of its own with the old model and effort.

`agents set-model producers` saves the default producer profile as `family:model:effort`.
The command writes `producer` in `[roles]`.
`models_registry.producer_launch_settings()` validates the profile for each producer start, restart, resume, move, transfer, and clone.
A named producer profile in `[roles]` uses `producer.name`.

The default row has this form.

```ini
[roles]
producer=claude:fable:medium
```

The model name is an alias that the shared model registry resolves.
`member_account.producer_account(kind, *, to="")` selects the account before admission.
An admitted producer's same-family resume uses `member_launch.configured_launch`.
It reads the member's saved account before the group account.
Both functions select the workers account for Codex.
Claude uses the producers account, or the showrunners account while the producers group has no selection.
An explicit `--to` overrides that selection before admission, and for an admitted Claude producer.

`accounts.eligible_producers(membership, family)` selects active, unpaused, local producers of the configured family.
`accounts.producer_settings()` returns the `LaunchSettings` of all producers, or `InvalidProducerSettings`.
Invalid settings exclude each producer.
`settings_report_scope` limits its warning to one per operation.
A workers swap includes active local Codex showrunners, unit directors and producers unless they are paused.
Each resumes the same Codex thread on the selected account.
A Codex showrunner or unit director keeps its thread, folder and pane when it resumes after a pause.
A plain resume uses the current workers pin or, without a pin, the current workers account.
A paused move uses its target account.
A change to the workers selection invalidates the previous pin.
Test members use their test account.
The director uses the Codex model from its named profile first, then from its role.
If neither has a Codex model, the saved launch of the conversation supplies it.
If the saved launch also names no model, the resume fails and keeps the session record.
A producers group move includes eligible Claude producers.
Claude unit directors and showrunners keep their group selection.

A repeated move selects a stopped producer even when its recorded home already names the target.
Only proof that the producer runs on the target permits the move to skip it.
`LiveAccountUnproved`, a `ResumeFailed`, identifies a live process with unreadable account evidence.
A move returns `StopFailed` with the unreadable account reason.
It sends no stop or start and makes no home change.
Producers, units, and showrunners share this move check and `member_account.repair_home`.
The move writes `home` only when it changes.
The home records an account; it does not prove that a start finished.

`pane_launch.write` owns retained producer bindings.
`pane_launch.producer_start(directory, expected)` writes the start contract before each retained launch, including an own-pane exec.
`ProducerStartExpectation(member, session, kind, folder, home)` defines the expected launch.
Publication checks the native identity, process generation, family, folder, and account.
The shared `.publication.lock` protects every pane record writer.
Publication replaces earlier bindings through the recoverable `.producer-publication` record without closing their panes.
`pane_launch.read_entries` returns no entries or lock file when the record folder is absent.
Resume compares source and destination pane locations before it lists panes.
An own-pane resume therefore needs no pane list call.

### Catch-up reader

`scripts/agents/catch_up.py NATIVE_ID [--blocks N] [--chars N]` prints the last blocks of a saved conversation.
A session that takes a producer role reads the earlier conversation of that role with it.
`NATIVE_ID` is `session:<id>`, `codex:<id>` or an ID alone. An ID alone selects the newest transcript of either family.
A block is one user message, assistant message, tool call or tool result. A tool block is one shortened line.
A Claude compaction summary is one block. A Codex compaction summary is encrypted, so only its time shows.
The reader finds transcripts through `scripts/lib/transcripts.py` and reads from the end of the file in windows that double.
`config/catch_up.conf` sets the default block count, the characters kept from one message, the tool line length and the first read window. Times use the user's zone.

`scripts/agents/catch_up.py NATIVE_ID --since-compaction` prints the last compaction and all later blocks in transcript order.
The compaction block shows the Claude summary or the Codex compaction time.
If the block count is below `blocks` in `config/catch_up.conf`, the reader adds earlier blocks up to that total.
The `--blocks` option has no effect with `--since-compaction`.
Earlier blocks print before the compaction in transcript order.
The reader skips blocks with empty text.
If the transcript has no compaction, the reader prints from the start.
The message and tool line limits come from `config/catch_up.conf`.

`scripts/agents/catch_up.py NATIVE_ID --user-prompts --near ISO_TIME [--minutes N]` reads prompts from the saved transcript.
`nate_turns.transcript_prompts` reads Claude prompts typed between turns and during a turn.
It includes old human queue attachments without a command ID.
`near_minutes` in `config/catch_up.conf` sets the default window on each side of `ISO_TIME` to 10 minutes.
If `ISO_TIME` has no offset, the reader uses the user's time zone.
The reader prints each prompt in full with its time in the user's zone, in `%m-%d %H:%M:%S` format.
It prints Claude prompts in time order and uses the time on the queued attachment when available.
It skips tool results, hook text, system reminders and messages from other sessions.

### Create a producer

`agents add-producer NAME` validates the producer profile in `config/models.conf`.
The create command validates the name and records the README text before it writes the README.
The staff owner publishes the creation machine and creation ID under `[producer_creations]`.
The staff owner compares names without case distinctions and refuses a claim when a marker or staff row exists.
The staff owner checks the current marker before removal.
A pending creation requires the local creation record on that machine.
Resume on another machine names the machine that holds the record and gives the `add-producer` command.
It creates the README from `templates/producer/README.md` when the README is absent.
The first conversation receives a prompt to read the README and run `/producer:produce`.
The creation record keeps the time for prompt recovery after a failed start.
Resume accepts a matching Codex user turn even when the turn has no timestamp.
A malformed Codex rollout line blocks automatic retries of the opening prompt.
Check the reserved pane for the opening prompt.
After a successful creation or a repeat, the command tells the List producer (`page.list.owner`) the name, staff ID and job.
The notice key `producer-added-<staff ID>` with a 1440-minute window stops a second notice.
A failed notice exits nonzero; repeat the command to send it.
If the prompt is absent, run `agents resume NAME --resend-opening-prompt` on the creation machine.
The command sends the prompt once when the pane is idle and its input is empty.
The create or resume command removes the shared creation entry after prompt confirmation, staff admission, and pane publication.
The command reports the staff id, account and tab.

### Rename or retire a producer

`agents rename OLD NEW` renames the staff row and retains the staff id.
It updates the session label and tab title.
When the document folder has the old name, the command moves it to the new name, updates the staff document path, and changes the full old path in the vault.
Rename and retire refuse while the producer has a pending admission.
The command saves its steps in `<pane record directory>/.producer-rename-<OLD>` and removes this record at the end.
If a rename stops, the same command continues from the saved step.
The command refuses a different new name. The message gives the saved new name.
If the producer of the record has no staff row, `agents rename` fails and keeps the record.

`agents retire NAME [--to PRODUCER]` requires no open questions.
If a real producer without a clone source lacks `handoff.md`, the command requests the file and returns.
The command stops the conversation and waits for the shell before it closes the tab.
It then reads the open List items.
It moves those items with log source `agents retire` and tells each item's showrunner.
The retirement receipt keeps the session id and notices.
The command records notice delivery after the send succeeds.
A retry refuses if the producer has a different session id.
The command removes the staff record after a final read confirms that no open List items remain assigned to the producer.
Before it removes the staff record, the command completes the vault lines of each stopped rename that holds the producer's staff ID. It then removes that rename record.
- If the present document folder of the producer exists, the full old path changes to this folder. If this folder is the old folder, no line changes.
- If the staff record still gives the old folder, and the old folder and the new folder in the rename record both exist, no line changes. The command prints one line with both folders and the files that have the old path.
- If the present folder does not exist, the full old path changes to the new folder in the rename record.
- If neither folder exists, no line changes. The command prints the same line.
- If the rename moves no folder, no line changes.
- If a search or a write fails, or a file still has the old path, the command fails. It keeps the staff record, the names and the rename record. It prints the retry command with the staff ID.

It keeps the conversation files.
The command removes the producer's own creation, cast and saved clone records, and its idle lock files.
It does this for the current name and each former name, so another producer can use these names.
A record belongs to the producer when it holds its staff ID or its conversation ID.
The command keeps a record of another producer.
A damaged record names no owner. The command removes it only if no staff row and no open creation has the name.
A damaged rename record with an ID in the file name stays. It blocks no command that uses a name.
It prints one line for each damaged record. If it keeps the record, the line says that the name is in use.
If a record is damaged and the staff record is incomplete, the command fails and keeps the damaged record and the receipt.
The command prints the retry command with the staff ID.
A real producer keeps its document folder.
The command removes a test producer's private document folder only if each entry is a regular file named `README.md`, `.gitignore`, or `handoff.md`.
It keeps unsafe or shared folders and prints the path and the reason.
The command checks only the recorded local folder directly under `producer_folder_root`.
It holds the start lock for the folder name and checks all staff rows, clones, pending starts, and the folder mount.
It prints the path before removal.
If a system error interrupts removal, the command keeps the receipt. It prints the retry command with the staff ID.
Producer clones and test producers skip the handoff request.
The command can retire a test producer in one run without `handoff.md`.
When staff removes a test producer, it records the model keys for the producer's current and former names.
`agents prune-test-state` removes those model overrides after the test producer is absent.
After the registry save succeeds, prune clears the keys for the overrides it removed.
A later producer can use the same name and save a new override before admission.
Prune keeps an override if an enrolled producer owns the name.

### First start

`ProducerFirstStart(name, folder)` represents a producer before staff admission.
`agents add-producer` starts it. `agents resume NAME` continues a pending creation.
It is separate from an admitted `StaffRow`.
`producer_folder_root` in `config/staff.conf` defaults to `~/rust/hanadocs`.
The first start requires `<root>/<name>/README.md`.
A producer named `ada` uses `~/rust/hanadocs/ada/README.md`.

The first-start path uses this order:

1. Lock the producer's first admission through `staff.slot_operation`.
2. Adopt one proved live session with the producer name before a new reservation.
3. Reserve the producer's tab in the configured workspace.
4. Save `PendingProducerAdmission(pane, terminal, kind, home)` at `_producer_admission_path(name)`.
5. Start without a resume argument through `restart.producer_first_arguments(name)`.
6. Prove the native identity through `Herdr.producer_admission_launch`.
7. Admit the row through `staff.ensure("producer", ..., runtime_id=identity)`.
8. Publish the retained binding through `pane_launch.staff_admitted` under `producer_start`.
9. Remove the pending admission record after publication succeeds.

`producer_conflicts` uses `sessions.running_sessions`, the Codex index, and loaded daemon threads.
It checks live agents in producer workspace tabs and panes with the producer label.
An empty labeled shell does not count as a live session.
`adopt_named_producer` adopts exactly one proved native conversation without a launch.
Adoption by name checks the launch arguments for a bound profile. Only cast checks the live conversation during adoption.
It records that session as `current_session` and preserves its account and working folder.
It records the configured producer folder as the document location.
It saves the proved account home in the staff row before it publishes the pane binding.
It publishes a retained binding when the live session has a proved pane.
Two live sessions cause refusal before any staff write or launch.
An unproved live session also causes refusal.
The refusal names each conflicting session ID and pane on one line.
An unreadable Claude registry or daemon registry refuses producer admission.
Recovery checks live sessions before it resumes a retained conversation.
Recovery adopts a different proved live session and removes the pending admission record.
Recovery resumes the retained conversation only when no other live session carries the producer name.

`agents cast SESSION producer NAME` checks the live profile and validates the proposed row before it writes the cast journal.
The preview also validates an existing row that matches the proposed profile.
The command resolves the session ID or tab name first. Several matching tabs always cause a refusal.
If no tab matches, the refusal lists the tab name and session ID of each live conversation without a staff row.
Only the same conversation can continue the saved job. The journal records three stages.

1. At `started`, the command reads the same conversation again and uses its current model and effort.
   It saves the profile, prepares the README, admits the staff row and publishes the pane.
2. At `admitted`, the command uses the saved profile to stop and resume the same conversation.
3. At `resumed`, the command sends the List notice for a regular producer. It then removes the journal.

After resume, the cast closes the original pane only if the same terminal has an idle shell with no other process.
The cast keeps the producer pane. A retry uses the source pane and terminal IDs from the journal.

A test cast tells the producer to contact no session. Test producers skip the List notice during creation and cast.
At `started`, the journal has no staff ID. Retirement removes it only if the conversation ID matches.
At `admitted` and `resumed`, the journal includes the producer staff ID.
Retirement removes that journal by staff ID even after a transfer changes the conversation ID.

To continue after admission, the same staff row must still name the saved conversation.
If the conversation stopped, give its ID, the original selector, the saved tab name or the producer name.
Without a matching staff row, only a live conversation can start a new cast at these stages.

A different conversation uses the new job. It replaces the journal at the first write after the checks.
A refusal before that write leaves the journal intact. A preview never changes the journal.
If the live conversation already holds the name, the command removes any unrelated journal and reports success without a restart.

If the journal has no valid stage, use the removal command in the error message. Then repeat the cast.
After an interrupted write, repeat the cast if the error gives that instruction.
To remove the matching staff row and journal instead, run `agents retire NAME`.
If the List notice fails, `agents transfer NAME` leaves the journal with the old conversation. `agents retire NAME` clears it by staff ID.

`agents cast SESSION unit [NAME] --showrunner SHOWRUNNER [--plan PATH] [--unit-type direct|merge|style] [--dry-run]` gives a live Claude or Codex conversation a unit role.
The tab title supplies the default name. A native session ID requires NAME.
The command checks the repository and staff role before admission.
It does not wait for an open turn or form. Finish them first, because the stop ends them.
The preview shows the source folder, unit worktree, branch, accounts and named row with the live model and effort.
The cast saves this row before the stop. The default unit profile stays the same.
After the unit opens in another pane, the cast closes the source pane under the same conditions as a producer cast.
The cast saves a record for the showrunner and unit before it writes the profile.
The terminal prints `agents cast SESSION unit NAME --showrunner SHOWRUNNER` with the conversation ID and options before the stop.
Repeat that command after an interruption. The cast removes its record after it clears the opening and launch intent.
Retirement removes this row. For a live or test unit, `agents set-model units --member STAFF_ID --remove-override` also removes it.
The attach path in `add_unit.py` stops the source and proves that the process ended.
It resumes the same conversation in its original folder on the units account.
A new unit waits on standby without a plan.

`agents stop NAME` resolves a producer name to its row's `current_session` before tab label selection.
Several tabs with the producer label therefore do not select a different conversation.
The shared native process reader uses Claude's session registry to prove a plain `claude` start.
The process arguments need no session ID.

`agents transfer NAME` gives a producer role to the conversation that runs it.
`producer_transfer.transfer` checks for a pending admission while it holds the `producer-first-NAME` slot.
If an admission is pending, transfer asks the user to run `agents resume NAME` first.
`producer_transfer.transfer` holds the `producer-first-NAME` slot and the row lock for these steps:

1. Refuse a caller that another staff row records. Refuse a producer on another machine.
2. Prove the caller through `stop_resume.producer_adoption_launch`: native id, family, account home, folder, and pane.
3. Refuse a Claude caller outside the selected producer account. Print the `agents move` command.
4. Read the settings through `models_registry.producer_launch_settings`. The family of the producer profile must match the caller.
5. Stop the old conversation through `restart.stop_row`. Print its `catch_up.py` command. Wait for each shell before closing its pane.
6. Write the row through `staff.transfer_producer`, then publish the pane record as the producer binding.
7. Give the tab the producer name through `retitle_row`; the saved layout supplies the position of the old tab.

`restart.restart(stop_all=True, only=(row id,))` then restarts the caller outside the row lock.
The restart runs in a detached process and sends no opening prompt.
The row id, the document, and the `staff:<row id>` message queue do not change.
Each step is safe to run again; a caller that already holds the row skips step 5.

`agents remove-stray NAME SESSION` removes a local stray producer conversation.
The command uses this order:

1. Refuse a session that any staff row records as its `current_session`.
2. Prove the producer name and native process identity before the stop.
3. Save `PendingProducerCleanup` before the first change.
4. Stop the selected conversation through `stop_resume.stop`.
5. Delete the admission record if its saved content still matches the proved admission record.
6. Close its proved terminal through `Herdr.close_retained_pane`.
7. Delete its transcripts across Claude account projects folders through `Path.unlink`.
8. Delete the failed start record of the session with `shutdown_failures.forget`.
9. Delete the cleanup record after every step completes.

The pane and terminal match also applies when no retained launch entry exists.
The cleanup record path is `<pane record directory>/.producer-cleanup-<name>-<session>`.
The record holds the name, session ID, process IDs, process start times, agent kinds, and herdr session.
It also holds the pane IDs, tab IDs, terminal IDs, admission match, admission content, and transcript paths.
`ProducerCleanupStep` stores a progress hint.
Each command checks every saved target, regardless of that hint.
A process stop is complete when the saved PID is absent or has a different process start time.
An absent saved pane needs no closure.
The saved tab and terminal IDs protect other targets when the pane still exists.
An absent admission record or transcript needs no deletion.
Each completed step atomically saves its progress before the next step starts.
A repeated command reads the saved targets without native identity discovery.
Each step permits repetition after a failure between its action and its progress write.
A lost stop progress write cannot require a removed registry entry or absent pane metadata.
Cleanup also completes when only the saved transcripts remain.
A failed pane closure retains the terminal target even without herdr session metadata or a retained launch entry.
A failed transcript deletion retains the transcript targets.

Pane closure preserves other panes in the same tab.
The command adds no permission rule and uses no shell deletion command.
A repeated command prints `unchanged` when no cleanup record or selected resource remains.

The record path is `<pane record directory>/.producer-admission-<name>`.
The saved record also holds the folder.
A repeated resume uses the saved record to complete the admission.
Later resumes use the admitted row's `current_session`.
The pending record retains the original account.
A conflicting `--to`, family, or folder returns failure and preserves that record.

A lost or replaced reserved pane requires proof that its retained conversation stopped.
Recovery reserves another pane and transfers the retained entry without `pid` or `proc_start`.
It then retires the lost pane's launch.
A shell is eligible only without a retained entry or with this pending producer's identity.
A shell with another session's retained launch stays unchanged; recovery opens another tab.

`_resume` checks pending admission before it reads the model registry.
A registry error during pending admission returns `ResumeFailed` and preserves the record.
Without pending admission, a registry error permits the generic resume lookup.
The [upkeep service](herdr-restore.md#restore-services) recovers admitted producers after server loss or reboot.
`agents stop NAME`, `agents stop --all`, and local producer exit save an exit hold before the stop.
If the stop fails, the command restores the previous hold.
A remote producer exit saves a pause before the stop and changes it to an exit hold after confirmation.
If the exit hold write fails, the pause keeps the producer stopped.
The staff row stores the hold. The restart record keeps the producer's fixed ID for `agents restart`.
Upkeep checks the hold under the producer's row lock. It reports the skipped producer once per run.
`agents resume` and `agents restart` clear the hold after the producer starts or a live process confirms it already runs.
Resume in the producer's own pane clears the hold before `execvpe`, so upkeep can retry if the new agent exits.
A saved restart ID alone does not block upkeep. A crash without an exit hold remains eligible for recovery.
Accepted limit: a storage fault after the hold write (a failed directory sync, or an unreadable staff record during rollback) can leave a running producer with a hold. Upkeep then does not recover it after a crash; `agents resume NAME` clears the hold.

## Worker resume results

A session move selects only worker rows whose staff `parent` names the moved row.
Owning a run does not select every worker in that run.
The fixed staff ID identifies each child once, even when several runs name it.

`inventory.worker_resumes` returns `WorkerResume` results from `resume_message.py`.
`Resumable` and `Idle` carry `ClaudeChildResume` values.
Each child has one result:

| Result | Evidence | Message |
|---|---|---|
| `Resumable` | The child's turn was live | The unchanged command from `resume_worker_command` |
| `Idle` | The child's readable turn was not live | `idle` and `nothing to run now` |
| `Unavailable` | The run, worker record, or known staff role is unavailable | One `anomaly:` line with the child and reason |

The reader selects staff members under the moved parent.
It reads each member's backend and current native session.
The member's `KnownWorkerRole` supplies the child's role without a history fallback.
A Claude child uses its `impl_worker_<slot>.json` record and the matching status file.
The status reader searches the run root and the work folders of the run; it does not search `tmp/**`.
A readable status other than `implementing`, including `capacity_exhausted`, gives `Idle`.
An unavailable child does not hide another child's result.

`session_staff.worker_run_entries(snapshot, rows)` returns real `(run, entry)` pairs.
`worker_run_index(snapshot)` also includes owner-marker runs without a worker record.
Source release uses native process evidence and does not scan those runs.
Both readers share one scan and report unreadable evidence as anomalies.
`unit_runs.run_folders` preserves root and name order, removes duplicate resolved paths, and skips each root's `active` marker folder.
An unreadable root does not prevent reads of other roots.

Pane worker resumes use `PaneWorkerResume` with a fixed staff id and an active dispatch id.
The director receives `Worker <staff id>: busy dispatch <dispatch id>` for each active direct child.
The message names idle children separately.
It keeps the account move source and destination.
Restart and pane restore select each worker's current staff parent directly.
Closed idle workers stay closed until their next assignment.

`quota_state.no_worker_mode()` reads the quota state at each call, from the current `XDG_STATE_HOME`.
`scripts/whoami/quota_state.py` is a leaf module, so restart, resume and worker code never import `quota_alert`.
A missing or unreadable state reads as off.
In no-worker mode, `worker.restore` prints `<worker>: not resumed: no-worker mode` for each Codex worker it would start or resume, and leaves it stopped.
Only natedev stops Codex sessions at weekly zero with credits off.
The quota pass holds the workers move run lock through each stop.
It skips the stop if it cannot take the lock without waiting.
On Linux, the quota pass selects Codex processes and their descendants by the directory identity of `CODEX_HOME` in the process root.
If the process omits `CODEX_HOME`, the pass uses that process's `$HOME/.codex`.
It verifies each pinned process's account home, lifetime, and Codex tree before it sends any signals.
It sends SIGKILL to each verified process.
One `kill_grace_seconds` deadline bounds the wait for exit after SIGKILL.
Before the first signal, the quota pass saves the account's staff workers, their open passes, and the selected process lifetimes.
It holds each available worker lock through the stop.
It includes workers with busy locks in the cleanup request and continues the stop.
The quota pass uses Herdr to check process ownership after it sends all signals for all accounts.
If Herdr cannot prove ownership, the worker stays unresolved for a later pass.
Each worker's cleanup can start once its recorded processes have exited.
The cleanup checks each worker's account, session, and open pass under the worker lock.
An unknown backend or unreadable pass keeps that worker's request open for a later check.
The cleanup records completion after success. A later quota pass retries incomplete cleanup.
In no-worker mode, no command starts new worker work. Each refuses with exit 2 and the `quota_state.NO_WORKER_START` text:
- `assign.sh`, before it writes run state;
- `worker.py add` and `worker.py assign`;
- `worker_panes.py start-or-resume`.
In the mode, `style_plan.py next-phase --session-dir` restores the run and phase records of each ticket and sends no assignment. It prints `style-ticket-<id>: <the refusal text>`, and the director does the ticket directly.
`worker.restore` and account moves keep work that started before the mode, so a Claude worker with an open pass resumes.
`agents restart`, the restart of a director, `agents resume` and unit recovery all restore workers through `worker.restore`.
A skipped worker leaves the restart record. After the mode ends, the next assignment starts it.
If the worker is paused or exited, no assignment starts it. Only `agents resume <worker>` starts it.
`stop_resume` refuses a Codex worker row with `no-worker mode keeps Codex workers stopped`, before it opens a pane.
`resume_message.worker_mode()` gives `WorkersHeld` in no-worker mode.
The resume, restart and relaunch messages of an active director then carry the `no_worker_mode_on` text from `config/accounts.conf`.
These messages have no worker lines.
A terminal relaunch of a paused director sends the pause notice.
Pane worker resume uses the dispatch record and transcript to select one step.
An idle worker receives a continuation prompt when its transcript contains the open dispatch.
Restore holds the dispatch lock across the record read, receipt read, and prompt delivery.
Restore, named resume, and director notes use one receipt rule.
An unsubmitted dispatch keeps the saved assign command and its saved prompt path.
Director notes reuse shared dispatch history reads.
A matching DONE or a finished record suppresses the resume step for that pass.
A later detached result does not require another DONE.
Restore uses the worker pane with the proved native identity for its continuation.
It checks that the worker is idle. The prompt checks the native identity again before it sends input.
The decision reads the record and transcript once per worker and uses the restart's shared run index.

## Launch names

`LaunchNames.read()` supplies one staff snapshot for lookup, labels, and restore.
The Mac obtains that snapshot from the staff owner through one SSH read.
The native session ID selects the staff row and its current name.
An unavailable staff read preserves the saved launch name and prints a diagnostic.
An empty name does not clear an existing title.
Restore updates a stale tab title even when its pane title already matches.
A resume resolves the saved staff reference to its current native session.
Saved launch marks contain no copied `STAFF_ID`.
The [pane restore](herdr-restore.md) uses this same naming policy.

## Restart

A status pass shares one Codex snapshot, one worker-run search, and one pane observation.
It reads pane processes through a direct socket batch and reuses the results during that pass.
The server accepts one request per socket. The batch reads those sockets in parallel.
Read-only layout results share their data. Listed rows use shallow copies for caller edits.
The launch helper uses the same Codex snapshot.
Confirmed stops remove the selected rows' old Codex liveness entries.
An unconfirmed stop checks only its target's current identity and process generation before a launch.
A live target stays running. An unreadable target stays on the restart list.
A missing rollout file or changed generation alone does not prove exit.
Restart launches after a failed stop only when it proves absence or a different process running another conversation.
Worker restore uses the shared run index.
The stop helpers use the shared Codex snapshot.
Action checks still prove the target process before a signal.
Independent rows stop and start in parallel.
`restart.start_parallel` in `config/shutdown.conf` limits concurrent native history loads during a bulk restart.
The default is 4. The accepted range is 1 through 64.
`worker.stop_parallel` limits concurrent worker stops in no-worker mode.
Each row stop reads the pane list and pane processes once, inside its own `herdr.observation_snapshot()`.
Each identity check forgets its pane's evidence before it reads that pane again.
A pane process that exits between the pane read and the process read counts as starting or exiting; the scan prints no notice.
Each restore line starts with the staff name, including worker restore results.

Before a power-off, run `agents stop --all`.
After login, run `agents restart`.

`agents stop --all` selects live Claude and Codex rows on this machine from `staff.json`.
The selection includes producers, such as the List producer.
A complete unscoped read prunes recorded rows whose sessions still run.
Each prune checks current liveness again while it holds the row lock.
A refused row lock preserves the entry.
A partial liveness read prints an anomaly and prunes nothing.
Recorded stopped rows remain pending.
Each stop holder saves its selected rows while it holds their row locks.
After a refused stop, `agents stop` removes the provisional entry for a non-worker before it releases the row lock.
No command clears the whole record.
It starts nothing.
`stop --all --only ID[,ID...]` and `stop --all --account ACCOUNT` merge selected rows into the record.
These scoped stops preserve other saved rows.
A live session without a staff row prints one anomaly line. Stop does not save it.
`agents restart --all` uses the same selection and stop loop, then resumes the selected rows.
Restart keeps the saved entry after a failed or unconfirmed stop.
If restart ends before the start step, a later `agents restart` can resume the session.
After worker recovery, restart checks the original stop target again before it removes the entry.
Without a stop target, restart uses the existing live conversation check.
For a worker selected by ID, the current conversation must also run in the target process.
If either check fails, restart keeps the entry. Each restored worker leaves the list independently.
An earlier worker entry stays on the list until worker recovery resolves it.
Before it stops a worker, restart checks the settings for that worker's assigned role.
If the settings are invalid or unreadable, restart reports the role error and leaves the worker running.
Restart checks the worker's current role under its row lock. If the role changed, restart leaves the worker running.
Other selected rows continue through stop and restart.
Worker restore uses the checked policy if the role still matches.
A role write between the last restart check and restore can make restore refuse and leave the worker stopped.
If this rare race occurs, a later restore recovers the worker when its role and the role's settings are valid.

`agents restart ACCOUNT --all` selects live rows on that Claude or Codex account.
It reads the account from each observed process environment.
A hosted Codex thread uses its daemon's account home.
Selected rows restart on ACCOUNT.
Each worker matches its own account.
Filtered restarts leave unselected owners and workers unchanged.
Without `--only`, the count omits sessions that do not match ACCOUNT.
A live worker without account evidence then prints `NAME: left alone; account unknown` once.
Without `--all`, ACCOUNT filters saved rows by their last session's account.
An unknown ACCOUNT prints one error and returns status 2 before any stop.
`--dry-run` lists selected rows and reports missing targets. It changes nothing.
Without ACCOUNT, the existing selection and role accounts apply.

`--only ID[,ID...]` also limits `--all`. A live session must match both ACCOUNT and `--only`.
`--all --only` accepts staff IDs and current session IDs. A name does not select a session.
The count includes unknown IDs, names and stopped sessions. Each gets one line with the reason, even in a dry run.
The report gives `agents restart --only ID` for a stopped local session with a launch folder and no hold.
If the worktree no longer exists, the report gives the reason and omits the command.
For an exit hold or a pause hold, the report names the hold.
For a remote session, it names the computer. For an unreadable state, it gives the reason.
The parent resolves session IDs to staff IDs before it waits for upkeep.
If upkeep changes the session ID, the command still selects the same staff row.
The child uses the selected IDs and the reasons from the parent.
The child does not stop sessions that ACCOUNT excludes.
With `--only`, the count includes each requested session that ACCOUNT excludes, including workers.
The report and the dry run say if the session uses another account or if the account is unknown.
The restart returns 1 for these exclusions.

For every `--all` restart, a stop without a target sends no signal. Restart checks the conversation.
If Claude or Codex still runs with a process ID, the report keeps the refusal reason.
The session does not count as back. Plain `--all` restores the stopped workers of a live director unless the director is paused.
If the stop selected a target, restart first checks its PID and start time.
If the process still runs, the report keeps the stop reason. The session does not count as back.
If the director runs without a pause hold, its selected workers can restart even when the command cannot read the launch details.
After the target exits, restart checks the conversation.
After the target exits, a live Claude director with a process counts as back.
If the stop state of an active director is unreadable, plain `--all` retries the check once.
It checks the original target first if one exists.
If either check proves the conversation stopped, restart starts the director and restores its workers.
If the start fails, the report gives the start error. The entry stays pending.
A worker that stops with its director stays pending if restart cannot confirm the worker stopped.
A new Codex client cannot prove that the thread stopped.
The named report says `Could not confirm the restart` if a Codex thread still runs after the target exits or if evidence is missing.
The named restart keeps the saved entry and returns a nonzero status in these cases.
Without `--only`, an unreadable state still uses the normal error and retry rules.
A failed stop alone does not change the exit status of plain `--all`.
`--only` without `--all` starts a stopped session and restarts no live one.
For a session that already ran at the start, except a worker, the report says that the command did not restart it.
The report then gives the `--all --only` command and does not count that session as back.
A stopped session that starts before or during the retry counts as back.
The retry checks the session under the staff row lock before it removes the saved entry.
A named restart returns 0 when all selected sessions return without a start error.
It returns a nonzero status for an incomplete named restart. A dry run can return 0 with missing IDs.
An `--only` run observes only the requested rows as restart candidates.
It judges workers only for selected worker rows and their parents.
It retains incomplete evidence and anomaly lines for a selected worker.
It skips the scan for live sessions without staff rows.
The shared pane read still supplies complete identity evidence.
A run without `--only` keeps the existing observations.
If a stop includes the caller, restart continues in a detached process before the first stop.
The caller prints the restart log path and returns 0 when the child claims the log.
The child writes the final report and returns the restart status.
Other restarts run in the caller's process.
A stop checks the current conversation before it sends a signal.
A failed row does not stop other rows.
After the start pool finishes, restart reads each failed unit director or showrunner conversation again.
If the read proves that the conversation stopped, restart retries that start once with the same arguments.
A successful retry prints only `<name>: down; started`.
If the row becomes live before the retry launches it, the retry prints only `<name>: unchanged`.
A second failure prints `<name>: down: <reason>` on stdout and keeps the row pending.
An error without text uses its type name as the reason.
A live or unknown conversation gets no retry.
When `--only` confirms that a stopped session now runs, the report counts it as back.
The same line includes start errors after launch, including unconfirmed readiness on either attempt.
The command returns 1 if a readiness error remains, even when the session runs.
If another process started the session, the report omits placement and `AgentNotStarted` errors from before launch.
Trust-write failures and row-lock refusals keep their existing behavior without a retry.
An unreadable native identity in a retained pane excludes that pane from placement candidates.
It does not abort another row's launch.

`agents restart` resumes the saved rows that do not run.
`agents restart` and `agents stop --all` print the log path first.
The commands keep the full report under `shutdown_state_root()/logs` and retain the files.
A command that stops its caller continues in a detached process.
The parent gives the detached process access to the open log file.
The detached process fixes the selected staff IDs before it attempts the claim.
The report uses these IDs for its session count.
The detached process creates a claim file before it stops any session.
On Linux, the detached process confirms the claim to `systemd-run`.
On macOS, the detached process confirms the claim through a pipe.
The parent tries to create the same claim file after the launcher returns.
If the child claims the log, the parent prints one line with the log path and the background status.
The child writes a failure report if a step fails after it claims the log.
If SIGKILL or power loss leaves only the log path, run `agents restart` again.
The failure report names each selected session and records its known result.
The detached process writes and flushes the full list of sessions before it stops any session.
If the parent claims the log, it reports the count, the cause, and the step in the terminal and the log.
A child that starts after the parent claims the log exits without stopping any session.
If a report write fails, the child tries the same log again and returns a nonzero status.
If the second write fails, the child writes the full report to stderr.
The Linux user service sends stderr to the journal.
Its final line includes the names and steps for unresolved sessions from the first process.
If log setup fails, the first line gives the path and the rest of the report still appears.
If the command needs to detach, the report gives the repair for the log error.
For an unknown log error, Nate sends the error to the top-level showrunner.
The report counts confirmed sessions out of the total, including workers.
Restart counts resumed sessions as back.
A restart without `--only` also counts sessions that already run as back.
Dry runs show the count and list sessions without making changes.
Each unresolved session gets one line with its name, the reason, and who does the next step.
A worker line also names its owner.
The final line gives the open steps for the directors and Nate.
If there are no steps, the final line says `Nothing for you to do.`
Restart keeps entries that need another restore attempt.
Restart reads the dispatch state and live detached runs by worker staff ID.
Restart counts a worker as back when it needs no resume message or when restart sends the message.
Restart sends a required resume message before it tries to recover the worker's completion.
If recovery fails after the resume, the worker counts as back and the report gives the director's step.
If removing a saved entry fails, the report names the session and gives Nate's step.
Restart removes only worker entries that it resolves.
Run `worker.py restore` in the owner session to see completed dispatches in open phases.

Herdr upkeep skips row work while a stop or restart holds the activity lock.
Saved rows can remain after the activity lock closes.
Stop pauses upkeep and waits for its producer row locks before reading fresh staff and liveness data.
The `upkeep_row_wait_seconds` setting in `config/shutdown.conf` limits the wait.
If the time expires, the report names the row and gives the command to run again.

A restarted unit director or showrunner gets one continuation message in its current conversation.
The shared resume message builder supplies the text.
The default cause is "agents restart ran".
The restart option `--why TEXT` replaces that cause.
The message asks the session to continue its work.
If Codex message delivery fails after launch, restart reports one anomaly line with the director's name and the first error line.
The director counts as started and leaves the restart record.
Restart checks each unit director and showrunner that it starts with a continuation message.
The check uses the launched account home and native session identity.
It reads only turns after that director's start.
Herdr keeps one cursor for each native transcript and preserves the requested cursor's launch offsets.
The Claude resume check uses the requested cursor when the pane reports the same ID.
The check creates its own cursor when the pane reports a different ID.
Herdr waits for the native session identity and uses that identity to check the opening prompt's target.
A starting agent can lack its registry record, its process start time or its argv.
Herdr retries the identity read and the target check until the launch deadline.
The pause between tries starts at `PANE_POLL_SECONDS` and doubles up to `START_RETRY_MAX_SECONDS`.
Herdr reports each reason for retaining a target once per target during an opening prompt attempt.
Only a failure at the deadline prints the native session error.
Herdr checks the requested and discovered transcripts before typing, sending Enter or reporting a failure.
If the send gate finds a different native ID, the failure check includes that ID's transcript.
The receipt check reports a matching turn, a readable search with no match, or unknown evidence.
An inaccessible transcript directory gives unknown evidence.
Unknown evidence blocks a send.
A matching turn gives the submission state `confirmed`.
A new launch with no transport process gives `not_sent` when Herdr finds no matching turn.
All other results without a matching turn have the state `unknown`.
Add-unit closes a session for an opening prompt failure only when the state is `not_sent`.
Herdr uses the last native ID reported by the pane to publish the staff relationship.
When a transcript confirms the prompt during startup, Herdr publishes the staff relationship before it returns success.
Staff publication uses the remaining launch time.
The result reports a staff publication error in a separate field.
A change in the recipient does not cancel a matching turn.
Herdr requires one registered foreground agent and a recorded recipient for the same process.
The registered agent must lead the foreground group or be a Claude child of the group leader.
Herdr accepts the child only when its direct parent runs the package's resolved `scripts/lib/relaunch.py` with the `run` argument.
The parent is Python, or the Bash of `scripts/lib/relaunch_wait.sh` with that same command after it (`scripts/lib/relaunch_command.py`).
Herdr reads the live child and parent identities before and after it reads the parent command.
Herdr reads the parent command again and refuses input if either identity or the command changes.
Herdr limits the slash-command record lock to the remaining launch time.
Herdr prepares the slash-command record before it reads the transcript.
After the gate accepts the send, Herdr writes the record.
Herdr can evict an old record after the transport starts.
If startup fails, Herdr removes the new record and keeps the older records.
Each attempt reads the transcript for a matching turn before it checks the pane.
The gate reads the composer first, then checks the terminal and registered foreground recipient.
The gate checks that the agent is idle before record publication and transport.
Typing requires an empty composer. Herdr types at most once per launch.
An empty composer ends Enter retries for that launch.
Retries of `add_unit.py`, `add_showrunner.py` and `agents promote UNIT` check the transcript before they send Enter for a matching draft.
A rerun in the retained pane never types the prompt.
If the composer is empty at the deadline and the transcript has no matching turn, Herdr reports "sent once, not confirmed".
The terminal, process, or composer can still change between the last check and the terminal's receipt of input.
The launch deadline limits the pane queries and both transport calls.
The prompt transport uses the remaining time after its process starts.
Outside account moves, a resume prompt refusal can tell the operator to check the retained pane and send the prompt by hand.
For a Claude launch with an opening prompt, restart uses the greater of `start_seconds` and `opening_prompt_seconds`.
`config/shutdown.conf` sets these limits to 20 seconds and 90 seconds.
The operation deadline can reduce either limit.
Other launches use `start_seconds`.
The launch limit covers the start, input readiness, and proof of the opening prompt's user turn.
The separate resume check then requires an assistant turn or tool call.
The cursor skips complete historical records without parsing their JSON.
Herdr preserves a caller's cursor and prepares one before the start command when the caller supplies none.
If the native session identity changes, the cursor reads that transcript from byte zero and filters turns by the launch time.
The cursor retains observed turns, so prompt submission does not remove evidence from the resume check.
The reader leaves a final record without a newline unread until the writer completes it.
The launch boundary follows the last complete newline.
A malformed Codex record with a newline makes the transcript unreadable.
A Claude transcript missing from the current read also makes the transcript unreadable.
A matching user turn followed by an assistant turn or tool call confirms resumed work.
A slash command matches in the form that Claude saves: its command name and its arguments.
All checked directors share one deadline.
The check ends as soon as every director resumes.
After the deadline, the report names each director whose check failed.
The reason can be a missing continuation message, no work after the message, or an unreadable transcript.
The director checks the continuation message.
It skips paused and exited directors, unchanged rows, failed starts, workers, producers, dry runs, and stop-only commands.
It does not change the exit code, restart record, or staff.
config/shutdown.conf sets resume_check_seconds=180 and resume_check_interval_seconds=5.

A paused director starts and keeps its pause record during restart or reboot.
Restart sends the pause notice and leaves the director's workers on hold.
Restart, reboot, and resume use the same Code Mode takeover steps for active and paused directors.
These steps keep the pause record.
For a paused director with a pending takeover opening, `agents resume` completes the takeover and keeps the pause.
A later `agents resume` can then clear the pause and send the continuation.
The takeover opening includes the pause message after the takeover line.
The pending record keeps the opening text from the switch.
A pause that starts after the switch does not change the saved text.
Workers that stay stopped keep their restart entries until they resume or a later action removes the entries.
The pause continuation stays available to `agents resume`.
An exited director stays stopped and keeps its exit record and restart entry.
A running row gets no continuation message.
Producers keep their existing start behavior.
Herdr server restore keeps its existing start behavior.
A row leaves the saved list when it starts or already runs.
`stop_resume.resume` removes a row after a confirmed start while it holds the row lock.
Upkeep, account moves, watchdog recovery, and named resume share this removal.
Named resume also removes a row after a successful continuation message.
These removals and restart cleanup occur before the row locks release.
Native resume, continuation messages, restart, and pruning use `shutdown_record.remove_started`.
A failed start adds the row to the list.
A refused row lock changes no saved row.
`--only` leaves other saved rows on the list.
`stop --all --dry-run` prints each selected name, row ID, kind, and tab position with `would stop and save`.
`restart --dry-run` prints saved rows and identifies live rows outside the saved list.
A row without a saved tab says so on the same line.
Both commands change nothing.
`--only ID[,ID...]` selects staff rows for callers that resume a moved unit.

`shutdown_record.py` stores only a JSON list of staff row IDs in `shutdown/restart.json`.
The record stores no session facts, progress, claims, recovery states, or pane positions.
The record holds only rows that a restart starts:
- `stop --all` and scoped `held-sessions` save no worker that `worker.restore` would not start.
- `worker.not_restored` names that worker: a Codex worker in no-worker mode, or a worker with no active dispatch and no detached run.
- `restart` removes a saved id with no staff row or a saved worker that `worker.not_restored` names.
- `code_mode.role_mode()` gives the mode of a unit or showrunner: Code Mode, unless `[code_mode]` in `config/models.conf` has `false` for its role. The `code_mode` mark of a staff row gives Code Mode also with `false`.
- An ordinary conversation of such a row changes to Code Mode at its next `agents restart`, `agents resume` or account move. The row needs no mark. The launcher binds a new Code Mode session to the same row. The opening prompt names the old session, its transcript, and the run folder. A conversation already in Code Mode resumes normally, also when the role has `false`.
  The change costs one full read of the old transcript and the takeover opening of the new conversation. The read of a conversation in Code Mode stops at its last mode entry, near the end of the file.
  Claude writes `left` in the mode entry when a Code Mode conversation starts one time without Code Mode. That conversation stays ordinary, so `transcript_mode()` reads it as ordinary and its next restart starts a new Code Mode session.
  An unavailable transcript keeps the conversation and prints one anomaly line. The start continues.
  The `accounts.py exec` command and terminal relaunch use plain resume.
  A director on Codex needs no takeover and keeps its conversation.
  A cast, a promote, a demote and a repeat of a saved start keep their conversation. The session and its staff row keep the mode of the conversation. An ordinary conversation changes to Code Mode at its next restart or account move.
  A clone of a Claude session keeps the mode of its source.
  The `set-code-mode` and `clear-code-mode` verbs of `staff.py` set and remove the mark.
- The SessionStart hook saves the mode of each Claude session in its launch record: `1` with Code Mode, `0` without it. A resume or a move reads the transcript for the mode only when the staff row has no mark and the record has no value. The value `0` never reaches the Claude process. In a pane that restores its conversation, the mode that the start selects replaces the saved mode.
- The report names the removed entry and gives the reason.
- `restart --dry-run` prints the same line with `would leave the restart record` and changes nothing.
- Staff removal, `worker_panes.close`, and the Codex worker stop in `worker_capacity.py` remove IDs with `shutdown_record.forget`.
- Staff removal also deletes the failed start record of each removed session with `shutdown_failures.forget`.
- An id stays only after a failure that a retry can fix, such as an unreadable dispatch record.
`shutdown_record.update` holds the record lock for each change.
If the command time limit ends first, the error names that limit.
If the lock wait ends first, the error says "the record is busy".
Unscoped `held-sessions` prunes confirmed live entries after a complete liveness read.
It checks current liveness again under each row lock.
It saves the live tab positions and preserves recorded stopped rows.
`held-sessions ACCOUNT` and `held-sessions --only ID[,ID...]` merge selected rows and preserve other saved rows.
A failed staff read preserves the record.
A partial live-row read prunes nothing.
The stop loop can still save rows that it stops.
Herdr stores the tab order and associates each saved tab with its staff row ID.

Start reads `current_session` and the worktree from staff.
A producer without a recorded folder uses the user's home folder.
The native pane reader identifies Codex sessions from their resume arguments or pane reports.
Callers without a report read the process's own pane through the same reader.
No thread identity comes from an open rollout file.
It finds the transcript and its account by the current session ID.
Claude uses `--resume ID`. Codex uses `resume ID` in the worktree.
The launch sends no work prompt.
Start leaves live sessions and other foreground work alone.
Restart does not send phone pushes or use `add_unit.py`.

`restart_support.py` retains the continuation-message API for the quota watcher.
`restart.wait_for_confirmation` supports the existing unit attachment path.

Before the first Claude launch, a move writes trust once for each distinct member folder in the target home.
This lets new Claude processes read all the entries at startup.
A process that already runs there can still save an older file and erase entries.
The final launcher writes trust again for its current folder after account selection.

The Accounts launcher writes Claude trust after the final account selection, immediately before exec.
It uses the current folder and the final account home.
The write uses the repository trust key, or the folder itself outside a repository.
A failed write prints one anomaly with the folder, account file, and error.
The launch then returns its failure result without a process start.
A composer with a draft waits until the deadline without changes to the draft.

Worker restore shares the command's run index and Codex snapshot through stopped-worker startup.
Restore uses `worker_panes.worker_run` for run selection and fallback.
Stop selects workers from their current staff parent.
An owner restart excludes each worker whose role check failed from both stop and restore.
An explicit stop without restart can stop workers with invalid role settings.

An unconfirmed worker stop needs targeted proof of process absence before restart can launch that worker.
Live or unknown evidence leaves the worker pending.
The worker check uses the same function as the Codex row check.

### Restart one idle agent

`agents restart-one STAFF_ID --why REASON` restarts one idle local agent in its current Herdr pane.
The command reads the active staff row by ID and requires a restart reason.
It checks that the pane's foreground process belongs to the row's current conversation.
The command shares pane replies until it sends the stop signal.
A full shell scan uses the Herdr socket and reads each missing reply through the command line.
The command reads the source pane again for each idle check.
It checks the process, conversation, idle state, and empty composer again before the signal.
At the signal, the command discards the shared replies.
When the new agent’s composer is ready, the command starts a new snapshot for the other panes.
It reads the source pane and the pane and agent lists again for each check.
It resumes the same conversation in the same pane.
For a stopped session, the command reports `The session has no unique live process. Run agents resume NAME`.
For a worker, it names the staff ID in place of `NAME`.
A confirmed restart removes the row's entry from the restart record.
The command prints one result line.

- Exit `0` means that the restart succeeded.
- Exit `1` means that the request is invalid or the restart failed.
- Exit `2` means that the command refused the restart because the agent or a required lock was busy.

### Legacy Claude launchers

`assign_claude.run` installs no signal handler.
Its child commands inherit the launcher's process group.
Stop that group to stop the launcher and its child commands.
`assign.sh` uses `exec` for `assign.py` and creates no separate process group.
The current native worker path does not call the legacy Claude launcher.

The launcher checks the claim owner under the claim lock before each publication.
The launcher records its PID and process start in `impl_claim_<slot>.json` before work starts.
The claim also records the host, boot, and PID namespace.
`read_worker_claim` rejects dead processes, zombie processes, and reused PIDs.
It compares local processes only when the saved scope matches the current scope.
It retains claims with missing start evidence, missing scope, different scope, or unreadable identity.
Status readers recover an `implementing` status whose launcher has ended.
They write `error` and add a blocked board entry under the claim lock.
The next assignment can replace the ended claim.
Normal completion still releases the claim.
An interrupted exit retains the claim, including a Python `KeyboardInterrupt` from SIGINT.
A killed launcher cannot record pass completion.
Its ledger entry keeps the last saved state.

### Gates during a session restart

A session stop sends TERM, then KILL after the grace period, to the one proved agent PID (`stop_resume.py`).
It sends no signal to the process group, the child processes, or the build cgroup.
A normal stop keeps the pane and its shell.

A detached run continues across a session stop or restart.
`detached_runs.py start` starts the shell waiter in a new process session.
The command runs in its own session and in a `builds-detached.slice` scope when systemd is available.
The record saves the command's process group.
The waiter forwards TERM to the group when it receives TERM, INT or HUP.
`detached_runs.py stop` checks the waiter and command identities before it signals the command group.
`stop` takes the record path or a bare run ID.
It finds a bare ID in the `detached_runs` folder of each open run in the staff file.
When no record matches, it names each folder it searched.
A stop ends only the detached run. The pass stays open.
The worker receives the STOPPED result and the reason as its next message.
The shell saves the exit status before it invokes `finish`.
`finish` loads the current code.
`finish` sends one ordinary `send.py` message to the worker's staff ID.
`send.py` routes a stopped or closed worker's message to its holder.
The supervisor does not retry the send or issue an alert.
If the waiter dies, the next start, worker restore, or explicit `detached_runs.py reap` checks the saved command identity.
It completes the record after the command and its processes end.
The record, log and exit status stay in the run folder's `detached_runs` directory.
A detached result does not require another DONE.

`verify.sh final` detaches by itself only for a registered Codex worker.
A bare call from a Claude director stays attached.
`assign.sh` does not detach the commands that its worker starts later.

Survival of a gate run in a Claude background shell is unproved.
`copies.py run` starts the gate in attached mode.
`gate.py` stops its module groups on TERM or HUP.
Before another run, check for a complete saved gate result.
Put a gate that must survive a restart in a detached run.

The cloud gate runs as its own user service and on a remote guest.
A local stop does not end it. Its outcome stays under the Git `cloud-gates` folder.
The local import and type checks after the cloud result still need the local caller.

A surviving run keeps its memory queue place and its age.
A new process does not take over the place of a dead waiter.
A restart can kill a shell waiter after its command ends but before its finish step.
Then `detached_runs.py reap` runs the gate controller cleanup of that step and finishes the record.
A command that still runs in the run slice keeps its record and its gate controllers.

A session restart is not a machine restart. A reboot or power-off can end local supervisors and waiting processes.

## Reboot

Run `agents reboot` from a terminal outside Herdr. The command refuses inside a Herdr pane.
The shared Herdr session must have the name `agents`.

1. Save and stop the local sessions through `agents stop --all`.
2. Stop Herdr only when a fresh read finds no live or unidentified agent.
3. Run `~/.claude/scripts/lib/py ~/.claude/scripts/lib/session_move.py`.
4. Restore the server and the saved sessions through `agents restart`.

The server stop uses `herdr --session agents server stop`.

Before the first step, the command runs `session_move.py --dry-run` through the same Python shim.
The plan gives the size of idle folders and counts live folders to size after the stop.
Use `agents reboot --dry-run` to see the plan without running the four steps.
If session move returns an error, the plan reports that it is incomplete and omits the totals. The dry run returns status 1.

The reboot holds the Herdr upkeep job lock across the four steps and releases it on failure.
The reboot also holds `reboot.lock` exclusively beside the shared Herdr server socket across the four steps.
The common Herdr launcher takes a shared lock before it creates a pane.
The direct Herdr start for a producer reservation takes the same lock.
A lock refusal reports that a reboot is running.
Nested starts in one process use the same open lock file, including starts in the reboot's restart step.
The Herdr server start functions take the same shared lock before they can start a server.
Manual starts through a pane command, `accounts.py exec`, `cli_agent.sh`, or native Herdr can bypass the lock.
A shell wrapper can start an agent after a resume times out, and a fork without exec can retain the lock.
All staff tooling shares one `XDG_CONFIG_HOME`, because a process with a different config home locks a different file.
A slow Ghostty window or pending Linux service can start the server after its shared lock closes and reboot takes the exclusive lock.
A remote attach started during a reboot can start the server through the Herdr SSH bridge without the lock. Attach after the reboot prints its Attach line.
The `agents resume` command holds the lock while it changes staff or recovery records.
The direct resume API also holds the lock for starts in an existing pane.
The `agents restart` and `agents move` commands hold the lock while they save restart or move records.
The `agents add-producer` and `agents transfer` commands hold the lock while they change producer state.
Dry runs can read state during a reboot.
A failed stop, server stop, or restart leaves the next step in `agents/reboot/reboot.json` under the user state folder.
Run `agents reboot` again to continue at that step.
A retry at the server stop checks for resumed sessions. Step 1 saves and stops those sessions and keeps the earlier restart entries.
If an interrupt ends the reboot, the report lists the saved sessions that still need a restart.
A folder move failure permits restart to proceed.
The final report names the failed copy folder if available and assigns the move failure to the verify owner.

The first output line gives the log path in the folder set by `reboot_log_folder`.
The default log folder is `~/.local/state/agents/reboot/`.
The command adds the time to each log line. It keeps older logs and sets `latest.log` to the most recent run.
A terminal shows each step on one line with an elapsed time and a spinner.
Stop and restart progress includes the current session name.
The report counts completed sessions and reads the current total under one lock.
Output to a pipe uses one line for each name and omits the spinner.
The move step shows the `session_move` summary. The per-folder refusal details go to the log.
The report names sessions or workers that need a step and says whether Nate must act.
The last line gives the command `herdr session attach agents`.

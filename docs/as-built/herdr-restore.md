# Herdr restore

`herdr session attach agents` restores the saved workspaces, tabs, and panes.
The saved launch selects each conversation and account.

## Pane launch record

- `scripts/agents/pane_record.py` keeps one file per herdr session,
  `~/.local/state/herdr-panes/<session>.json` (`HERDR_PANE_RECORD_DIR` in tests), keyed by
  `HERDR_PANE_ID`.
- Each entry holds the pane's Claude launch: the account folder (`CLAUDE_CONFIG_DIR`), the cwd,
  the `-n` name, the `--model` value, whether `--remote-control` was given, the conversation id
  at that start (the fixed staff id for a staff member), and the `ENABLE_TOOL_SEARCH` and probe
  marks. It saves no staff labels: a launch computes them from staff. No credential
  enters it: a resume rebuilds the account variables from the account folder.
- `scripts/hooks/session-start-pane-record.py` writes the entry at SessionStart
  (startup, resume, clear, compact) from its own Claude process: the environment it inherits, and
  the flags from the nearest ancestor whose argv is Claude (`herdr.is_claude_process`). So a pane
  started by hand is covered the same as one restart or add_unit started. A session outside
  herdr (`HERDR_ENV` not 1, or no `HERDR_PANE_ID`) writes nothing.
- A start replaces its own pane's entry under a file lock.
  The Claude hook uses the session socket to prove the foreground owner.
  It can contact the socket without the herdr binary.
  The hook checks that its nearest Claude ancestor has the proved foreground PID.
  A failed check produces a diagnostic and retains both records.
- The conversation id that counts is herdr's own `agent_session` for the pane, kept by herdr's
  hook; the id in the entry is a check on it. A pane herdr no longer has is ignored, so a stale
  entry needs no cleanup.

The settings.json entry, one more SessionStart item:

```json
{"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": "\"$HOME/.claude/scripts/lib/py\" \"$HOME/.claude/scripts/hooks/session-start-pane-record.py\""}]}
```

The [launch-name policy](shutdown-and-restart.md#launch-names) supplies current names without copied staff marks.

## Pane restore

- Each entry holds `flags_read` and `ended`.
  A false `flags_read` means that the recorder could not read the agent arguments.
  A true `ended` marks a saved conversation that stopped.
- `pane_record.py seed [--session NAME]` writes the entry of each proved foreground owner.
  It reads the owner's arguments and folder from `pane process-info`.
  For Claude, it reads the environment and the conversation id in `<config>/sessions/<pid>.json`.
  The process start time must match before and after these reads.
  For Codex, it uses the proved owner's native conversation.
- `session_staff.py repair` recovers a missing Claude launch only when its PID and native identity match the proved foreground owner.
  A Claude child cannot replace its Codex parent's retained launch.
- Restore keeps live conversations.
  The saved-pane path checks occupancy before it starts a launch.
  The launch and close paths check ownership separately.
  Unknown conversation evidence prints one anomaly line and permits a guarded launch.
  Saved entries remain eligible after an intentional stop or when `flags_read` is false.
  The shared launch path checks the selected terminal before it sends keys.
- A restore follows a recorded folder move to the new folder.
  A missing launch folder refuses that pane: the launch prints one line with the folder and starts nothing.
  A row whose worktree was removed starts no pane.
- Restore reuses a retained shell when its terminal and folder match.
  A replacement uses the saved account and the current staff identity, name, and folder.
  A saved pane without a staff row uses its saved identity, account, and folder.
  Both routes send no opening prompt.
  They preserve the saved Remote Control setting and `disableAgentView`.
  Producers use the current producer profile.
  Other Claude resumes use the model and effort from the latest real assistant turn.
  A saved-pane resume or worker account move uses the saved model when there is no usable turn.
  A worker account move uses the role model if the saved model is empty.
  A same-role worker restore uses the role model when there is no usable turn.
  Worker account moves and same-role restores use the role effort when the turn has no effort.
  A restart checks the assigned role before stopping the worker and uses that policy for restore.
  A direct resume with saved launch data can proceed when the Claude role is missing or unreadable.
  Without a launch record, `restart.session_launch` supplies the model and effort that the turn records.
  The launch-name reader supplies the current display name.
- A replacement closes its source only after resume publication proves the new conversation.
  A source pane that gains another conversation or program stays open and prints an anomaly.
  A failed start preserves the pane. A failed restore returns exit status 1.
- Herdr keeps the restored layout. Herdr can also resume each pane on the server's account without the pane's `--env`.
  Set `[session] resume_agents_on_restore = false` to disable native agent restore.
- Before a power-off, run `agents stop --all`. It saves each local live staff row before its stop.
- After login, run `agents restart`. Stop starts nothing.
- `agents restart --all` uses the same selection and stop loop, then starts the selected rows.
- `restart.start_parallel` in `config/shutdown.conf` limits concurrent native history loads during a bulk restart.
- The selection includes producers. A live session without a staff row prints one line and stays unsaved.
- `agents restart` starts the missing rows from the saved row ID list.
- Staff supplies the current session and worktree. Herdr saves tab order by staff row ID.
- Restart sends no work prompt and does not restore unrelated panes.
- A restore takes focus only when that launch created a window
  (`WindowServerCreated`). After focusing that window, it closes untouched startup
  workspaces. Restoring into an existing server leaves focus and startup workspaces alone.
- On natedev, `herdr-agents.service` is a transient unit that `systemd-run` creates.
  The upkeep timer restores producers through shared resume.
- The herdr startup path takes the shared reboot lock, then adopts an answering server. Otherwise it
  starts one with `systemd-run` on Linux. On the Mac it starts the server directly from a desktop
  session, or opens an attach window to start it from a non-desktop session.
  The standalone attach command connects in client mode after the server is ready.
  Remote attach uses SSH to focus the tab on the target host.
  The focus command uses the shared reboot lock to restore an absent server.
  After focus succeeds, the local Herdr client attaches with local keybindings.
  Herdr can replay saved pane commands when its configuration allows agent restore.
  Claude commands wrapped by `lib/relaunch.py` recover the matching conversation's
  session labels and resume note. This is separate from `agents restart`.
- The Mac has no `/proc`. There `pane_record` reads a parent with `ps -o ppid= -p <pid>`, and the
  arguments and environment from the kernel's KERN_PROCARGS2 record (`account.kern_procargs2`,
  split by `account.procargs2_parts`). On both machines an environment keeps only
  `CLAUDE_CONFIG_DIR` and the names the entry keeps; every other value, a token included, is
  dropped as it is read. The Mac hides the environment of a system binary such as `/bin/zsh`,
  never of Claude.

## Restart one idle agent

`agents restart-one STAFF_ID --why REASON` restarts one idle local agent in its Herdr pane.
The command uses the active staff row ID and checks that the pane runs that row's conversation.
It resumes the same conversation in the same pane.
A director or showrunner receives a continuation that includes the reason.
The command prints one result line.

- Exit `0` means that the restart succeeded.
- Exit `1` means that the request is invalid or the restart failed.
- Exit `2` means that the command refused the restart because the agent or a required lock was busy.

## Codex panes

- `member_launch.codex_command` builds the program, arguments and environment for a Codex start, resume or fork.
  Herdr sends the command to the pane. Accounts executes the command for a direct launch.
- A Codex worker pane launch passes `--no-daemon`. A daemon-attached Codex reports no `agent_session`.
- A fresh Codex worker waits for an empty input line before Herdr sends `worker_first_turn_text`.
  The wait, the message and the first turn share the `worker_first_turn_seconds` limit in `config/direct.conf`.
  If no empty input line appears, Herdr reports the last screen and sends nothing.
  After the first turn ends, `worker_panes.start_or_resume` publishes
  the staff row from the pane's `agent_session`.
- A known identity launches with `resume <id>` and gets no first turn.
- A Codex launch entry holds `codex_policy`: the `--sandbox`, `--ask-for-approval` and `-c` option
  and value pairs, in launch order (`pane_launch.launch`, paired and `--opt=<v>` forms, stopping at
  `--`). A Claude entry has no such field.
- `pane_record.resume_arguments` passes the saved identity and policy to `member_launch.codex_command`.
  The command uses `resume <id>` and keeps the saved effort, service tier, rate-limit notice and `notify` settings.
  Configured producer resumes use the current model, effort and service tier.
- The record omits `-c projects=...` and `-c mcp_servers.local-statusline=...`, so a resume uses the current launch folder after a move.
  `member_launch.codex_command` passes one `projects` value when the launch needs folder trust.
  It trusts the launch folder. For a linked worktree, it also trusts the main checkout when Git confirms it.
- `herdr.pane_native_process` reads pane membership for one foreground `codex`:
  - an `agent_session` equal to the row's `current_session` proves the pane;
  - a `resume` argument proves the pane when the report is empty (`UnreportedResume`: a resumed
    Codex reports nothing before its first prompt) or equals the argument;
  - a report that names another session proves nothing, and so does a pane row that cannot be read.
- `herdr.native_process` uses the resume argument or the pane report. It reads no open rollout file.
- Callers without a report use the process's own pane report through the same reader.
- `pane_agent_start_seconds` is the one launch deadline, for a worker and for a side pane.
- `herdr.child_environment` removes `NO_COLOR`. With it, Claude draws no SGR, and `_composer_input`
  reads the faint placeholder as typed text.
- The pane's terminal owns `TERM` and `COLORTERM`. `herdr._pane_environment` removes them at a new
  tab, a split and an existing-pane launch. A Codex tool shell holds `TERM=dumb`. With it, `/etc/zshrc`
  turns off the line editor, so zsh keeps the raw tty that a stopped Codex leaves, and the Enter
  from `pane run` never ends a line.

## Restore services

`scripts/maintenance/herdr_upkeep.py` restores admitted producers through the shared resume path.
`config/herdr_upkeep.conf` sets a 120-second interval and a 60-second run limit.

Each upkeep run uses this order:

1. Restore or adopt the shared herdr server.
2. Save the shared layout.
3. Refresh the detection rules.
4. Close each launched pane whose agent ended and that nothing keeps, through `pane_end.sweep`.
5. Check each selected producer. Call `stop_resume.resume_for_upkeep(row.id)` for recovery.
   A stopped producer waits while its start account has 0% of its weekly usage left and no paid credits.
   One phone message names the account and the reset time. The first run after the reset starts the producer.
6. Check unassigned nightly and main red results.

If a Herdr step raises an exception, upkeep still checks those results and the job fails.

`accounts.producer_upkeep_members()` reads the local staff snapshot.
It selects local, unpaused producers from both families, including producers with exit holds.
Absent staff returns `()`.
One `accounts.settings_report_scope()` covers the operation.
Invalid producer settings exclude each producer and produce one warning per operation.

Each producer has its own tab in the configured `producer_workspace`, normally `producers`.
Resume uses its current conversation, the current producer profile, and family account.

Upkeep first checks whether Claude copied the conversation in the same staffed pane.
The foreground process must match the saved process ID and start time.
Upkeep changes the staff row only if the Claude registry lists the previous ID in `formerNames[].sessionId`.
Upkeep reads the launch records and the Herdr pane list once for the producer, showrunner and unit copy checks.
It checks showrunner and unit processes only when the pane reports a different ID from the staff row.
Upkeep records the new ID in staff if the row still names the former conversation.
If staff, the registry and the foreground runtime agree on the new ID, upkeep can correct a different pane ID without that history.
Upkeep sends the new session ID with `--seq` from `time.time_ns()` and `--session-start-source resume`.
A current pane ID needs no write.
Upkeep reads the pane again to verify the new ID before it restores the pane and tab labels from staff.
If the report, verification or label change fails, upkeep prints one line with the member name.
It leaves the same process running.

Upkeep checks the current conversation and its account folder before it takes a row lock.
It skips the lock and further pane scans when one live process matches the configured family and the recorded folder.
Pending starts, admission records, and unconfirmed opening prompts still require the shared resume path.
The same path checks missing or uncertain processes and repairs account records.
A paused producer stays stopped.
The resume path checks exit and pause holds under the producer's row lock.
Upkeep does not admit a configured name that has no staff row.
The [first-start contract](shutdown-and-restart.md#producer-launch-and-admission) defines admission.

A failed start, `ResumeFailed`, unknown session, or exception prints one stderr line for that producer.
The loop continues with the other producers.
The next upkeep run retries the failure without a stored failure record.
The start order rotates by `int(time.time() // interval_seconds) % len(producers)`.
Run spacing that repeats this remainder can repeat the same first producer.

`run_job` passes the run deadline as `HERDR_UPKEEP_DEADLINE`.
Each resume uses the earlier run deadline or `now + [shutdown] start_seconds`.
At the run deadline, the loop prints `producer budget ended` and ends.
The next run selects the remaining stopped producers again.

After a herdr restart, upkeep restores missing producers through this same path.
After a reboot, the timer provides the same recovery when the user service starts.
On natedev, the NixOS upkeep module starts with a graphical login.
Recovery before login requires `users.users.${username}.linger = true` and `nate.jobs.herdr-upkeep.needsDesktop = false`.

The Accounts launcher writes Claude trust after the final account selection, immediately before exec.
It uses the current folder and the final account home.
The write uses the repository trust key, or the folder itself outside a repository.
A failed write prints one anomaly with the folder, account file, and error.
The launch then returns its failure result without a process start.
A composer with a draft waits until the deadline without changes to the draft.

## Checked unit lookups

Pane reports keep failed pane lists, unassigned panes, and unreadable registry evidence. A proved owner establishes presence even when other observations fail. A lookup requires complete relevant evidence to report absence.
An unassigned pane has no staff candidate, so it gives an anomaly line and blocks no unit's absence.
A failed pane list or an unreadable registry still blocks absence for every unit.

An observed empty pane requires one foreground shell with the same PID as the pane shell and the foreground process group.
The unit lookup checks the ancestry and controlling terminal of each other holder.
It ignores a holder outside the pane shell's process tree if the holder has a different controlling terminal or no controlling terminal.
A shell descendant or a holder on the pane terminal keeps the pane owner unknown.
Unknown ancestry or terminal evidence also keeps the pane owner unknown.
On Linux, a changed or unreadable process start time makes its ancestry and terminal unknown.
An empty pane adds no failure to a conversation search.
A complete search can prove absence and let a resume use the empty pane.

The unit lookup requires a recorded process start and a matching native conversation for every Claude owner.
For a pane, the lookup also requires proof of the foreground PID.
A failed native check or a missing recorded start leaves ownership unknown.
Inherited marks can identify candidates for the report.
The lookup takes the socket path from the current record for the proved PID and process start.
It rejects a different path in the snapshot.
It checks the connected peer PID and verifies the process start before and after the connection.
A proved Claude owner can have no messaging address.
The lookup combines pane and standalone proofs for each conversation before it selects an owner.
Repeated proofs for the same PID and process start count as one owner.
A single proved owner takes precedence over incomplete evidence.
Proofs for different processes or process starts leave the owner unknown.

Process placement can prove a Herdr pane, prove that a process is outside Herdr, or report an unknown placement. The bulk scan retains read failures. A cache miss requires a PID lookup before Codex can use its process arguments.

An action clears the pane evidence in the enclosing report before report reads resume.
Two Darwin processes that hold one Herdr listener cause a placement scan failure.

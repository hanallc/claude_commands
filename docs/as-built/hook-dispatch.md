# Hook dispatch with forked children

**Status:** as-built (build-followups-efficiency phase 4, 2026-10-28).

## What it does

Claude Code starts one process per registered hook command. Before this
change, a Bash call started 6 Python interpreters for PreToolUse and 2 for
PostToolUse, and a Stop started 4. Each interpreter pays its start-up and
import cost again.

`scripts/hooks/hook_dispatch.py <event>` starts one Python interpreter for the event.
Claude registers `pre_tool_use`, `post_tool_use`, and `stop`.
Codex registers `codex_pre_tool_use`, `codex_role_start`, `codex_role_prompt`, `codex_stop`, and `codex_session_end`.
The Codex shell dispatcher checks Bash calls.
The Codex role handlers restore session context, apply pause and hold rules, and continue director runs.
A live Codex home adds the argument `directors` to each of these commands.
With it, the dispatcher acts only when the staff row of the session is a live unit or a live showrunner.
A worker, a test member and a session with no staff row get no output and no state change.
The shell command starts Python only when `HERDR_AGENT_PANE` is `1` and `UNIT_TEAM_ROLE` is empty.
Each pane that our tools open has `HERDR_AGENT_PANE`, and each start of a producer, a showrunner or a unit on Codex sets it for the process.
A worker start also sets `UNIT_TEAM_ROLE`.
Only the first session after `agents cast --attach` has no mark, if the user started it in their own tab. The next start of the member sets it.
The shell command does not test `STAFF_ID`, because a director has no `STAFF_ID` in its first process.
A private Codex home registers the commands without the argument. There the dispatcher does not check the staff row first.
`/new` or `/clear` gives a Codex pane a new thread. Before the staff row check, `codex_role_start` gives the row of the director that thread.
`staff_session_identity.follow_codex_thread` makes the change only for the source `startup` or `clear`, and only with this proof:

- The launch record of the pane names the staff row, the process and the start time of the process.
- The nearest Codex process above the hook is that process. A `codex exec` that the director starts does not match.
- `STAFF_ID` names the same row when the launch set it. If it names another row, the hook writes the reason to stderr and changes nothing.

A program change fences the row before the new process starts, and it writes the new conversation itself.
The hook changes nothing and writes no error while the row is fenced or when the program of the row is not Codex.

The change is only for a unit or a showrunner. `/resume` to another thread in the pane does not change the row.
The other `SessionStart` handlers run at the same time and can read the row before the change.
Document jobs use `codex_hooks.py job-tool <claude|codex>` for the PreToolUse check of their client family.
The dispatcher reads stdin once and starts the matching hooks in table order.
Each hook runs in a child process.
The dispatcher reports an invalid deadline or result frame as a hook error.
A blank line is an invalid frame. End of stream without a frame keeps the child's exit code and no output.
A timeout counts as no result.

## The tables

Each row is a hook file in `scripts/hooks/`, the tool-name matcher it had in
`settings.json`, and its timeout (600 s unless stated). The retained hooks keep their order.
git-guard (`scripts/hooks/git_guard.py`) has two checks:

1. It denies a Bash call that holds `git push` with any other command
   (rca 261114-1). An ask rule such as `Bash(git push * -f *)` matches across
   the whole compound command, so the deny comes before the user gets a prompt.
2. It denies a new branch (`checkout -b`, `switch -c`, `branch`, `branch -m`,
   `worktree add -b`) whose name origin holds at a commit that the start does not
   contain (rca 261129-3). The first push of that branch fails, so the deny comes
   before the first commit. `make_worktree.sh` makes the same check.
   `config/origin_branches.conf` sets the time for the origin reads; a slower origin allows the branch.

transcript-guard (`scripts/hooks/transcript_guard.py`, List 922) denies a change to a
conversation file: a `.jsonl` file under a `~/.claude*/projects` folder. It denies Write,
Edit and MultiEdit on such a file. In Bash it denies a redirection, `tee`, `rm`, `mv`,
`truncate`, a copy to one, `sed -i`, `dd of=`, `find -delete`, and inline program text that
writes while it names a projects folder. Inline Python (`-c` text or a here-document) passes when
the code proves that each write target is another file: a target built only from text, safe path
calls and plainly assigned names, that names no projects folder or only a memory file. The checks
follow a `cd` or `pushd` that the text fixes; for the Python proof, a folder change that the text
does not fix counts as a move into a projects folder. It also denies a move or removal of a folder that
holds a conversation file. Reads and memory files stay allowed. The check reads command
text, so a script that builds the path at run time gets past it.
A `>` inside a quoted word before a conversation file also counts as a redirection, because a program can run that word
as code. Only a known reader is excepted (`is_reader`): `grep`, `rg`, `jq`, and `python -c` code that only reads, also behind
`env -C`. Such code imports only `READER_MODULES` and opens files only in a literal read mode (`python_only_reads`).
If its text also holds a word of a run or a write, as code or as data, it passes only when each attribute, from-import
and built-in is a known reading name (`READER_NAMES`, `READER_BUILTINS`). An unknown program, module or name keeps the refusal.
The check finds the known forms of a write from Python. It does not find every form.
Known limits: the full text of `eval`, `ssh` and a shell behind `timeout`, `xargs` or `env -C` is not read as shell code,
and `echo x >| <conversation file>` passes.
The refusal names `send.py received NAME HH:MM` to print a read message again. It names no `cp`: Claude Code
shows a permission prompt for a copy from a projects folder.
The same hook also denies a write to a memory file (`~/.claude*/projects/*/memory`) by a unit director,
a worker (List 3192) or a showrunner (List 5689). It reads the staff row of the session only when the payload names a memory folder.
The memory check runs the same Write, Edit, Bash and `apply_patch` checks with a memory path counted as a
conversation file. The refusal tells a unit director or a worker to put the note in its List item or send it
to its showrunner. It tells a showrunner to put the note in the List item or send it to its producer.
Only producers and sessions with no staff row still write memory files.
Codex runs the same guard in every account home through its own `transcript-guard` handlers on `Bash` and `apply_patch` (`codex_hooks.py`). It reads a Codex command word list, its `workdir`, and each path an `apply_patch` text adds, changes, deletes or moves to. A shell flag group such as `bash -lc` counts as `-c`.
Each refusal appends one line to `~/.local/state/transcript-guard/refusals.log`: UTC time, session name,
tool and the refused form, with no file content. `config/transcript_guard.conf` `enabled=off`
turns the hook off; it reads the switch only for a refusal, and any other value keeps it on.

| Event | Hooks, in order | Matcher |
| --- | --- | --- |
| `pre_tool_use` | heredoc-guard, tool-output-read, procfd-guard (5 s), showrunner-move-guard, change-review-gate, checkpoint-doc-gate, git-guard (10 s) | `Bash` |
| | transcript-guard (10 s) | `Bash\|Write\|Edit\|MultiEdit\|NotebookEdit` |
| | copy and scratch policy (`scripts/copies/copy_guard.py`, `guard_timeout_seconds` in `config/copies.conf`) | `Bash\|Write\|NotebookEdit` |
| `post_tool_use` | basedpyright, fn-length | `Edit\|MultiEdit\|Write` |
| | context-usage (message off in `config/context_usage.conf`) | all tools |
| | push-delivered | `PushNotification` |
| | sendmessage-miss | `SendMessage` |
| `stop` | compaction-marker-clear, conversation-pause, context-deferral (10 s), herdr_tab_title | — |

`settings.json` has one dispatcher entry per event:

- PreToolUse: matcher `Bash|Write|Edit|MultiEdit|NotebookEdit`, timeout 3060 s.
- PostToolUse: no matcher, timeout 2430 s.
- Stop: no matcher, timeout 1850 s.

Each outer timeout covers the largest sum of hook budgets that match one tool.
It also covers 30 s of dispatcher overhead.
`permissions.deny` also holds `Edit(~/.claude*/projects/**/*.jsonl)`.
It also holds `Edit(~/.local/state/prompt-ledger/**)` for the prompt record (List 923, `worker-holds.md`).
An `Edit` rule applies to every built-in tool that edits files, `Write` included.
The PostToolUse and Stop timeouts each retain 600 s from a retired hook.

`scripts/hooks/test_hook_dispatch.py` checks that the tables match
`settings.json`: a dispatched hook file must no longer appear as an entry of
its own.

`stop-direct-continue.py` has a separate Stop entry with `asyncRewake: true` and a 60 s timeout.
It runs after the turn ends.
Exit 2 sends its stderr reason to the agent in a system-reminder.
The user sees only "Continuing the unit run".
The hook wakes above the threshold only when the final line differs from the last wake.
The hook permits a stop when the final status matches `paused_status_pattern`.
Holding and blocked prefixes alone do not prevent the wake.
A pending CLI background task permits a stop for every director.
A merge unit stops without a wake when it has no live worker run, active worker dispatch, or queued message.
An own detached run supplies a later completion notice and does not count as merge work.
An open recorder phase or an old worker status file alone does not prove that the merge unit has work.
A direct unit stops without a wake when it has no queued work, open worker pass, pending plan phase, or open phase at work.
An open phase is at work only when it had an event in the last `work_folder` `keep_days` days and no open wait names it.
An open wait that names no open phase holds each phase that has no event after the wait started.
The hook reads the plan in the worktree of the unit's staff row when the recorder state stores no worktree.
A plan file that does not exist counts as no plan.
The hook reads the staff unit type, active dispatches, live detached runs, and CLI background tasks.
It reads queued messages for the fixed staff ID and the current session without consuming them.
This merge work permits a wake above the threshold when no CLI background task is pending.
Unknown state without work permits the stop and reports the read errors in one anomaly line.
The detached-run scan skips each damaged record, reports its path, and retains other live runs.
The scan retains folder read errors; the list readers raise read errors, and an absent folder counts as empty.
Other directors can also stop while their own detached runs remain live.
Declared waits and paused status lines still permit a stop.

These hooks stay outside the dispatcher, as their own entries:

- the shell hooks: `pre-tool-use-build-hold-guard.sh` (Bash),
  `berth_pre_edit.sh`, `berth_post_bash.sh` and `pre-tool-use-brp-launch-gate.sh`;
- `pre-tool-use-push-gate.py` (PushNotification, 120 s);
- the SessionStart, SubagentStart, PreCompact, PostCompact and UserPromptSubmit hooks.

The random-ack PostToolUse entry is removed (user, 2026-10-28 11:59 EDT).
`post-tool-use-random-ack.sh` stays. Its header names the `settings.json` entry
that turns it on again.

## How a hook runs

- The copy policy calls its entry point directly.
  Each other child loads its hook as a fresh `__main__` module through importlib's bytecode cache.
  The child has its own input, output, argv, environment, working directory, import path and signal state.
- The child reports its exit code, stdout and stderr to the dispatcher through a pipe.
  `SystemExit` supplies the exit code. Hook files can still run directly as scripts.
- The dispatcher enforces each deadline. It kills and reaps a child that exceeds its budget.
  The dispatcher discards that child's output and continues with the next hook.
- The basedpyright hook runs its check in a separate process group.
  It starts to stop the complete group after 10 seconds, and also when SIGTERM, SIGINT or SIGHUP ends the hook.
  SIGKILL of the hook does not stop the group.
- The dispatcher uses no signal handler. Each hook runs with its own signal state.
- A separate worker has 10 seconds to preload the shared libraries and report readiness.
  If the worker misses the deadline, the dispatcher kills and reaps it. The dispatcher then runs the hooks without shared imports.
  The preload worker waits for approval before it starts a hook.
  The worker checks its connection before each hook. If the dispatcher exits, the worker stops scheduling hooks.
- Each hook with a configured budget has 10 seconds to read its budget.
- The preload worker pauses garbage collection during shared imports and restores the previous setting.
  The process that forks hooks freezes its objects to reduce page copying during child garbage collection.
  Imports made in one hook child end with that child.

## How the results combine

The full rules are in the module docstring. In short:

- Any exit 2 wins. stdout is dropped, and stderr is the stderr of the exit-2
  hooks in table order, joined by a blank line.
- Otherwise the dispatcher exits 0 and merges the JSON of the hooks that
  exited 0:
  - `permissionDecision` by precedence deny > defer > ask > allow, with the
    reasons of the winning hooks joined;
  - every `additionalContext` joined in table order;
  - `systemMessage` texts joined;
  - any `continue:false` wins, with its `stopReason`;
  - a PostToolUse or Stop `decision:block` wins, with the reasons joined.
- A hook that exits with another code, or prints invalid JSON, adds a
  `systemMessage` line that names the hook and its stderr.
- Where the Claude Code docs state no rule (simultaneous stderr, reasons,
  `updatedInput`, unknown keys), the docstring writes down the policy.

## Compaction start markers

`pre-compact-marker.py` runs separately because session hooks stay outside the dispatcher.
Claude's `PreCompact` registration passes `--family claude`.
The managed Codex `PreCompact` handler passes `--family codex` and uses matcher `*`.
Both commands read `session_id` from the hook input.
Codex 0.167.0 supports `PreCompact`; its common input includes `session_id`.
See the [Codex hook reference](https://learn.chatgpt.com/docs/hooks).

The hook writes `~/.local/state/compaction/<session_id>.json`.
The file has exactly three fields: `session_id`, `family`, and `started_at`.
`family` is `claude` or `codex`.
`started_at` uses ISO 8601 with a UTC offset.
The atomic file helper writes a temporary file beside the marker, then replaces the marker.
A new marker replaces the previous marker for that session.
The hook writes its marker first without a lock.
If the atomic write cannot confirm durability, the hook removes the marker if its content still matches the write.
The hook then reads `retention_hours` from `config/compaction_marker.conf`, even if it refused the input.
An exclusive flock on `.lock` covers only the removal of old markers.
The hook never waits for the lock.
A busy lock or an invalid retention setting skips only the removal.
The hook removes markers older than the retention period, which defaults to 24 hours.
If removal fails for one marker, the hook continues with the next marker.
The hook writes no marker for invalid input.
It exits 0 without output on each error.
The cargo-handler compares this marker with the last transcript `compact_boundary`.
`compaction_marker.py` shares the marker folder, session ID pattern, `clear(session_id)` and `claude_compaction_started_after(session_id, launch)`.
During an account move, `scripts/agents/stop_resume.py` calls `claude_compaction_started_after(session_id, launch)` to check whether Claude started compaction after launch.
The clear function deletes only that session's marker and takes no lock.
Claude clears the marker at Stop, UserPromptSubmit, and PostCompact.
Stop uses the existing dispatcher process.
UserPromptSubmit clears the marker before the conversation-pause work in its existing process.
PostCompact uses `compaction-marker-clear.py` as a separate command.
Codex clears the marker at UserPromptSubmit and PostCompact.
Its UserPromptSubmit shell command exits before Python starts when no `*.json` marker exists.
Codex 0.167.0 lists both events; UserPromptSubmit reports no matcher.
All clear entry errors exit 0 without output.
The next turn clears a marker when compaction fails or the user cancels it.

Claude reads the registration from `settings.json` after deployment.
Install and trust the Codex handler separately for each account home through `CODEX_HOME`.

## Original dispatcher benchmark

Child CPU per hook event, measured by `bench_hooks.py`: 20 runs per side,
`settings.json` before and after, the same payloads and transcript.
natedev, 2026-10-28 20:51–20:53 EDT. Load average was 150–230 (other builds
ran), so the absolute numbers are high, but both sides ran in the same
window.

| Event | Before | After | Change |
| --- | --- | --- | --- |
| PreToolUse, one Bash call | 419.1 ms (7 commands) | 218.5 ms (2 commands) | −48% |
| PostToolUse, one Bash call | 157.4 ms (4 commands) | 132.2 ms (2 commands) | −16% |
| **One Bash call** | **576.5 ms** | **350.7 ms** | **−39%** |
| Stop | 317.4 ms (4 commands) | 168.3 ms (1 command) | −47% |

The PostToolUse "before" column includes the random-ack hook (10.5 ms), which
this change removes. An earlier run at a lower load (same day) gave
PostToolUse 143.8 → 104.2 ms and Stop 229.3 → 134.1 ms.

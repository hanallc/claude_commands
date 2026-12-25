# Session roster and messaging

> **Status: as-built.**

## What it is

The roster lists Claude and Codex sessions on natedev and the Mac.
It includes showrunners, unit directors, workers and freestanding sessions.
It finds the user's Codex sessions in Herdr panes and account daemons.
`scripts/message/roster.py` only lists. `send.py` selects identity from staff and checks transport through the roster. It reaches a staff member on either machine. `broadcast.py` selects roles, a production's unit directors, or a unit's workers on both machines. Each kind of session lists its own kind natively where it can and uses the roster for the rest; the instruction texts say which tool to use. Every message to the user passes one gate, `scripts/notify/pushover.py`, which refuses a message that neither states the user's action (`--action`) nor says none is needed (`--no-action`). A headless reviewer then checks each push for clarity before it is posted (`docs/as-built/message-clarity.md`). Shutdown tests run under a guard that fails a test, instead of sending, when it reaches a real send.

Outside tests, `session_send.send_argv` defaults to `~/.claude/scripts/message/send.py` when available. Tests and hosts without that file use the checkout sender.
`send_argv` starts `cargo-courier send` when the staff row of the recipient has `"mailbox": "cargo-courier"` and the command uses only options that cargo-courier accepts. It then gives the address `staff:<id>`. The `send.conf` key `courier.program` names the program; without the key it is `cargo-courier`. The search uses the `PATH` of the caller, then `~/.local/bin` and `~/.cargo/bin`, and the command holds the path that the search gives. If the program is absent, `send_argv` selects `send.py`, which keeps the message in the outbox of the member. No staff row has the field, so each send starts `send.py`. A caller gives each option to `send_argv` or `session_send_argv`. An option that a caller adds to the finished command has no part in the selection.
A `session:` or `codex:` address has no such record and starts `send.py`. The selection does not protect the old mailbox, because the row can change after the read.

### Data flow

```
this machine's records ──► roster._local_roster ──┐
other machine: ssh roster.py --here --snapshot ──►├─► Roster(entries, problems)
                (AllMachines only)                │
                                                  ├─► roster.py           text | --json
                                                  ├─► send.py             one recipient ──► postmaster | relay | worker pane delivery
                                                  │                                         | thread/queue/add | pushover.py
                                                  │                                         | ssh send.py --here
                                                  ├─► broadcast.py        groups ──► send.py --to <address> --here per row
                                                  │                                  + ssh broadcast.py --here
                                                  └─► top_level.py        ThisMachine ──► /notify_top_level send.py
```

### Record sources

The roster joins staff, run records, and process evidence.
Staff supplies each worker's current session, parent, and task role.
Each worker row shows its plain staff role without a review lens.
The roster reads no current role from the agents log.
The [worker design](long-lived-workers.md#staff-membership-and-dispatch) defines stored run fields.

Unit run events also record waits on named work.
`progress_history.py start-wait --target WORK --by WHO --reason CONDITION --kind KIND` writes `wait_started` and prints the wait ID.
`--target` requires `--by` and `--reason`.
The event adds `wait_scope: unit`, `target_work`, `wait_by`, and `wait_attribution: {state: UnitTarget}`.
It keeps the existing reason, kind, owner, start time, and wait ID fields.
It has no phase or pass attribution and needs no current phase.
`finish-wait --wait-id ID` writes the usual `wait_finished` event.
Starting the target phase writes `wait_finished` for each open unit wait on that target.
`phase_waits.unit_waits` also closes waits on `wait_unclosed`, target phase start, and run finish.
It returns open waits in start order; the newest wait on a target replaces its earlier reason.
`phase_waits.phase_waits` excludes unit waits.
The Units board reads these reasons from the run events it already reads.

A director's declared turn wait belongs to the phase when exactly one phase is open.
With zero or several open phases, the declaration names the work in a unit wait.
If a new declaration names different work, the recorder ends the old unit wait as `Unclosed` and starts a new wait.
The recorder removes the status prefix from the work and capitalizes its first letter.
The unit wait records the supplier's name or `the user` in `wait_by`.
If the recorder cannot find one supplier name, it records `a peer`.
The board uses `the answer arrives` as the condition for ending the wait.
An explicit address prefix names the supplier.
Without a prefix, a declaration that contains the word `peer` leaves the supplier unresolved.
For other supplier declarations, the recorder uses the run's showrunner when available.
A direct reply or a verified postmaster forward from the named supplier ends a supplier wait.
For a relay, the recorder checks the native sender ID against the supplier's current session.
It checks each message in a group or a batch of kept messages.
The run's staff ID identifies the director after a session change.
Typed input or a verified user relay from the showrunner ends a user wait.
The prompt hook removes `turn_wait.json` when it ends either wait.
Unit waits leave phase pause time and ETA unchanged.

| Source | Where | Gives |
|---|---|---|
| Showrunner registrations | notifier timers under `~/.local/state/notifier/showrunner-*` (`NOTIFIER_STATE_DIR`), via `showrunners.registered_showrunners()` | Owner staff id; staff supplies the current session, name, and document; native records supply the socket; a showrunner on Codex has a `codex:` address and no socket |
| Unit staff rows | `staff.json`, via `unit_lookup.doc_units` with a present worktree | unit id and worktree per row (fallback only) |
| Open runs | The director's staff row | `run` stores the run folder; `current_session` selects the director |
| Run heartbeats | `<run>/heartbeat.log` | a run is live if written within `unit_runs.LIVE_HEARTBEAT_SECS` (600 s) |
| Staff worker rows | `staff.json`, through `staff.local_snapshot()`: rows of kind `worker` under the run's director whose backend reads `ClaudeBackend`. A running registry record counts as Claude evidence when no transcript exists yet | Claude workers |
| Staff workers | Staff membership and backend evidence | Fixed staff id, current native session and pane state |
| Review state | `<run>/<worker>_status[_<lens>]`, `<run>/<worker>_pid[_<lens>]` | running blind reviewers |
| Codex account daemons | each account home from `agent_accounts.codex_homes`, at `<home>/app-server-control/app-server-control.sock` (`ROSTER_CODEX_SOCKET` replaces the list for tests) | loaded threads: native id, cwd, status, owning daemon |
| Process table | `ps -eo pid=,ppid=,comm=,args=` (`PROCESS_TABLE_PS`) | Codex exec processes and reviewer descendants |

The roster reads staff membership and pane evidence.

The worker command preserves staff identity when it closes a worker.
The roster uses the staff row's current native session.
Each roster name comes from the staff row that owns the native session.
A native session without a staff row has an empty roster name.
Its native address still accepts messages.
The roster reads one staff snapshot and passes it to each entry reader.
Codex thread titles and herdr labels do not become recipient names.
The native registry helpers live in `scripts/message/session_records.py`.
A missing registry folder or an unreadable record leaves unmatched liveness unknown.
The roster reports each unreadable path and keeps entries that it can read.
A process count needs a complete registry read.
`sessions.py` exports those helpers and adds staff recipient lookup.
Staff imports the native helpers directly, so neither module imports the other.

### How each row's role is derived

A live run is a run directory with a marker whose director session is running, or a heartbeat younger than 600 s (then it has no running director).

Claude rows come from `sessions.running_sessions()`, one per `sessionId` (newest `updatedAt`). A headless `claude -p` run is never running there: its record's `entrypoint` starts with `sdk-`, or `relay_identity.live_relay_identity` verifies its saved sender and process start identity against that PID's live process. This also excludes relay records that have no entrypoint. A real session named `relay/<name>` stays visible. A sender record left by an earlier process with the same PID cannot hide it. First match wins:

Codex rows:

- **Worker.** Staff membership and pane evidence supply state and process evidence.
  The fixed staff id resolves the current thread and parent through one staff snapshot.
  A worker whose backend is Claude appears only as a Claude row.
  The staff row supplies the task role through `KnownWorkerRole`.
  A review worker shows `review` without a lens lookup.
  An unknown staff role produces an unrecorded assignment without a history fallback.
  Open workers show the native status and pane.
  Other workers show stopped, closed, unknown or incomplete evidence.
  Closed workers use an unrecorded assignment without a slot or launch-file lookup.
  `session_staff.worker_directory` supplies the working directory.
  Staff parents supply the director and showrunner relationships.
- **Blind reviewer.** `<worker>_status[_<lens>]` reads `reviewing` with a live `<worker>_pid[_<lens>]`.
  A `codex exec` descendant supplies kind `codex`.
  Otherwise, a `claude` descendant supplies kind `claude`.
  Without either descendant, the roster adds no reviewer.
  A known native registry identity supplies its current staff name.
  Other reviewers have an empty name.
  The assignment shows `review`.
- **Freestanding.** The roster lists each daemon thread once. Worker threads appear under their workers.
  The roster checks the foreground Codex process even when Herdr reports a session.
  `read_foreground_pane_owner` supplies the current thread ID.
  If the check fails, the roster shows the pane without a messaging address.

### Domain types (`roster.py`)

- `RosterEntry` (frozen): `machine`, `kind` (`claude` | `codex`), `role` (`showrunner` | `unit director` | `worker` | `producer` | `session` | `freestanding` | a test kind), `name`, `status`, `reach`, `cwd`, `showrunner`, `director`, `assignment`, `thread`, `session`, `account` (`AccountLabel`, `AccountUnread`, or `AccountAttributionUnavailable`).
- `reach: Messageable(address) | WaitingForCodexClient(address) | CannotReceiveMessages(reason)`.
  - Claude: `session:<id>` with a messaging socket, else `CannotReceiveMessages("no messaging socket")`.
  - Codex worker: `worker:<parent>/<worker name>` uses the current native session and pane evidence.
  - Use `codex:<thread id>` for a proved pane thread or a loaded daemon thread.
  - Blind reviewer: `CannotReceiveMessages("blind reviewer")`.
- `ShowrunnerRelationship = RunsProduction | UnderShowrunner | ProductionWithoutRunningShowrunner | NoShowrunner`; `DirectorRelationship = DirectsUnit | UnderDirector | NoDirector`; `Assignment = WorkerAssignment | NotAWorker`.
- `thread: CodexThread | NoCodexThread` (current staff session, pane thread or daemon thread); `session: ClaudeSession | NoClaudeSession` (the Claude identity, kept even without a socket).
- Link addresses, text nesting, sort and `--of` use `_session_address(entry)` on `session`, so a socketless unit director still owns its workers.
- `Roster(entries, problems, warnings)`; `RosterScope = ThisMachine | AllMachines`; `roster(environment, scope) -> Roster` (scope required). Unreadable durable-role records are warnings: they preserve the readable rows and do not make recipient discovery incomplete. Other source failures remain problems. `diagnostics` combines problems and labelled warnings for display.
- `SenderIdentity = CodexThread | ClaudeSession | NoSession` from `sender_identity(environment)`: `CODEX_THREAD_ID` first, then `CLAUDE_CODE_SESSION_ID`. `is_sender(entry, identity)` matches a Codex row's `thread` or any row's `session`; `NoSession` matches nothing.
- `is_top_level(entry)`: a Claude row that is not a worker and not a unit director `UnderShowrunner`.
- `is_closed_worker(entry)` identifies worker rows whose pane observation confirmed closure.
- `cannot_receive_message_text(entry)`: the one refusal text for `send.py` and `broadcast.py`, `<name> cannot take messages (<reason>)` plus a tail: a worker `UnderDirector` gets `; contact its unit director <name> or wait`, a worker with `NoDirector` none, a socketless Claude session `; wait for it to open its messaging socket, then read the roster again and send again`.

### Unit labels (`roster.py`)

`roster.py` holds the one rule that names a session's showrunner and unit for build views and copy folders. Callers never derive these names themselves.

- `UnitLabels` shows the parent showrunner row's `name` and the unit row's `name`.
  A stopped showrunner keeps its staff name. `—` marks a missing part.
- `unit_labels(entries) -> dict[str, UnitLabels]` keys a full roster's entries by Claude session id and Codex thread id. The Builds page uses it (`docs/as-built/build-memory-admission.md`, "Queue API").
- `unit_labels_for(session_ids, environment) -> dict[str, UnitLabels]` resolves Claude session ids and Codex thread ids.
  It reads session records, the showrunner registry, staff membership, and backend evidence.
  Staff parent rows select each worker's director and showrunner.
  It uses the worker's current native session.
  It does not use the `environment` argument or read the process table or accounts.
  It omits unknown ids and returns `{}` after an error.
  `/build:status` uses this function (`docs/as-built/build-targets.md`).
- Both paths use `session_staff.group_labeled_sessions`.
  Duplicate live or unknown processes produce a fault.
- Native runtime IDs select staff rows for session labels.
  `pane_launch.RecordedLabels` and `StaffLabels.environment` remove retired copied identity values.
  A folder or session name does not select a staff row.
  The [staff identity contract](staff-accessors.md#staff-identity-and-backends) defines this join.
- `UnitLabels.folder_name() -> str` names the copies folder `<copies root>/<showrunner>-<unit>/<phase>-<purpose>`: showrunner `hana`, unit `lfo` gives `hana-lfo`. A unit name equal to the showrunner name, or one that starts with the showrunner name and `-`, is the folder name alone (`cargo-liner-style` + `cargo-liner-style-types` gives `cargo-liner-style-types`). The prefix rule needs the hyphen: `hana` + `hanami` gives `hana-hanami`. A `—` part is left out with its hyphen (`builds`, `lfo`); with both parts `—` the session name is the folder name. A caller looks up labels with `unit_labels_for([<session id from owning_session.owning_session()>], environment)`, so a Codex worker resolves to its unit director. No caller uses `folder_name` yet.
- `roster.py` and `inventory.py` use package imports for repository modules.
  Account helpers load lazily, so label-only callers do not load account discovery.

### `agents status` command

`shutdown.py` sends `status` to `status_entry.py` before it loads the lifecycle commands.
`agents status` starts the SSH request before it reads local inventory and prints the local report first.
The command uses the 120 s peer timeout and reports an unreachable peer separately from an unavailable report.
`--here` reports only this machine's sessions.

The production staff owner sends its staff snapshot and account role map on the peer command's stdin.
If the data is absent or invalid, the peer can read staff over SSH even with `--here`.
It also reads roles from their authority when needed.
The supplied data applies to this command only.

Inventory skips unit and pane discovery if the account has no selected sessions.
The report still includes unattributed sessions.
Inventory reads the first record of each run log and preserves the plan ranking.
It reads Git state for distinct checkout folders with at most four workers and preserves session order.

### `roster.py` command

`roster.py [--json] [--kind claude|codex] [--here] [--all]` hides closed workers by default in text and JSON.
`--all` includes closed workers; library callers and `--snapshot` retain them.
Without `--here`, the command reads both machines through the existing peer snapshot route.
The peer command has a 20 s timeout and removes session identity variables.
It runs beside the local read and merges this machine's entries first.

- **Text** starts each machine's section with its SSH alias (`natedev` or `mac`).
  `send.py --machine` accepts this alias or a host name from `config/machines.conf`, without regard to case.
  Both values select the configured SSH alias.
  Rows follow this order: showrunner → unit director → worker, then unit directors with no running showrunner and their workers.
  Next come `director not running: <session dir>` groups for workers with no listed director, freestanding Claude, and `your Codex sessions`.
  Each row uses `<role> <name>[ (you)][ (context)] — <kind>, <status>[, <slot role>][, <unit>][, <cwd with ~>]`.
  `(you)` marks the sender's row on this machine.
  Every freestanding Claude row with a registry name shows that name, then its address in brackets.
  A row without a registry name shows its address alone.
  Rows omit pids and ports.
- **`--kind`** keeps rows of that kind and adds each listed worker's unit director and showrunner (same machine) as `(context)` rows; `--json` includes them unmarked.
- **`--json`** prints `{"entries": [...], "problems": [...]}`.
  Each entry is flat: `machine`, `kind`, `role`, `name`, `status`, `address`, `cwd`, `production`, `showrunner`, `showrunner_address`, `unit`, `director`, `director_address`, `slot_role`, `session_dir`, `thread` (id or `null`).
  The `machine` field holds the SSH alias (`natedev` or `mac`) that `send.py --machine` accepts.
  `name` holds only the staff name.
  `shown_name` uses the registry name for every freestanding Claude session with a registry name.
  Link fields are empty for no-link states and for a showrunner's or director's own row.
  The `address` field is empty for `CannotReceiveMessages`.
  Entries omit the `session` field.
- **`--snapshot`** (hidden from `--help`) prints `RosterSnapshot`: tagged JSON for exchange between machines.
  The peer receives one stdin document with the caller's encoded staff snapshot and role map for the whole run.
  The document includes local production-document facts, so the peer reads those facts without SSH to the caller.
  Empty stdin keeps normal reads; invalid stdin adds a problem and uses normal reads.
  The `registry_name` field holds `RegistryName` or `NoRegistryName`.
  An older snapshot without this field decodes as `NoRegistryName`.
- **Problems** go to stderr as `could not read: <source>: <detail>`; the other machine's are prefixed with its host; an unreachable machine, timeout or undecodable snapshot is `<host>: not reached: <why>`. A decodable snapshot is used whatever the remote exit status. Exit 0 clean, 1 with any problem.

Durable-role warnings print once on stderr with `warning:`. JSON and snapshots carry an optional `warnings` list; older snapshots without it have no warnings. Warnings alone leave exit status 0. `send.py` prints them once and continues transport resolution; they do not trigger the incomplete-roster refusal. `top_level.py` and `broadcast.py` display the same diagnostics while retaining readable recipients.

### `send.py`: one recipient

`KEPT` confirms that Send saved the message. A later release can still need a receipt.

```
send.py --to NAME|uds:<path>|session:<id>|worker:<parent>/<worker>|codex:<thread>
        [--from NAME] [--summary TEXT] [--key KEY [--repeat-minutes N]]
        [--here | --machine HOST] [--timeout SECONDS]
        (--text TEXT | --file PATH | stdin)
send.py --to user --text-id ID --value KEY=VALUE ...
send.py ack KEY | reopen KEY | pending [NAME] | retire --to ADDRESS --from SENDER --key KEY
send.py drain-sockets
```

The pages give the words of a message to the sender on stdin through `session_send.send_words`.
A scheduled notice gives them as a file on stdin. Linux refuses one command argument of 128 KiB or more.

The argparse boundary builds `RosterLookup(to)` for each recipient.
`RecipientResolutionScope` is `LocalOnly`, `LocalThenPeer`, or `NamedMachine(host)`.
`--here` selects `LocalOnly`.
`--machine HOST` selects `NamedMachine(host)`.
The default is `LocalThenPeer`.
The two flags together cause a usage error.
`Options.action` is `UserAction` or `NoUserRecipient`.

`send.py` reads one `staff.snapshot()` for each session send. `resolve_staff_recipient` selects each staff recipient.
A typed name first matches an exact canonical staff path or short name. Unit names use the staff name.
An exact staff name takes precedence over the `<name>-unit` form.
The `<name>-unit` form uses `copies.unit_owner` and matches only rows of kind `unit`.
In a `/` path, only the last part uses the form, and the earlier parts must match the parent chain.
The resolver selects the unit's staff ID before it checks the peer roster.
For a live local Claude address or a Codex worker with a local holder, the roster limits worker detail reads to the sender and recipient.

A lookup failure or a missing recipient name calls `failed_lookup.report`.
The detector records the sender and failed name in `failed_lookups.json` under the message state directory.
The detector tells the sender's owner on the first failure and at most once per pair every 24 hours.
Each notice includes the count since the last notice, the caller command line, known configuration paths, and the printed reason.
The count stays until a notice is confirmed as sent, queued or kept.
An in-flight notice blocks a second notice for one send budget.
A worker's owner is its director.
Other staff senders use their first showrunner ancestor.
The notice addresses a staff owner by its staff id, so two units with one name stay distinct.
`failed_lookup_owners` in `send.conf` maps senders without a staff row to duties.
If the map has no entry, use the duty in `unit_anomalies_to` from `production.conf`.
Staff senders without a parent also use the duty in `unit_anomalies_to`.
The detector sends notices as `send.py` and ignores failures from that sender.
Detector errors print one stderr line and preserve the failed send's result.

A bare worker name selects a worker under the sender's own unit.
A match only in another unit refuses delivery and lists the full paths.
One selected staff row supplies its `current_session`. Several matching rows produce a named ambiguity error and no delivery.
The repeat-notice owner follows staff parents to the showrunner. It uses the default owner for a non-staff sender.

A staff name takes precedence over registry names, without regard to case.
Without a staff match, a unique registry name selects a live freestanding Claude row, on this machine before the peer.
A name without a staff row or live session prints `send.py: no staff row or live session for 'x'`.
That refusal exits 2. It creates no relay or queue.

Explicit `uds:`, `session:`, `codex:`, and `worker:` addresses also select a matching staff row's `current_session`.
Worker lookup uses the native ID from the local or peer roster. The roster and registry supply transport for the current session.
A staff member's old live socket cannot override its current session.
The release worker checks queued `session:` and `codex:` addresses without a staff match. It skips routing if neither roster has a match.
The worker shares these rosters only for absence checks in one release cycle.
A possible match requires a fresh lookup before delivery.
The next cycle reads both rosters again, even after an error.
`uds:` stays on this machine. `--machine HOST` forwards the selected address.

The SendMessage-miss hook uses the same resolver and snapshot. It reports the matching transport and a send command.
The hook never sends a message. Successes, socket misses, and unrelated failures do not read the roster.


Every ssh send runs `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/send.py" --here ...` with the text on stdin. `remote()` reads the outcome word from the last stdout line there, prefixing the detail `on <host>: `; a run that prints no outcome line (usage errors, `cannot take messages`, ambiguity, `no roster session has address`, which go to stderr) returns `FAILED: ssh <host>: <reason>`. Action flags are forwarded only for `--to user`.

Send prints an outcome header and logs the full text in `$XDG_STATE_HOME/message/log.jsonl` (default directory `~/.local/state/message`).
After Review creates `message/review-asks.jsonl`, Send also logs Review Asks there under the same lock (see [review-links.md](review-links.md)).
Exclude rows with `kept_event` or the outcome `measured` when you count send outcomes. Count each send attempt separately.
Send logs `Release inbox wait`, `Release worker past lifetime` and `Delivery try without an arrival` as `measured`. These rows contain no message text.
The last row gives the reason, the duration (`try_seconds`) and the message IDs (`kept_ids`) of each kept delivery try that ends without a delivery.

| Line | Exit | Meaning |
|---|---|---|
| `SENT: <how>` | 0 | delivered; the outbox path reports `postmaster; verbatim` or `postmaster; NOT VERBATIM`, then `session:<id>` |
| `SKIPPED: <why>` | 0 | key acknowledged, or inside its repeat window |
| `KEPT: <why>` | 0 | Send saved the message for a batch, a pause continuation, a retry or a reader notice. This does not confirm delivery to the original recipient. |
| `PENDING: <why>` | 5 | A previous send still needs confirmation |
| `RETRY: <why>` | 6 | Another send holds the key |
| `QUEUED: <why>` | 1 | a Claude recipient or staff member without a live transport; kept under its native session id |
| `REFUSED: <why>` | 2 | `pushover.py` refused before sending; nothing kept |
| `HELD: <why>` | 4 | a user push not sent: it failed review (revise and resend), or another sender's claim on a legacy hold is live |
| `REPLACED: <why>` | 0 | a newer version replaced this user push; nothing was sent |
| `FAILED: <why>` | 3 | The sender could neither deliver nor keep the message. |

The `--to user` outcomes in full, including `SENT: … rewritten:` and `sent despite failed review:`, are in `docs/as-built/message-clarity.md`.

Usage errors, the stderr-only refusals above, an unreadable `--file` and an empty message also exit 2.

`send.py` uses the checked relay for every Claude socket delivery on both hosts while postmaster is off.
`_postmaster_recipient` returns `RecipientNotInRegistry` for all recipients.
The direct relay receives the original timeout and logs `unresolved`.
When the pane has one foreground Claude PID with unavailable argv, the relay can use the registry for the exact conversation.
This route requires one registry record with the same live PID, process start, and a socket path.
The conversation ID must be a canonical UUID.
A pane report that names a different conversation or is unreadable prevents this route.
The relay checks the pane report during planning and again before it writes.
The relay checks the current registry, connected peer PID, and process start before it writes.

The relay runs `command claude -p` with Sonnet, auto mode, and only the `SendMessage` tool.
It disables MCP, slash commands, and settings sources and removes inherited `CLAUDE_*` variables.
For a unit, showrunner, producer, or worker, the relay reads the sender's staff role and the current role map.
The relay uses the workers account while its Claude route is active.
A sender without a staff role uses the showrunners account from the local role map.
A worker uses the showrunners account when no Claude workers route is active.
The relay does not use the `CLAUDE_CONFIG_DIR` of the sender for these messages, because a long run can hold an account that its team left.
The relay uses the caller account only when the role map gives no account for the message.
It also uses the caller account when a sender without a staff role cannot read the role map.
For a sender without a staff role, the Mac reads the saved map without SSH.
An announcement relay uses the staff snapshot from the send.
If the staff read fails, a Claude announcement relay follows the rule for senders without a staff role.
A verified Codex worker can receive the announcement through its native thread.
Before a relay uses the default home, it checks credit for the numbered account that matches the login.
An account refusal returns `REFUSED` before the relay starts and creates no queue entry.
The queue saves the sender's fixed staff ID when it identifies a staff role.
Socket queue recovery uses that ID to find the sender's current role.
The saved native sender ID still identifies the sender in the message.
The relay prompt gives the target, the summary and the short `RELAY_MESSAGE_STAND_IN` text.
The prompt does not carry the message, so a long message takes no longer to relay than a short one.
The PreToolUse hook approves the first `SendMessage` call and sets its `to`, `message`, and `summary` to the approved values.
The hook refuses later calls and calls without a tool ID.
The proxy checks the request and writes it to the recipient's verified socket.
The relay requires a completed proxy write of the approved text and one explicit success result for the forwarded tool ID.
The relay logs model input that differs from the prompt (target, summary or stand-in) in `STATE/relay_mismatches.jsonl`.
The log limits the target length, shows short excerpts at the first difference from the stand-in, and marks summary changes.
The `SENT` line reports when the guard set the approved input for a changed call.
If the model makes several calls, the `SENT` line gives the call count and reports one proxy forward.
The relay saves the tool stream in `STATE/relay/<to>.jsonl` unless it uses the Mac fallback token.
The relay session has its own temporary folder, which is removed when the relay ends.
`--timeout` defaults to 40 s for every transport.
If `~/.config/claude/oauth-token.gpg` exists, the relay decrypts it for authentication.
A cold GPG agent causes queueing with `gpg-agent is cold on <machine>: run github-warmup there`.
Claude queue records live under the recipient's session ID in `STATE/queue/`.
The queue keeps the latest message per `--key`.
`pending` prints and clears the messages.
`--key` with `--repeat-minutes` skips an ordinary repeat within the window. User announcements bypass the repeat window.
`ack` skips every later send with the key until `reopen`.

The relay name has the form `relay/<sender>`. A name alone does not identify a relay: a real session can use the same form. The message body always carries `Shown sender: <display name>`, even when the display name equals `--from`. The conversation-pause hook reads the original sender with `relay_identity.message_sender_name` for scheduled messages and its return question. The native SendMessage miss hook resolves the exact target through staff. A non-staff name can use a live roster row. Verified relay recovery retains its saved sender lookup. This name is display text. `send.py` records the runtime sender ID separately.
Caller lines that start with `Sender native id:` get a `> ` prefix in delivered text.
Rendering converts line separators to LF before it quotes caller labels, including sender and forwarded display text.
Only the metadata block directly after the preview is generated. A quoted label elsewhere is caller text.
Forwarded stamps require `SSH_CONNECTION` as a context check against accidental use.
A session can inherit this variable. The check does not prove that `remote()` supplied the stamp.
Code under the same account can set that environment. The mark is not authentication.
See [message-clarity.md](message-clarity.md#sender-identity) for the stamp and queue rules.

The relay launcher saves the sender name in `STATE/relay_senders/<pid>`.
It stores the native address, publication time, process start and Linux boot ID in `<pid>.identity`.
The sender removes the identity file after the relay exits.
A reply goes first to the verified live relay.
If the relay socket is unavailable, the sender checks the current staff session for the saved name.
Only then can a verified native sender address supply a destination.
An unreadable registry delays delivery and preserves a known conversation address.

The sender keeps unresolved replies in `STATE/unresolved-replies` and arms a timer for each reply.
The timer first checks after 60 seconds.
The worker moves a resolved reply to the destination queue.
At the first check after 15 minutes, it moves an unresolved reply to `STATE/undelivered-replies`.
It sends the replier one notice with the original text and instructions to send it again.
An interruption during timer setup uses the same notice and archive.
The release worker checks replies without a timer at startup.
A failed replacement check keeps the reply. Each definite delivery failure counts toward the copy limit.
At the limit, the worker archives the reply and sends the replier one notice with its text.

`send.py drain-sockets` recovers raw `uds__*.sock.jsonl` queue files under a separate `.drain-sockets.lock`, so its relays do not block normal sends. It delivers each message in a recent file (newest entry under 24 hours old) to the live session, marked `Stuck message from <original time>:`. A saved relay sender takes precedence over queued recipient metadata. Each stable recovery ID gets a flushed and fsynced attempt in `STATE/socket-recovery-attempts.jsonl` before relay, then a durable result in `STATE/log.jsonl` before the queue checkpoint. The message log keeps one row per result; attempts do not count as messages. A rerun skips confirmed sends and retries known failures without a second queued copy. An attempt with no result is archived without resending, reports `UNCONFIRMED: stuck reply from <time> to <name> may have arrived; archived, not resent`, and exits 3 once. Its archive checkpoint preserves other unsent entries, and a retry reuses an identical archive instead of copying it. Unresolved or unreadable files stay in place with a report naming the file (exit 3); the drain continues with other files. Files at least 24 hours old move intact to `STATE/socket-queue-archive/`; one line reports the count and oldest and newest message times. Archive names never replace an existing file. `UNCONFIRMED` and `SENT` lines are printed and flushed before removing the queue entry; a rerun may repeat the report without sending again. The old-file summary (`archiving <n> socket queue files: …`) is printed and flushed before any of its files move, so an interrupted move cannot hide the count; a rerun names only the files still to move. `pending` keeps its existing print-and-clear behavior.

### Codex queue drain

`send.py pending` without a target stays Claude-only. It uses the caller's live Claude session.
`pending codex:<thread>` selects a Codex native thread explicitly and needs no Claude registry entry.
The reader also selects queues owned by the current staff row, including rows kept for an earlier thread.
For Codex, it reads only the local staff record and starts no SSH operation.
It keeps the sender stamp, shown sender, message order and newest keyed copy.

`scripts/hooks/codex-queue-drain.py` calls the same reader for Codex `SessionStart` and every `PostToolUse` event.
The adapter uses the payload's `session_id`, so an inherited parent thread id cannot select the parent's queue.
The reader releases the queue and pause locks before the hook prints `hookSpecificOutput.additionalContext` and flushes stdout.
After a successful flush, the reader takes the queue lock again and confirms each director result.
It removes the delivered copies and preserves new arrivals and unread worker results.
A write or flush error leaves the rows for a retry. An unreadable queue stays in place.
Claude `pending` uses the same rules. A direct Python call without output confirms the results before it returns the text.
Concurrent hook calls consume the selected rows once. An empty queue produces no hook output.
A process exit after the flush and before removal can cause repeated output on retry.

`scripts/hooks/codex_hooks.py install` registers and trusts both handlers in each selected Codex home.
The queue drains at startup or after the next completed tool. An idle session waits for its next hook event.
Live pane and daemon delivery use their existing paths. The hook needs no pane registration and adds no timer.

### Postmaster mod

Postmaster is a local Claude Code mod in `mods/postmaster/`, loaded directly with `--plugin-dir`; the trial start procedure loads `/home/natepiano/.claude/mods/postmaster` from main. It uses a Claude session named `postmaster` in `/home/natepiano/postmaster`. It reads and writes only under `STATE/postmaster/`, starts no process and makes no network call. `STATE` is `$XDG_STATE_HOME/message`, defaulting to `~/.local/state/message`.

The mod folder holds `.claude-plugin/plugin.json`, `hooks/`, `tests/`, and `tsconfig.json`.
The manifest names the mod `postmaster` and has no marketplace field.
`hooks/hooks.json` loads `register.ts`.
In the loaded mod, `register.ts` alone calls the engine through `$`.
`callsFor($)` supplies `env.get`, `fs.read`, `fs.write`, `fs.exists`, `fs.list`, `session.id`, and `session.send`.
It reads the literal environment names `HOME` and `XDG_STATE_HOME`.
It also supplies `Date.now` and a timer that uses `globalThis.setInterval`.
`startOutbox` and `startReplies` use those calls.
The tests supply their own calls.
`protocol.ts` defines the JSON types, validators, `VERSION`, and `PATHS`.
It sets `POLL_MS` to 500, `BATCH` to 20, and `REPLY_WINDOW_MS` to 30 minutes.

**Courier module (off)**

The module is not loaded: `hooks.json` names only `register.ts`, and `register.ts` does not use the module.
`hooks/courier.ts` has the parts: `createCourier(program)` holds the one `listen`, and `callsFor($)` gives the engine calls.
`hooks/courier_register.ts` has the `register` that uses them. It starts `cargo-courier` from the `PATH`.
Claude Code loads only a `register` that is a function in its own file, with each `on("<event>", hook)` in it. `hooks.json` can name one file only.
Only a start of the real Claude Code shows that `courier_register.ts` loads. The plugin tests do not show it.
The present `listen` of cargo-courier refuses this command, because it still needs `--generation`. Phase 7 of the plan of hermes brings the form that the lines below describe.

- At `session.start` it starts `cargo-courier listen --session <id>` with `$.process.open`. `$.process.spawn` is not usable, because its input is `/dev/null` and `listen` ends with its input.
- A clear, a resume or a branch gives the process another session ID, and no `session.start` fires. The module reads the ID again after `session.load`.
- At `session.end` the module stops the `listen` of the session that ended, and no hook waits for that. A `session.load` after it starts a new `listen`, also for the same session ID.
- The same session ID starts nothing more. A new session ID closes a running `listen` and then starts a new one.
- `listen` does not read the staff record. It starts at any time and serves the session until its input ends. The endpoint belongs to the session. The sender reads the holder of `claude-delivery` from the staff record at each send.
- A start of `listen` fails only while an old `listen` of the same session still holds the folder, when the `PATH` of Claude has no `cargo-courier`, or after a system error.
- Each stdout line names the socket of one request. The module fetches the request one time and sends it one time with `$.session.send`. Requests run side by side.
- The module does not keep the order of two requests that come close together. The second one can reach the session first.
- The sender decides the result. The module writes no receipt and tries no request again.
- When `listen` ends or cannot start, the module starts it again after 1 s. Each further wait doubles, to at most 60 s. A run of 60 s sets the wait to 1 s again.
- The module starts the bare name `cargo-courier` from the `PATH` of Claude. If the program is absent, or its folder is not in that `PATH`, each start fails. The waits grow to 60 s in about one minute. Then the module tries one time each 60 s until the session ends. It gives one report for each `listen` that the module holds.
- Errors go to `errors/` with the start `courier: `. Each error text of `listen`, and its end, gives one report until a run of 60 s. Another text between them does not repeat the first one. After 100 texts the module forgets them. No report holds the text of a message.
- The end of Claude aborts the open and read calls of `listen` about 30 ms before `session.end`. Thus a failed open or read gives its report only with the next start of `listen`. An end during the wait drops that report. A request in progress at the end can leave a report.
- The waits use `$.clock.after`.

**Files and formats**

Each record is one JSON file. The engine refuses reads and writes over 4 MiB, so the mod never rewrites a growing log. `$.fs` has no rename, so a rewritten file can be read torn; the reply and forward records are each written once, so a reader that sees one after its write finished reads it complete. Timestamps ending in `_ms` are non-negative safe integer milliseconds; entry ids are 32 hex characters, either case, and hashes are 64 lowercase hex characters. A write creates its directory; the client creates `outbox/`. The mod lists only regular files named `<32 hex>.json`, so the client's `.<id>.json.tmp` and `.<id>.withdrawn` files are never read.

| Path under `STATE/postmaster/` | JSON fields and meaning |
|---|---|
| `outbox/<id>.json` | `{id, session_id, recipient_pid, recipient_start, socket, text, sha256, deadline_ms, sender, reply_to_session_id}`. The recipient fields and socket come from the live registry. The sender is nonempty. |
| `claimed/<id>.json` | `{id, claimed_ms, run}`; `run` identifies the hooks worker as `<at_ms>-<uuid>` |
| `results/<id>.json` | `{id, outcome, detail, sha256, claimed_ms, finished_ms}` plus the three recipient fields from a valid entry. The mod hashes the entry text or empty text when the entry is unreadable. |
| `heartbeat.json` | `{session_id, at_ms, version, run}`. The mod writes it each poll and before each send. Each claim uses the same `<at_ms>-<uuid>` value for `run`. |
| `delivered/<at_ms>-<n>.json` | `{route, socket, sender, reply_to_session_id, session_id, at_ms}`; `route` is `open` or `withdrawn`; names one delivery route |
| `replies/<at_ms>-<n>.json` | `{at_ms, socket, name, session_id, senders, body, targets}`; replying identity, distinct original sender names in first-route order, body and intended destination ids. Written once, before the first forward |
| `forwards/<at_ms>-<n>.json` | `{forwarded}`; confirmed forward destination ids for the reply of the same name. Written once, after the last forward; it exists only when forwarding is done |
| `errors/<at_ms>-<n>.json` | `{at_ms, error}`; file/start/poll errors, including failed durable route withdrawal. The Courier module also writes its reports here. |

The client resolves the original sender by its current name.
One live match gives `ReplyToSession(session_id)`. All other results give `ReplyUnroutable()`.
The wire entry uses `reply_to_session_id: ""` for an unroutable reply.
The mod uses that field to select the `session` or `unroutable` variant of `ReplyDestination` when it registers or restores a route.
The routing fields stay in the wire entry.

The current mod can omit recipient fields from `failed`, `withdrawn`, and `abandoned` receipts.
Python accepts a fieldless receipt from any worker by entry ID and applies the same outcome rules as main.
If a receipt has recipient fields, Python checks that the session ID, PID, and process start time all match the entry.
A partial or mismatched recipient leaves delivery unconfirmed.

| Receipt outcome | Python result |
|---|---|
| `delivered` | Confirm delivery and check whether the hash matches. |
| `failed` or `expired` | Permit relay with that reason. |
| `withdrawn` | Permit relay with reason `unclaimed`. |
| `abandoned` | Retain the claim as unconfirmed. |

A delivery starts with `<name>: <summary>`. The client removes a leading `send.py in ` from the sender name.
The next line is `Sender native id: <id>`, followed by `Shown sender: <display name>` when needed.
The metadata ends with `Tag: <tag8>`. The tag is the first eight characters of the entry ID.
Line breaks in the name, summary and shown sender become spaces, so each metadata field is one line and the header has a fixed form.
The recipient's UI still shows `Message from @postmaster:` before the delivery, because the engine send call has no sender field.
A blank line separates the metadata from the original text.
Distinct tags prevent the recipient's repeat-text filter from dropping equal messages.

**Worker, claim and fallback**

The outbox path below applies when the sender selects postmaster.
It waits for a receipt for up to three seconds before withdrawal.
The `claim_grace_seconds` setting in `config/postmaster.conf` allows another 15 seconds when a claim exists.
Confirmed delivery reports `SENT: postmaster; …`.
An unconfirmed claimed send reports `FAILED` with exit 3.
Its key stays pending across repeat windows and caller exits.
A proved outbox miss allows relay with `max(1.0, options.timeout - attempt.seconds)`.
The miss reasons are `absent`, `stale`, `self`, `unclaimed`, `outbox-error`, `failed`, `expired`, and `relay-only-sender`.

Either `session.start` or `session.receive` starts one shared worker promise, restoring replies before starting the outbox; concurrent hooks await the same start. A failed start writes an error and permits the next hook to retry. The 0.5 s poll never overlaps itself. Each poll writes the heartbeat, retries pending route withdrawals and unwritten results, marks a claim from an earlier worker without a result `abandoned` without sending again, then takes at most 20 new entries oldest-first by mtime, rewriting the heartbeat before each. The poll body, a failed start and each hook's `.catch` write one `errors/` file and never rethrow; a reply handler that throws writes none. Either way the hook hands the event on with `next(e)`.

`$.fs` has no rename or remove, so a claim file decides who delivers and the mod removes nothing. Per entry the mod reads it, writes `claimed/<id>.json`, then checks that `outbox/<id>.json` still exists. Gone → `withdrawn`; malformed → `failed` (`unreadable entry`); `deadline_ms` past → `expired`; else the mod registers the reply route and makes one `session.send({ to: { sessionId }, text })` with the text byte for byte. `isDelivered: true` → `delivered`; `isDelivered: false` → `failed` with the engine's reason in `detail`; a throw before the send → `failed`, a throw from the send → `abandoned`, with the error text in `detail`. `failed` therefore also covers a file step that failed before any send, and the client relays at once on it. An unwritten result stays in memory and is rewritten on later polls without a second send.

The client writes `outbox/.<id>.json.tmp` and publishes `outbox/<id>.json` with `os.replace`. Its deadline comes from `wait_seconds`. The client polls `results/<id>.json` at the configured interval. At the deadline, it withdraws the entry before checking the claim. A filesystem error during the claim check counts as a possible claim. A successful withdrawal without a claim proves that the mod cannot send. A `withdrawn` receipt also proves nondelivery. Both permit the relay.

A keyed send stores one postmaster stage record under the registered recipient's session ID.
Different addresses for that session use the same record.
The record contains the entry ID, owner PID, process start time, and stage.
Send syncs the changed records in `keys.changes` or the replacement `keys.json` before the next step starts.
Send also syncs the directory when it creates or replaces a file.

| Stage | Meaning and recovery |
|---|---|
| `direct-relay` | The sender reserves a relay without outbox publication. A live owner keeps a retry pending. A dead or replaced owner permits recovery. |
| `reserved` | The sender saves this stage before publication work. A failure before publication or the owner's death permits recovery. |
| `publishing` | The sender saves this stage before `os.replace()` exposes the entry. Exceptions and owner death retain the claim and receipt evidence. |
| `relaying` | The sender saves this stage before relay fallback from a proved outbox miss. A live owner keeps a retry pending. |
| `relay-unconfirmed` | The relay started or completed a recipient write without confirmed acceptance. This stage prevents another send with the same key. |
| `resolved` | The sender saves a definite postmaster outcome before receipt cleanup. Confirmed delivery completes the claim. A proved miss permits fallback. |

For an unconfirmed Claude socket write, the recipient queue keeps the first relay receipt with the message.
This includes account move prompts and messages without keys.
Older workers preserve the `receipt_message` row for a worker that can check the receipt.
The sender saves the mailbox marker after the queue write. It starts the worker after it releases the locks.
Each relay submission has a unique delivery ID in the Sent line.
The receipt records that ID, the conversation, the start time and the encoded body hash.
Only an uncertain write needs a transcript search.
The worker reads the live transcript backwards to the send time. A compressed archive gives no proof.
The release worker checks each receipt separately. A matching later user entry confirms delivery.
If one transcript entry matches several old receipts without delivery IDs, the worker marks all those receipts as ambiguous.
Each message stays in recovery. A later retry cannot use that entry as proof.
For a confirmed receipt, the worker logs a `sent` event and removes the copy.
For a move, the retry timer allows `receipt_scan_max_seconds` for the session to resume.
Other sends keep their normal retry schedule.
If the receipt is missing, the worker keeps one delay notice until the send path accepts it.
The transcript scan can use one third of the remaining release time.
If the scan times out, delivery remains unconfirmed.
The worker retries the message before it sends the notice.
If the retry succeeds, the notice reports success.
If the retry uses the available time, the sender queue keeps the notice for the next release.
For ordinary messages without a receipt, the worker tries the delay notice once.
If the sender cannot receive the notice or a lock blocks it, the recovery reader takes the notice.
The first write counts toward `delivery_copy_limit` (default three).
If the sender has no address, the notice goes to the duty holder.
At the limit, the director or the recovery reader takes the message.
A `kept` event records that transfer. It does not confirm delivery to the original recipient.
For a pending postmaster claim, the release timer checks the result by entry ID with or without a message key.
The ten-minute cleanup preserves each pending watch, claim and result until the worker handles the receipt.
The worker checks for a matching receipt before it applies the `receipt_scan_max_seconds` deadline.
At the deadline, the reader keeps the unresolved message. The worker logs `kept` and removes the watch and timer.
If the watch disappears, the worker stops the timer. The original reader notice remains in effect.
A late delivery receipt adds a final `sent` event. The check never sends another copy.
A peer receipt can confirm delivery after a reader receives a notice.
The log marks these updates with `kept_event`. They do not add send attempts or Review Asks.

For an unconfirmed agent relay with a pending key claim, each retry checks for a receipt without another relay.
Review calls `send.py` once per recipient.
For Review, `send.py` counts unconfirmed relay attempts up to `delivery_tries` in `review_links.conf`.
The default is three attempts, including the first send.
`send.py` does not retry an ordinary failure.
The Review server alerts the showrunner after an ordinary failure or when the relay reaches the limit.
A `KEPT` or `QUEUED` result needs no failure alert.
For other unconfirmed relays, `result_push_retries` in `detached_runs.conf` limits retries after the first send.
The sender counts an older claim without a count as one send.
At the limit, the sender saves a resolved failure and blocks later sends for that key and recipient.
Receipt queries do not use a try.

A failed stage write stops the send before its next step.
A concurrent retry reads the saved stage and receipt.
A publishing reservation without a receipt or file evidence reports unconfirmed delivery with exit 3.
It never starts another send.
A replacement reservation prevents the earlier sender from starting a relay or queued copy.
A dead `relaying` owner without a definite result leaves delivery unconfirmed with exit 3.
Recovery is possible if a legacy `relaying` record identifies a direct relay process and the owner is dead or replaced.
A definite relay failure releases the claim.
Relay delivery or queue acceptance saves the canonical session and stable recipient alias under one lock.
The same write removes the pending record and preserves the repeat window across staff restarts.
An unstaffed session uses its canonical identity for the claim, repeat guard and queue owner.
Its socket address does not create another acceptance key.
An explicit logical recipient also checks the canonical session's repeat window.
A canonical claim retains its previous acceptance timestamp and restores it if the new attempt fails.
Postmaster delivery also saves stable acceptance before queued-copy cleanup.
An interruption before ordinary bookkeeping cannot permit another delivery.
The postmaster wait and grace stop at the sender's `--timeout` deadline.
If that deadline ends first, the sender reports unconfirmed delivery with exit 3 and starts no relay.
A claim gives the postmaster ownership until a receipt proves delivery or nondelivery. A missing receipt after the configured grace becomes `DeliveryUnconfirmed`. An `abandoned` receipt or failed withdrawal also leaves delivery unconfirmed. The client never starts another transport for that uncertainty. An explicit `failed`, `expired`, or `withdrawn` receipt proves nondelivery and permits a relay retry. An explicit refused send becomes `failed`; the mod withdraws its reply route and retries an unwritten route withdrawal on later polls.

A delivered result's hash sets `verbatim`. A mismatched hash still reports delivery with `NOT VERBATIM`. Unreadable result files remain pending. The client retries an unparsable heartbeat up to three times, 20 milliseconds apart, because an overwrite can produce incomplete JSON. An invalid heartbeat or a heartbeat without a non-empty `run` counts as `stale`.

The client saves and syncs `resolved` before it removes a definite receipt. A failed stage write keeps that receipt for a retry. Confirmed outcomes then attempt entry cleanup before removing temporary files, claims, and results. An unconfirmed outcome retains its claim and result evidence. A failed entry removal also retains that evidence, which prevents another mod send. Each published attempt first prunes old files through the existing retention rules. Outbox entries, claims, and results expire after 10 minutes; claims and results stay while their entry exists. Delivered reply routes expire after 30 minutes. `postmaster.py status` also removes expired errors and archived batch events.
The `error_retention_days` setting in `config/postmaster.conf` sets their retention period. The default is seven days. It prints heartbeat status, worker identity, error and reply counts, and today's route counts in `user_zone()`. It exits 0 for a fresh live heartbeat and 1 otherwise.

`RELAY_ONLY_SENDERS = frozenset({"shutdown"})` bypasses all postmaster file access. Shutdown messages use the relay's explicit `Shown sender: shutdown` attribution; these messages keep the relay during the trial. The mod delivery share below excludes them. Removing `shutdown` from the set is the one change once recipients are shown to read the real sender from the first line.

**Replies**

A reply is a `peer` event with a complete cross-session wrapper and a route for the `from` socket within the 30-minute window.
The handler reads `from` and `from-name` from the opening line and extracts the body from the wrapper.
If the body starts with `postmaster:`, the handler passes it to the postmaster session before it reads the route.
It ignores leading whitespace and letter case for this check.
For a reply, the handler writes one reply file with the socket, body, and intended destinations.
It forwards the body to each distinct session destination for that socket.
It writes the confirmed destinations to a `forwards/` file of the same name.
It returns `{ kind: "consumed", reason: "postmaster reply" }` and starts no turn in the postmaster session.
The handler also records and consumes replies to script senders with no destination.
Other events and handler failures pass to `next(e)`.

A forward has the form `<name> (answer to <answerTo>): <body>`, followed by a blank line and `Tag: <at_ms>-<n>`.
`progress_history.py` reads the key from the final `Tag:` line and matches the forward against the text that `PostmasterReplyRecord.matches_forward()` rebuilds from the reply record. A sender name can contain `): `, so the reader never splits the forward at that text. The reader does not accept the earlier forward format.
With several senders, `<answerTo>` has the form `one of <a>, <b>`.
Each forward has a new tag. The recipient answers the sender named in the text.
The mod registers the route before the outbox send returns so it can recognize an early reply.
A refused delivery removes only its own route.
If a send throws an error, the mod keeps its route because the delivery result is unknown.
A replacement worker restores valid `open` routes within the 30-minute window.

**Start, check and stop procedure**

The unit director runs this on natedev, from main, since the session loads `~/.claude/mods/postmaster`. No worker runs it. All message recipients are throwaway sessions created for the check. The permanent directory is outside the repo and must already be trusted by each account used. Every launch removes all environment variables whose names begin `CLAUDE`, including variables restored by shell startup, and uses a shell whose child is `command claude`. Retain each new session's registry identity and pid; end only those processes. No pane input, settings edit or marketplace installation is part of the procedure.

**Log checks for step 2**

`STATE/log.jsonl` records `time`, `machine`, `from`, `to`, `key`, `summary`, `text`, `outcome` and `detail`.
A local Claude send adds `via` (postmaster, relay or queue), `postmaster` (delivered, a miss reason or unresolved) and `seconds`.
The elapsed time includes relay fallback. Send rounds it to three decimal places.
For a session without a live registry record, Send logs `via: queue` and `postmaster: unresolved`.
Only a relay attempt uses `via: relay`. Other transports and skipped sends omit these fields.
Send stores replies separately under `replies/`.

Use `kept_id` to trace one queue entry.
Rows with `kept_event` record later checks and changes, including replacement, removal, handoff, delivery, parking and unconfirmed delivery.
A producer release logs `kept` while the reservation or archive holds the bodies, even after a refusal.

From the repo root, define `pm_rows` once; it selects today's local Claude rows using the user's zone, without computing the trial's results here:

```sh
pm_rows() { ~/.claude/scripts/lib/py -c 'import datetime,json,os; from pathlib import Path; from scripts.lib.user_zone import user_zone; z=user_zone(); today=datetime.datetime.now(z).date(); p=Path(os.environ.get("XDG_STATE_HOME",str(Path.home()/".local/state")))/"message/log.jsonl"; rows=(json.loads(s) for s in p.read_text().splitlines() if s.strip()) if p.exists() else []; [print(json.dumps(r)) for r in rows if "kept_event" not in r and "via" in r and datetime.datetime.fromisoformat(r["time"]).astimezone(z).date()==today]'; }
```

Each following line reads those rows without changing state. The delivery-share denominator includes `queue` rows as messages not delivered by the mod; the relay count includes only `via: relay`. Compare the daily relay count to the baseline of about 600 and the elapsed-time median to the relay baseline of 4.5 s; use the trial start timestamp to select the two-day interval for the final comparison.

| Number | One-line command |
|---|---|
| Mod delivery share, excluding `shutdown` | `pm_rows \| python3 -c 'import json,sys; r=[json.loads(s) for s in sys.stdin]; r=[x for x in r if x["postmaster"]!="relay-only-sender"]; print(sum(x["via"]=="postmaster" for x in r)/len(r) if r else 0)'` |
| Relays today | `pm_rows \| python3 -c 'import json,sys; print(sum(json.loads(s)["via"]=="relay" for s in sys.stdin))'` |
| Delivery time, median seconds by route | `pm_rows \| python3 -c 'import json,statistics,sys; r=[json.loads(s) for s in sys.stdin]; [print(v,statistics.median(x["seconds"] for x in r if x["via"]==v and x["outcome"]=="sent")) for v in ("postmaster","relay") if any(x["via"]==v and x["outcome"]=="sent" for x in r)]'` |
| Queued and failed counts | `pm_rows \| python3 -c 'import collections,json,sys; c=collections.Counter(json.loads(s)["outcome"] for s in sys.stdin if s.strip()); print("queued",c["queued"],"failed",c["failed"])'` |
| `claimed-no-result` count | `pm_rows \| python3 -c 'import json,sys; print(sum(json.loads(s)["postmaster"]=="claimed-no-result" for s in sys.stdin))'` |
| Replies consumed | `python3 -c 'import os; from pathlib import Path; p=Path(os.environ.get("XDG_STATE_HOME",str(Path.home()/".local/state")))/"message/postmaster/replies"; print(sum(f.is_file() for f in p.glob("*.json")))'` |
| Replies passed on, and confirmed forwards | `python3 -c 'import json,os; from pathlib import Path; p=Path(os.environ.get("XDG_STATE_HOME",str(Path.home()/".local/state")))/"message/postmaster/forwards"; r=[json.loads(f.read_text()) for f in p.glob("*.json")]; print(sum(bool(x["forwarded"]) for x in r),sum(len(x["forwarded"]) for x in r))'` |

Reply counts cover retained files, not just today; use `at_ms` and the trial start to select the same measurement interval as the log. A reply can have several confirmed forwards.

Step 2 results (natedev, 2026-10-13 10:07 to 2026-10-15 10:07 EDT, 701 rows): 533 went through postmaster, 167 through the relay, and 1 was queued with no send because no session was live. Excluding the 125 `relay-only-sender` (`shutdown`) rows, the mod delivered 533 of 576 (92.5%). Relays were 61 in the first 24 h and 106 in the second, against a baseline of about 600 a day. The median `sent` time was 0.67 s through postmaster (p90 1.71 s) and 7.09 s through the relay, which includes the wait before falling back. All 31 `unclaimed` rows came from three broadcasts sent in the same second (4, 8 and 19 recipients), and each was sent by the relay. The rest of the misses were 2 `claimed-no-result`, 6 `self` and 4 `unresolved`; 5 rows ended queued (that 1, plus 4 relays whose recipient had ended) and 0 failed. 10 replies were consumed and none was forwarded. No `errors/` file was written. Adopted 2026-10-15.

**API measurement record**

A probe mod driven by files in `STATE/postmaster/probe/` measured the API; it is no longer in the tree. Commit `cd85b091` holds its code and the earlier version of this document holds the full probe procedure. The table below preserves the measured evidence; it is separate from the start procedure above.

**Mod API on Claude Code 2.1.296, measured 2026-10-12**

Each evidence cell names the request id and the report, receive or transcript line, or the exact command output, and quotes the deciding text. Line numbers refer to the measured copies; the text below preserves the evidence after those copies are removed.

| Point | Answer | Evidence |
|---|---|---|
| Send by session id to another process | Works across processes; B received the message. | `b-id-1`, `report.jsonl` line 2: `"disposition":"returned","answer":{"isDelivered":true}` (128 ms); B's transcript line 8: `Postmaster trial b-id-1. Record receipt; no reply needed.` |
| Send by `uds:` address | Works; B received the message addressed to its socket. | `b-address-1`, `report.jsonl` line 3: `{"isDelivered":true}` (82 ms); B's transcript line 33: `Postmaster trial b-address-1. Record receipt; no reply needed.` |
| Reach of sessions under the other accounts on natedev | Both `~/.claude3` (C) and `~/.claude1` (D) are reachable by id and socket address. | `c-id-1`, `c-address-1`, `d-id-1`, `d-address-1`, `report.jsonl` lines 4–7: each `{"isDelivered":true}` (147, 85, 124, 89 ms). C and D transcript line 8 respectively contains `Postmaster trial c-id-1.` and `Postmaster trial d-id-1.` |
| Sender name the recipient sees and the wrapper | The sender is the mod's session, `pm-probe-a`; the wrapper also names the plugin. | `b-id-1`, B's transcript line 8: `Another Claude session sent a message:` then `<cross-session-message from="uds:/run/user/1000/cc-socks/1788523.sock" from-name="pm-probe-a" from-mode="prompting" from-plugin="postmaster">`, the body, `</cross-session-message>` and the usual peer-message note. |
| Where a reply lands and what `session.receive` carries | B replied to A without a permission prompt. The event has `origin` and `text`; the sender's name and address are inside the wrapper text. | `b-reply-1`, B's transcript line 59: SendMessage `{"to":"uds:/run/user/1000/cc-socks/1788523.sock","message":"consume-1"}`. `received.jsonl` line 1: `"origin":{"kind":"peer"}` and `"text":"<cross-session-message from=\"uds:/run/user/1000/cc-socks/1788501.sock\" from-name=\"pm-probe-b\" from-mode=\"prompting\">\nconsume-1\n</cross-session-message>"`. |
| Whether consuming the event starts no turn | Both matching messages were consumed; A had no transcript before or after either and started no turn. | `consume-1` and `consume-2`, `report.jsonl` lines 10 and 13: `"status":"armed"`. `received.jsonl` lines 1–2: `"consumed":true` with `"consume_request_id":"consume-1"` / `"consume-2"`. The second wrapper has `from-name="shutdown"`. `a_transcript_positions.txt` lines 1–3: `absent` before, after `consume-1`, after `consume-2`. |
| Burst limit at 20 and at 60 | All 20 sends delivered in 2915 ms (84–292 ms each). The following 60-send burst delivered 14 and refused 46 in 6112 ms: its first 12 delivered, reaching 32 consecutive deliveries; two more delivered about 2 s apart. Refusals return an answer. | `burst-20-1` / `burst-60-1`, `report.jsonl` lines 18–19: delivered sends answer `{"isDelivered":true}`; refusal answers `"isDelivered":false` with `Too many messages to this session just now: 32 were sent recently and more would be dropped by its rate limit, so this one was not sent. Batch what remains into one message, or wait a little before sending more.` |
| Send to a dead session | Returns a refusal in 7 ms; does not throw. | `dead-1`, `report.jsonl` line 14: `"disposition":"returned","answer":{"isDelivered":false,"reason":"no live session on this machine has id 00000000-dead-4000-8000-000000000000 (a session that exited, or another machine's; a Remote Control or cloud session is addressed by its session_... id)"}`. |
| Send to self | Sending to A's own id returns a refusal in 2 ms. | `self-1`, `report.jsonl` line 15: `"disposition":"returned","answer":{"isDelivered":false,"reason":"no live session on this machine has id 1168e59f-292b-4a4f-954d-e3b42d44e716 (a session that exited, or another machine's; a Remote Control or cloud session is addressed by its session_... id)"}`. |
| Own session id, pid and environment | `$.session.id()` matches A's registry id; no mod call supplies the session pid. `process.env` is absent. Engine environment calls supply HOME and report XDG_STATE_HOME unset. | `started.json`: `"session_id":"1168e59f-292b-4a4f-954d-e3b42d44e716"`, `"source":"$.session.id()"`; `"pid":null`, `"reason":"globalThis.process.pid is unavailable; no mod call gives the session pid"`, `"process_env_available":false`. `environment_read`: HOME `"answer":"/home/natepiano"`, XDG_STATE_HOME `"answer":{"status":"undefined"}`. |
| File write/list/read/exists, overwrite and visibility in another process; no rename or remove | All six file operations succeed. Write returns undefined; list returns entries with `name`, `kind`, `size`, `mtimeMs`, `isLink`; read returns text and exists returns true. Write creates missing parent directories. Contents are visible by the write's return or the observer's next sample; overwrites can expose a torn value. | `files-1`, `report.jsonl` line 22: `"ok":true`, writes `"answer":{"status":"undefined"}`, exists `"answer":true`, rename/remove `"status":"unavailable"`. `files_observer.txt` lines 2–4: first content at 1791854021802 ms (write ended 1791854021820); final content at 1791854021860 (replacement write ended 1791854021859). |
| Poll mechanism and ten idle minutes: `poll_count`, `max_gap_ms`, `completed_count`, `max_completed_gap_ms` | `globalThis.setInterval` polls every 500 ms; tick interval is 60000 ms. Twelve consecutive idle ticks share one worker; both counts rise by 120 per tick. Worst callback gap is 535 ms and worst completed-check gap is 644 ms, below 2000. Engine calls remain usable after the start hook returns. | `timer-1`, `report.jsonl` line 24: `"mechanism":"globalThis.setInterval","interval_ms":500,"tick_interval_ms":60000`. Tick lines 25–36: first `"poll_count":1079,"completed_count":1061`; last `"poll_count":2399,"completed_count":2381,"max_completed_gap_ms":644`; maximum `"max_gap_ms":535`. |
| Whether the hooks worker is replaced, or starts twice, during a session | Neither occurred during the measured session; this does not establish restart behavior. | `report.jsonl` line 1 is the only `start`: `"already_running":false`. Every line carries `"run":1791853586367`, including the final tick at `"started_ms":1791854789653`. |
| Whether the types file exists after a load | Yes. The engine generates `claude-code/index.d.ts`, its own `types/tsconfig.json`, and `claude-code-tools/` / `claude-code-mcp/`; all are ignored by Git. | At A's load `claude-code/index.d.ts` was written with 621847 bytes and 15990 lines. Generated configuration: target/lib `es2023`, no `DOM`, `moduleResolution: bundler`, `strict`, `noUncheckedIndexedAccess`, `skipLibCheck`, `typeRoots: .`, types `claude-code`, `claude-code-tools`, `claude-code-mcp`; include `../../hooks`, `../../types`, `../../tests`. |
| The `tsc` command | Passes with exit 0 using the generated engine types. The mod configuration uses ES2023 without `DOM` and includes tests; engine declarations already supply the worker globals. Hook and call types come from the engine, including `Register` and `On`. | `nix shell nixpkgs#typescript --command tsc --noEmit -p mods/postmaster`: `exit 0`. Initial `step14.txt` result was `exit 2`: `TS2717` / `TS2403` on duplicate DOM globals and `TS2322` on the custom registrar. Final check reports `engine-derived hook and call types, ES2023 without DOM, tests included`. |
| What `command claude plugin validate --strict` prints | Strict validation exits 0. | `step14.txt`, strict validation output: `./register.ts hooks: session.start, session.receive`; `gating hook with .catch: session.receive`; `calls: $.env.get, $.fs.exists, $.fs.list, $.fs.read, $.fs.write, $.session.id, $.session.send`; `env writes: nothing`; `env reads: HOME, XDG_STATE_HOME`; `✔ Validation passed`, `exit 0`. |
| What the test kit exports | Declarations export values `describe`, `expect`, `mock`, `test`, `tier`. `mock.clock`, `store`, `env`, `session` cover engine clock, store, environment and session append; there is no ready send/file fake. Tests answer `session.send` and file calls with their own bottom hooks and raise `session.receive` through the engine. `mods/postmaster/tests/kit.test.ts` holds one case for each: the fake clock, a send answered by a test hook, file calls answered from memory, and a raised receive that is consumed or passed on. The bottom `session.send` hook receives the destination as the bare id string, also when the caller passed `{ sessionId }`; file hooks answer with `{ value }`. | `testing_module.d.ts` lines 567–609 declare the four mocks; lines 1041–1058 give the engine `$` and test `on` hooks beneath plugins. `command claude plugin test mods/postmaster` in `step14.txt`: `claude plugin test: no *.test.ts or *.test.tsx under /home/natepiano/worktrees/claude-build-followups-shutdown/mods/postmaster`, `exit 1` before a test file existed. With `tests/kit.test.ts`: `4 pass`, `0 fail`, `Ran 4 tests across 1 file.`, exit 0. |
| Recipient drops identical text from the same sender | A delivered answer does not ensure a turn: B drops a message equal to the previous text from that sender. Each delivered entry needs distinct text, with the real sender and entry id on its first line. | `burst-20-1`, recorded screen line: `Dropped a peer message from @pm-probe-a (uds:/run/user/1000/cc-socks/1788523.sock): identical to the previous message from this sender.` B's transcript lines 67 and 74 hold one arriving record per burst despite 20 and 14 delivered answers in report lines 18–19. |
| Atomicity of an overwrite through `$.fs.write` | An outside reader can see mixed old/new content. Readers of rewritten JSON must retry an unparsable value. | `files-1`, `files_observer.txt` line 3 at 1791854021860 ms: `'postmaster file trial\n second write\n'`; line 4, the same ms: `'postmaster file trial, second write\n'`. The replacement write ended at 1791854021859. |
| Engine clock calls and fake-clock scope | The engine declares `$.clock.now`, `sleep`, `after`, `every`. The kit's fake clock moves those calls; it cannot advance the probe's `globalThis.setInterval`. | `testing_module.d.ts` lines 569–570: `Answers $.clock from a clock in memory that moves only when the test moves it`; lines 632–633: advance resolves waits from `$.clock.sleep`, `after`, `every`; `timer-1`, report line 24: `"mechanism":"globalThis.setInterval"`. |

### `broadcast.py`: groups on both machines

```
broadcast.py [--here] [--announcement [--unpause]] --from NAME (--all TEXT | --producers TEXT | --showrunners TEXT | [--production SHOWRUNNER] --units TEXT |
             --agents TEXT | [--of UNIT] --workers TEXT | --top-level TEXT)...
```

`BroadcastGroup = AllRoles | Producers | Showrunners | UnitDirectors | UnitsOfProduction(address, production) | Agents | Workers | WorkersOfUnit(address, unit, machine) | TopLevel`.
The group type stays separate from the roster's `Role` because flags overlap.
`--unpause` is valid only with `--announcement`, and it refuses `--production` and `--of`. Before the send, `restart_stopped_directors` reads staff.
It runs `agents resume <id>` for each current producer, showrunner and unit row with a `Paused`, `Exited` or `ResumePending` hold.
The order is producers, then showrunners by owner depth, then units. Each row is read again first: a parent resume can resume its tree.
The resume path forwards a Mac row to the Mac. A failed restart or staff read makes the command exit 1, and the send continues.
An ordinary broadcast omits workers whose reach is `CannotReceiveMessages`.
An announcement selects running sessions.
It attempts a verified route even if the worker status or Codex session name is unknown.
The gray line counts omitted sessions, including workers the roster proves closed.
The announcement reports workers with unknown or incomplete evidence as `not reached` if they have no verified route.
It reports unavailable producers, showrunners and unit directors as `not reached`.
The same filter applies to delivery and empty-group checks.
The roster keeps these rows for direct sends and other readers.

| Flag | Members |
|---|---|
| `--all` | every eligible row, including producers |
| `--producers` | roster rows whose session or thread matches the current session of a producer in staff |
| `--showrunners` | role `showrunner` |
| `--units` | every unit director; after `--production <showrunner name or session: address>`, unit directors whose `UnderShowrunner.address` matches that showrunner |
| `--agents` | every worker and freestanding session, Claude and Codex |
| `--workers` | every worker; after `--of <unit, director name, or session: address>`, workers whose `director` is `UnderDirector(<that director's address>)` |
| `--top-level` | `roster.is_top_level` rows |

- `is_sender` excludes the sender by identity. Scoped groups select members by the director's or showrunner's address.
- `RunsProduction`, `DirectsUnit`, `ProductionWithoutRunningShowrunner` and `NoDirector` rows join no unit worker group.
- A row several flags select gets one delivery, carrying the last selecting flag's text, so a role flag after `--all` keeps its own text.
- Each message is `<text>`, a blank line, and the closing line `Sent directly to <groups> on <machine> and <other machine>; do not pass it on.` (`on this machine` under `--here`).
- Broadcast runs `send.py --to <address> --from <sender> --here --text ...` for each selected `Messageable` row.
  It runs up to 24 sends at a time (`AT_ONCE`) without action flags.
  If a recipient disappears after the roster read, the delivery fails on that machine.
  An ordinary broadcast prints the refusal from `send.py` for each selected non-worker with `CannotReceiveMessages`.
  These refusals do not affect the sent count or the exit status.
- For an announcement to a group that includes workers, each machine reads its roster again after its first send pass.
  It sends to selected workers that start during the first pass.
  It retries a worker only when the first send failed before submission.
  If the second read proves the worker stopped or closed after a failure before submission, the gray count includes it.
  Each read prints roster problems as diagnostics and uses the rows it can read.
  A failed staff read appears in the announcement report and causes exit 1.
  A missing staff file counts as a failed read.
  The command prints the sender's staff diagnostic even when delivery succeeds.
  A message that `send.py` forwards to a worker's director counts as delivered.
  A Mac worker can miss the announcement if it starts after the Mac refresh while the first local pass is still sending.
  Recorded test recipients keep their staff identity for delivery and retry.
- An ordinary broadcast counts kept messages separately and reports why each message was kept.
  A kept message leaves the ordinary broadcast exit status unchanged.
  An announcement lists a kept message under sessions not reached.
- Without `--here`, `ssh <other machine> env -u CODEX_THREAD_ID -u CLAUDE_CODE_SESSION_ID [BROADCAST_SEND=...] BROADCAST_CLOSING_MACHINES=... broadcast.py --here --from <sender> <same groups>` runs in parallel (120 s timeout); its lines print under `<host>: `. The replay spells an all-workers group `--all-workers` (accepted by `main`, absent from `USAGE`) so it does not inherit an earlier `--of`. ssh exit 255, a timeout, or a nonzero exit with no `NOT sent` line yields `<host>: NOT sent: <why>`.
- `--of` is resolved once across both machines before any delivery: one director gives its machine and address; several give exit 2 with `<target> matches more than one unit director:` and their addresses; none gives `unknown unit <target>; known units:`. If the other machine is not reached, `--of` sends nothing: one `NOT sent` line, exit 1. `--of` without a following `--workers` is a usage error.
- `--production` resolves a showrunner's staff name or session address across both machines before delivery.
  An unknown or ambiguous target exits 2 and lists the known or matching showrunners.
  A staff read failure stops delivery on the affected machine.
  The report names each missed unit that the roster or staff record identifies.
  The other machine delivers when it can identify the production and match unit directors to their staff parent.
  An ordinary production broadcast sends nothing if the peer roster is unreachable.
  A production announcement can deliver locally if it can verify the production and its local unit directors.
  Other roster problems stop the command before delivery. The command reports the first problem and exits 1.
  Roster warnings permit delivery.
  A scope without a later `--units` exits 2 with the usage line.
  The closing line names `unit directors of <production>`.
- Remote replay carries the resolved address and production through the internal `--resolved-production` spelling.
  If the first machine cannot read staff, the other machine resolves the production before delivery.
  The internal `--all-units` spelling keeps an unscoped group independent of an earlier production scope.
- An ordinary broadcast uses `<shown name> [<address>] - <outcome>[: <detail>]`.
  The outcomes are `sent`, `sent (started during the send)`, `kept`, `held`, `skipped`, `no live session`, `NOT sent` and `not reached`.
  The address appears in brackets when it differs from the shown name.
  A producer's `held` line uses the staff name. Other lines use the roster name, which can include the job.
  An ordinary broadcast reports a skipped or replaced send as `skipped` with its reason. This outcome leaves the sent count and exit status unchanged.
  An announcement groups local sessions under Producers, Showrunners, Unit directors, Workers, and Sessions for other roles.
  The report shows one sent count for the other machine and lists each failed delivery.
  The terminal displays the headings in blue and the successful second-pass deliveries in green.
  An announcement reports each failed delivery to a running session as `not reached`.
  The `Sessions not reached - ` line lists those sessions and unreachable machines.
  The report also lists the other machine's `kept`, `held` and `skipped` results.
  The line `N sessions not sent (no error)` includes the gray count from both machines.
  The terminal displays the count in gray when it supports color.
  An empty group prints `<group> - none on this machine` on each machine.
  If the command selects `--producers`, a failed staff read also reports `producers - NOT sent`.
  An ordinary report ends with `<N> sent in <S> s` and the message footer.
  An announcement report ends with `Sent to N sessions.`.
  The command exits 1 on `NOT sent` or `not reached`. It exits 2 on a usage error and 0 on success.
  Roster problems print as `broadcast: roster: <problem>`.
  Without a production scope, delivery to the other rows continues.
- The library function `broadcast(sender, texts: Mapping[BroadcastGroup, str], *, scope=ALL_MACHINES) -> list[Delivery]` uses the same delivery procedure as the command.
  `report(deliveries) -> bool` prints the report and returns `False` on delivery failure.
  `send(session, sender, text, *options) -> str` returns an empty string for `sent` or `kept` and a reason for `skipped`, `NOT sent` or `not reached`.

The commands `/announce` (`--all`), `/producer:announce` (`--producers`), `/unit:announce` (`--units`), and `/showrunner:announce` (`--showrunners`) use both machines.

### `top_level.py`

Reads the `ThisMachine` roster and runs no ssh. It prints `<name>\tuds:<socket path>` for each `is_top_level` Claude row except the sender.
It uses the newest running record for each session ID. Sessions with the same name get separate lines.
A row without a socket prints `not reachable: <name> [<session id>] has no messaging socket` on stderr.
It records each recipient with `build_hold.py record-recipient --session-id --name`. A failure exits with code 1.
Roster problems print as `top_level: roster: <problem>`. An argument causes a usage error and exit code 2.
`/notify_top_level` sends with `send.py`. It adds ListAgents peers on the other machine unless the caller uses `--here`.
It asks showrunners to give the message to their unit directors.

### `sessions.py`

- `read_session(path) -> SessionRecord | UnreadableSessionRecord`; `procStart` is `NotRequired[str]`, filled with `""` when absent (callers read `record.get("procStart", "")`).
- `process_start(pid) -> str | None` is the one process-start reader: Linux reads `/proc/<pid>/stat` as bytes, splits after the last `)` and returns field 22 when all digits; macOS runs `ps -o lstart= -p <pid>` under `LC_ALL=C`, `TZ=UTC`, 5 s timeout. `scripts/agents/inventory.py` imports it as `_process_start`.
- `running_session(record)`: the pid exists and a nonempty `procStart` equals `process_start(pid)`, socket or not; a record with no `procStart` is running when its messaging socket exists. `messaging_socket_exists(record)`; `live_session(record) = running_session and messaging_socket_exists`.
- `_readable_records()` yields every readable record; `running_sessions()` and `live_sessions()` each filter it through their own predicate per record, newest `updatedAt` first.
- `addressed(to, records)` resolves `uds:`, `session:`, or a staff name through its current session.
  Registry names and former names do not resolve.

### `process_table.py`

`Process(pid, parent, command, arguments)` is a `NamedTuple`.
`snapshot() -> dict[int, Process]` runs `PS`.
The module reads `PROCESS_TABLE_PS` at import and uses only the standard library.

### `codex_daemon.py`

- `daemons(environment) -> list[CodexDaemon]`: each `CodexDaemon(home, socket)` comes from `agent_accounts.codex_homes(agent_accounts.observe_workers_home())`, using `<home>/app-server-control/app-server-control.sock`. `ROSTER_CODEX_SOCKET` replaces the whole list with one endpoint whose home is its socket's `parent.parent`. The caller's `CODEX_HOME` does not select a route. Missing sockets are quiet; an existing socket that fails to answer produces a problem naming its home. Each daemon row records its owner and the account for the owner's home. A snapshot keeps that owner.
  A pane row has no daemon owner.
- `loaded_sessions(socket_path) -> list[DaemonSession] | DaemonUnreadable`: an HTTP upgrade to a WebSocket on the Unix socket, JSON-RPC `initialize`, the `initialized` notification, `thread/loaded/list` (paged by `cursor` / `nextCursor`), then `thread/read {threadId, includeTurns: false}` per id. `DaemonSession(thread_id, name, cwd, status)`; name falls back to the id, status to `unknown`. One 5 s deadline covers the whole exchange (`_OperationDeadline`, `_clock = time.monotonic`). No socket file → `[]`; a repeated `nextCursor` or any failure → `DaemonUnreadable(reason)`, which the roster reports as a problem.
- `read_daemons(environment) -> list[DaemonRead]`: reads all account sockets concurrently under one shared 5 s deadline, within the peer roster's 20 s timeout. Each result carries its owner and either loaded sessions or its own failure; results stay in account-list order, so a stalled account does not hide a healthy account's rows. Standalone `loaded_sessions` calls start their own deadline; this reader passes the shared deadline through the same socket exchange.
- `queued_inputs(socket_path, thread_id, *, timeout) -> tuple[AcceptedInput, ...] | DaemonUnreadable`: the inputs in `thread/queue/list` whose turn did not start. A stopped daemon gives an empty result.
  `held_inputs` also returns the inputs of all turns, and a stopped daemon gives `DaemonUnreadable`. `scripts/message/switch_queue.py` uses both for a [program change](shutdown-and-restart.md#program-change).
- The roster checks daemon threads after it selects workers and foreground panes.
  The roster and Send compare the resolved account folders.
  Only a complete scan with no Codex client in the account gives a thread `WaitingForCodexClient` reach.
  Its `codex:<thread>` address stays valid. Send keeps the message in the queue.
  The scan cannot detect a client that the local process list omits.
  If the account has no other visible client, the scan reports absence.
  A client warning does not make the roster incomplete. Send refuses an unknown address when the roster confirms absence.
- A client that starts with `codex resume <id>` claims that thread.
  Send treats the thread as attached even if the window later shows another thread after `/new`, `/resume` or `/fork`.
  If the account has a client without a claim for the target thread, Send allows delivery and warns the sender.
  An incomplete scan or an account folder that does not resolve also permits delivery with a warning for unclaimed threads.
  The last check before submission determines the arrival state. The saved daemon attempt retains that state for a later receipt.
  The peer reports the state on a separate `CODEX_ARRIVAL` line. A missing report means the peer gave no proof.
  Send shows client warnings only for the selected daemon recipient.
  The `SENT` line confirms acceptance and explains why arrival is uncertain. The sender must not send the message again.
  Broadcast shows this warning for each affected recipient.
  For a later delivery, Send queues one arrival warning per message for the sender or designated owner.
  The director gets the warning for a detached result. Send skips messages without a sender address or owner.
  An arrival warning cannot cause another arrival warning. Other notices follow the usual delivery rules.
- Send saves the arrival warning of a kept message before the message leaves the queue.
  It saves the uncertain arrival with the receipt before the acceptance.
  After a stop or a failed save, the next try sends no second copy and saves the warning.
  Until then, a mailbox read, a pause transfer, a newer message with the same key or the removal of the recipient does not remove the row.
  A manual retirement of the message removes the row and its warning.
  After three failures or 15 minutes, the holder of the notice duty gets the warning. With no holder, the archive keeps it.
  If this save also fails, the message or the group stays, and Send tries again.
- Arrival warnings have two limits.
  1. The separate `once-receipt` query confirms acceptance but gives no arrival state.
  2. On macOS, a new command that mentions a Codex executable can cause an uncertain result without an interactive client.
- Send checks the client again after daemon initialization, before the queue write.
  The check takes at most two seconds and reserves at least half the remaining time for transport.
- The `SessionStart` and `PostToolUse` hooks give the conversation its messages without a client check or an arrival warning.
  Codex 0.179.0 does not schedule another `SessionStart` when the client returns to a thread that the daemon still has loaded.
  The next successful tool can trigger `PostToolUse` first. This event has no fixed delay.
  If the daemon reloads a thread from history, Codex schedules `SessionStart` for the next turn.
  The first eligible hook or the next scheduled delivery retry gives the conversation its saved messages.
  A retry also handles a message that Send saves after the hook or that another delivery holds during the hook.
  Send retries ordinary messages after 60 seconds, then 120 seconds, then every 240 seconds.
  Send schedules each detached result retry within 60 seconds of the previous start.
  Send retries the source within 30 seconds or `director_batch_retry_seconds`, whichever is shorter.
  A result retry does not advance the ordinary retry schedule.
  Send submits a prompt immediately to a worker with status `WORKING`. The prompt does not interrupt the turn.
  The ordinary intervals also have a limit of `session_batch_minutes` minutes.
  Send issues a late notice after 15 minutes by default.
  A group retries every 30 seconds by default.
  If Send cannot save a sender notice after acceptance, it retries only the notice.
  The receipt prevents a second delivery of the group.
  At the notice deadline or the delivery copy limit, the holder of the notice duty gets the notice.
- Codex 0.179.0 source for resume and hooks
  1. https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server/src/request_processors/thread_processor.rs#L4257-L4278
  2. https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/session/session.rs#L2389-L2426
  3. https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/hook_runtime.rs#L143-L207
  4. https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/hook_runtime.rs#L373
- Send uses `thread/queue/add` on the selected daemon. It reports `SENT` after the daemon accepts the message.

### Messages to the user

`scripts/notify/user_action.py` holds the action as a type:

- `ActionRequired(text)`, `NoActionRequired()`, `UserAction = ActionRequired | NoActionRequired`, `ActionUnstated()`, `ActionRefused(reason)`, `ActionAllowed()`.
- `parse_user_action(action, no_action) -> UserAction | ActionUnstated | ActionRefused` refuses both flags together, empty text and placeholder text (`none`, `n/a`, `nothing`, `no action`, `-`, any case).
- `refused_at(action, priority) -> ActionAllowed | ActionRefused` refuses `NoActionRequired` above priority 0.
- `notification_header(action, session)` includes a line for each session or action present. The session line comes first.
- `notification_message(action, body, session)` joins the header and body with a line break when both are present.
- `FIX` gives the recovery text. `REFUSED_BEFORE_SENDING` gives the stderr marker.

`scripts/notify/pushover.py --text-id ID --value k=v…` is the direct phone boundary.
It refuses a missing template before review, credentials, claims, or posting.
`send.py --to user` uses this boundary and requires the same template.
Legacy pushes already kept during silence still release.
Agent-written values receive live review.
Each push ends with `Sent by: <sender> · Template: <id>`.
Priority 2 repeats until acknowledgment or expiry.
The review and delivery outcomes are in `docs/as-built/message-clarity.md`.

Senders:

- `send.py --to user` requires `--text-id`; the template supplies its title and action.
  Decisions and blocked pushes require an action.
  Other recipients reject action flags.
  A channel refusal becomes `REFUSED`; other delivery errors become `FAILED`.
  Probe sessions send no phone pushes.

| Need | Phone priority |
| --- | --- |
| note | 0 |
| decision | 0 by default; 1 only when `0 < due - now <= decision_high_priority_window_seconds` |
| blocked | 2 |

`--due` requires ISO 8601 with an explicit offset and a user decision.
`config/send.conf` sets `decision_high_priority_window_seconds=1800`.
The sender reads this value at use.
An overdue decision stays at priority 0 and records a diagnostic.
`--priority 1` cannot bypass this rule.
Release recalculates the priority of a kept decision.

- `escalate.hold(key, push: RenderedPush, minutes=15)` keeps the registered template id and its values. Legacy free-text holds stay unchanged. They are not delivered or replaced. The owner must revise them with a registered template.
- `restart_support.send_message(recipient, ...)` raises `ValueError` for `user`; `restart_support.alert_user(push: RenderedPush, *, machine="")` is the shutdown path to the user; the catalog render supplies title, body and action; it takes no scope, and callers skip the call when the session record's `alerts` is `"none"`.
- `/alert_user` uses a registered template. Mac callers add `--machine natedev`. Only a reviewed blocked push with a registered template can use the exact rendered emergency fallback after delivery fails.

### Shutdown test guard (`scripts/agents/test_support.py`)

- `ShutdownSendLeaf(StrEnum)` names each real send leaf in `scripts/agents/*.py`, the last call before a process that delivers to a session, the other machine or the user: `restart_support._deliver_message`, `restart_support.retire_shutdown_messages`, `restart._retire`, `remote.run_remote`, `remote_control.launch_fixer`, `restart_support.run_notifier`. The fixer launch remains guarded because it starts a detached service; Remote Control recovery has no phone-send path.
- `ShutdownTestCase.setUp` patches every binding in `_REAL_LEAF_BINDINGS` with a stub. A reached stub records the hit and raises `AssertionError("shutdown test reached real send leaf <dotted name> for <recipient>; fake the step above it, or allow_leaf(ShutdownSendLeaf.<member>) and fake the subprocess beneath it")`, so no process starts. A cleanup fails the test for any recorded hit, so a caller that catches the error still fails. `restart._retire(dry_run=True)` passes through.
- `allow_leaf(leaf: ShutdownSendLeaf)` restores the real function for the rest of the test (class-wide when called in `setUp` after `super().setUp()`); anything but a `ShutdownSendLeaf` raises `TypeError`, and `ShutdownSendLeaf("<unknown>")` raises `ValueError`. A test that patches a leaf itself needs no `allow_leaf`.
- `registry_confirmation(ids: frozenset[str]) -> restart.RegistryConfirmation` is a test helper beside the guard: the answer for a stand-in `restart.wait_for_confirmation`, one `SessionRecord` per id in sorted order.

### Instructions: which tool each session uses

- **Claude sessions** (see `commands/message.md`). Use ListAgents to list local Claude sessions.
  Use `roster.py` for Codex workers, unit-director and showrunner relationships, and sessions on the other machine.
  Use `send.py --to <address>` for one session and `broadcast.py` for groups.
  The sender hook refuses native `SendMessage` to another session, including urgent messages.
  Use `send.py --urgent` for urgent messages.
- **Codex sessions** read `~/.codex/AGENTS.md`, workers included. Codex has no scriptable list, so its text points to `roster.py`, `send.py` and `broadcast.py` for every kind. `codex/AGENTS-messaging.md` is the source: listing, sending, groups, messaging the user, "Outcomes and recovery", partly missing results, the message rules, the sandbox rerun, the images and links rules, and the user-specified behavior rule.
- Both texts carry the same outcome and recovery words.
- `scripts/message/install_codex_agents.py [--machine HOST] [--agents-file PATH | --codex-home PATH]` installs that text in `AGENTS.md`.
  The default file is `~/.codex/AGENTS.md`. Use `--codex-home` to select the file in a private account.
  The installer writes between `<!-- claude-messaging: begin -->` and `<!-- claude-messaging: end -->`.
  - No markers: appends the block, creating the file and parent if needed.
  - Exactly one begin and one end, begin first: replaces only the block.
  - Any other marker state: exits 1 with the file unchanged.
  - Every byte outside the block is kept; unchanged content prints `Unchanged messaging block in <path>` and writes nothing.
  - The write is atomic: an exclusively created `.<name>.<hex>.tmp` sibling takes the old file's permission bits and moves in with `os.replace`, removed on any failure.
  - `--machine HOST` runs the installer's own source there over ssh (20 s) with the text on stdin (hidden `--from-stdin`), so the host needs only its `~/.claude/scripts/lib/py` interpreter shim, not its own installer or text; it relays the host's output and exits 0 or 1.

### Key files

- `scripts/message/roster.py` — the roster, both machines, `RosterSnapshot`, refusal text, unit labels
- `scripts/message/sessions.py` — session registry readers, process-start reader
- `scripts/message/process_table.py` — the shared process table
- `scripts/message/codex_daemon.py` — daemon reader and `queue`
- `scripts/message/send.py` — one recipient, any address, either machine, the user; tagged outbox text and route log fields
- `scripts/message/postmaster.py` — outbox client, named attempt/reply/recipient states, cleanup and status
- `mods/postmaster/hooks/{protocol,outbox,replies,register}.ts` — JSON validators, polling, reply routes and shared hook startup; `courier.ts`, `courier_register.ts` — the Courier module, not loaded; `mods/postmaster/.claude-plugin/plugin.json`, `hooks/hooks.json`, `tsconfig.json` — manifest, module list, strict type check
- `scripts/production/broadcast.py` — groups on both machines
- `scripts/message/top_level.py` — top-level Claude sessions here
- `scripts/notify/user_action.py`, `scripts/notify/pushover.py` — the message-to-user gate; `scripts/notify/review.py` — the clarity review
- `scripts/message/escalate.py`, `scripts/agents/restart_support.py`, `scripts/agents/restart.py` — held and shutdown messages
- `scripts/agents/test_support.py` — shutdown send guard
- `codex/AGENTS-messaging.md`, `scripts/message/install_codex_agents.py`, `commands/message.md`, `commands/announce.md`, `commands/producer/announce.md`, `commands/unit/announce.md`, `commands/showrunner/announce.md`, `commands/notify_top_level.md`, `commands/alert_user.md` — instructions
- Tests: `scripts/message/test_{roster,send,postmaster,codex_daemon,process_table,sessions,top_level,install_codex_agents}.py`, `scripts/notify/test_pushover.py`, `scripts/production/test_broadcast.py`, `scripts/agents/test_*.py` (`test_send_guard.py` proves the guard); `mods/postmaster/tests/*.test.ts` exercise fake call sets and kit-loaded hooks

## Invariants

- Roles and links come from records, never names. Nesting, `--kind` context rows, broadcast membership, sender exclusion and `--of` match on `session:<id>` / thread identity, never on names.

- Everything an agent reads in the roster text is plain words: no pids or ports. `--json` is the flat public form with no session field; `--snapshot` is the lossless form between machines only.

- A source that cannot be read becomes one problem line naming it; the rest still prints. Every consumer prints `Roster.problems` and continues.

- Every address is unique on both machines: `session:<id>`, `worker:<parent>/<worker>`, `codex:<thread id>`.
  A `CannotReceiveMessages` row has an empty address and takes no messages.
  Broadcast skips worker rows with this reach.

- Pane state determines whether a worker can receive a message.

- `--action` / `--no-action` go only with `--to user`; every other recipient carries `NoUserRecipient`; `broadcast.py` passes no action flags; `remote()` forwards them only for `user`.

- No message reaches the user without `--action` or `--no-action`. `REFUSED:` (exit 2) means fix the flags and resend, never another phone path.

- Under `LocalThenPeer` a local match is sent here and the other machine is not asked. Every ssh send and every per-row broadcast send passes `--here`. `--here` keeps `roster.py`, `send.py` and `broadcast.py` to this machine.

- `--all-workers` appears in no command file or Codex text.

- `process_table` uses only the standard library, so `broadcast.py` can import `roster.py` without a cycle.

- `running_sessions()` and `live_sessions()` select per record through their own predicate; a change to `running_session` keeps that. `sessions.process_start` is the one process-start reader. A record with a `procStart` is running only while it matches its process, socket or not, so a phantom is never a roster row, a broadcast line, an unreachable line or a cause of name ambiguity. A headless run (`sessions.headless`) is never running either, so a relay is never a roster row and no name lookup finds it.

- The mod writes its claim before checking the outbox entry. The client withdraws the entry before checking the claim. An unconfirmed claimed send gets no relay or queued copy.

- Postmaster is folder-loaded, with no marketplace installation or settings change. Its file access stays under `STATE/postmaster/`, and it starts no process and makes no network call.

- Tests never write the real outbox: scratch HOME/state, fake clocks and mod/file/send calls only.

- Every `TestCase` in `scripts/agents/` derives from `ShutdownTestCase` and calls `super().setUp()` first. A new send leaf, or a new module that imports `run_remote` by name, gets an entry in `_REAL_LEAF_BINDINGS` and a stub in `setUp`.

- Live checks never message a real session: they use a scratch background Claude session, a private pane worker and a scratch daemon thread, all removed afterwards. The postmaster check uses throwaway recipients and leaves only the service session running for the trial. Listing real sessions is allowed.

- `commands/message.md` and `codex/AGENTS-messaging.md` describe roster discovery, delivery results and recovery.
  Only Claude recipients use postmaster.

## Calibration / gotchas

**Roster records**

- A Claude worker ledger id is the background id that `scripts/direct/claude_worker.py` reads from the start banner.
  The id is a prefix of the `sessionId`.

- Session records are one file per pid, indexed by `(sessionId, pid)`; the newest `updatedAt` wins. A pid-to-name map therefore cannot hold a stale name.

- Blind reviewers (`codex exec` via `agent_exec.sh`) carry no `--name` or `--session-dir`; only the review status and pid files find them.

- Review artifact names and progress records retain the review lens.

- No running registered showrunner is a correct, common state.

- A worker under a heartbeat-only run is `NoDirector`, so refusal wording handles a missing unit director.

**Sending**
- Under `--machine HOST`, `remote()` keeps the outcome word from the other machine's last stdout line, so a `REFUSED:` there stays `REFUSED` (exit 2). Only stderr-only exit-2 errors (cannot take messages, ambiguous name, no roster session has address, usage) return as `FAILED: ssh <host>: <reason>` (exit 3).
- `uds:` is always this machine's socket, even with `--machine`.
- A worker keeps its staff identity between turns. Current pane evidence determines whether it can receive a message.
- Staff worker delivery resolves the observed pane and its holder.
- A closed, stopped or unknown pane keeps the detached result in the worker queue. The timer stops at the retry deadline.
- A director notice leaves the worker copy in the queue. A resume checks the staff ID, run ID and pass ID before delivery.
- When the pass ends or changes, cleanup requires director acceptance. A failed handoff or unknown ownership keeps the result.
- After a resume, the timer retries the retained result for one more period. Cancellation before submission does not confirm delivery.
- Before a retry, the sender checks the director transcript for the earlier handoff. A matching receipt confirms delivery.
- The director queue owns the retry while it holds the result. Director acceptance cancels a pending duty notice.
- A new Codex handoff uses the director staff queue. The sender also checks older thread queues for the same source and director.
- At the deadline, the log records an accepted director handoff as `kept`. Only worker delivery confirms the result for the worker.
- `pushover.py` exit 2 also means usage or missing keys; only the `refused before sending:` stderr marker marks a refusal. A caller with no keys and no action flag gets the action refusal, not `keys missing`.
- Every roster problem on stderr carries `could not read: `, so a machine not reached reads `could not read: <host>: not reached: <why>` (exit 1). In a sandbox this usually means rerun outside it, or use `--here`.
- The ssh commands run `$HOME/.claude/scripts/...` on the other machine, its main checkout: a branch's changes reach it only once merged and pulled there. A `BROADCAST_SEND` set here is set there to the same path, and a path missing there fails the send there.

**Postmaster**
- Strict checks from the repo root: `command claude plugin validate --strict mods/postmaster`, `command claude plugin test mods/postmaster`, and `nix shell nixpkgs#typescript --command tsc --noEmit -p mods/postmaster` (natedev has no `tsc`, `node` or `bun` on `PATH`). Repeat validation and the kit after a Claude Code update. The bare `claude` name is a shell alias, so commands and launches spell `command claude`.
- The validator accepts only direct `$.noun.method(...)` call sites and literal `$.env.get` names, and refuses `import()` and a re-exported `register`; the mod imports only its own files with import declarations. A new engine call goes into `callsFor($)` in `register.ts`, never into `outbox.ts` or `replies.ts`. The calls of the Courier module go into `callsFor($)` in `courier.ts`.
- Engine-generated `mods/postmaster/.claude-plugin/types/` stays ignored; it supplies `Register`, the hook and call types and the worker globals, so the mod uses ES2023 without `DOM`. The engine writes it only when a live session loads the folder; in a fresh checkout `tsc` reports `TS2307` for `claude-code` until then.
- `--plugin-dir` reloads the folder when its files change. A pull on main replaces the worker 19–23 s after `register.ts` changes. The shutdown pane record retains each plugin directory as an absolute path. Account moves and pane restores pass those directories to Claude again. Old records without those directories need a manual launch with the plugin flag. A stopped postmaster needs a manual start.
- The cloud gate provides Node.js without the Claude mod runner. The Python gate runs the receipt fixture from `outbox.test.ts` with Node.js. The fixture calls the real mod and writes its receipt to a temporary file. Python checks the receipt with `is_outbox_result` and `receipt_matches_recipient`. The Python fakes use the same receipt as their template.
- After about 32 quick sends to one session the engine answers `isDelivered: false` (then about one per 2 s); the mod does not pace, so these surface as `failed` and the client relays them.
- The postmaster identifies a reply by the sender's socket. The relay socket from `send.py --to postmaster` has no reply route.
  The postmaster takes an ordinary turn for that message.
- `quota_alert.py` reads `quota_relay_timeout_seconds` from `config/accounts.conf` for session sends. The default is 40 seconds, with 10 seconds reserved before `send_budget.seconds()` adds the delivery allowances. Phone sends use `review.user_send_seconds()` and `send_budget.user_seconds()`.
- Unmeasured: whether a `$` taken in `session.receive` keeps the outbox poll timer alive after a receive-first start. The live check could not reach receive-first; a hook reload starts the new worker through `session.start`.
- The test kit skips a throwing `fs.list` hook, so a test that makes the listing throw sees the kit's own implementation failure instead.
- `/home/natepiano/postmaster` is outside the repo and trusted per account. A new account or a removed/recreated directory can meet the folder-trust dialog.
- A refused send whose route withdrawal write also fails leaves `open` on disk. If the worker is replaced before a retry succeeds, it restores that route and a message from that recipient within 30 minutes can forward to the sender. This is accepted for the trial: it requires a failed write and replacement before the next 0.5 s poll retry, and `REPLY_WINDOW_MS` bounds it.
- `forwarded` lists only confirmed destination ids. An empty list can mean an unroutable sender, a refused forward or a throwing forward. These forwards are neither retried nor written to `errors/`; read the logged body, identify the intended sender and resend by hand.
- Routes accumulate by recipient socket. A later script message does not remove an earlier sender's route; replies cannot be assigned to a single message while several routes are live.

**Codex daemon**
- An ephemeral daemon thread refuses `thread/queue/add` (-32600) and cannot be archived; live checks start threads with `ephemeral: false`.
- `thread/read` does not show a queued message; `thread/turns/list` does once the turn starts.
- `thread/list` includes saved threads, including those of finished workers, with status `notLoaded`.
  `thread/loaded/list` shows the threads that the daemon hosts. A thread can stay loaded after its client exits.
  The roster checks Herdr separately for Codex panes.

**Session liveness**
- Read `/proc/<pid>/stat` as bytes: the kernel's 15-byte `comm` limit can cut a process name inside a UTF-8 character.
- When `process_start` returns `None` (malformed stat, `ps` failure), a record with a `procStart` is not running until its start reads again, socket or not.
- The macOS `ps -o lstart=` path is covered in tests only with a faked `ps`.

**Imports**
- Repository modules share one package identity.
  The [package bootstrap](merge-gate-and-test-speed.md#python-package-imports) selects the entry checkout.
- Buildlog imports `scripts.buildlog.record`. Shutdown uses `shutdown_record.py`. These modules have distinct names. Shutdown has no alias for an old module name. `roster.py` imports shutdown's `remote` by package.

**Tests**
- `PROCESS_TABLE_PS` is read at import: a test that sets it reloads `process_table` or patches `process_table.PS`.
- `scripts/agents/test_inventory.py` fakes `sessions.live_session`, so `live_sessions()` must call that predicate per record. The build hold and shutdown suites read `live_sessions()`.
- Tests that fake both session readers hide the socket cases; socket fixtures build real session records, and socketless fixtures carry a real start.
- `RUN_REMOTE` stubs and restores four bindings: `remote.run_remote`, `restart_support.run_remote`, `restart.run_remote`, `shutdown.run_remote`.
- `_REAL_LEAF_BINDINGS` holds the real functions captured at import, so `allow_leaf` restores them even inside a case nested in another guarded case.
- An uncaught leaf hit is reported twice (the stub's error, then the cleanup's failure); assert the outcome, not a failure count.
- A guard proof case defines its `ShutdownTestCase` subclass inside the test method and runs it into a `unittest.TestResult()`; a module-level subclass would be discovered and run on its own. `ShutdownTestCase` has no `test_*` methods, so importing `test_support.py` adds no tests.
- `restart_support.alert_user` takes no scope and always reaches `DELIVER_MESSAGE`; a caller skips the call when the session record's `alerts` is `"none"`.
- The child processes of `test_shutdown_cli*.py` run outside the guard. Neither process reaches a leaf.
- `test_restart_support.py`'s fake sender reads stdin only where `send.py` reads it (a message send, not `retire` or `pending`), so a test fails when the real sender would block on an open stdin.

**Instructions**
- `commands/message.md` "Finding sessions" and `codex/AGENTS-messaging.md` carry the same words and nothing checks that they agree: after editing either, edit the other, then run `install_codex_agents.py` here and with `--machine mac`.
- `.gitignore` is `*` plus allow entries, with none for `codex/`, so a new file under `codex/` needs `git add -f`. `!mods/` and `!mods/**` allow the mod folders, and `mods/**/.claude-plugin/types/` keeps the engine-generated types out.

**Ruled out**

- A session's role from its name (a Claude worker's slot role is the one value read from a name); a transport-specific route state in `broadcast.py`; name matching for membership or sender exclusion; a `--json` field for `RosterEntry.session`.

- `live_sessions()` as `running_sessions()` filtered by the socket check; making `procStart` required.

- Writing AGENTS.md in place.

- In the postmaster: a rename deciding who delivers (`$.fs` has none; a claim file decides); reaching `node:fs` through a dynamic import (the validator refuses it); `$.clock.every` for the poll (not measured live, `setInterval` was); pacing sends in the mod; a sweep or a session-registry lookup in the mod; a durable withdrawal-recovery step in the mod; any file rewritten whole as it grows.

- In the client: removing `delivered/` files at 10 minutes, because a new worker still restores those routes. A relay or queued copy on `claimed-no-result` can duplicate delivery. `quota_alert.py`'s timeout belongs in `send.py`.

## Why

- **One lister, the existing senders.** `roster.py` lists and never sends; `send.py` reaches one session and `broadcast.py` a group, both from the roster. One way to list, one way to send to one, one way to send to a group, and no second sender to keep in step.

- **Session discovery.** ListAgents lists local Claude sessions. `roster.py` lists Claude and Codex sessions on both machines.
  It includes each worker's unit director and showrunner. Claude and Codex sessions both send with `send.py`.

- **The user's Codex windows.** The roster lists freestanding Codex sessions from Herdr panes and account daemons.
  For a pane with a proved thread, `send.py` sends a prompt to the pane with the thread ID as the target.
  If a daemon also lists that thread, the roster omits the duplicate daemon route.
  For a daemon thread without a pane or worker route, `send.py` uses the control socket of the owning daemon.
  `--agents` counts loaded sessions.
  `send.py` keeps messages for a known unloaded thread until it loads.
  If the account has no client, Send keeps the messages until a client returns.

- **Both machines by default.** Units run on both machines, so `roster.py` and `broadcast.py` cover both; `--here` limits them. A machine that does not answer is one line, and the rest still prints.

- **Local first, and absence must be proven.** The other machine is asked only after this machine is shown to have no match. A local roster with problems cannot show that for a bare name, so the send stops and asks for an address or `--machine`; an address still goes on to the other machine. For the same reason `--of` is resolved once across both machines and refuses when the other machine is not reached: a partial roster cannot prove a director name unique, and a name or address replayed to the other machine can mean nothing or a different director there.

- **`--snapshot` is separate from `--json`.** The flat `--json` keys stay stable for scripts; the snapshot keeps every variant, including a socketless director's identity, so its workers stay linked across the ssh hop.

- **`CODEX_THREAD_ID` wins in `sender_identity`.** A Codex shell inherits its launching Claude session's `CLAUDE_CODE_SESSION_ID`.

- **The message-to-user gate is a required field, not a model's reading.** An emergency alert once reached the user's phone saying neither what to do nor that nothing was needed. A field cannot be skipped by accident, costs no time, never fails open the way a timed-out model call would, and tests check it without a network. Only the sender knows the action, so the sender writes it. The gate lives in `pushover.py` because every path to the user ends there; emergency is for an action needed now.

- **Shutdown tests can never reach the user's phone.** Two fixture alerts once reached it from a test whose fake had gone stale. The guard fails at the last call before a real process, so a stale fake fails loudly instead of sending.

- **The installer writes atomically.** `Path.write_bytes` truncates first, so a failed in-place write would erase the user's rules outside the block and leave markers every later install refuses.

The owning machine reads account attribution and includes it in the snapshot.
Claude rows use their process configuration.
Codex workers use current backend evidence.
Daemon rows use the socket home.
Reviewers and herdr panes require a readable process environment.
Missing attribution from an older peer is distinct from an unreadable account.
Account notes retain that peer's rows until attribution returns.

`peer_snapshot(environment)` returns a `Roster` or `PeerNotReached(host, reason)`; `peer_roster` retains its existing `Roster` interface. Snapshots accept the optional tagged `account` field: a missing field becomes `AccountAttributionUnavailable("peer sent no account")`, while a read failure is `AccountUnread`. Worker attribution uses current backend evidence.

## Herdr placement

Session labels come from `unit_lookup.every_labeled_session()`. Native runtime ids select current staff rows. Incomplete identity evidence causes refusal. Interactive herdr Codex panes remain visible.

Automatic silence ends only after a user prompt passes source classification.
Generated prose carries a script envelope and writes no source record.
The classifier checks the envelope before it reads source records.
Only slash commands use source records.
Slash-command classification is a heuristic.
A user can type the same slash command in the same pane while a script command waits.
The two submissions can then exchange classifications.
The same classification controls the WaitingForUser end and conversation-pause answers.
A classification error can leave WaitingForUser open or bypass a conversation-pause answer.
Peer prompts, script prompts, harness notices, and unknown prompts preserve silence.
The return notice names the activity session.
`~/.local/state/notify/auto-silence-events.jsonl` records each transition and ignored activity under the silence lock.
An append failure preserves silence and held pushes.
Raw agent calls to herdr `send-text` remain outside this source-marking boundary.

Every new phone push requires a registered template before review or delivery.
Message the user with `~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py --to user --text-id ID --value KEY=VALUE`. Use `decision.choices` for choices, `alert.blocked` for emergencies, and `nate.adhoc` for notes without an action. Each template supplies its need and action. Emergency pushes also need `--clears-when "<check>"`. A decision uses normal priority unless its explicit-offset `--due` falls inside the configured window. Use a specific registered template when one fits. Run `review.py show ID` for its values. For `decision.choices`, pass `choices` as a JSON list of objects with `label` and `effect`. Also supply `sender`, `title`, `session`, `machine`, `situation`, `recommended_choice`, and `recommendation_reason`.

For `decision.choices`, file the question with `/unit:question` or `/showrunner:question`, then pass its record path with `--question`.
Filing a question alone never sends a push.

Postmaster replies use a fixed `staff:<id>` or an explicit `session:<id>`.
A fixed staff ID selects the row's `current_session`.
The sender label remains message text and does not select a reply destination.
The relay miss hook uses the relay process identity and its recorded sender.
A registry name does not prove a relay identity.

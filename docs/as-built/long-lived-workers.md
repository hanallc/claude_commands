# Long-lived workers and fresh document jobs

## Native workers and detached commands

Live consumers read staff membership and backend evidence.
`StaffSnapshot.backends` derives backend evidence from each current native session.
`session_staff.worker_backend` returns recorded evidence or a reason for unavailable evidence.
Worker displays and cleanup read `worker_panes.observe_parents`.
They show stopped, closed, unknown and incomplete states.
`inventory.worker_resumes` keeps Claude child commands in `ClaudeChildResume`.
`refusal_watch.py` owns `QUOTA_REFUSAL`.

The assignment launcher uses native worker panes.
Detached commands use `detached_runs.py` and the `detached_runs/` record folder.
Completed run folders keep their roster files.
`progress_history.py` and `usage/agents_log.py` keep their historical reads.

## What it is

Unit workers keep their staff rows and names across assignments.
Staff records identify each worker independently of its current session, run or account.
`worker_panes.last_pass` compares the last pass of a worker with the run and the phase of the assignment.
An assignment with the same run and the same phase resumes the native conversation, for each role.
A worker with the role `astra-reviewer` keeps its conversation for each assignment while its holder keeps the worker.
An assignment with another run or another phase is new work. It starts an empty native conversation.
New work uses the family switch path without an extract, so it sends no `/compact` and no text of the old conversation.
The old conversation file stays on disk. The old pane closes and a new pane opens in the director's tab.
A retry of the same pass, a restore, an account move, an answer and a run result keep the conversation.
The exception is an open change of program. A restore or an account move that finishes it can start a new session (`shutdown-and-restart.md`).
A worker with no earlier pass keeps its conversation.
A start can stop before the first prompt and leave a closed Claude worker whose session has no transcript.
The next assignment starts a new session for that worker, because Claude cannot resume such a session.
If that assignment has the same run and phase after a change of model family, its prompt names the extract that the stopped start saved.
If that assignment is new work, or no extract was saved, its prompt names no extract.
The switch record keeps `replaced_session`, the session of the last pass, from a session change until the next pass begins.
If new work replaced that session and stopped before its pass began, a repair starts a new session, and its prompt names an extract of `replaced_session`.
If the transcript of `replaced_session` is missing, the launcher refuses the repair with one line.
If a Claude home is unreadable, that assignment stops and starts no session.
A stopped pass of an earlier session does not hold a worker that has a new session.
If the last pass or its phase is unreadable, the launcher refuses with one line and starts no session.
A busy or unknown worker keeps its conversation, because `can_close` and the worker lock apply before the new start.
Without `--to`, `select_worker` reads the workers of the assigned role with no hold.
It first takes an idle worker whose last pass has this run and this phase.
Then it takes an idle worker whose last phase is not open in this run, then the others. Each group is in role-number order.
Thus a worker that can still get a repair keeps its conversation if another worker is free.
If a new start fails before publication, the staff row keeps the old session. The next assignment starts again.
Codex code review uses read-only review workers.
Codex workers compact before an assignment that continues their conversation if their recorded token count exceeds `unit_compact_above_tokens`.
The launcher returns when a child accepts that dispatch through `scripts.lib.detached.start_detached`.
The child uses a separate session, so a signal to the caller's process group does not stop it.
`worker_compact_seconds` sets the deadline for `/compact --wait --timeout` and the following turn-end wait.
The launcher checks the token count before it waits for the worker.
If the first check requires no compaction, the launcher checks again when the worker can accept input.
A missing transcript requires no compaction until a check finds a count above the limit.
The first count above the limit sets the transcript position for the completion check.
The launcher passes the transcript position to the detached helper.
A later token count cannot cancel required compaction.
Both direct dispatch and the helper refuse delivery if the required transcript disappears, becomes unreadable or becomes shorter.
Only a new record of completed compaction in the transcript proves completion.
For a nested `contextCompaction` item, only `item_completed` proves completion.
An `item_started` event cannot reset the token count or permit prompt delivery.
If the deadline expires, the worker checks for this record before it reports a timeout.
A complete compaction record lets the worker send the assignment.
The child then sends the prompt and confirms its transcript receipt within `worker_settle_seconds`.
It writes its output to `compact-<dispatch id>.log` in the run folder.
If compaction fails, the helper returns `REFUSED` (2) and reports the cause on one line.
It sends no prompt and clears only matching `/compact` composer text.
An incomplete worker launch returns `UNCERTAIN` (8) before compaction starts.
A failed send of a detached result leaves the pass active.
Unit pause, move, and end use staff membership.
Usage reports compare checkpointed phases through the usage store.

## Pane submission and completion

`assign.sh` returns after successful prompt delivery or an accepted detached compaction. Both return exit 0.
`assign.sh` and `assign.py` accept `--reply-file <absolute path>` for the reply output.
Text, relative paths, and empty values exit 2 before dispatch.
The old `--summary` option exits 2 and names `--reply-file`.
Both reply writes and dispatch reply paths use the checked `Arguments.reply_file` value.
Worker lists and automatic selection check all saved passes for each worker.
An older pass can hold the worker while it waits for `DONE`.
Automatic selection skips a held worker even if its pane is idle.
It also skips a paused or exited worker. [Tasks for a paused or exited worker](#tasks-for-a-paused-or-exited-worker) describes this.
If all reusable panes are held, the selector can choose a free worker name.
The launcher checks the selected worker under its lock before it records a new pass or starts compaction.
Detached run records identify the owner by staff ID.
Legacy records without a staff ID identify the owner by worker name.
If a live supervisor names a missing or unreadable record, the check holds the workers that share its run folder.
Explicit assignments check the current pass.
The early return prints `compaction runs detached; the prompt follows` with the worker name.
The pass stays active while the child completes delivery.
An assignment with no compaction due keeps its attached delivery path.
Codex dispatch also requires the prompt in its transcript before it reports submission.
Codex dispatch waits up to `worker_settle_seconds` for the receipt.
An unproved Codex prompt returns uncertain when this bound passes or the process exits.
A recorded prompt remains submitted after a process exit.
Claude can record the prompt later.
A failed delivery command returns an error.
The launcher copies captured worker output to stderr on a nonzero exit.
Assignment recovery prints the reason if pending pane cleanup prevents submission.
The transcript prevents replay.
A matching final transcript reply proves completion.
A matching dispatch prompt also permits completion from the hook's own DONE reply before the final transcript record appears.
The native hook sends its payload to a separate handler through stdin and returns.
The child reads stdin before it applies the completion rule.
The payload stays outside the child argument list.
The handler runs once outside the terminal session.
The pass retains its id, launcher arguments, reply path, and completion actions.
The director ends its turn after the assigned synchronous review.
The turn hook sends the director the worker, phase, outcome, and pass id.
The notice includes the reply path when the reply has text.
The director reads that reply when the message resumes it.

`scripts/herdr/turn_end.py` serves both families.
Codex uses the global `Stop` handler installed through `scripts/hooks/codex_hooks.py`.
Codex worker launch lines contain no `-c notify` argument.
Claude receives an asynchronous `Stop` command through launch-line `--settings` JSON.
The launcher changes no account settings file.
The hook finds the worker through its native conversation id.
It follows a per-worker link to the dispatch's existing state file.
The link lives in `dispatches/<staff id>` beside the staff record.
This lookup includes dispatches outside the run root.
Older workers without a link use the held-run lookup.
A session without a worker pass changes nothing.
A later event retries unfinished completion steps for a completed pass.
The hook reads the worker's run inside the worker lock.
A new assign finishes the unfinished completion before it replaces the link.
That notice names its own pass and says it is a late result. The pane stays for the new assign.
The late step does not retire the worker, and it keeps a hold that the new assign also owns.
If notice delivery fails, the assign returns uncertain and reports the pending notice.
A replacement for a failed pass starts after the hook delivers the pending notice.
The recorder gives the replacement a new pass id even when the assignment inputs match.

Each assign call takes a new pass id before submission, so a repeat of a completed dispatch submits its prompt again.
A dispatch match uses the slot, phase, role, prompt path, launcher arguments, and saved prompt content digest.
The pass records the digest before submission.
Changed content at the same prompt path starts a new pass after completion.
With an active pass, changed content returns busy and names that pass without printing `submitted`.
This refusal applies when the launcher arguments change.
The recorder repeats the content check under its lock before it changes the pass.
The intentional second review stage keeps its existing pass across its separate prompt path.
Only `worker.py restore` retries a recorded assign pass.
When the pane has no receipt of the prompt, restore reruns the saved `assign.sh` command with `--retry-pass <pass id>`.
The retry submits the saved prompt once, and refuses when the recorded assignment or prompt changed.
The saved completion includes the reason and pane for a close anomaly.
A completed rerun sets its status file to `done` before it checks the notice.
A replay of a settled hook event sends no second message.
This includes a legacy status replay that arrives after a different status.
Each completion notice ends its first line with `; pass <dispatch instance id>`.
An explicit rerun can retry a pending notice with its original delivery key.
An explicit rerun leaves settled notices alone.
Each notice uses the worker's native identity and name, including a notice from the director's rerun.
The sender identity remains the same after a session change and retirement.
Each status transition gets a sequence ID and a delivery key.
A repeated native turn ID uses its existing event.
Without a native turn ID, an unchanged status uses the current event.
A transition back to an earlier status gets a new event.
The pass keeps notices separately from the saved reply.
Recovery can replace the saved reply after the notice settles.
An empty turn reply writes no reply file and adds no `; reply <path>` text.

A new Codex worker has no resume argument.
Its pane session report supplies the first native identity.
`herdr.foreground_pane_owner` proves the owner for pane actions, retained launches, and status reports.
`_pane_sessions` reads identities from that proof.
Resume uses pane metadata to find candidates when the process scan is incomplete.
It requires the proved conversation before it reports an existing Codex session.
The roster uses the proved Codex PID for the conversation, account, and folder.
Unit reports join the proved owner to staff.
Inherited marks and retained launches can identify which unit has an unknown pane.
The report records an anomaly when no eligible unit can receive an unknown pane.
The report also records failures to list panes.
A unit without owner proof remains unknown when either anomaly leaves its pane uncertain.
A registry entry supplies activity only for a proved pane owner or a confirmed non-pane process.
An inherited identity on a proved shell can associate a stopped unit with its pane.
Session commands require a matching foreground owner before they read or route to a pane.
The unit pane selector returns exit 3 without an address when the owner is unknown.
The Claude SessionStart hook checks the nearest Claude ancestor against the foreground PID before either write.
A worker roster needs a proved open pane before it uses a Claude registry entry for status and routing.
A proved Codex PID can supply its account while its conversation address stays unknown.
A Codex process with no thread proof blocks the stop proof of a conversation.
The exception is a pane whose launch record names another staff row, because that pane runs the other row's thread.
`process_placement` distinguishes a verified pane, a confirmed non-pane process, and unknown placement.
The staff thread reader uses resume arguments only for a confirmed non-pane process.
`pane_activity` checks whether the pane runs a program or sits at its shell.
Program names from occupancy and startup checks are diagnostics.
The list shows `unknown` for an unproved owner, including a live Node descendant with unreadable arguments.
A shell with an inherited thread id has no foreground agent.
The Linux placement scan and the owner check share each process state in the report, including failed reads.
An input check reads fresh process state.
During an input check, the ancestry read supplies each descendant's exit state.
The terminal check uses that state to skip zombie processes.
Codex launch capture refreshes the process state and uses one foreground proof.
Launch diagnostics omit argument tokens.
The function requires one foreground Codex process with known arguments.
All other foreground processes must descend from that Codex process.
A Claude child cannot claim the Codex pane.
If a foreground Codex process has no arguments, the pane owner stays unproved.
If the identity remains unknown, the pane notice lists the foreground program names.
After its first turn, the launcher clears the cached pane list before it checks the published worker.
This refresh includes the pane session report and the process evidence within an observation snapshot.
An incomplete final scan names the state, the scan reason, and membership in the parent's tabs.
Every worker operation takes the name lock before the fixed-id lock.
The launcher holds both locks from publication through dispatch recording and submission.
The recorder validates the selected slot, phase, and predecessor before it records a retry, stage continuation, or new assignment.
The first `ready` hook waits for these locks before it checks the dispatch.
An ignored turn can close the pane when no dispatch holds the worker.
A matching DONE for an ended pass follows the late DONE rule if the hook has no completion for that reply.
The hook saves the late reply in a file named for the pass.
It sends one notice with the earlier pass state and reply path.
The hook records delivery before it tries to close the pane.
A later matching DONE updates the saved reply even after a completion action fails.
The hook preserves the action error and notice record.

A native Stop asks the hook to read the current worker transcript.
The hook needs a matching DONE in the transcript to complete the pass.
The hook verifies the worker, pass, and stage under the worker lock.
For Codex UUIDv7 threads, the reader selects the newest rollout across the active and archive folders.
The reader and staff lookup check all existing date folders from the day before creation in UTC onward.
The extra day covers local dates. Both searches include files at the top level.
The reader scans Claude and Codex transcripts backward for the assignment prompt.
The reader keeps the earliest exact prompt after the previous dispatch.
A quote or a repeated prompt after DONE cannot hide the reply.
For a two-stage review, the first prompt starts the search for results from both stages.
It processes the retained replies and results in order without another read.
It reads forward from the start if it cannot find the prompt or the stream cannot seek.
Each cursor saves the stream, the byte offset after the record, and the SHA-256 digest of the line.
Both values include the final newline, even before the writer adds it to a valid JSON record.
Recovery retains the verified reply and received and pending runs from old files.
A cursor with a prefix digest cannot match a byte offset.
A matching DONE in the transcript replaces that old reply and its list of pending runs.
Recovery keeps the greatest verified position for that pass stage.
An earlier record or a different stream cannot replace the saved occurrence.
A later occurrence can replace it with the same text, the same timestamp, or no timestamp.
The exact prompt and pass marker checks use separate receipt states and consume the same transcript stream.
Both checks identify a detached run delivery by its first line before they check for a dispatch prompt.
The parser discards each decoded record after both states read it.
A later reply updates an unfinished completion without repeating its actions or notice.

A Stop with unresolved transcript evidence saves pending verification under the worker lock.
The pending record identifies the pass and stage.
The next turn event or a detached-run reap can retry the transcript read.
Reap also checks pending verification for workers that have no detached runs.
The sender can deliver a result while verification remains pending.
Verification continues until completion or a pass or stage change.
The `worker.py list` command shows `worker DONE` while the pass waits for the worker's DONE line.
Recovery requires an occurrence cursor before it accepts a saved DONE.
A worker puts its question in its reply and ends the turn.
The turn hook sends that reply to the director.
A `no DONE` notice can reach the director while verification remains pending.
The latest transcript turn after the prompt supplies the notice text and position.
An unavailable transcript or a missing prompt defers the notice.
The hook records the latest notice position that it accepts and the latest position that it delivers.
The same stream must retain the accepted record at its byte offset.
A stream change requires a different session or transcript path and a verified prompt.
The hook carries matching notice positions into the new stream.
The hook starts a new notice order when the new stream has no matching notice positions.
The callback checks the current session, path, and notice position under the worker lock before delivery.
The notice leaves the pass active and runs no completion actions.
An unexpected screen prompt ends no turn, and the director finds it only when it reads the pane.
A turn without DONE reports `no DONE` when no pending work explains it.
An empty turn also reports `no DONE` after prompt acceptance if the pane is idle or the transcript records compaction.
The hook reports an empty turn only when no pending work explains it.
During verification, the transcript must identify the empty turn at its own position.
A startup turn before prompt acceptance sends no notice.
A final reply without a staff row goes to the showrunner only if the recorder confirms that thread accepted a worker prompt.
The notice includes the worker's last reply and leaves the pass active.
Resubmit that work with `worker.py answer <name> --text "Read the assigned prompt and do the work."`.
`answer` takes the same worker lock as `assign`.
It requires an active pass, a saved delivery, and transcript proof that the worker accepted the delivery.
If compaction holds the lock or the pass lacks proof, `answer` refuses to send input.
A working pane or an uncertain pane state prevents input.
A matching DONE blocks input when it covers every result of the pass.
Use `assign.sh` for new work.
A blocked Codex question receives only the supplied answer text.
After a question box answer, `answer` waits up to `worker_settle_seconds` in `config/direct.conf` for transcript proof: the output of the question call or the answer text.
Without that proof, `answer` exits uncertain with `answer delivery unknown` and does not report success.
If the same question is still open, the pane is still blocked and the transcript shows no answer, a new answer replaces the pending one.
Other answers include the saved completion ID in the DONE instruction.
`answer` records the pending submission for the worker, pass, stage, and transcript position before it sends input.
A retry for the same request sends no input.
A transport error keeps the submission pending if input could have reached the pane.
The transcript must show acceptance and a new question or an ended turn before the next answer.
When one Claude paste tag encloses the entire message, the worker compares the text inside the tag with the expected answer or prompt.
The normal hook handles DONE for the same pass.
If the reply ends with a different DONE ID, the no DONE notice names both IDs.
The pass stays active and the pane stays open until the reply contains the matching DONE.
The saved stage ID controls pane closure and reuse when the pass requires a reply.
The reply on disk must match the completed receipt.
If the report path resolves to the reply path, the hook keeps the raw reply there.
If the caller requests a distinct report path, the hook writes the report there.
The report includes the heading when the assignment has a summary.
The completion hook saves the reply and records the pending notice for the exact pass.
Restart restores a selected live worker before it removes the worker from the restart record.
This rule also applies when restart cannot confirm that a stop ended the live process.
An incomplete restore keeps the worker in the restart record.
The hook runs saved completion actions and records delivery before it closes the pane.
A failed delivery keeps the notice pending and the pane open.
The hook, restore, and assignment use the same completion recovery under the worker lock.
Recovery continues a saved completion or checks for matching DONE in the transcript.
The restart prefilter sends each saved worker to restore, including workers with no active pass.
Unavailable completion evidence keeps the restart entry.
Pane closure alone keeps the restart entry.
Completion removes the entry after it saves the final result.
Restore reports incomplete recovery if pane closure fails.
Restore reports the worker name and reason when completion recovery keeps its pane.
The next restore retries closure without sending the completion notice again.
Each pass keeps an append-only notice record in its run directory.
The record holds each event ID, notice, route, and settlement.
The record retains event IDs so a retry can recognize a duplicate.
The first notice for a pass with a legacy stamp imports the stamp as one settled event.
The record keeps the stamp for that status even if a different status arrives first.
The progress recorder keeps the stopped pass receipt for late reply recovery.
The hook saves pending diagnostics in the completion checkpoint before it writes the notice record.
The hook sets `recording_done` after all pending diagnostics are durable in the notice record.
If the notice write fails, the next hook publishes the saved diagnostics.
A new assignment can use an open, stopped, or closed idle worker while the old notice remains pending.
The new assignment still requires valid completion evidence and safe pane reuse.
A new assignment can append notices without reading the notice record or taking a message lock.
A later hook or reap retries the pending notices with their original delivery keys.
The stopped pass can retry its diagnostics while it waits for a matching DONE.
The retry checks for a director receipt with the same delivery key.
A matching receipt settles the notice without a send.
A receipt lookup failure leaves the notice pending.
A repeat-guard hold settles the notice after the guard queues a notice for the owner.
Peer delivery preserves the repeat-guard hold reason. Other holds leave the notice pending.
The hook marks `scratch.worker_task(row.id)` ended before it closes the pane.
The worker's scratch folders remain for manual removal.
A failed cleanup adds a diagnostic to the director notice and permits pane closure.
The hook saves each retained scratch path and reason separately from the notice text.
Each send checks the saved paths and omits confirmed missing folders.
The notice omits legacy scratch details that have only text.
A failure to read or check the saved paths leaves the notice pending without a send.
`progress_history.complete_dispatch` records completed and failed passes.
It matches the slot and dispatch instance id before it records an outcome.
A refused launcher retry retains the existing pass and its run, including a run with one worker.
When DONE arrives during launcher error recovery, the hook finishes the saved actions.
The director's notice names the earlier state.
The recorder preserves the status of each ended pass.
A DONE that arrives after recovery has finished sends a late notice.
`progress_history.read_completed_reply` reads a reply when the saved completion names its file and the final DONE matches the dispatch.
It reads the reply file once and prints the text from that read after validation.
The check includes second-stage IDs and late reply files.
The hook saves the completion before it sends the notice.
The reply is ready before the hook stamps notice delivery, including when completion actions report an error.
The check reads passes in the current recorder state.
The review trial uses the latest completion duration for each pass.
Named adversary and contract reviews use the same completion hook.
Their DONE reply records `done` and sends one notice.
The hook also saves an assigned style review result.
A close anomaly retains the completed outcome and sends a separate diagnostic to the director.
The close matches the pane's terminal identity and closes it without a foreground-process wait.
Uncertain ownership or failed closure produces a retained-pane diagnostic.

The final diff event uses `EventKind.STAGE_READY` for a review with two stages.
The hook saves the first stage's DONE reply before the second stage starts.
The director sends the final-diff event with `turn_end.py stage-ready <worker>`.
A stopped reviewer pane gives the director a notice that names `worker.py restore`.
`worker.py restore` sends Stage 2 to a reviewer that finished Stage 1 when the final diff is ready.
A reviewer with a delivered Stage 2 gets no second copy.

### Hook input sources

The [Codex Stop reference](https://learn.chatgpt.com/docs/hooks#stop) defines JSON on stdin.
Its fields include `session_id`, `turn_id`, `cwd`, `hook_event_name`, `stop_hook_active`, `transcript_path`, `model`, and `last_assistant_message`.
A null `last_assistant_message` becomes an empty reply.
Saved launch records can retain legacy `notify` arguments.
The handler ignores their `agent-turn-complete` payloads.
The global Stop hook supplies completion for those workers.
The [Claude Stop reference](https://code.claude.com/docs/en/hooks#stop) defines JSON on stdin.
Its fields include `session_id`, `transcript_path`, `cwd`, `permission_mode`, `hook_event_name`, `stop_hook_active`, and `last_assistant_message`.
The hook uses the native id to select the worker.
The hook applies the completion rule described above.

### Stop hook deployment

The director installs the hook after deployment.
Each registered Codex home must trust the shared `hooks.json` handlers.

1. Set `CODEX_HOME` to the account home and run `scripts/lib/py scripts/hooks/codex_hooks.py install`.
2. Run `scripts/lib/py scripts/hooks/codex_hooks.py check` with the same `CODEX_HOME`.

The installer reports the `turn-end` handler as trusted.
The shared Stop hook needs no worker launch option.
The `role-stop` handler applies the pause and continuation rules of a director. The shared `turn-end` handler records worker completion.
In a live home, `role-stop` acts only for a live unit or a live showrunner.
A private Codex home gets the form without this check, with `install --private-continuing-home PATH`.
Every Codex session runs the handler at each turn end. A non-worker turn exits as ignored and adds one line to `~/.local/state/herdr/turn-end-ignored.jsonl`.
A Codex process that started before the Stop hook was installed (2026-11-09 08:27 EST) runs no Stop hook. Measured: such a process finished turns after that time and added no line.
Close that worker's pane. Its next assign starts a new process that has the hook.
A pane launched with `-c notify` sends a payload that the handler saves as an ignored line with an empty thread.
Why: legacy notify passed the payload as one argument, and Linux refuses one argument over 128 KiB. Long-lived threads lost turn ends that way (2026-11-09).

## Unit code reviewers

Unit reviewers use read-only access.
Writers retain their writing roles.
Concurrent review assignments use separate worker identities.
Titles use the current staff placement and assignment role.
`workers.shown_name` numbers unit workers in their parent's staff order.

## How it works

### Staff identity and admission

A worker has one fixed staff id, name, parent and worktree.
`worker.py` takes the staff id in place of the name. It changes the id to the name before it takes the worker lock.
Its `role` records its last dispatch. Its `home` records the absolute account folder.
`KnownWorkerRole | WorkerRoleUnknown` and `SessionHome | HomeUnknown` represent these values.
Missing keys mean unknown. Serialization omits missing values.
An invalid value remains unknown and retains its raw JSON value.
`progress_history.begin_dispatch` uses `staff.set_worker_role`.
Pane publication uses `staff.set_home`.
`current_session` selects its Claude session or Codex thread.
A family change preserves the fixed staff id.
The [staff design](staff-accessors.md#staff-identity-and-backends) defines the row fields and backend evidence.

`worker_admission.admit(name, run, *, reference="")` returns `WorkerStartAllowed` before a backend starts.
The launcher uses the stored kind for an existing worker.
For a new worker, it uses the parent's kind to select the account route.
Its slot is `NewWorkerSlot` or `ExistingWorkerSlot(row)`.
`PublishedWorker(row, handoff)` means that staff publication succeeds.
Only successful publication permits successful dispatch.
`assign.py` completes admission before it records the implementation pass.
A publication failure runs the caller's cleanup callback and reports the native id.
The Claude coordinator tries to stop an unpublished session.
A failed stop reports `cleanup unproved`.
A failed pane admission closes only the new pane that this call created.
A reviewer hold failure or a failure before dispatch submission ends only the worker pane that this call created.
The same cleanup applies when worker restore fails before it submits its resume prompt.
Cleanup closes only the saved pane and terminal.
The close target is the worker's current session for both Claude and Codex.
It retires a staff row only if this launch created the row.
A resumed worker keeps its existing row after cleanup.
An existing pane keeps its pane and staff row.
A failed close prints `anomaly: <pane>: cleanup failed: <reason>` and preserves the original failure code.
An incomplete start also closes its new pane.
The start result identifies a new pane and its saved terminal.
Dispatch reads staff rows before start and adds no pane scan for cleanup.
A target refusal before prompt delivery runs cleanup.
Cleanup stops only after target checks pass and the prompt can reach the agent.
Restore cancels cleanup through the callback in `Herdr.prompt`.
For an existing pane, the launcher quits its own agent and keeps the shell.
Both paths compare the current terminal and process with the identities saved after launch.
A replacement process remains open. Cleanup prints one anomaly with the pane id.

A new slot takes the parent/name lock before the row lock.
If a sibling split fails with `pane_not_found`, the start retries once from the parent pane.
If all siblings disappear before the layout read, the start uses the parent pane when the layout confirms it.
Other errors and a failed parent split keep the current failure path.
An existing slot takes the row lock.
`worker_operation` locks the admitted row.
For a new slot, it first checks membership under the parent/name lock.
Admission and publication use the same fixed staff reference.

### Family handoff and retry

This section describes a family change at an assignment.
For a change of a running worker, see [Program change of a worker](shutdown-and-restart.md#program-change-of-a-worker).

`switch_worker` extracts source context, releases the source, creates the destination and publishes its native identity.
Both families use this sequence.
`FamilyHandoff` has `NoFamilyHandoff`, `TranscriptHandoff(extract, source)` and `TranscriptUnavailable(reason)` variants.
The extract contains assignments, final replies and changed paths.
It excludes tool request bodies and tool output.
A missing transcript prints an anomaly and permits dispatch without a handoff.
`TornTranscriptRecord` permits extraction from the valid lines of a damaged transcript.

The source result is `SourceReleased`, `SourceUnresolved(reason)` or `SourceReleaseUnknown(reason)`.
`stop_resume.release_source(row, backend)` preserves each stop reason and supplies the next action.
Native evidence must prove that the source stops or is absent.
Unknown evidence preserves the source and prevents the family change.
`StopUnproved` proves neither absence nor continued execution.
The operation checks the fixed staff id and current session before it stops a source.

An existing worker's default switch request is `sha256(f"{staff id}:{destination family}")`.
`assignment_id(prompt)` hashes the resolved prompt path, modification time and contents.
Retries keep the original prompt file as the assignment identity.
`DispatchRecord(assignment_id, state)` uses these states:

| State | Stored value | Meaning |
| --- | --- | --- |
| `NO_RECORD` | empty text | No known dispatch state. |
| `CREATION_INTENT_RECORDED` | `prepared` | The request precedes backend creation. |
| `DISPATCH_IN_FLIGHT` | `sending` | Delivery starts, but acceptance is uncertain. |
| `ASSIGNMENT_ACCEPTED` | `accepted` | The destination accepts the assignment. |

`DispatchOwner.TURN_SUBMISSION` delegates acceptance recording to turn submission.
`record_dispatch` checks its expected request under the exclusive record lock.
It preserves a request that another operation replaces before lock acquisition.
`dispatch_record(run, name, *, report_anomaly=True)` reports an unknown stored state and uses `NO_RECORD`.
The diagnostic is `anomaly: <name>: unknown dispatch_state <value>; using NO_RECORD`.
This anomaly does not refuse admission.
`report_anomaly=False` suppresses the diagnostic on repeated reads.

`dispatch_pending(run, name, prompt)` matches the assignment id and a state other than `ASSIGNMENT_ACCEPTED`.
An unreadable record prints one anomaly and returns false.
A family change still reaches the switch operation.
A retry reuses the published destination and places the saved extract before the assignment.
An accepted retry prints `unchanged`.
The launcher retains its original prompt identity and its dispatch record.
`review.sh` has no pending dispatch check and does not restore a saved extract.

### Claude coordinator

`assign.py.execute_herdr` sends normal assignments through `worker.py` and native worker panes.
The retained `scripts/direct/claude_worker.py` API runs Claude coordinator steps within its caller's process.
`assign_claude._run` calls its functions directly.
The module has no command line or shell protocol.
It reads `claude_worker_register_wait_secs` before it stops a source.
It verifies the destination against the running Claude registry before staff publication.
It records the role before delivery.
Delivery starts one Python child through `scripts/lib/py`.
The child calls `send.py --to session:<id> --from launcher --file <prompt>`.
`CLAUDE_WORKER_SEND_SCRIPT` selects the delivery script.

`assign_claude.run(ClaudeLaunch)` provides the retained coordinator API and its integration fixture entry.
`ClaudeLaunch.worker` selects `NewClaudeWorker` or `ClaudeFollowUp`.
`claude_worker.open_worker` and `follow_up` take a `ClaudeTurn`.
The launch returns `Delivered(native_id, turns_before, launch_environment)`, `Unchanged`, or `NotDelivered(code)`.
`TurnsNotCounted` represents a new session without an earlier turn count.
`wait_for_turn` reads Claude agent listings and logs in the same process.
`claude_worker_poll_secs` sets its interval; `UNIT_WORKER_POLL_SECS` overrides it.
One `nix_env.ensure` supplies the settings and start environment.
The account step uses `accounts.account_for_unscoped_launch`.
The banner's `backgrounded` line supplies the native id.
The registry lookup resolves that id within `claude_worker_register_wait_secs`.
`assign_claude._run` records published workers in `finally` before it starts the heartbeat watch.
The watch follows the coordinator process during the wait.
A signal after the banner stops an unpublished session through `claude stop`.
An unreadable log supplies a fallback summary.
A transcript record without a message object adds no turn.
The launch uses exit 127 for a missing binary and exit 2 for refusal or failed delivery.
Other launch failures use exit 1; TERM, INT, and HUP use 143, 130, and 129.

A retry that finds its original user prompt in the transcript records acceptance without another send.
A complete transcript without that prompt permits delivery.
A damaged transcript without that prompt refuses uncertain delivery.
The refusal says `Claude prompt delivery is unknown: transcript has a torn JSON line; resend refused`.
A missing transcript keeps the published session and places the saved handoff before the assignment.

### Launcher claims

`worker_state.publish_worker_claim` writes `impl_claim_<slot>.json` atomically.
The record holds `pid`, `worker`, and the process start in `started` when available.
An unreadable start prints an anomaly and leaves `started` absent.
`read_worker_claim` returns `HeldWorkerClaim(pid)` when the start matches or the current start cannot be read.
It returns `EndedWorkerClaim` for a gone process, zombie, changed start, or missing recorded start.
An absent or malformed record, or a record without a positive pid, gives `NoWorkerClaim`.
Claim release compares the recorded pid with the launcher pid.

### Account selection

The [account design](accounts.md) defines the selected workers account and its authority on natedev.
Both machines resolve this selection through `role_map.py`.
The selected account is separate from a worker's thread and role.
Account moves preserve the thread while the native worker operation changes its home.
A move to Claude keeps the selected Codex account.

### Launchers

The launcher records the fixed worker id before it reports successful dispatch.
Role and lens records describe the current assignment.
A later assignment retains the worker identity. New work gives it a new native session.
A prompt names its expected HEAD and asks the worker to read the current tree.
Review prompts retain the Three Gods sentence and the Type Design Contract.

A failed launch keeps the run open.
The launcher records failure only for the pass that it started.
A retry without `--session-dir` uses the current run from the run pointer or the environment.
The director records `finish-run` and calls `end_session.sh` when the run ends.
The phase reservation stays until a checkpoint releases it.
`prepare_session.sh` and `end_session.sh` select `CODEX_THREAD_ID` before `CLAUDE_CODE_SESSION_ID`, as `staff.runtime_id()` does.

### Choosing a worker for a review

Each review lens uses the unit's read-only reviewer through `assign.sh --role review`.
Concurrent reviews use distinct workers.
Only the adversary lens starts early.
The director retains its dispatch handle for Stage 2 and cancellation.
Closure review uses the review role without a lens.
`progress_history.py` gives each extra worker its own `Agent N` number after `impl` and `test`.
The first recorded pass or board handoff establishes the order.
The original `review` worker appears only when a displayed stage assigns it.

### Resume messages

`resume_message` builds one prompt for resumed conversations.
`ResumeWorkers(results, cwd, panes)` combines child resume results with pane worker states.
`inventory.worker_resumes` reads direct Claude worker children and preserves their saved launcher arguments.
Each child's `KnownWorkerRole` supplies its current role.
An unknown staff role produces `Unavailable`; the reader does not use dated assignments as a fallback.
Pane observations supply native worker resume state.
`AccountMove` names the source and destination accounts.
A busy recipient gets only its `own_pass` continuation.
An idle worker row receives no prompt.
A director can receive the list of busy and idle worker children.
Restore reaps detached orphans before it resumes workers.
A full restore reaps once per held run folder.
A limited restore reaps once per selected worker in each held run folder.
It preserves excluded workers and workers with unknown pane evidence.
It prints each reaped run id.
Restore reopens workers with active dispatches, and the unit's own workers in the restart record.
It reads each worker's dispatch record and transcript once to select the resume step.
An accepted dispatch gets a continuation prompt only when the worker is idle.
Restore holds the dispatch lock across the record read, receipt read, and prompt delivery.
An unsubmitted dispatch keeps the saved assign command as its step.
Restore, named resume, and director notes use the same receipt rule.
Director notes keep the saved prompt path and reuse shared dispatch history reads.
A dispatch with a DONE line or a finished record gets no resume note or step.
Later chat does not reopen a completed dispatch.
The restart shares its run index and snapshots.
Idle workers stay closed until their next assign.
Account moves must preserve closed idle workers.

### Cleanup

Run end acts on every run that the ending director holds.
It leaves another director's run unchanged.
The marker's run precedes the other runs under the run roots.
`run_folders` excludes each root's `active` directory.
A failed scan still retains the marker's run.

`end_session.sh` removes phase workers and tracked run scratch.
Scratch removal keeps a checkout that contains a live detached command's working directory.
It does not follow directory links or remove run logs, histories or the run directory.
The later steps continue after a failure.
Run end does not start a sweep.
It removes only the ending session's active marker.
Another marker's live or unknown owner prevents removal of its former run folder.

Staff supplies worker names, parents, worktrees, and backend identities.
A rename or transfer preserves the fixed staff references.
`rename.py` changes the unit row and repairs its session and display names.
A changed unit name changes matching folder and branch suffixes.
`--to-branch <name>` sets an explicit branch.
Every unit branch change pushes the target to origin before sessions resume.
Equal old and new unit names keep the folder and staff name.
See [production rename](production-rename.md) for unit branch moves.

### Measurement: `scripts/whoami/worker_usage.py`

`worker_usage.py` requests local collection before it reads the default usage store.
With `--db`, it reads only the specified store.
The collector reads local files. The report includes earlier Mac records when the store contains them.
The [usage design](usage-ledger.md) defines the worker report, dated model weights and source states.
The report compares before and after windows, or daily windows around `DEFAULT_T_LIVE`.
It reports usage per checkpointed phase and names incomplete source evidence.
Missing readings, credits or checkpoints produce explicit unavailable results.

## Fresh document jobs

Each Claude or Codex session in a Herdr pane can start a designer or reviewer job, with or without an open phase.
`document_callers.py` names the caller. A verified producer, showrunner or unit is a caller with a staff row.
Each other session is a caller with a session address: `session:<id>` for Claude and `codex:<id>` for Codex.
A session whose staff row has no proved owner is refused, for example during an owner transfer.
The brief saves the session address. The job of such a caller has no worker row, so an account move does not include it.
A session with no readable native ID is refused.
Use `assign.sh --role designer` or `assign.sh --role reviewer` with a request ID, prompt and checkout.
The caller supplies the allowed plan paths for a designer.
A producer can list writable paths for a Codex reviewer with `--paths <file>`.
Other reviewers have read-only access.
A producer's Codex designers and reviewers can send staff messages through `plan_write`.
The staff authority reserves each writable path for one open job.
Before the reservation, the launcher checks no-worker mode, the worker holds and the caller pane. A refused start reserves no path.
If a later error leaves the job with no client, the job ends as interrupted and its paths are free.
The launcher prints the request ID and the command that continues the job before the reservation.
After the reservation, it reads the saved reply. A job that has a reply starts no client, and the command prints that reply.
The launcher checks the native permissions before it sends the brief.

The caller and request ID identify one job.
For a caller with a staff row, an account move restarts the open job in the same pane on the new account with its saved brief.
`astra_work.py` saves the brief, input revisions, selected profile and launch state.
Repeat the command with the same inputs to recover the job after an uncertain result.
The job stays pending while the launcher checks the evidence for the first launch.
Use a new request ID for another assignment.
Use `assign.sh --role <role> --request-id <request ID>` to continue the job or read its result.
When the job ends, a notice goes to the staff row or to the session address of the caller.
The notice to a session address stops when the live session check proves that the session has ended.
If the check cannot prove it, or the native ID still has a staff row, the notice stays pending.
The saved result stays in both cases.
A job whose pane closes before its reply ends as interrupted, and the caller gets that notice.
The start output names the receipt folder and `document-job.json`, the file that holds the reply.
A session whose native ID changed can read its result there.

A staff handoff advances the live job binding. Job completion uses the native ID in the launch record.
If a handoff changes the native ID before cleanup, the live job stays pending.
Cleanup keeps the native transcript and saves a copy and a usage receipt. It retires the job worker when the job has one.

## Worker listings

`worker.py list all --json` gives each retained worker row `name`, `id`, `current_session`, `state`, `role` and `activity`.
The staff row supplies `role` and `home`. The `home` folder name supplies the account label.
`work` is `idle`, `busy` or `unknown`, from `worker_panes.worker_state`.
An unknown role uses `WorkerRoleUnavailable`. An unknown home uses `AccountUnavailable` and omits `home`.
`worker.py list all --json --all-parents` reads workers for every manager and adds each parent's name as `manager`.
It needs no caller row and makes no process, pane, or thread read.
Its `state` uses the saved dispatch status or staff hold.
Its `activity` uses the saved pass activity, then its status.
History lookup resolves fixed manager ids through the staff record, even after a session change.
History lookup reads the last 64 KiB of each file, plus one byte to skip a leading partial line.
History-only dispatches outside this window use the same unknown fields as missing dispatches.
It skips invalid lines and decodes only wanted worker events.
Listing reads no role map or account history. Missing dispatch history does not change the staff role or home.
Per-manager listing keeps its live observations.

History lookup resolves fixed manager ids through staff, even after a session change.
It merges events from newest to oldest across files.
A file search stops when newer dispatches supply each worker's state or all remaining events precede each worker's creation.
A UUIDv7 staff id supplies its first conversation's creation time.
Older id formats have no creation bound.
The reader skips invalid lines and keeps history events absent from the current pass slots.
Stored account history resolves only the unit group and reads its history once.

## Detached worker results

`detached_runs.py start` reads the caller's worker role from staff.
It refuses a worker with the role `review` or reviewer before it creates a folder, takes a lock, or saves a run record.
The command prints one line to stderr and exits 2.
Read-only reviewers run single test functions directly. Send detached run work to a worker with write access.
A unit director or showrunner gives `detached_runs.py start` its own folder with `--session-dir`.
The run record saves the caller's staff ID. The waiter starts in a separate process session.
After the waiter starts, `start` saves its identity and prints the start line.
When old runs need cleanup, `start` launches `reap` in a separate process session and exits.
The cleanup process removes old records by age. It does not read the worker transcript.
The command writes its standard output and errors to `<run>.log`.
The waiter, stop monitor, finish process and start cleanup write their output and errors to `<run>.supervisor`.
Cleanup removes both logs with the record of a finished run.
If the supervisor cannot start, `start` stops any command that it admitted.
It removes all run files except the supervisor log.
It prints the path to `<run>.supervisor`. This file also receives output from the delivery of old results.
Cleanup removes supervisor and command logs without records after the same retention period as a finished run.
`detached_wait.sh` waits for the command. The waiter starts no Python process.
`start` runs the waiter and the command's admission shell with `LC_ALL=C`, so neither loads a locale.
The admission shell and the finish launcher give the caller's `LC_ALL` back before their exec, or unset it when the caller had none.
The waiter waits with `wait -n`. In bash 5.3, `wait` with a PID allocates a table of about 512 KiB.
Before the command runs, `start` saves its PID, group, and start identity.
After the monitor starts, `start` reserves `<run>/tmp` under the record lock.
The command uses that folder for `TMPDIR`, `TEMP`, and `TMP`.
If the write to the admission pipe fails, `start` removes the folder under the lock.
It releases the lock before it stops the command.
For Verify, `start` also accepts the script pin before the command can run.
If a limited scope fails before admission, the waiter reports exit 125 and skips the command.
Only a command without this limit can retry once without a scope.
`start` starts a shell to handle waiter signals.
A signal makes the waiter write a note beside the run record.
The shell starts the stop command, which sends TERM to the command group.
The stop command checks the identity again before it sends KILL after the grace period.
The waiter shell writes the exit status to `<run>.exit` itself. It starts no program, because a program adds its memory to the finisher's.
An empty exit file is not a saved status.
The launcher waits for the waiter to exit and starts `finish` from the saved source checkout.
The command cleans the slice and puts the result in the queue before it marks the run finished.
The reaper uses the same queue when it finishes a running orphan.
The sender uses the recorded staff ID and the key `detached-run:<run_id>` with `--once-per-key`.
The park guard tries the delivery and transport locks without waiting. It holds both through the pane close.
The finisher takes the transport lock after it releases the run record lock.
If the worker parked for this run, the finisher checks the pass again under the worker lock.
For an ordinary result, both worker locks share the deadline from `staff.conf` (`operation_lock_seconds`).
A stopped run keeps its blocking wait.
On timeout, the finisher and the orphan reaper request delivery after they release their locks.
The finisher removes the exit file, the signal marker and the Verify pin even on the first worker lock timeout.
The launcher runs the next attempt from the original repository. It reads the finished record and uses the same queue entry.
The launcher retries `finish` once after 0.05 seconds if it returns `FINISH_RETRY` (75).
A busy worker lock leaves the result queued. The sender retries after unlock or at the retry deadline.
The sender also retries for up to two seconds if a pane starts or changes.
It releases the worker lock between attempts.
If the worker cannot resume, the sender logs the last reason and sends the result to the director immediately.
If the finisher stops before it requests delivery, the result stays in the queue.
The next delivery attempt tries to resume the matching parked pass.
The notice includes the run ID, exit status, log path and reason.
A change of owner, a missing dispatch, a different pass, or a missing run record also triggers this notice.
If the director refuses the notice, the next delivery attempt retries it.
The worker queue keeps the result. Each delivery attempt checks the same pass and pane ownership before it tries to resume the worker.
The sender uses one director receipt for the result across retries.
Worker restore uses the queued result to open the pane.
It restores the pane and clears the park marker before it requests delivery at unlock.
The finisher saves the result before it marks the run finished.
If admission fails, the record stays open and the finisher returns 75.
The next finish reuses the same result ID and retry budget.
After completion, the finisher only requests delivery of an existing result.
A pause lock defers the request until unlock.
If the request write or worker launch fails, the sender tries the existing mailbox directly.
If the retry has no worker or timer, the sender takes the inbox lock and runs the release loop.
The launcher locks the inbox directory until it starts the worker.
During launch, another sender checks that a worker reads the wake pipe.
The owner checks the inbox again after it releases the lock.
If the retry request fails, the sender restores it or uses the existing timer.
A repeated finish checks the unread result under the worker lock before it restores a parked pass.
The finisher combines duplicate wake requests only in the current process.
A new process checks the queue again.
Send schedules each source retry within 30 seconds or `director_batch_retry_seconds`, whichever is shorter.
Send schedules each director handoff retry within 60 seconds.
Both intervals start when the attempt starts.
The result claim keeps its deadline across restarts.
In a mixed mailbox, the `.retry` file keeps the deadline and delay for ordinary messages.
The timer uses the earliest deadline. Only due rows get a turn.
If the time limit stops a due row before its turn, Send retries it after 1 second and keeps the other deadlines.
An unlock or a turn end can start an ordinary retry early.
Send submits the prompt immediately if the worker status is `WORKING`, `IDLE` or `DONE`.
Submission does not interrupt the worker or prove that it read the prompt.

The sender records the worker, the result key and the director ID.
If staff data lacks the parent, the sender checks the original run owner.
The worker and the director have separate delivery states.
The sender saves the need for a director copy before a read or a release can remove an expired result.
An unreadable staff record, a failed resume or an exhausted worker budget also requires a director copy.
The sender keeps the full result until the director accepts it.
There are four exceptions:

- After the worker and the director both left the staff, a delivered notice can end the result.
- A proved delivery to a unit director that runs the command itself ends the result.
- The result of a stopped or replaced run needs no director.
- If the arrival of a written director copy stays unknown, the message-owner duty takes over the result.

The director accepts a result on delivery or when the pause file or batch saves it.
The pause file or batch then owns delivery.
A queue entry or a worker read cannot confirm director delivery.
A duty notice also proves no delivery, but at the end of the unknown state it ends the director tries.
After worker delivery, the worker queue keeps the consumed source until the director accepts it.
A consumed result cannot open a pane or extend an interrupted reply.
Before a retry, the sender checks the director transcript for the previous delivery ID and message body.
If the relay stops before it saves the receipt, Send rebuilds the receipt from the claim and the saved result.
It checks even when the key records queue acceptance or the old repeat guard held the result.
A submitted copy blocks a new copy while its arrival is unknown.
These conditions leave the arrival unknown:

- The transcript check is unfinished.
- The director has no conversation file, or the check skips a compressed file.
- The copy waits in the input of the director session.

A copy that the director session takes during a turn is an arrival. A copy that leaves the input in another way is not.
The result stays pending, and the next try starts the check again from the end of the file.
The unknown state ends when it is `session_batch_minutes` old. The start of the copy in its claim or its initial receipt gives the age.
Send then does these steps:

1. Give the full result to the message-owner duty, if the duty does not have it. For a stopped pass, the duty gets only the short notice.
2. Write a log row that names the unknown arrival.
3. End the director tries. The source row parks or leaves the queue by the usual rules, and a row in the director queue leaves.
   The key record of the queue copy then gets a mark for the unknown arrival, not a proof.

If the notice fails, the tries continue. Send makes no second director copy.
A peer reports the end to the sender, and the sender does the same steps.
Send makes a new copy only if a complete check finds no copy, or if the director queue lost the copy without a proof.
The first proof of arrival or transport acceptance goes to the key record of the handoff as `director_proof`.
For each transport, Send saves this proof in the same write as the acceptance. A later try reads the proof and sends no copy.
Only the director queue retries a copy that it holds.
If a unit director runs the command itself, a proved delivery to that unit closes the result.
This also applies to a queue read, and to a delivery that is proved after the deadline but before the director copy goes out.
Before the result leaves the unit queue, Send saves a closed proof on the key of the handoff.
Send then removes a copy that waits in the director queue on the same machine, and does not send it.
The sender matches the source ID and the director staff ID, even for an older Codex queue.
The sender removes final newlines before it sends the handoff or checks the body hash.
Each process uses `Sender native id: unavailable` for the handoff from `send.py`.
The release worker shares one part of the release interval between the initial receipt and the saved attempt receipts.
It reserves the rest for delivery.
The sender checks the session and the result body before it accepts an initial receipt.
The queue assigns a turn number at admission.
The sender saves a new turn number with the claim before each delivery attempt.
A parked result keeps its new turn number while director delivery or duty delivery remains pending.
The release worker skips parked results and director copies until their individual retry times.
The release worker tries each due result within the operation deadline. Transport time does not extend the retry interval.
The lowest eligible number goes first. File order and line order decide ties.
Old rows with no valid turn number start at zero.
The sender saves the result role and the stop policy with each result.
A peer checks both fields before it checks a receipt or changes the key.
The peer accepts the source role for a worker and requires the handoff role for a director.
The peer saves a digest of the recipient, receipt and body after delivery or a durable pause or batch save.
The peer reports the digest and identifies the type of hold.
The sender checks this digest before it confirms acceptance.
If SSH loses the reply, the original sender keeps the result and uses the same peer receipt.
The peer checks its queue and its delivery proof before it tries another copy.
The peer uses the result context to skip the repeat guard for a director handoff.
An older peer receives a separate delivery attempt. The sender keeps the stop policy and retries unless the peer reports delivery.
The startup scan checks the worker copy count before it converts a result from the old queue format.
The notifier checks the queue on each tick. It requests delivery for unfinished results even if a wake request failed.
It requests no delivery for a result with stopped tries.
For an active pass, the duty reader receives the full message if the director cannot receive it.
Director acceptance cancels a pending duty request. A duty error cannot stop a director retry.
A result after a stop of the pass goes only to the director, if the run itself was not stopped.
The queue row of a run that was itself stopped or replaced has `run_stopped`.
A signal to the waiter, for example from a reboot, is no stop of the run. The run record then has `waiter_signaled`.
The director gets nothing for a row with `run_stopped`, also no resume failure.
The reader still gets the result with the usual tries, unless the row also has `after_stop`. That row goes to no reader.
If the last try fails, the message-owner duty gets the result. This rule is the same for a unit and a worker.
Send tells the duty before the row parks or leaves the queue. If the notice fails, the row stays active and the next release tries again.
A parked worker result leaves the queue when its pass ends or changes, or when the worker leaves the staff. The duty then gets no second notice.
There are three known limits:

- If the holder of the duty changes between two tries, each holder can get the notice.
- If no staff member holds the message notices or the unrouted alerts, no reader gets the notice at once.
  Send archives the result in `undelivered-messages` and queues it for the pending reader. The release tries that queue until a holder exists.
- A row that an old program saved has no `run_stopped`. It follows the rules of a run that was not stopped.

You can install the new code while hooks, finishers, timers and release workers run.
An old program preserves each `run_result_v1` row byte for byte.
A new program converts and delivers results from the old queue format.
If an old program still processes a claim during the upgrade, the recipient can receive the result twice.
The result stays available until delivery.
After an interruption, repeat the scan with the new code.
The scan preserves converted rows, claims and unknown records.

Completion, cancellation or replacement of a pass removes a parked result only in these cases:

- The director accepted a copy.
- The run was stopped or replaced. The message-owner duty got the notice before the row parked.
- The arrival of the director copy stayed unknown, and the message-owner duty got the notice.

After a worker leaves the staff, the result timer also removes each parked result that the director accepted or does not need.
It also removes a parked result whose arrival at the director stayed unknown.
If the worker and the director both left the staff, the timer also removes a result that no director accepted.
First, the next try requests a notice for the holder of the message notices.
The notice has the full text. If that text omits the exit status or the log path, the notice also has them.
The result ends only after a recorded delivery of the notice to the holder or the alternate reader.
A recorded delivery means that the transport accepted the notice, not that the session showed it. The same rule applies to the director.
Each confirmed delivery sets `notice_delivered` on the key of the notice in `keys.json`.
A queue read by the reader also sets it. If the keys are unreadable, no notice counts.
These notices have no recorded delivery, so the result stays:
- The notice is still in the queue.
- A manual command retired the notice. No program sends that notice again.
- The notice went to the pause file of a paused holder. The result stays also after the resume.
- The delivery of the notice is uncertain, or Codex accepted it but its arrival is not sure.
- The notice moved to the queue of the other machine.
- The sender stopped before it recorded the delivery.

After the notice request, the tries of the result stop.
To find a result with stopped tries, look for `"tries_stopped": true` in the queue file of the worker, `queue/staff_<worker ID>.jsonl`.
That row has the full text of the result.
The tries start again when the worker or the director returns to the staff, or when the worker resumes.
If the delivery of the notice is still uncertain at the copy limit, no later alert comes.
A result without a saved director, a result after a stop and a result with a waiting director copy keep the usual tries.
The timer removes no result if the staff record is incomplete, or if the retirement of the worker is open.
A result that no director accepted also stays while the retirement of the director is open.
`log.jsonl` gets one `removed` row for each removed result. That row has the text of the result.
The row of the delivered notice in `log.jsonl` also has the exit status and the log path.
A failed handoff keeps the worker copy and the run record.
A late handoff checks the pass again. The next prune can remove the finished run after the retention period.
Restore opens a parked pane when the queue contains a matching result for a finished run.
After the worker lock opens, resume requests immediate delivery even if a retry marker exists.
An active result keeps its deadline. An inactive result gets one bounded retry period.
The timer uses the same interval and deadline rules.
If cancellation precedes submission, the sender keeps the result until the worker or director accepts it (L5787).
At the deadline, the sender retries a failed handoff with the same receipt. It skips a handoff that the director already accepted.
The sender checks the staff ID, run ID and pass ID under the worker lock before delivery.
After a folder move, the current dispatch link must identify the new folder. The message uses the current log path.
Ordinary messages still go to the holder if the worker cannot receive them.
Reap removes old queue links and logs each old `completion_pending` flag that it clears without sending.
Old delivery commands exit successfully without sending.
The worker can complete its pass without a run result.
The memory test samples the waiter and its descendants. It excludes the workload and stops when the waiter exits.
Each sample measures the sum of Pss and swap. The limit is `waiter.memory_limit_kb`.
The command runs in its own session.
On natedev, the launcher starts the command scope in `builds-detached-<id>.slice`.
`command.memory_max_gib` in `config/detached_runs.conf` limits the command scope to 8 GiB with no swap.
At the limit, the kernel first reclaims memory. If that fails, it stops the whole scope.
The launcher also limits a direct `systemd-run --scope` wrapper. If systemd refuses the limit, the command cannot start.
A scope behind another program, such as `nice`, `timeout` or a shell, has no such limit.
A host without a user manager runs the command without a scope or this limit.
The test switch `BUILDLOG_SCOPE=0` disables the scope.
Queue steps use separate scopes in the same slice. The queue controls their memory.
The launcher exempts its own `verify.sh`, `copies.py run` and `production/hand_made.py` entry points.
The finisher checks the run slice for memory kills before it removes the slice.
The result gives the saved limit and directs the caller to `/build:hand_made`.
The slice name uses the run ID without dashes.
Each run slice is under `builds-detached.slice`, which is under `builds.slice`.
The limits and anonymous memory totals of `builds.slice` include the nested scopes.
The queue charges each unowned scope inside a run slice.
The launcher indexes the run record and saves the slice identity before it starts the command.
It exports `DETACHED_RUN_SLICE` to the command.
The index lets the live-run reader find the slice after its supervisor exits.
The reader also checks records named by live supervisors and legacy stop markers.
It matches older records without an index to their slice names.
An index without its record gives a read error.
The supervisor or reaper removes the slice index after it saves the finished record.
The scope launchers use the run slice when the variable is set.
Transient services keep their usual placement.
`detached_runs.py start` requires `systemd-run --scope` or `systemd-run --user --scope` when the program is `systemd-run`.
Other `systemd-run` forms return exit 2.
The launcher adds `--slice-inherit` unless the wrapper specifies its own slice or already requests inheritance.
A wrapper with its own `--slice=` gets the limit, but the run slice can miss its memory kill.
In that case, the result gives the exit status without the memory message.
The guard skips `env` assignments and the two-word `-u` and `--unset` options.
If `env` uses another option, the guard refuses the start when a later argument contains `systemd-run`.
To set a smaller limit, use `systemd-run --user --scope --collect -q -p MemoryMax=<cap> -- <command>`.
The record saves the command's process group as `command_group`.

1. Wait for the stop lock.
2. Read the current run record.
3. Check whether the slice is populated.
4. Check that the caller's stop route still applies.
5. Save the stop reason if both checks pass.
6. Send TERM through pidfds to processes that still belong to the run slice.
7. Give the processes the stop grace to exit. A slice with a registered AWS gate controller adds the longest controller stop limit. The stop prints the full wait.
8. Write `1` to the slice's `cgroup.kill` if the slice is still populated.
9. Confirm that `cgroup.events` reports `populated 0` or that the kernel removed the empty slice.
10. Stop each registered gate controller. Wait for a submission that stops its own unit, up to the controller stop limit. A registry link that its holder removed after the listing counts as ended.

The added wait lets a merge batch roll back and a gate step stop its AWS unit before KILL.

An unreadable slice, a replacement directory, or a slice that stays populated after KILL produces an error.
The record stays running until `finish` or recovery confirms that the slice is empty.
`finish` checkpoints the exit code and cleanup intent before it checks the slice.
The run record saves `finished_at` when it records the confirmed end of the slice.
The caller saves the stop commit before it sends a signal. The stop commit is final.
Recovery syncs the record directory before it signals a slice for a saved stop commit.
A sync error leaves the record available for another attempt.
A read error before the commit leaves the run record unchanged.
After waiter loss, the next reap uses the saved process identity to check whether the command and group ended.
If the waiter saved an exit status, reap resumes slice cleanup before it checks the end.
The hold enforcer checks the active holder set again after it acquires the stop lock.
If pruning removes the run during the lock wait, the stop returns a refusal.
Builds Kill recovery uses the same locked route check for a first commit.
It can finish the commit for its action.
The stop commit saves the notice ID in the run record.
Pruning keeps a finished run while its notice ID is present.
Builds acknowledges the notice ID after it saves `SendingNotice` or confirms that the action was abandoned.
Builds recovery uses the saved run path to acknowledge notices after either event.
An acknowledgment confirms the run directory sync even when the notice ID is absent.
An acknowledgment error does not block notice delivery.
After acknowledgment, the usual pruning rules apply.
A run that ends by itself just after the stop commit reports as stopped.
Recovery finishes committed stops and the pending cleanup of runs without a supervisor.
On Linux with pidfds, a run without a saved slice can receive TERM and reports an unconfirmed stop.
On systems without pidfds, the stop checks the saved leader identity and sends TERM to the group.
After a normal command exit, `finish` gives the slice members the stop grace to exit.
`finish` stops any processes that remain and reports them as a cleanup in the result.
A build hold records the run as stopped after the same slice stop confirms the end.
A run with a saved stop reason reports `STOPPED` and includes the reason.
The result gives the exit status unless a memory failure replaces it with the saved limit.
Exits 76 and 77 also include instructions for the next action.
A stop ends only the detached run, regardless of who requests it.
Agents start in the configured agents slice, even when a detached run starts them.
An existing pane clears `DETACHED_RUN_SLICE` before it starts an agent.
The pass stays open. The worker receives the STOPPED result and the reason as its next message.
The sender restores a parked worker through the usual result route.
The waiter records the exit status of the leader.
`finish` checks that the stopped group ended before it delivers the result.
The folder reader finds pending stops by index and verifies their status in the run record.
Writers save a committed run stop as `run_stop_committed`.
Readers also accept `stop_pass_requested`, the name in saved records of older runs.

### Separate pass cancellation

A capacity stop or an explicit `worker.py end` can cancel a pass.
- `worker.py end` writes `canceled` to the assignment status file.
- A capacity stop writes `error` to the assignment status file.
- In both cases, the recorder writes `canceled` to the pass history.
The turn hook keeps the staff row for a canceled pass even when the assignment requests `end_worker`.
If the worker starts a run before it accepts another assignment, the run record saves `after_stop`.
At finish, the recorder checks the saved stop for the worker ID and the original pass ID.
If the recorder canceled that pass, the recorder also sets `after_stop`.
An active pass keeps the usual worker delivery route.
If the run was not stopped, the queue keeps each `after_stop` result for the director. Neither the worker nor the `pending` command receives it.
An `after_stop` result with `run_stopped` goes to no reader. Its row stays in the queue until the worker leaves the staff.
The recorder keeps the stop across phase changes and failed launches until the worker accepts another assignment.
If the run was not stopped, the sender sends the result to the director immediately, even if another pass has started.
If the director cannot accept the result, the sender retries on the usual schedule.
If the director has not accepted the result by `kept_notice_at`, the message-owner duty receives one short notice.
The notice identifies the run, worker, director, reason and log path. It omits the result body.
The worker and director queues use the same notice key. A failed save leaves the notice due.
The sender continues director retries after the notice, until the director accepts the result or the unknown state of a written copy ends.
The recorder saves the canceled status, stopped outcome, reason, and notice in one state write.
After cancellation, the normal close path closes the idle pane if no live run holds it.
Restore can close the same idle pane while a stopped reply remains pending.
A closed or stopped pane sends no DONE, so it ends the stopped reply wait for restore, `end`, and assignment.
A worker result uses the ordinary message path. The sender never repeats an uncertain submission.
`end` can close an idle or stopped pane after an interrupted pass if no live run holds it.
Restore accepts a sent worker message without a separate transcript receipt.
The pane close keeps the staff row and native conversation.
The close checks the current pass under the worker lock after the recorder releases its lock.
`worker.py answer` reports `no active pass`.
The turn hook sends the director one stopped notice with the worker name and phase.
The recorder retains the notice for delivery after another pass replaces the stopped pass.
The turn hook uses the shared receipt to save a late DONE reply and keep the stopped outcome.
The turn hook records the saved reply path when the stopped pass is still current.
After the notice is recorded, the hook locks the worker and checks the pass again.
It refreshes the saved file from the latest verified reply.
The normal close path requires a current idle state for a stopped pass with a live agent.
After it releases the worker lock, the hook records a close refusal and sends the reason to the director.
The hook releases the worker lock before it retries undelivered close refusals, including refusals from replaced passes.
The notice lock prevents duplicate delivery.
The recorder retains the original prompt and reply path after a replacement pass starts.
If the Stop event has no DONE marker, the hook uses each unsaved receipt to check the transcript for its DONE marker.
The hook records an unreadable archived reply in `turn-end-ignored.jsonl` and continues with the current pass.

### Detached run recovery

A run without a pane pass uses the ordinary result delivery.
A repeated request to stop a finished run sends no additional signal or result.
If the supervisor dies, the orphan reaper finishes the record and delivers the result.
The next start, worker restore, notifier tick, or explicit `detached_runs.py reap` invokes this recovery.
The tick job `recover-run-ends` calls `recover_lost_runs` for each open run folder and each staff run folder.
It reads each run with a `.command-active` marker and a dead waiter.
If the command ended, it delivers the result through the orphan reaper.
If the command still runs, it sends one message: the run program died and the result is late.
The session that owns the run gets this message. For a run of a worker, its director gets it.
`late_notice` in the run record keeps the message single. A run with a committed stop gets no such message.
A run with a saved exit status waits `DETACHED_RUN_START_GRACE_SECS`, because its finish step can still run.
The result carries `Detached run: <run_id>` as its stable marker.
Before Herdr sends keys to Codex, `foreground_pane_owner` checks which descendants can hold the terminal.
The function reads the kernel process state and skips each confirmed exited child.
It checks stdin for the other descendants.
A pipe permits input to Codex.
If a descendant uses the pane terminal or its stdin is unreadable, Herdr rejects the prompt.
The holder receives the result with one anomaly line that names the program.
`check_patch` checks patch paths against the binding generation and phase reservation.
It rejects patches outside the bound paths or repository.
The check does not cover arbitrary shell or Python writes.

### Astra work header

`scripts/astra/astra_work.py` records assignment identity before dispatch in `<!-- astra_work {JSON} -->`.
`AstraWork` schema 1 identifies the role, member, document, assignment time, reply path and work.
`PhaseWork` records the run, phase, phase instance and history file.
`StandaloneWork` identifies work without a phase.
`HeaderMissing` and `HeaderInvalid` preserve failed read reasons.
`phase_work` requires exactly one matching active or open phase in the run state.
`read_header` checks exact keys, schema, role and the UTC assignment time.
The brief command creates the prompt exclusively and refuses an existing reply.
An identical brief retry keeps the original file and assignment time.
For a job with `--document` and no `--prompt`, `assign.sh` requires `--session-dir` and `--phase` together or neither.
It refuses an unresolved phase.

## Worker operation fencing

`scripts/herdr/worker_panes.py` owns `worker_lock` and `WorkerLockHold`.
`worker_lock` takes the parent's name lock before it reads the published worker and locks the fixed staff id.
It holds both locks until the operation ends.
The name lock prevents a hook from taking the fixed-id lock between publication and `WorkerLockHold.bind`.
A competing dispatch returns `Kept` when the lock is held.
`worker.py dispatch` holds both locks from launch through pass creation, prompt submission, or detached handoff.
The detached child takes the same lock before compaction and keeps it through prompt delivery.
It releases the lock before the completion hook ends the pass.
`worker_dispatch_state` keeps an active pass with a saved submission held during this gap.
A transcript that ends with the dispatch DONE line proves completion before the hook records the pass end.
An active pass without a saved submission, a held worker lock, or a live detached run is stale.
`scripts/production/staff.py` owns `slot_operation` and `row_operation`.
These locks protect native identity publication and family changes.
Inherited child processes share the staff lock through its file descriptor.

Native stop paths use the caller's absolute monotonic deadline through row locks and worker stop calls.
`operation_deadline` carries that limit through callbacks and nested helpers.
An omitted deadline inherits the active limit.
An explicit limit can only reduce it.
Nested scopes restore their parent on every exit.
New threads and processes receive the absolute deadline explicitly.
`acquire_flock` handles shared, exclusive and immediate lock requests.
Lock expiry propagates as `OperationDeadlineExpired` to the incomplete shutdown report.
A released lock does not prove that a turn stops.
Native idle or stopped evidence must prove the source state.

## Staff membership and dispatch

A worker has a fixed staff id, a parent and a current native session.
A family change preserves the staff id and changes the current session.
Staff storage uses schema 2.
Backend readers derive the family and account from current session evidence.
They store no separate backend record.

Native dispatch identity comes from the recorder's pass and history records.
The held Claude launcher stores the fixed staff reference and slot in `impl_worker_<slot>.json`.
It stores no worker name or backend family.
Mesh roster entries use fixed staff IDs as keys and retain dispatch telemetry.
Pass selection uses the fixed worker ID and checks the current staff parent.
Run selection searches the current parent's runs.
A supplied run folder must name that parent's fixed staff ID.
A dispatch link supplies dispatch detail only.
Current membership comes from the staff parent, rather than the presence of a record.
`worker_state.worker_record_path` resolves the staff member before it selects the slot file.
`worker_admission.parent` reads the run owner from the state file.

## Displays and messages

The roster, board and account display read staff members and pane evidence.
`worker_panes.observe_parents` shares one pane read across the selected parents.
Each display preserves the reason for incomplete evidence.
A missing pane record does not prove that a worker has ended.

Staff worker addresses use `worker:<parent>/<worker>`.
Message selection resolves the fixed staff id and current session.
Ordinary messages can go to a verified worker pane with status `working`, `idle`, or `done`.
For a worker address, the holder receives the message and cause if the pane is unavailable.
The sender also uses the holder if it confirms that submission failed before input.
If the pane may have received the message, the sender reports unconfirmed delivery and stops.
Daemon sessions retain their `codex:<thread>` route.

## Retirement and resume

Unit retirement stops workers through the pane worker path.
DONE closure preserves worker rows and conversations.
`worker.py add` without a name uses the same selector. It takes the lowest free name only when no idle worker is free.
A worker name is a role and the lowest free number, for example `impl2`.
`worker_for_name` applies this to `worker.py add --name` and to `assign.sh --new-worker` and `--to`.
An existing worker, a designer and a reviewer keep their names.
A new name becomes the idle worker, or the lowest free number when no worker of the role is idle. One line names the worker.
The style launcher asks for `style-ticket-<id>` and gets a worker the same way. `ticket_dispatch` finds the ticket's worker by the phase title.
A retry of a ticket goes back to its worker.
Run cleanup selects workers from its dispatch records and calls `worker.py end` for each selected member.
`remove_workers.py` resolves the selected staff member before it calls the worker command.
Shutdown keeps saved Claude child launcher commands in `ClaudeChildResume`.
Pane worker resume messages keep the fixed staff id and dispatch id.
Account move messages preserve the move source, destination and task context.
Native source release requires a confirmed stop or absence.
Unknown source evidence preserves the source and prevents the family switch.

The sweep uses staff ownership and pane states to retain live run folders.
Stopped or closed workers can supply end evidence.
Unknown or incomplete evidence retains the folder and names the cause.
Detached command records retain their own process and working directory checks.

### Tasks for a paused or exited worker

A task does not start a paused or exited worker. Only `agents resume <worker>` starts it, and then it gets tasks again.
`staff.must_stay_stopped` is the condition, and `worker.task_refusal` gives the reason with the resume command.
The reason does not say if the session runs, because the refusal does not read the pane.
`select_worker` reads such a worker as absent, also when its session runs. The worker does not count as free or as busy.
Its name stays in use. If no other worker of the role exists, the selector gives the lowest free name and a new worker starts.
If the other workers of the role are busy, `worker.py assign` refuses with exit 6 and `assign.sh` with exit 2.
An assignment or `worker.py add` by name refuses with exit 2 and prints the resume command.
`assign.sh` refuses before it writes the assignment files or records a pass.
`worker.dispatch` and `worker.add` check the row again under the worker lock, because the worker can pause after the selection.
An Astra review also makes this check under the lock, before it starts its reviewer.
A repeat of an open pass gets the same refusal, also with `--retry-pass` or `--resume-pass`. The pass stays open and unchanged.
`agents resume <worker>` ends the pause or the exit before it continues the pass, so the saved command then starts the same pass.
A repeat of a completed pass with `--retry-pass` or `worker.py assign` starts nothing. It sends only the notice of the pass, also for a paused or exited worker.
A second `assign.sh` command without `--retry-pass` opens a new pass, so the rules for a new task apply to it.

## Shared helpers

`worker_lifecycle.py` owns watchers and watcher events.
`finished_run_status` has the same owner.
`herdr.py` owns `loaded_threads`.
`codex_test_support.py` owns the shared launcher fixtures with their existing names.

## Pane closure and restore

Restore scans all panes for duplicate identities.
It reports unknown panes only in the parent’s tabs.

When a detached run holds a parked worker, `worker.py answer` returns 8.
It names each run and gives the `detached_runs.py stop` command for its record.
Wait for the result unless you intend to cancel the run.

The completion hook closes a worker pane after DONE.
An immediate repair or phase dispatch can retain the pane.
A canceled pass permits closure when the agent is idle and no live run holds the pane.
Recovery saves a matching DONE for an interrupted pass as a late reply and follows the normal notice procedure.
A live detached run keeps the reply wait open.
Otherwise, a stopped worker or a closed pane ends the wait.
An idle pane ends the wait only if the transcript shows no live turn and the queue holds no matching result.
Restore closes the released pane. Release without a reply sends no notice.
Pruning uses the age of the finished run.
A finished hook permits closure of an idle pane after pruning removes the detached run records.
An idle worker parks when its pass waits only on live runs that name the pass.
Parking closes the pane and keeps the pass, launch settings, and conversation.
A failed close keeps the park marker while the pass waits only on live runs.
A later event retries the close.
When the run ends, the sender restores the parked pane with its saved launch settings and sends one ordinary message.
If the pane cannot resume, the holder receives the result.
A live detached run also keeps a stopped worker's pane at the shell, so the Codex capacity stop cannot close it.
When that run ends, its run-end event checks whether the stopped pane can close.
A run with a dead supervisor and a dead command stays live only if its saved group still has live members.
Reap recovers the run after its group ends.
A failed close keeps completion pending for the next event.
A repeated `finish-pass --status canceled` can retry closure for the same pass.
The stop report names each pane that stays open.
`worker.py end` recovers a matching DONE before it retires the worker.
It also retries a saved unfinished completion.
If the slot is interrupted or empty, `worker.py end` can use a newer retained canceled pass for the same worker session.
It uses the saved STOPPED receipt to recover that pass.
An unfinished saved completion in the interrupted slot blocks the switch.
`end` keeps the worker and names the interrupted pass and its run.
It keeps the staff row while the STOPPED notice remains pending.
`worker.py end` and `worker.py answer` read the same receipt, `dispatch_receipt`, for the active pass.
`worker.py end` also checks for a late reply after recorder cancellation, even when the pane is closed.
If it finds a verified reply, it saves the reply and completes the hook before retirement.
A canceled pass requires no future DONE.
A delivered STOPPED notice permits retirement if no verified late reply exists.
The close reads no process. It closes the pane at once.
Closure keeps the staff row and thread.
The next assign in the same run and phase resumes that thread in a new pane. New work starts an empty thread.
An account move closes the pane of an idle worker after the close check.
A move resumes any other open worker, and a stopped worker with an active dispatch, in the same pane.
A paused or exited worker stays stopped, and the move saves its account.
When a worker's agent process ends, the pane shell starts `scripts/herdr/pane_end.py` in the background.
The helper starts in `/` so the retirement check sees no helper in the unit worktree.
The pane shell keeps its working directory.
The helper waits for the worker lock for up to `upkeep_row_wait_seconds` in `config/shutdown.conf`, so a stop, move or restart that starts the next agent in the pane keeps it.
If the lock stays held, it logs a `kept:` outcome, and the next upkeep sweep checks the pane again.
It keeps the pane for an account move claim, a planned restart, a live detached run, or unfinished test work outside no-worker mode.
Otherwise it closes the pane. The pass record stays, and a later restore resumes the worker in a new pane.
For a consultation pane, the same check closes the pane at its shell, so a stopped launcher leaves no empty pane.
Each outcome line goes to `pane_end.log` in the launch record folder.
Herdr upkeep applies the same check to each launched pane that shows no agent, so a missed close is corrected on the next upkeep run.
The sweep also closes, at its shell, an ended probe pane and a pane with no launch record whose label is the `agent_name` of a staff owner and a worker; a failed start leaves that label.
Any other pane with no launch record stays open.
An agent start that opens a pane writes a start record, with the agent name and the start deadline, before the agent starts.
A start in an existing pane writes no start record and removes an old one.
After that deadline, the sweep closes, at its shell, a pane with a start record and no launch record.
The sweep also closes, at its shell, an ended pane whose launch record names a staff row that is gone.
Restore reopens workers with active dispatches, and the unit's own workers in the restart record.
When no restart is active, a unit's restore resumes those workers and removes their restart entries.
Idle workers stay closed until their next assign.
Account moves preserve closed idle workers.
After restore, the command lists completed passes in open phases, newest first.
Each line gives the current worker name, phase, dispatch id, and reply path.
The reader uses recorder passes and history events without adding a record.
Each finished event retains the saved reply path before another dispatch replaces its pass.
A missing saved reply path prints `unavailable`.
Repeated restore calls list the same results while their phases remain open.
The director applies `<RestartTakeover/>` from `docs/direct/restart_takeover.md` before repeating work.

## Worker account display

`worker.py list all --json` gives each retained worker its name, fixed id, current session, state, role and activity.
JSON rows also give `dispatch_id`, `run_path`, `completion_state`, and `reply_path` from the newest recorder pass.
Missing dispatch evidence uses empty strings and `completion_state: "unknown"`.
It computes `work`, `account` and `home` when it reads each worker.
It stores none of these three fields.
`worker_panes.worker_state` supplies `work` as `idle`, `busy` or `unknown`.
`member_account.resume_account` supplies the account label and absolute home path.
Unavailable backend evidence gives `account` the `AccountUnavailable` state and its cause.
That row has no `home` field.

`worker.py list [open|closed|all]` defaults to open panes and parked workers.
`list closed` shows closed panes. `list all` includes uncertain rows too.
The positional filter uses `WorkerFilter`; `--all-parents` replaces the old `--all` flag.
The flag still selects saved dispatches from every parent.
`list all --json --all-parents` needs no caller staff row.
It reads pane evidence for a worker with a park record.
Open and closed filters use current pane evidence, including with `--all-parents`.

Text output has aligned headers: `#`, `Name`, `Account`, `Activity`, `Pane`, `State`, and `Waiting on`.
Activity uses the active dispatch kind, then the worker's role when no dispatch is active.
Waiting on shows live detached run labels.
It shows `-` when the worker has nothing specific to wait for.
JSON includes `waiting_on` for parked workers.
A parked worker shows `parked` in State.
Text rows place open panes first and retain the current order inside each group.
`_worker_pane_state` maps each observed worker to its pane and state words.

| Observed worker | Pane | State |
| --- | --- | --- |
| `OpenWorker` | `open` | `paused` or `exited` from staff, else `busy`, `idle` or `unknown` |
| `StoppedWorker` | `open` | `exited` |
| `ClosedWorker` | `closed` | `-` |
| Any other class | `unknown` | `-`, with its reason |

A row whose pane is not open prints `-` for the account.
Saved dispatch rows print `-` for Pane and use their recorded dispatch state.
`display_cells.machine_column` adds a foreign machine inside the account cell, in parentheses.
A worker uses the machine of its parent's worktree.
`list_workers(as_json=False)` supplies text values without changing JSON fields.
JSON retains its existing row order and schema; only the selected filter removes rows.

## Assignment settings and command files

Pane workers have no option for compaction during a turn.
Codex keeps its own full-window limit.
`commands/unit/direct.md` defines `<LongLivedWorkers/>`.
`docs/direct/repair_rounds.md` references it from `<FixDispatch/>`.
`docs/direct/launch_implementation.md` references it from `<LaunchImplementation/>`.
`docs/direct/early_review.md` defines `<EarlyReviewArm/>` and the early review worker.

### Key files

| File | Purpose |
| --- | --- |
| `scripts/production/worker_admission.py` | Admission, publication and family changes. |
| `scripts/direct/claude_worker.py` | Claude launch and retry. |
| `scripts/herdr/worker_panes.py` | Native worker observation and pane operations. |
| `scripts/production/document_job.py` | Launch, recovery and cleanup for fresh document jobs. |
| `scripts/agents/worker_lifecycle.py` | Lifecycle locks, watchers and event records. |
| `scripts/whoami/worker_usage.py` | Usage store report. |

## Invariants

Staff publication precedes successful assignment delivery.
A family change preserves the fixed staff id, parent, worktree and queued messages.
An uncertain stop does not authorize a replacement source.
A retry preserves the original assignment identity and the saved handoff.
A worker identity file names the fixed staff id.
Saved identity records do not select the next model.
Native policy checks retain a compatible running worker and restart it in place when its policy must change.
Review artifacts identify the pass and lens.
Every worker prompt repeats the Three Gods sentence and the Type Design Contract, directly or through a reference.
Usage reports name unavailable values and incomplete sources without changing the usage store.

## Calibration / gotchas

Worker reuse depends on fixed staff identity, assignment role and availability.
A rename does not authorize name-based replacement of an existing worker.
A missing completion message does not prove that a native turn stops.
Usage weights have dates and can differ between report windows.
`DEFAULT_T_LIVE` is `2026-10-10T18:17:00Z`.
The before window covers the preceding seven days.
Codex edit calls can contain `tools.apply_patch(` inside JavaScript.
Edit detection excludes quoted text.

## Design rules

A conversation retains context between the assignments of one phase in one run.
Each new item or phase starts an empty conversation.
Read-only reviewers and writers have separate access policies.
Checkpointed phases provide the comparison unit for usage reports.
Staff owns worker identity and parent relationships.
Native evidence owns current execution state.

## Incomplete owner evidence

The worker scan records incomplete evidence for each backend. Staff removal refuses an unreadable scan that could include the target worker.
The scan skips a process when the pane proves a different foreground PID or an empty shell.
The scan can exclude a different PID before it reads the foreground owner's conversation.

A unit report records the staff lifecycle and current owner evidence separately. A unit can have a recorded pause or exit while the current owner is unknown. The watchdog preserves the outage and any recovery result when the owner is unknown. A direct resume checks current owner evidence for a unit in a production. Demotion selects a launch mode only after a fresh owner check.

The unit list takes the status and address from the checked owner. It leaves the pane address blank for a standalone owner.
The unit report uses activity from the current record that matches the checked PID, process start, and conversation.
The unit board uses the checked owner for presence.
The board marks an unknown owner as unknown in the summary, Director column, and detail heading.
Census session rows contain no PID or process start.
The board omits command names and shell waits from these rows.
The board shows unknown director work when shell rows indicate possible work and other records do not establish the work state.
The board uses checked owner activity when the census is readable.
It shows idle for explicit registry idle.
It shows unknown director activity when the census is unreadable or the checked evidence does not show activity.
Proved absence remains visible when the census is unreadable.
The live unit ID collection retains unknown units and scan failures.
The inventory reports unreadable placement as unknown.
Worker director lookup checks the staff member's current conversation.
It returns `UnknownUnitDirector` when it cannot establish ownership.
A standalone Claude director needs a recorded process start and matching native identity.
A single proved owner takes precedence over incomplete registry records.
Conflicting owner proofs for the same conversation return `UnknownUnitDirector`.
A missing or unavailable messaging socket does not change proved ownership.
Stall watch checks the unit owner before it reads a pane or retires prompt state. A retained launch alone supplies a candidate.
An empty candidate pane stays unassigned to the unit. The unit's prompt state stays in place when its pane is unassigned or unknown.

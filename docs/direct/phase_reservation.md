# Phase reservations

<PhaseReservationContract>
Coordination applies to all unit work. Each piece of work has one name.
New work usually uses the unit name and the UTC start time, including seconds.
For example, `<unit name>.2026-12-05.12:13:07` is a work name.
When a name already exists, use the next free second.
Open work with an old name keeps its session ID for the checkout.
New phase and ad hoc work in that checkout use the same session ID and the new work ID.
New work in another checkout uses the start time unless that checkout has open work with an old name.
The phase directory stores the name in `berth_work_name` beside the checkout record.
A phase that moves into a worktree keeps the name of the one live reservation that worktree holds.
The worktree then gets no second reservation for the paths its first reservation holds.
The paths a phase claims leave out the commits that the reservation target already has.
A phase instance keeps its name when another instance uses the same phase label.
Checkpoint merge and bound release use the instance in the checkpoint event.
Each style claim keeps the name of the phase instance that acquired it.
A session switch keeps the same name.
If the phase has no name at the switch, its first claim saves the name.

Run `phase_reservation.py migrate-work-names --session-dir <run>` to preview the names of open legacy work.
Use `--staff-file <file>` to read the owners from a copied staff record.
Repeat `--session-dir` for more runs.
Verify the output on a copy, then add `--apply` to save the names.
Open legacy work keeps its name until release.
The command skips phases with missing checkouts and prints their paths.
It reports each refusal and continues with the other phases.
It exits with status 2 if any phase was refused.

Persist exactly one tagged `PhaseReservationState` for each open
phase at `${PHASE_DIR}/delegated_phase_reservation_state.json`. A script verb
makes every state change, atomically; never write or delete this file by hand.
Read it back before the next lifecycle action; the initial state must be
durable before dispatch. The verbs:

| Change | Verb |
| --- | --- |
| Initial state from `/sync board` | `phase_reservation.py enroll --session-dir "${SESSION_DIR}" --phase <id> --board <board_ready\|unconfigured>` |
| First touch to `Active` | The Codex worker hook, or `phase_reservation.py record-active` at <CheckpointCommit/> step 5. It checks only the paths that the merge target does not have. An unreadable target leaves out no path. Many paths go in several checks, and a refusal of one check refuses the record. The reservation keeps the paths of the earlier checks, and the refusal names it. When the target has every change of the phase to its paths since its baseline, the message says so. |
| Lost open phase record | `phase_reservation.py repair --session-dir "${SESSION_DIR}" --phase <id> --repo <repository>` requires a recorder-open phase. It restores `Active` from a live mapped reservation and the phase baseline. Without that mapping, a recorded `Active` reservation in `CHECKPOINT_RELEASED` returns to `enrolled_awaiting_first_touch`. Repair logs and posts the change, then prints `claim`. Other reservation-bearing records stay unchanged. Missing records without a live mapping exit 2 with enroll/claim commands. A finished phase prints `progress_history.py start-phase`. A phase with its own release marker refuses repair. |
| `Active` to pending release | `phase_reservation.py committed --session-dir "${SESSION_DIR}" --phase <id> --commit <checkpoint commit>`; a style ticket adds `--ticket <ticket>`, and the record then also names the ticket and the worktree, so the reservation stays held until that ticket's merge. A pending record without a ticket accepts a later commit while the reservation is `active`. It accepts any other commit only when Berth protects the reservation at exactly that commit. For a commit that the recorded checkpoint contains, the refusal says that no step is needed |
| Bound checkpoint release | `phase_reservation.py release-checkpoint --phase <id> --commit <checkpoint commit>` releases the phase of the calling unit. It exits 0 after a release, and also when the phase was released before. Otherwise it gives the reason and exits 2. A released ad hoc edit keeps no folder, so a second release of it exits 2. |
| Checkpoint merged | `merge_checkpoint.py` makes the same release after the push. If the checkout, or the commit that Berth protects, has later work that the merged commit does not contain, the reservation stays held. The row completes with a warning. The merge of the next checkpoint of the same phase releases the reservation. If that phase has no further checkpoint, run the commands in the warning while the unit run is open. If the phase has no checkout, the row completes with a warning that gives the recovery commands. If the record names a later checkpoint, the reservation belongs to that checkpoint and the row completes. If the checkout does not contain the checkpoint, or Berth cannot read the reservation, the release stops with the reason. |
| Unbound checkpoint release | `phase_reservation.py release` calls `cargo-berth release` under the phase's work name. If `Active` names the requested reservation and the open instance's checkpoint event names `HEAD`, the wrapper writes Pending first. A failed release keeps Pending for the next invocation. The wrapper returns the exit code of Berth: 0 = the reservation has ended, 8 = it stays open for the merge, 9 = it stays open because Berth cannot judge it. A cargo-berth before output contract 7 gives 0 for all three. |
| Missing checkout | For an `Active` record, read the lifecycle from a surviving checkout. For `outstanding` or `released_after_checkpoint`, run the printed `committed` and `clear --released` commands with the protected tip. For `released_without_checkpoint`, run `clear`. For `active`, tell your showrunner and run the orphan retirement command only on its word. Then run `clear`. |
| Held reservation released at ticket merge | `style_ledger.py ticket merge` runs `phase_reservation.py release-held --session-dir <run> --phase <id> --ticket <ticket> --merged <style branch tip>`: it releases an `active` reservation from the recorded worktree at the checkpoint, confirms on the board a release whose protected tip is the checkpoint, or a later commit that descends from it and that the merged commit contains, and clears the record as `clear --released` does; a record not held for that ticket is a no-op, and a moved worktree or an unconfirmed release exits 2 and keeps it |
| Reservation ended, commit on the target | `phase_reservation.py clear --session-dir "${SESSION_DIR}" --phase <id> --repo <checkout>` closes the record without `--released`. Berth must show that the reservation ended, or the board of the phase's own repository must not know it. Git must show the recorded commit on `origin/<target>`, or on the local target and the default branch of `origin` together. A repository with no remote needs only the local target. If the board knows the reservation, the reservation names the target. If not, the target is the one that a claim in the production's repository uses. In other repositories, the command refuses. For an `Active` record, the commit comes from the phase history. When that phase is still open, its checkout must also have no uncommitted change, and `HEAD` must be that commit. For an `Active` record, a Berth release without a checkpoint, or one that proves integration, needs no Git proof and no check of the checkout. For a finished phase, a matching merge receipt also gives the Git proof. Otherwise, without both proofs, the record stays and the refusal gives the reason. If the commit is merged, run `git fetch origin` and repeat. The removal of a checkout always checks the checkout of an open phase with an `Active` record, unless a discard abandoned the reservation. If the history has no checkpoint, `HEAD` must be the protected tip of Berth, if there is one. |
| Pending release confirmed | `phase_reservation.py clear --session-dir "${SESSION_DIR}" --phase <id> --released <checkpoint commit>` leaves `reservation_released` with the commit; the phase leaves edit attribution while its plan review finishes. |
| Inactive state at phase end | `progress_history.py finish-phase --status completed` |
| A finished phase reopened | `progress_history.py start-phase` on that phase id restores its enrolled state from the board answer that `enroll` kept |

Exit 2 means the verb refused the change; it names the state it found and
leaves that state as it is. The domain states and on-disk shapes are:

```json
{"kind":"repository_not_enrolled","phase":"<phase>"}
{"kind":"enrolled_awaiting_first_touch","phase":"<phase>"}
{"kind":"active","active_phase_reservation":{"reservation_id":"<id>","coordination_run_id":"<uuid-v7>","phase":"<phase>","phase_start_head":"<full object id>"}}
{"kind":"checkpoint_committed_awaiting_release_confirmation","checkpoint_release_confirmation_pending":{"reservation_id":"<id>","coordination_run_id":"<uuid-v7>","phase":"<phase>","phase_start_head":"<full object id>","checkpoint_commit":"<full object id>"}}
{"kind":"checkpoint_committed_awaiting_release_confirmation","checkpoint_release_confirmation_pending":{"reservation_id":"<id>","coordination_run_id":"<uuid-v7>","phase":"<phase>","phase_start_head":"<full object id>","checkpoint_commit":"<full object id>","held_for_ticket":"<ticket>","worktree":"<unit worktree>"}}
```

| State | Created only from | Lifecycle |
| --- | --- | --- |
| `RepositoryNotEnrolled` | `/sync board` returning `unconfigured` | Owns no reservation; supplies no release argument. |
| `EnrolledAwaitingFirstTouch` | `/sync board` returning `board_ready` | The registered edit hook still owns first-touch acquisition; supplies no release argument. |
| `Active` | A clear check that acquired or already held the scopes: the Codex worker hook, or the checkpoint backstop for a first touch no hook recorded. A later clear check that names another reservation of the same phase replaces it, as after berth released the recorded one. `repair` may restore it from berth's session map only after the board confirms it is active | Copies the returned reservation and coordination-run ids, phase, and protected phase-start HEAD; supplies a release argument. |
| `CheckpointCommittedAwaitingReleaseConfirmation` | <CheckpointCommit/> step 6 or the unbound `release` wrapper. The wrapper uses the open instance's checkpoint event when its commit matches `HEAD`. | Keeps the active fields and the full checkpoint ID. Resume at release confirmation. For a style ticket, the record also names the ticket and checkout. `release-held` releases that reservation at ticket merge. |

These are
`PhaseReservationState::{RepositoryNotEnrolled,
EnrolledAwaitingFirstTouch, Active(ActivePhaseReservation),
CheckpointCommittedAwaitingReleaseConfirmation(
CheckpointReleaseConfirmationPending)}`. Do not represent any of them as an
absent record or a bare optional value.

`ActivePhaseReservation` is orchestration memory: never reconstruct it from a
marker, rendered prose, or conversation. Only a recorder-open phase can have a lost record.
Finished phases and phases with their own release marker cannot use repair.
Reopening a finished phase removes its release marker with the restored enrolled state.
Use `repair` to restore a lost record.
It reads the berth mapping under the stored work name.
It can recover a legacy reservation that the director held under the session ID.
It confirms `active` on the board, then restores `Active` and logs and posts the repair.
The reservation must belong to the folder in `--repo`. Repair refuses a reservation of another folder and does not change the record.
Repair reads the folder from the berth journal, or from the board if the journal gives none.
If neither gives a folder, repair restores the record.
The phase keeps the folder answer in `reservation_folder.json`. The next edit reads only the later journal events.
The edit hook does not report a lost record for the mapping of another folder.
A phase that waits for its first edit with such a mapping takes no edit and does not hold that reservation.
The edit uses the ad hoc work of its own folder. Berth refuses a claim of the phase there and names the way to start new work.
Without a live mapping, repair resets an `Active` record whose reservation has board status `outstanding` or `released_after_checkpoint`.
The new state is `enrolled_awaiting_first_touch`.
The kept board answer and baselines stay unchanged.
The repair log and board post name the released reservation and its board status.
The reset writes the new state only after the log append and board post succeed.
If either fails, the record stays unchanged and repair prints no `claim` command.
`repair --to <reservation>` replaces the record with that active reservation of the same coordination run.
Its scopes must cover the phase's files list.
When `--repo` names the reservation's worktree and not the phase worktree, the phase moves to that worktree.
That worktree must be a model worktree of the unit, and the phase baseline must be a commit in it.
The worktree change is written just before the record.
Repair prints the phase's `claim` command and returns 0 when the board post succeeds.
Run that command with `--repo` set to a model worktree.
Each checkout, including the unit's home, must have a completed worktree record.
The main checkout must list it on the branch in the record and share its Git common directory.
Its model path must name the unit that owns the run.
Pending release, a release marker, or any other board status prevents this reset.
An unreadable board for either the recorded reservation or a mapped reservation also prevents this reset.
Never supply reservation or run ids by hand.
An existing live record stays unchanged.
`CheckpointReleaseConfirmationPending` is durable proof that the
checkpoint commit succeeded and only release confirmation remains: never create
or reconstruct it from conversation or from `git rev-parse HEAD` read at a later
time, and delete it only after <CheckpointCommit/> validates a successful
release.

An unsuccessful ending applies <RetainPhaseReservation/>. This includes
a cancelled no-diff phase, dispatch or run error, failed checkpoint commit,
every `single` run including a dirty one, user stop, drift refusal, busy ledger,
and failed release. Never invoke release from an error handler, cancellation
path, single-mode completion, run summary, or session cleanup.
</PhaseReservationContract>

<RetainPhaseReservation>
For `Active` or `CheckpointCommittedAwaitingReleaseConfirmation`, leave both the
engine reservation and `${PHASE_DIR}/delegated_phase_reservation_state.json`
intact. Report that the phase stopped before its checkpoint release could be
confirmed and name the recovery action that stopped; retain the reservation id
in durable/internal recovery output even when ordinary user-facing prose omits
tooling ids. Retention is still required when `release` may have died after
appending its checkpoint: only <CheckpointCommit/> step 7 may later confirm that
journalled success from matching outstanding evidence and delete the record.

After the coordination boundary has produced a state, a state file that is
absent, malformed, names another unfinished phase, or disagrees with a validated
claim is lifecycle loss, not non-enrollment: stop and report it. Absence before
that boundary is ordinary and must not be misreported as loss.
`RepositoryNotEnrolled` and `EnrolledAwaitingFirstTouch` require no engine
release.
</RetainPhaseReservation>

<CoordinatePhaseReservation>
Run after phase authorization and task selection, immediately before
<LaunchImplementation/>. It is the only pre-dispatch coordination boundary.
Do not dispatch until this contract reaches one of its four persisted states.

0. On resume, read this phase's state file first. A valid state for this phase
   is authoritative:

   | State | Resume action |
   | --- | --- |
   | `Active`, this phase | Resume without another claim. |
   | Either inactive state, this phase | Resume without an engine mutation; when enrolled, acquisition remains the registered edit hook's. |
   | `CheckpointCommittedAwaitingReleaseConfirmation`, this phase | The checkpoint already committed and only its release confirmation remains: resume at <CheckpointCommit/> step 7 without re-committing, re-claiming, or dispatching. |
   | Either reservation-bearing state, another unfinished phase | A stranded reservation; stop the new dispatch. |

   A completed phase removes its inactive state under <RecordPhaseCompletion/>,
   so no old inactive tag is silently reused for a new phase.
1. When no state exists yet, create `${PHASE_DIR}` and write its `files` list
   from the Work Order's Files field: one repository-relative path per line, a
   trailing `/` covering the tree below it. A phase alone needs no list; with
   two open, it is how a worker's edit finds its phase, so keep each path in
   exactly one phase's list and add a path a worker's refusal names. Then invoke
   the shared `/sync board` entry point once, under <BerthDecisions/>:

   ```sh
   set -o pipefail; cargo-berth board --json | jq -r .status
   ```

   Only the status is read, so the board's long JSON is never saved as tool
   output, and nothing needs deleting. Empty output or a non-zero exit is
   `ledger_unreadable`.

   | Result | Action |
   | --- | --- |
   | `unconfigured` | Persist `RepositoryNotEnrolled` with `phase_reservation.py enroll --board unconfigured` and proceed silently. |
   | `board_ready` | Persist `EnrolledAwaitingFirstTouch` with `phase_reservation.py enroll --board board_ready` and proceed without claiming predicted paths. |
   | `ledger_unreadable` | Stop the run; it is never opt-out. |
   | `busy` | Stop with “the ledger is busy, try again” and the exact board command to rerun; do not retry. |
2. Run `phase_reservation.py claim --session-dir "${SESSION_DIR}" --phase <id> --repo <folder>`.
   Use `--before <reservation id>` to integrate before a holder.
   Use `--after <reservation id>` to integrate after a holder.
   Repeat either option for other holders. The phase integrates after each unnamed holder by default.
   If Berth reports `blocked_by_overlap`, the command retries only when you specify an order.
   If Berth gives a default answer, the command retries even without these options.
   If no holder overlaps, the phase keeps its reservation without an order.
   For an active phase, the refusal prints the `cargo-berth` command. The phase worker runs it in its own session.
   This command saves the name and checkout before the claim.
   In the production's repository, the claim target is the production's merge branch.
   When the document of a child production gives a local branch in `Branch point`, that branch is the target.
   A style production does not use this exception.
   In other repositories, Berth selects the target.
   When the files list supplies no exact files, the first edit claims its paths.
3. The Claude and Codex edit hooks use the stored name of the work in the edited checkout.
   When several pieces of work use the checkout, exactly one files list must cover each path.
   When the checkout has no open work, the first edit opens ad hoc work.
   The unit's next checkpoint in that checkout ends the ad hoc work.
   When Berth released the ad hoc reservation first, `clear --released <checkpoint>` ends the record.
   Berth's protected tip must be that checkpoint or contain it.
   When the ad hoc record waits for its release confirmation, the next edit reads that reservation from Berth.
   An active reservation keeps the record.
   When the reservation is released, outstanding or unknown to Berth, the record names a new claim.
   If the saved work name already holds another active reservation, the record names that one.
   The files list stays, so the next release also checks the earlier files.
   For any other answer, Berth gets no claim and the record stays.
   The edit hook records its reservation as `Active`.
   A path a sibling phase holds can produce `left_unmapped`.
   The hook allows that edit without recording the sibling's reservation.
   A blocked check refuses the edit and keeps the state.
   The worker reports a refusal to the director for <BerthDecisions/>.
   `cargo-berth` can refuse a change with `holder_unread`, because it could not read a worktree that has a reservation.
   The refusal gives the message of `cargo-berth` and the open reservations of that worktree.
   When the unread worktree did not reserve the file, the change is permitted and the answer has an alert.
   The alert names the folder and the error. `cargo-berth` gives it one time in 24 hours for each folder and error.
   The edit hooks and each command of `phase_reservation.py` show this alert, also when a later step refuses the change or stops at a time limit.
   One limit stays: when the time limit ends `cargo-berth` itself after it recorded the alert, the text is lost.
   An alert changes no result. The unit sends it to its showrunner.
   An alert of an unknown kind is shown in one plain line. The alerts of the board show only on the board (`scripts/berth/alerts.py`).
4. The Codex shell hook gives each Bash command to `cargo-berth hook post-tool-use`.
   cargo-berth compares the worktree with its saved fingerprint and claims only changed paths.
   The hook names the worker's work name (`CARGO_BERTH_SESSION_ID`) as the session.
   When cargo-berth sets `berth.stop`, the hook stops the turn with cargo-berth's reason.
   A stop only for an overlap with another holder is a notice, and the worker continues.
   The hook reads the causes in `berth.stop_causes`. For an older cargo-berth without that field, it reads the text.
   The notice has the report of cargo-berth first, then the result of a new check of each changed path.
   A refusal in that check stops the turn, except for a free path beside an overlap. A stop with a cause that the hook does not know also stops it.
   When cargo-berth has nothing to report, the hook claims nothing for a read.
   A newer cargo-berth then sets `berth.stop` to false with no message. An older one exits 0 and prints nothing.
   It still applies the refusals of `check_edit` that need no claim to each new changed path.
   One example is a path that no files list covers.
   It reads the board. When only another worktree holds a changed path, this is an overlap.
   An overlap does not stop the worker, and both changes stay in the file. The hook records no claim and no order.
   The notice names the paths, the holder, its branch and its reservation. The worker sends this to the director.
   The director decides the order with item 2, or with `cargo-berth claim --reservation` for an active phase.
   The next shell command checks these paths again.
   The notice comes again only for a new holder or a holder that released the path and took it again.
   `berth.foreign_held_files` names the changed files that other work protects now.
   The hook also checks such a file when an earlier command checked it, so a file that other work takes later gives a notice.
   An older cargo-berth does not state this list. Then a file that the hook checked before gives no notice.
   This is the same in each repository.
   With a `default_answer` in its `berth.toml`, a `cargo-berth check` that meets another holder is clear.
   The check then records that the first ready checkpoint merges first.
   One notice names the paths, the holders and the order, and the worker continues.
   The edit hooks, `record-active` and `claim` give this notice too.
   With this key, the first claim of a phase records that this work merges after each holder without a requested order.
   The edit hooks and `claim` give one notice of that order too.
   Each notice about files that other work holds has at most `berth_notice_max_chars` characters (`config/production.conf`). A longer one uses a short form.
   The short form names each file that fits with the number of its holders, then the number of the other files.
   A holder that the board does not show for the file is not in this number. A file with no other holder has no number.
   A file also has no number when only a message of cargo-berth names its holders.
   The short form keeps the fixed sentences and the start of a refusal for the free paths. A report of cargo-berth itself has no limit.
   Two exceptions can make the short form longer. A very long worktree path, or an edit in many worktrees: its command is never cut.
   A `holder_unread` refusal: it is never cut, because it tells what to do.
   This command of the short form shows all holders of the files that the worktree reserves or changed:
   `~/.claude/scripts/lib/py ~/.claude/scripts/berth/holders.py --repo <worktree root>`.
   Add file names to see only their holders. The command only reads.
   A path that this worktree and another one hold goes to `cargo-berth check`, which is clear after an order.
   A path that this worktree released and then wrote again also goes there, and the check claims it.
   This applies to a plain, a kept (`--keep-work`) and an abandoned release.
   Known limit: when a claim is released after a command that only read the file, the next shell write to that file gets no claim.
   For a kept or an abandoned release, the board can state the time of the last claim and not of the release.
   A write between that claim and the release then also goes to the check.
   The hook records the content of a released path. A `touch` or a `chmod` that Git does not record makes no claim.
   The first check of a Codex session has no recorded content, so there the change time decides.
   A path whose change time is not readable also gets a check at the next shell command.
   When the board is not readable, each new changed path goes to `cargo-berth check`.
   When any other response has no `berth.stop`, the hook runs the earlier `git status` and `check_edit` check.
   A refusal of that check stops the turn. An overlap is a notice here too.
   When `cargo-berth check` refuses a group of paths for an overlap, its free paths get one more check, which claims them.
   When that check is not clear, the notice names these paths and the reason, and the turn continues.
   Both berth hooks set `CARGO_BERTH_NO_REMOTE_READ=1` for each cargo-berth command that they start, so none makes a network read. Set it nowhere else: the merge and a release by hand need that read.
   Codex ends each berth hook after 30 seconds. The edit hook ends its steps after 25 seconds and refuses the edit.
   For a Claude edit, the edit hook has 90 seconds.
   Wait one minute, then make the same edit again. The same edit records a claim that the limit left unrecorded.
   The shell hook also ends its steps after 25 seconds and tells the worker.
   The next shell command does the check again. After a fault in its check, the hook does the same and names the fault.
   For this, the hook clears its record of the checked paths. This clear has a limit of 2 seconds.
   When this clear does not end or fails, the text says that the next command can skip a file.
   A failed write of the record after the check gives the same text.
   The worker gets the answer of cargo-berth in each case, and a stop stays a stop.
   At this limit, cargo-berth can hold a claim that the run state does not record.
   That claim is valid. The next check that asks cargo-berth finds it under the work name, records it and makes no second claim.
   When no check asks, the checkpoint finds and records it the same way.
   The shell hook needs separate registration.
5. Use the checkpoint commands for full drift and release.
   These commands select the work name and the recorded reservation.
   Legacy work uses its original Berth key until release.
   Release removes the name from the unit's allocation list.
6. Run a probe of phase or berth state only with
   `~/.claude/scripts/lib/py ~/.claude/scripts/direct/closed_copy.py --session-dir <run> --repo <repo> -- <program>`.
   The probe reads the real paths. Its writes end with it and change no live run.
   `phase_reservation.py` from a worktree refuses a live run folder and its phase folders outside the closed copy. The refusal gives the correct command.
</CoordinatePhaseReservation>

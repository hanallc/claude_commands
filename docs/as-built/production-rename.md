# Unit, showrunner, and producer rename

`agents rename OLD NEW` renames a unit, showrunner, producer, or worker.
See "Producer rename" for the producer steps.
The staff record supplies the current name, parent, document, worktree, and native session.
The command keeps the staff ID.
It repairs displays through the row's current native session.
It keeps panes that run another session.

The command accepts a staff ID, `showrunner/name`, or a bare name.
A bare name first selects the calling showrunner or its own units.
If none matches, the command searches all showrunner, unit, and worker rows.
Several matches require a staff ID or `showrunner/name`.
A same-name request repairs differing displays.
A completed rerun prints `unchanged`.
An unavailable display produces an anomaly line and a successful exit.

## Optional document and branch move

Use `--to-doc <path>` and `--to-branch <name>` to confirm a showrunner document and branch move.
Without these options, the command checks the document file name and merge branch for the current showrunner name.
It replaces whole name parts bounded by the start, the end, `-`, `_`, or `.`.
A match prints the suggested document path, branch, and command. Exit 3 means the command made no changes.
Without a match, the command renames the showrunner and keeps both names.
Run the printed command on the document's machine after the user confirms with `yes`.
On `no`, stop without changes.
The target document must remain inside the current Git checkout.
The command reads the current branch from the checkout that holds a legacy document.
For an enrolled document, it reads the merge branch from the production document and checks the integration checkout.
It reads the document path from staff.
It creates no rename journal.
It does not read or change legacy `rename.json` or `rename_unit.json` files.

1. Validate the requested name, document destination, and branch against current staff, files, and Git.
2. Change the staff name.
3. Move the document without changing its text.
4. Repair the Git index from its current source or destination entry.
5. Publish the new document path through `staff.set_doc`.
6. Rename the current branch with `git branch -m`.
7. Repair the session and display names.

Run the same command again after an interruption.
Staff supplies the current document path and name on each invocation.
When the source file moved before publication, the explicit destination and Git index identify the remaining work.
The index supplies the staged blob and file mode.
Recovery preserves staged and unstaged edits separately.
The command adds the destination index entry before it removes the source entry.
A missing source file does not require a saved checksum or step number.
The command reads the branch again before it changes the branch.
A completed document or branch step needs no repeated write.

A missing source does not permit an unrelated destination.
Recovery checks the destination against the Git tree and the current index.
Matching source and destination index entries identify an interrupted index update.
A staged Git rename identifies a completed move after source index removal.
A destination collision preserves the files and staff.
A target branch collision preserves the existing branch.
A wrapped document stays wrapped.
A completed retry changes no document, staff, or Git bytes or timestamps.
The showrunner path creates no commit and makes no push.
Legacy state removal remains a separate action after recovery.

## Unit branch move

Units accept `--to-branch <name>` without `--to-doc`.
`agents rename handler handler --to-branch cargo-liner-handler` changes only the branch.
A changed unit name also changes the matching folder suffix.
The explicit branch replaces the branch suffix change.
The rename keeps directors, workers, and their commands running.
A rename marker gives the tab its new sort position.
A label repair or tab restore keeps its saved position.

1. Read the current worktree from staff and the branch from Git.
2. Prepare the folder move through the shared unit move API.
3. Change the staff name and repair the displays.
4. Send the director and each worker one rename notice.
5. Move the folder and branch when current process evidence shows an idle worktree.
6. Push the target branch with an explicit refspec and `--set-upstream`.

A busy worktree keeps its folder and branch.
A later idle rerun finishes the pending movement.
The shared folder move state retains its existing recovery responsibilities.
The notice file contains a delivery key and pending recipient IDs.
It does not supply names or file paths.
Messages use the current staff name at delivery.
A second name change prepares all members with a new delivery key.
An interrupted rename can retry with either earlier notice file format.
A rerun prefers the caller's former name over a suffix inferred from the parent and branch.
The folder suffix and branch suffix change independently.
A custom branch without the former suffix stays unchanged.
A message timeout keeps that recipient pending and does not prevent later messages or movement.
The command removes completed notice state.

Use `unit_move.py move-folder` to move a checkout without a rename.
See `unit-rename.md` for a unit folder move.

## Showrunner folder move

Use `unit_move.py move-folder --unit <staff id> --to <path>` for a linked showrunner checkout.
The destination is `~/worktrees/<repo>/<name>/worktree`.
The command refuses an enrolled showrunner because it launches from the main checkout.
The command also refuses run paths inside the old checkout.
The command finds the old checkout from the production document path in staff.

1. Stop the native session through the shared restart code.
2. Disable the timers that match the showrunner by name or target.
3. Rename the Claude transcript and session temp folders to the project name for the new checkout.
4. Prepare to rebind the admission receipt if it exists.
5. Move the linked checkout with the checked rename of `worktrees.py`, then repair Git.
6. Publish the new document path through `staff.set_doc`.
7. Complete the admission receipt rebind if one was prepared.
8. Resume the same native session on the same account.
9. Restore the prior timer state.

The production document moves with the checkout and keeps the same bytes.
The command preserves the files and links in the showrunner state folder.
The command preserves the timer configuration.
The shared restart code finds the launch folder from the document path in staff.
The old checkout path is absent after a successful move.
On failure, the command restores the checkout, project folders, and records.
The command then resumes the session in the old folder.
The command reports the records it restores.
If the command stopped after the checkout move, run it again. It repairs Git and completes the move.
It then prints an anomaly line, because the earlier run can leave the session stopped and the timers disabled.
The line gives the restart command and one `notifier.sh resume` command for each disabled timer, but not for a paused timer.
No record tells who disabled a timer. The line can thus name a timer that someone stopped on purpose.

## Producer rename

`agents rename OLD NEW` on a producer moves its document folder `<producer_folder_root>/OLD` to `<producer_folder_root>/NEW`.
A document folder with another name stays in place.
The command refuses the List producer, a remote producer, a pending admission, and a destination that exists.

1. Write the rename journal with the folders, the live state, and one notice key.
2. Stop the native session through the shared restart code.
3. Rename the Claude transcript and session temp folders to the project name for the new folder.
4. Move the document folder with one rename.
5. Publish the new document and worktree paths through `staff.set_doc` and `staff.set_worktree`.
6. Change the staff name through `staff.rename`. The row keeps the old name as a former name.
7. Repair the session and display names.
8. Change each vault line that has the full old path `<producer_folder_root name>/OLD/`, for example `hanadocs/OLD/`. The command also reads untracked files. It does not read ignored files.
9. Start the same conversation in the new folder if it was live.
10. Send the renamed session one list with these groups in order.
    - Tracked `~/.claude` files that contain the old name as a whole word.
    - Text files in the producer's current document folder that contain the exact old name. The search includes untracked files and skips ignored files. It requires a Git repository. Paths start at the document folder.
    - Other tracked vault files that link to the old folder by its vault path `OLD/`.

    The message asks the session to correct the files, but not a file that records history.
11. Send each live session one "OLD is now NEW" message with the notice key.
12. Look for the full old path again. If a file still has it, list the file, keep the journal, and fail. If not, print the number of changed lines.

When the producer runs the command in its own session, the stop in step 2 would end that command.
So that session writes the journal, starts the same command in a detached process through `stop_resume.detach`, and prints the log path.
The detached process has no session id, and it does steps 2 to 12.
The conversation files move and keep the same bytes.
Run the same command again after an interruption. The journal and the folders show the steps that remain.
The renamed session corrects the listed files in its own commit. The command changes no other text: not the bare name, and no text in the `~/.claude` repository.
`vault_save.py` reads the producer folders from the staff document paths, so a moved folder keeps its media rules.

## Workers

A worker rename retains its staff ID, current conversation, parent, and backend.
The existing `staff.rename` writer calls `Herdr.retitle_row` for workers.
It renames proved worker panes and keeps their shared tab and workspace names.
An unavailable display produces one anomaly line after the staff rename.

## Scope and tests

Timers and stores retain their staff IDs during a rename.
A rename preserves document text, plan headers, prose, marks, and history.
Membership comes from staff parent relationships.
Folder-only moves use `unit_move.py move-folder --unit <staff id> --to <path>`.

The tests use private staff records, temporary repositories, and fake sessions.
They cover display repair, document moves, retained edits, index recovery, branch collisions, and an interrupted staff publication.
A legacy journal cannot change the result of a new rename.

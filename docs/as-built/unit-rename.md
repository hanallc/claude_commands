# Unit rename

`agents rename OLD NEW` renames one staff unit.
The command reads the unit from its staff row.
Use a staff id, `showrunner/name`, or a unique name; see `production-rename.md`.
It keeps the staff id, current session, parent, and recorded role.
A rename sets the staff name and the display labels before it moves the folder.
A same-name request sets the session, tab, and pane names to the staff name.
A finished rename prints `unchanged`.

## Former names

A unit, producer, or showrunner row keeps its former names in order from oldest to newest.
Older rows without a saved history start with an empty history.
Admission and rename refuse a new name that matches another row's former name.
This comparison ignores case.
The staff row records the previous name even if another row still uses it.
A `send.py` send to a name that matches only a former name fails with "<old> is now <new>; send to <new>".
This also applies when the other machine does not answer; see `message-clarity.md`.

For a rename that predates this record, run `scripts/lib/py scripts/production/staff.py add-former-name <staff id> --name=<former name>`.
The staff id names a unit, producer, or showrunner.
The staff owner writes the name under the staff lock.
The command refuses names that another row holds and leaves a repeat request unchanged.
For multiple backfills, enter the newest former name first.

## Worker name migration

Run `agents rename OWNER OWNER` once per owner at deploy.
Use the existing rename command without a new program or an all-owner option.
The command checks direct worker rows of that unit or showrunner.
A dashed role from staff.WORKER_ROLES keeps its full name and optional trailing digits.
For example, the bare names can be astra-designer or astra-reviewer1481574.
Other workers use the last name component as the bare name.
The preceding prefix must equal the owner name or end with `-<owner name>`.
For example, `cargo-liner-handler-review4` under `handler` becomes `review4`.

Without a bare twin, the command sets an open agent's name and its pane label before the staff name.
It also sets a retained shell pane's label before the staff name.
It then writes the bare name through the existing staff rename path.
It keeps the worker's fixed ID, native conversation, and parent.
The pane label still comes from `agent_name(owner, worker)`.
A rerun after either label step completes the staff rename.
The bare row can then find its retained shell pane.

Only OpenWorker, StoppedWorker, or ClosedWorker evidence permits the staff rename without a bare twin.
Other observations retain the qualified staff name and the existing pane label.
One kept line names the row and gives the evidence reason.
A later run with recovered evidence completes the label and staff rename.
The shared pane readers retain their existing evidence diagnostics.

When a bare twin exists, the old qualified row must have a closed pane and no active dispatch.
The command then uses the existing worker end path to remove the old row.
An open pane, a retained shell pane, or an active dispatch keeps both rows.
One line names both rows and the reason.
Unavailable evidence also keeps both rows.
A StaffRefused exception from worker.end keeps both rows.
One line names both rows and includes the refusal text.
The command continues with later workers and owner displays.

A prefix such as `widget-enhancements` does not end with the current owner name `widget`.
The command keeps `widget-enhancements-impl` and prints `/agents rename <id> impl`.
A repeated run changes no completed row.
It repeats the same explanation for an unresolved row and prints `unchanged` when nothing changes.

## Director rename

A new-name rename changes the staff name and sets the displays.
It reads the folder from staff and the branch from Git.
The staff row's folder is the unit's home, whatever its short name.
The home branch becomes `<new name>`, the branch that a new unit gets.
`--to-branch NAME` sets that branch instead.
A rename to the same name keeps the branch; `rename U U --to-branch U` repairs a home branch off the rule.
A home that is a main working tree keeps its branch.
In the managed layout, the checkout keeps its short name under the new unit folder.
In the legacy layout, the command replaces a trailing `-<old name>` in the folder name with `-<new name>` and keeps the parent folder.
An unmatched legacy folder name stays unchanged and prints one `anomaly:` line.

A rename never stops or restarts the director, its workers, or their commands.
The Claude project and session temp folders that the live director uses keep their old paths.
The next resume moves its conversation to the new checkout's project folder.
The idle shell of the director's saved pane does not delay the move.
Before the move, the pending rename record saves whether the director runs.
If the director runs, the command prints this line as soon as the folder moves, before the branch push.

```text
<name>: the folder moved while its session runs; when it is idle, run agents restart --all --only <staff id>
```

If the push fails, the caller still sees the restart line.
A retry of an unfinished rename can print the line again.
An incomplete or unreadable session list does not cancel the saved restart request.
The retry cancels the request only if it proves that the director stopped or started again in the new folder.
A completed rename prints no restart line on a retry.
If both paths have real project or temp folders, a unit rename keeps both folders in place.
If the move fails or the command defers it before the folder moves, each member gets the new name.
The name message tells each member to continue the current work.
When the folder moves with a live director, the director and each worker get one move message.
They get it even if they already received the name message.
The move message gives the new name and both paths.
Use the new path for each command and each file.
Do not create the old folder again.
The message tells each member to continue its work in the new folder.
Only the director needs a restart, and the message gives its command.
The agent that ran the rename runs that command once, while the director is idle.
The message says that a director whose session already started in the new folder needs no restart.
Without `--all`, `agents restart --only` leaves a live director running and returns a nonzero status.
No member restarts its own session.
If the director ran the rename, it asks its showrunner to run the command.
It also asks its showrunner if no restart came when its current work ends.
The command uses the shared send path and stable staff IDs.
The sender is `agents rename`.
The name and move messages use different delivery keys.
The notice file keeps the move message, its key, and the pending recipient IDs for each retry.
A second name change prepares all members again with a new delivery key.
Each member receives the final name, including members that received an earlier name.
The command removes this file when no message or folder move remains.
Document moves use current staff, files, and Git evidence.
The command ignores legacy rename journals.
One message timeout prints one anomaly line and keeps that recipient pending.
The command still sends the message to the other recipients.
The send path can queue a message for a stopped member.
A message key prevents duplicate delivery if the command stops before it saves the delivery result.

The renamed tab loses its saved position and sorts as a new tab among its siblings.
Other tabs keep their saved order.
The layout retains the tab's staff ID and terminal binding.
The rename path saves a marker before it changes the staff name.
A label repair, tab restore, or title hook keeps the saved position.
A saved marker lets a rerun finish the sort after an interruption or a layout save failure.
The command removes the marker only after it saves the new order.

The folder and branch move while copies run or wait in the build queue.
A copies run releases the source checkout after it saves its snapshot.
The rename uses the release record for detached copies.
The command keeps the folder and branch while a copy takes its snapshot.
The live director and its child processes do not delay the move.
Other active processes and detached runs still defer the move.
The command verifies the supervisor for each detached run that it checks.
It prints one line when it defers the move.
The pending move remains saved.
A rerun after the work ends moves the folder and branch and writes the staff location.
The new branch goes to origin at the selected tip.
The old branch stays on origin for pending merge work.
A waiting build keeps its queue place.
A running build finishes in its copy and reports its result.
Numbered copies retain their paths.
A stopped session stays stopped.
A retry reports stopped rows and keeps them stopped.
A director that was not running gets one `was already stopped` line with its `agents restart --only` command.
Idle workers get one count line: `<n> idle workers not running; a dispatch resumes them`.
Git command limits come from `config/production.conf` at use.
A finished rerun prints one `unchanged` line.

The rename updates saved List unit names and unit queue phase references.
List owners retain their fixed staff IDs.
The rename converts a legacy owner name to the fixed staff ID when the name identifies one row.
It also converts queued name addresses to the fixed staff ID.
Held messages keep their staff ID or conversation ID.
The rename notice record retains the old name until the saved references are repaired.

Use `unit_move.py move-folder --unit <staff id> --to <path>` to move only the folder.
The command stops the live unit, moves the worktree, updates staff, and resumes the same session.
The command refuses an occupied destination unless it can verify the checkout there as the unit's checkout.
A pending rename or a concurrent row operation prevents a folder move.
An open phase can continue after the move if its run records are outside the checkout.
The managed move removes the old checkout, lease, and lock names.
It also clears the old build output name when it can move or remove the output.
It reports the path of a nonempty output that it must keep.
Staff supplies the new folder for runs, panes, recovery, and resume.
The managed move record supplies the new path for a saved launch folder.
Claude transcripts and Codex threads keep their native IDs.
The managed move renames Claude transcript and session temp folders to the project name for the new checkout.
The temp roots are `<session root>/<shown name>/unit/tmp/claude-<uid>` and `/tmp/claude-<uid>`.
A session that started before List 5699 has its temp root at `<session root>/<shown name>/claude-<uid>`.
Each temp folder retains its session IDs, scratchpads, and task output.
A unit rename keeps the session temp root for the shown name at its original path.
Before the first rename, the move checks all destinations and checks for live sessions that can use the folders.
It also checks for a working directory or an open file in an old temp folder.
For a process that uses an old temp folder, the refusal gives the PID and path.
The move refuses a real folder at the destination and replaces a destination link to the source.
Earlier links at the source stay in place.
A root with no old project folder needs no move.
A failed rename reports the path and restores earlier renames and replaced links in reverse order.
The shared restart path can resume a live unit without an older launch record.

For a showrunner folder move, staff supplies the document path and Git supplies its checkout.
The move updates the staff document path and preserves the production document and the showrunner state folder.
See `production-rename.md` for the showrunner move steps.

## Tests

`scripts/agents/test_shutdown_cli_rename.py` covers row names, display repair, live messages, deferred moves, and idle recovery.
The `test_unit_move.py` module covers interruption recovery across the folder and branch operations.
The `test_herdr.py` module covers the new tab position and the saved order of other tabs.
Tests use private staff records, private processes, and fake sessions and terminals.

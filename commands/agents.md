---
description: Show, pause, exit, resume, clone, retire, rename, move, reboot, restart, or stop sessions. Remove strays, transfer sessions, add producers, and set models.
argument-hint: 'help | status [ACCOUNT] [--json] [--here] | pause NAME [--finish-step] [--keep-workers] --why TEXT | exit NAME [--finish-step] --why TEXT | pause --production SHOWRUNNER [--except UNIT ...] [--finish-step] [--keep-workers] --why TEXT | resume NAME [--why TEXT] [--to ACCOUNT] | resume PRODUCER --resend-opening-prompt | resume --production SHOWRUNNER | clone NAME NEW_NAME | retire NAME [--to PRODUCER] [--duty-to STAFF | --duty-to DUTY=STAFF ...] | duty list | duty move DUTY --to STAFF | delivery check | rename OLD NEW [--to-doc PATH] [--to-branch NAME] | move SESSION_OR_GROUP ACCOUNT [--dry-run] [--why TEXT] | stop-move GROUP | reboot [--dry-run] | restart [ACCOUNT] [--all] [--dry-run] [--only ID[,ID...]] [--here] | restart-one STAFF_ID --why REASON | stop SESSION [--dry-run] | stop --all [--dry-run] [--only ID[,ID...]] [--account ACCOUNT] | remove-stray NAME SESSION | transfer NAME | cast SESSION producer [NAME] [--job TEXT] [--dry-run] | cast SESSION unit [NAME] --showrunner SHOWRUNNER [--plan PATH] [--unit-type direct|merge|style] [--dry-run] | promote UNIT [NEW_NAME] [--doc PATH] [--log PATH] [--dry-run] | demote SHOWRUNNER [--plan PATH] [--port N] [--unit-type direct|merge|style] [--dry-run] | add-producer NAME [--job TEXT] | set-model ROLE MODEL [EFFORT]'
---

Use the `agents` program.

- `agents help`: show the usage. `agents` without arguments prints the same text.
- `agents status [ACCOUNT] [--json] [--here]`: show live sessions. `--here` selects this machine.
  Without an account, status includes Codex roles on both machines.
  On natedev, the command shows local account labels (`codexN`) and Codex home folders for the Mac.
  On the Mac, the command shows Codex home folders for both machines.
  Use `agents status codexN` on natedev to list only local sessions for that account.
- Use `agents pause NAME [--keep-workers] --why TEXT` to pause a unit or a producer or showrunner tree.
  Each director finishes its turn and holds at the prompt. The workers stop by default.
- `agents exit NAME --why TEXT`: stop the director and its workers. Keep their staff rows, tabs, and shells.
- Add `--finish-step` to pause or exit after the workers finish their current tasks.
- Use `agents pause --production SHOWRUNNER [--except UNIT ...] [--keep-workers] --why TEXT` to select a production.
- Add `--keep-workers` to let the workers continue during the pause.
  When nate asks in his own words for a pause where the workers continue, use `--keep-workers` without a question to him.
  For a Codex director, the command refuses `--keep-workers` and offers the default pause.
  A production pause reports each refusal and pauses the other selected directors.
- A pause of a session, a unit or the studio changes no List item: not its state, not its Paused mark, not its ETA status. The Paused mark is for one item that its owner sets aside for other work.
- Use `agents resume --production SHOWRUNNER` to resume its units.
- `agents resume NAME [--why TEXT] [--to ACCOUNT]`: resume a staff name, staff id, launch reference, or native session id.
  Resume the parent of a paused tree to resume its members.
  A Codex showrunner or unit resumes on its own selected account or the current `workers` account, also when `--to` names a different account.
- Use `agents clone NAME NEW_NAME` to fork a live Claude or Codex session beside its source tab.
- Use `agents rename OLD NEW [--to-doc PATH] [--to-branch NAME]` to rename a staff member.
- Use `agents move SESSION_OR_GROUP ACCOUNT [--dry-run] [--why TEXT]` to move Claude sessions to a numbered account.
  With a Codex worker, name the Codex account that the `workers` role uses.
  For a worker with an open change between Claude and Codex, name an account of the new program to finish the change.
  An account of the old program cancels a change that did not start to stop the worker.
- Use `agents stop-move GROUP` to stop a running move of `units`, `showrunners`, or `producers`.
- Use `agents retire NAME` to remove the staff record and tab. For an active unit, the command also starts checkout cleanup. It keeps conversation files.
  Before it transfers duties, the command checks the active checkout, its processes, and the registered mirrors.
  For a local checkout on natedev, the command checks the Mac only if a registered mirror of the unit uses the Mac.
  Update `copies.py` on the named host if the mirror check reports a usage error.
  A second remote retirement of the same unit from this machine waits without a time limit and then reads the staff record again.
  If a remote retirement reply is missing, run the command again with the same staff ID.
  The command uses the staff receipt to find the worktree host and its cleanup journal.
  Retirement keeps the forwarding journal when it cannot confirm the result of remote changes.
  After staff removal, retirement exits with status 0 and keeps the cleanup journal if a live process or mirror blocks cleanup.
  For a showrunner, retire or transfer its units first. Detach or retire its child showrunners first.
  Use a staff ID when a unit and a showrunner have the same name.
  The command checks and removes old retired unit records before it retires the showrunner.
  Close any pane the command names in an ownership refusal. Then retire the showrunner again.
  It stops the showrunner's workers and removes their records. It keeps the document and merge branch.
- Use `agents retire STAFF_ID` to remove an old retired unit record. The command checks each branch tip and keeps the Git refs and folders.
- Use `agents duty list` to show the holder of each duty.
- Use `agents duty move DUTY --to STAFF` to assign a duty to an active unit, showrunner, or producer. Only a showrunner can hold `sample-alert-message-agent`. Only a producer can hold `missing-agent-questions`.
  Only a unit on Claude can hold `claude-delivery`. Only a unit on Codex can hold `codex-delivery`.
  The holder keeps its family. `set-model` refuses a model of the other family for the holder, and a role change leaves it out.
  `agents exit` of the holder prints that urgent mail waits.
  Supply a staff ID or unique name. An exited member cannot receive duties.
  Use `--duty-to STAFF` when you retire a holder. That member gets all its duties.
  Use `--duty-to DUTY=STAFF` for one duty, and give the option again for each other duty. No duty moves if one recipient is refused.
- Use `agents delivery check` on natedev to check the holders of `claude-delivery` and `codex-delivery`.
  For Claude, it proves the holder, its family, its live process and its listener. `cargo-courier listen --check` proves the listener.
  The present `cargo-courier` does not have this command yet, so Claude is "not ready".
  For Codex, it proves the holder, its family and its live process. It does not prove a listener.
  It prints one line for each family, and the repair command when there is one. It exits 0 only when both families pass.
  If the staff record is not valid, for example with two holders of one duty, it prints only that fault and exits 2.
- Run `agents reboot [--dry-run]` from a terminal outside Herdr. See Reboot below.
- `agents restart [ACCOUNT] [--all] [--dry-run] [--only ID[,ID...]] [--here]`: restore saved rows or restart local live rows with `--all`.
- Use `agents restart-one STAFF_ID --why REASON` to restart one idle local agent in its current pane.
- `agents stop SESSION [--dry-run]`: stop the session and its workers. Keep their rows, conversations, and panes at the shell.
  A stop of a closed worker ends its open passes as canceled.
  SESSION can be a staff path, such as `assembly/fix2` or `hana/assembly/fix2`. A unit path stops the unit and its workers.
  A path that matches no staff row goes to the native session stop, which can match a saved session name such as `review/x`.
  A path that matches more than one staff row stops nothing.
- `agents stop --all [--dry-run]`: save the live local staff rows, then stop them without a restart.
- `agents remove-stray NAME SESSION`: remove a stray producer conversation on this machine.
- `agents transfer NAME`: give the producer role NAME to the session that runs the command.

## Clone a session

Run the command on the source session's machine.
Use its staff name, saved launch name, staff ID, or native session ID.
The source must have one proved Herdr pane.
Show the current model and effort in that pane.
For Codex, include Model with Reasoning in the status line.
The clone uses the source folder and account.
Its opening prompt names both sessions.
Send messages to the clone by its new name.

## Make a live session a producer

Use `agents cast SESSION producer [NAME] [--job TEXT] [--dry-run]`.
Give the Herdr tab name or a native Claude or Codex session ID.
The tab name supplies the default producer name. Supply NAME with a session ID.
Use `--dry-run` to see the session, profile, account and README path without changes.
Use `--job` to give the producer a job in its README.

The command saves the live model and effort in the producer row before it registers the producer.
It stops the session and resumes the same conversation on the role account.
Codex uses the workers account. Claude uses the producer account.
If that account lacks the Claude transcript, move the session first.
Repeat the command with the same options after an interruption.

## Make a live session a unit

Use `agents cast SESSION unit [NAME] --showrunner SHOWRUNNER [--plan PATH] [--unit-type direct|merge|style] [--dry-run]`.
Give the Herdr tab title or a Claude or Codex session ID. Supply NAME with an ID.
The tab title supplies the default name.
Wait for the session to finish its turn and close any form.
The session must use the production repository.
Use `--dry-run` to check the unit settings before the session stops.
The cast saves the live model and effort in the named unit profile. The default unit profile stays the same.
The same conversation resumes in its folder on the units account.
A new unit defaults to `direct`. Without `--unit-type`, an existing unit keeps its type.
Without a plan, a new unit waits on standby.

If the showrunner has a plan, commit it on the merge branch and push the branch first.
Pass the path with `--plan`. Remove any transferred phase from its previous unit plan.
Use `/showrunner:transfer_unit` to move an existing unit between showrunners.

## Promote a unit

Use `agents promote UNIT [NEW_NAME] [--doc PATH] [--log PATH] [--dry-run]`.
Run it in a terminal. Use `SHOWRUNNER/UNIT` if several showrunners have a unit with that name.
The unit becomes a child showrunner under its staff parent. Its name stays the same unless you give NEW_NAME.
The command first tries the recorded plan as a production document.
Otherwise, it searches the unit checkout for one valid Markdown production document outside `.git` and `target`.
If several documents qualify, it lists the paths. Select one with `--doc`.
Git must ignore the untracked production document and its untracked log.
The document specifies the merge checkout. Give `--log` relative to the showrunner checkout.

Use `--dry-run` to check the document, folder, account and showrunner profile.
A model row of the unit moves to the showrunner, and the showrunner starts with it. Without one, it starts with the showrunner profile.
The command stops the unit and resumes its conversation on the showrunner account.
It removes the unit type and restores the retained workers.
After an interruption, repeat the same command. The recovery command for a failed start includes the saved unit type.

## Demote a showrunner

Use `agents demote SHOWRUNNER [--plan PATH] [--port N] [--unit-type direct|merge|style] [--dry-run]`.
The child becomes a unit of its staff parent. Its conversation resumes on the units account.
Retire its units and merge their branches first.
The command reads the plan from `.unit.toml`, then the production document's Plan field, then the document itself inside the checkout.
Use `--plan` to select a file inside the child checkout. Relative paths start there.
The command keeps the saved port. Without one, Hana takes the lowest free BRP port in the configured unit range.
Use `--port` to select a port. The type defaults to `direct`.
Use `--dry-run` to check the plan, port, type, branch and worktree.

Repeat the same command after an interruption. A pending demotion keeps its type and stopped notifier for recovery.
The command marks the child document ended and leaves the parent document unchanged.
For a legacy production, it commits the child document on the unit branch.
It removes the notifier, generated prompt and counts cache. It keeps reminders and history.

## Create a producer

Use `agents add-producer NAME [--job TEXT]` to create a producer.
Each producer starts with its profile from `[roles]` in `config/models.conf`. `agents set-model producers` writes the default.

The creation command creates the README if needed and prints the staff ID, account and tab.
It tells the List producer the name, staff ID and job. A repeat in 24 hours sends no second notice.
Repeat the command with the same options after an interruption.

First admission adopts one proved live Claude session or Codex thread with the producer name.
It also checks live agents in matching tabs and panes in `producer_workspace`.
Adoption writes the staff row with that native session. It launches nothing.
Two live sessions cause refusal. An unproved live session also causes refusal.
The refusal names each conflicting session and pane. It writes no staff row.
An empty labeled shell does not count as a live session.
Recovery checks live sessions before it resumes a retained conversation.
Recovery adopts a different proved live session and removes the pending admission record.
Stop selects the producer row's `current_session` when several tabs have the same label.
The Claude session registry proves a plain start without a session ID in its arguments.

After the producer default changes family, run `agents resume NAME` for each producer.
The command changes the program as a member move does. See Set a model.
Claude uses the producers account. Codex uses the workers account. `--to ACCOUNT` selects a different account.
Repeat the command to continue an interrupted change.
If transfer reports a pending admission, run `agents resume NAME` first.

Remove a stray producer with these steps:

1. Run `agents remove-stray NAME SESSION` with the stray session ID.
2. Read the command result.

The command refuses any staff row's `current_session`.
It proves the selected process before it sends a signal.
It closes only the selected pane. Other panes in the tab stay open.
It deletes the selected transcript files across Claude account projects folders with Python.
It removes a producer admission record that matches the session or the proved pane and terminal.
It removes the matching admission record before pane closure and transcript deletion.
It saves the proved cleanup targets before the first change.
A repeated command uses that record to complete failed steps.
It deletes the cleanup record after every step completes.
A repeated command prints `unchanged` when no cleanup record or selected resource remains.

## Set a model

`agents set-model producers sol high` sets the group default. Add `--dry-run` to preview the change.
Add `--member NAME` to select one member. Use a staff ID or `SHOWRUNNER/UNIT` to select a namesake unit.
Add `--account ACCOUNT` to move the member to that account. Without it, the account of its role applies.
Use `agents set-model units --member STAFF_ID --remove-override` to remove the override of a live or test unit.
The member then takes the role default and its program. The command reports the inherited profile.

A producer, showrunner, unit director or worker can change between Claude and Codex.
A worker keeps its open task. A worker with no open task changes at its next task.
The change does not wait for the end of a turn.
A new conversation starts, reads the old one and continues its work. The staff ID, run, worktree and workers stay.
If the new session cannot start, the old session returns with its old model.
On `pending`, run the same command again.
A paused member stays stopped. `agents resume NAME` starts it with the new program.
If a member pauses during the move, `agents resume NAME` finishes the move.
A unit or showrunner then stays paused. Run `agents resume NAME` again to end the pause.

`designer` and `reviewer` save the role default.
The next designer or reviewer job uses the selected profile. An active job keeps its launch profile.
The command reports each session that it cannot update.
Without `--member`, `--account ACCOUNT` saves the role default, selects the account for the role and restarts each live session that uses the default.
Add `--dry-run` to see the sessions that restart. For workers, the account changes for all worker roles.
`--request-id` identifies the request.
Use the same request ID with `--preview-id` to submit or retry a model change.
Use `agents move` to change only the account.

```sh
agents set-model producers sol high --account codex2 --dry-run
```

## Rename or retire a producer

Use `agents rename OLD NEW` to rename a producer.
The command keeps the staff id and the conversation.
It stops the session, moves the document folder to the new name, and starts the same conversation there.
It changes each document line that has the full old folder path, and prints the number of changed lines.
If a file still has the full old path, the command lists the file and fails. Run the same command again.
It sends the renamed session one list of files to correct.
The list includes tracked `~/.claude` files and the producer's own documents that still contain the old name.
The document search needs a Git repository. It includes untracked files and skips ignored files and binary files.
The list also includes other tracked vault files that link to the old folder.
The session does not change a listed file that records history.
A producer that renames itself gets the rest from a detached process; the command prints its log path.
Each live session gets one "OLD is now NEW" message.
It reports the path of the document folder.

Use `agents retire NAME [--to PRODUCER]` to retire a producer.
Close the producer's open questions before you retire it.
Provide `handoff.md` for a real producer with no clone source.
The command retires a test producer in one run without a handoff request.
If the command requests the file, repeat the command after the file exists.
The command stops the conversation and closes its tab before it moves any open List items.
Open List items move to the selected producer or to the List producer by default.
Use `--to` only with a producer whose conversation is live.
The command removes the staff record and the saved pane records. It keeps the conversation files.
A real producer keeps its document folder.
The command removes a test producer's private document folder only if each entry is a regular file named `README.md`, `.gitignore`, or `handoff.md`.
It keeps unsafe or shared folders and prints the path and the reason.
You cannot rename or retire the List producer.

Pause and exit record the time, caller, and reason. The board shows `paused` or `exited`.
Resume removes the record. A paused director receives one continuation message.
Failed continuation delivery restores the pause and returns failure.
A stop dry run prints the selected session and workers without stopping them.
An exited director starts through the shared resume path.
Stop does not save or restore composer drafts.
Resume restores the saved folder and environment.
Codex uses the member's own selected account or the `workers` account. For a Codex showrunner or unit, `--to ACCOUNT` does not change this.
Claude units, showrunners, and producers use their group accounts.
For a Claude unit, showrunner or producer, `--to ACCOUNT` selects a different account. The member keeps it until its group moves.
A registered session without a role uses the account of its saved folder. Other Claude sessions use the units account.
For these sessions, `--to ACCOUNT` overrides the account.
The default reason is `resumed by name`.
Retired units do not appear in active status or the board.
Resume refuses a retired unit and gives the command to remove its record.
When resume selects a running conversation, it prints `unchanged` and returns status 0.
A closed tab uses the existing restore path.
An empty current pane can resume its own saved session.
Resume restores retained workers with their native conversations.
Resume of a worker row with no machine of its own restores that worker under its parent, on the parent's machine, as `worker.py restore` does.
In no-worker mode, resume brings back the director alone and keeps every Codex worker stopped.
The director's resume message then carries the no-worker notice and no worker lines.
Resume of a Codex worker row is refused in no-worker mode.
The short form `resume NAME [--why TEXT] [--to ACCOUNT]` stays available from any directory.

Use a staff id, a staff path, or a unique name for rename.
A bare name first selects the calling showrunner or unit and its direct children.
A unit rename changes the matching folder suffix and sets the home branch to the new unit name. The staff row's folder is the home.
A unit or showrunner rename updates its worker agent names and pane labels to `<new>-<worker>`.
Rename moves a test member's named profile to the new encoded key.
A test showrunner rename also moves qualified unit profiles in the same registry publication.
The profile move requires test kinds for all affected members.
A worker profile uses its staff ID, so rename keeps its key.
Use `--to-branch NAME` for an explicit unit branch. It wins over the rule branch.
Keep OLD and NEW equal to keep the branch and migrate old qualified worker names.
Use `rename U U --to-branch U` to repair a home branch off the rule.
A showrunner document move requires both `--to-doc PATH` and `--to-branch NAME`.
On exit 3, show the suggested document, branch, and command. Ask the user to reply `yes` to confirm.
Run the printed command after `yes`. On `no`, stop without changes.
A worker rename changes proved pane titles and keeps shared tab and workspace names.
Use `agents rename OWNER OWNER` once per owner at deploy to migrate old qualified worker names. It keeps each branch.
A qualified prefix must equal the owner name or end with `-<owner name>`.
A dashed role from staff.WORKER_ROLES keeps its full name and optional trailing digits.
Other names use the last name component as the bare worker name.
Without a bare twin, the migration sets the agent name and pane label before the staff name.
Only OpenWorker, StoppedWorker, or ClosedWorker evidence permits the staff rename.
Other evidence keeps the row and prints its name and evidence reason.
Repeat the command after the evidence recovers.
It ends an old row only when a bare twin exists, its pane is closed, and no dispatch is active.
It keeps other clashes and prints both rows with the reason.
A retirement refusal keeps both rows and prints the refusal text.
The migration then continues with the next worker.
An undecided prefix prints `/agents rename <id> <bare>`.
A repeated run keeps completed changes and reports only unresolved rows.
Retry the same command to complete an interrupted rename.
Show each anomaly and the final output.
See `docs/as-built/production-rename.md` and `docs/as-built/unit-rename.md`.

Move selects a session ID, an exact session name, or a group: `units`, `showrunners`, or `producers`.
It stops each selected session and resumes the same conversation in its local herdr pane on ACCOUNT.
One resume message explains the move and the retained Codex workers. Workers keep their threads.
A group move selects the group's account and moves every live member on another account.
The `producers` move also resumes eligible stopped Claude producers.
`--dry-run` previews the move. `--why` supplies the resume reason.
Each member prints one result line. Show the output unchanged.
Run the command on the machine that holds the session.
For stop or resume alone, use `agents stop SESSION` or `agents resume SESSION --why TEXT`.
See `docs/accounts.md` for account checks and refusals.

Transfer runs in a session that has no staff row, on the producer's machine.
It stops the old conversation and closes its tab. It keeps the row id, the document, and the message queue.
It sets the row's session, account home, and launch folder, then restarts the caller as the producer.
The caller's family must match the producer profile.
A Claude caller must use the producers account, or the showrunners account while the producers group has no selection. The refusal gives the `agents move` command.
After a failure, run the same command again.

Before a power-off, run `agents stop --all`.
After login, run `agents restart`.
Stop and restart select the same live local staff rows, including producers.
Stop saves each row ID before its stop. It starts nothing.
A live session without a staff row prints one anomaly line. Stop does not save it.
Restart keeps only row IDs whose starts fail.
`--only` selects row IDs and leaves other saved rows unchanged.
`stop --all --dry-run` prints each selected row and its position with `would stop and save`.
`restart --dry-run` prints saved rows and identifies live rows outside the saved list.
Both commands change nothing.

Restart with ACCOUNT and `--all` selects live rows on that Claude or Codex account.
Selected rows restart on ACCOUNT.
Each worker matches its own account.
Filtered restarts leave unselected owners and workers unchanged.
A live worker without account evidence prints `NAME: left alone; account unknown` once.
Without `--all`, ACCOUNT filters saved rows by their last session's account.
An unknown ACCOUNT prints one error and returns status 2 before any stop.
Without ACCOUNT, selection and role accounts stay unchanged.
`--only ID[,ID...]` also limits `--all`; ACCOUNT and `--only` must both match.
To restart one live session, use `--all --only ID`; `--only ID` alone starts only a stopped session.
If a stop includes the caller, restart continues in a detached process before the first stop.
The caller prints the restart log path and returns.
Other restarts run in the caller's process.
A row without a saved tab says so on the same line.
One anomaly does not prevent unrelated work.
Stop uses the limits in `config/shutdown.conf`.
See `docs/as-built/shutdown-and-restart.md` and `docs/accounts.md`.

## Restart one idle agent

Use `agents restart-one STAFF_ID --why REASON`.
Supply the active staff row ID and a reason for the restart.
The command resumes the same conversation in its current Herdr pane.

- Exit `0` means that the restart succeeded.
- Exit `1` means that the request is invalid or the restart failed.
- Exit `2` means that the command refused the restart because the agent or a required lock was busy.

## Reboot

`agents reboot` saves and stops the sessions, stops the Herdr server, moves session folders, and restarts the saved sessions.
Run the same command to continue after a failed step.
`agents reboot --dry-run` sizes idle folders and counts live folders that need a size check after the stop.
Read the run logs in `~/.local/state/agents/reboot/`. `latest.log` points to the most recent run.

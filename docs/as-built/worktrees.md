# Worktrees

`worktrees.py make <repo word> <unit> <short-name>` creates a checkout, a branch, and an assigned Cargo output folder.
The checkout's `target` link points to that output folder.
The worktree record stores the unit, short name, and output path.
`merge_checkpoint.py` writes the record of its [gate checkout](merge-gate-and-test-speed.md). This record has no branch and no merge branch, because HEAD is detached and no merge ends the checkout.
See [Build folders](build-folders.md) for the paths, name rules, and move commands.
A make of a removed checkout with a saved record uses the recorded branch.
If that local branch exists, the checkout starts at its current tip and keeps its work.
A make from a fixed commit refuses a branch that moved after the saved make.

The caller session's staff row decides the unit. A worker's row counts as its parent unit's row.
`worktrees.py make` and `make_worktree.sh` refuse a unit name that is not the row's current name.
They refuse a working directory inside the worktree of another staff row.
A session with no staff row makes the typed unit, as before the staff check. For `make_worktree.sh`, the folder guard accepts only a unit name from staff. [Finish](#finish) gives the names that `worktrees.py make` accepts.
A staff file that cannot be read refuses the make.

A managed unit move requires a branch and records it from the destination checkout's HEAD.
The move journal stores this requirement for recovery.
If a managed move stops, resume it with the same `worktrees.py move` command.
The retry completes cleanup at the old checkout and output names before it marks the move finished.
Migration also supports detached checkouts.
`worktrees.py record-branch <path>` updates an existing record from the checkout's current branch.
The command prints the old and new branch names.
It verifies that the checkout belongs to the recorded repository.
It refuses an unrecorded checkout or a detached HEAD.

Landed cleanup reports the checkout and its assigned output for manual review.
A merge runs this scan after main moves, because the scan can take minutes. A failed promotion runs no scan.
It keeps the record until the checkout, its Git registration and its assigned build output are gone.
If the output remains, `end_landed` keeps both branches and prints the command to retry `finish` with the checkout path.
A present tree with no work of its own stays, because a unit can use it before its first commit.
After removal, `end_landed` can end the record even if the tree had no work of its own.
If worktree setup fails, the checkout stays for review.

Worktree creation releases its source lease before it prepares the target link and calls `write_record()`.

## Rename a branch

The unit home in the staff record uses `<unit>`.
Each extra checkout uses `<unit>-<short>`.
Use `worktrees.py rename-branch --check` to review the unit checkouts in the current repository.
Use `worktrees.py rename-branch <path> --check` to review one checkout.
Omit `--check` only when you want to rename that branch.

The command requires a matching repository record and a clean checkout on a branch.
The command refuses a rename if another process holds the publication name, move lock or checkout lock.
A checkpoint gate owner marker also prevents a rename.
The command holds the land queue lock from the row check through the origin step.
It refuses an unreadable or invalid queue or batch.
It also refuses a pending commit on the branch outside main.

Git ignores replacement objects when it checks tips and ancestry.
Each existing target tip must be an ancestor of the current tip.
The command refuses a rename if another worktree uses the source or target branch.
A rebase or bisect in another worktree can reserve the target branch.
Git deletes a local target only if its tip still matches the checked commit.
Git moves the source branch settings to the new name and discards the settings of any local branch it replaces.
The command keeps local-only branches local.

Before each local rename, the command saves a `.rename` file beside the worktree record.
This file includes the exact log line for the rename.
The command uses `origin_deletion` to create and delete origin branches at the checked push URL.
If the new name points to an older ancestor, the command uses a plain fast-forward push to that URL.
If Git rejects the push, the command reports the reason and keeps both origin names.
It checks the exact new tip immediately before it requests deletion of the old name.
The new origin tip must match the local commit.
The command deletes the old name if its tip matches the local commit or is an ancestor of that commit.
The ancestry check for deletion ignores grafts and replacement objects.
If Git cannot confirm ancestry, the command keeps the old name.
A lease prevents deletion if the old tip changes after the check.
Another writer can delete the new name between the check and the deletion.
The command sets the upstream when the new name holds the local commit.
`renamed.log` beside `discarded.log` records the time, names and tips.
The `origin_old` field records the plan from `--check` as `delete`, `keep` or `-` for no old origin name.

Use `rename-branch --check` to see pending renames.
Run the same rename command again after an interruption.
Both the preview and the retry check the checkout, land queue, destination and tips again.
If a pending file lacks `origin_old`, the retry deletes the old name only when the tips match.
The retry repairs the record and adds the log line only if it is missing.
The command removes the pending file after all required steps succeed.

## Finish

`worktrees.py finish <path>` ends a phase worktree after its merge reaches main.
The unused-folder sweep ends each finished worktree with the same function. After a push to main, it does this at once for the worktrees of the merged branches. [Build folders](build-folders.md) gives the rule and the approval.
The sweep keeps a checkout whose HEAD is detached or on another branch than the record names.
Before it removes the checkout, it checks these conditions.

- the checkout has no uncommitted or untracked file;
- the checkout has no ignored file that no build or tool makes again. Only `__pycache__`, `.pytest_cache`, `.direnv` and the `target` link are made again. An unchanged copy of the [settings template](#settings-template-copy) does not keep the checkout;
- the landed-record checks of `end_landed` pass, except the keep of a tree with no work of its own;
- each local, origin and push tip of the branch is on the origin `main` tip, or has [equal changes](#equal-changes-on-main) on it. The sweep accepts equal changes only when HEAD has them;
- `origin_retention` and `branch_keep_reason` permit the branch delete;
- the process scan of `finished_worktrees.py` finds no process in the checkout;
- the build output locks are free;
- no lint copy is in the checkout. For the sweep and for `--discard`, no lint copy is in the build output.
  Only a person who runs `finish` without `--discard` while the checkout exists can remove lint copies from the output.
  A live owner or a read error keeps all copies and the checkout. A file beside the parts that the lint run makes does the same.
  The output must belong to the checkout. If the record names the output of another worktree, a lint copy in it keeps the checkout.
  With `sent.json`, the command checks new files and changes in size, modification time or mode.
  It also checks each file whose change time is later than the list. A fix cannot set that time back.
  With only an owner record, no fix started, or the lint run already began to delete the copy.
  Without either record, the command checks every file.
  The checkout or its HEAD history must contain the same file content at the same path.
  A link must match the checkout link. Other special files keep the copy.
  If a fix deleted a file, the checkout must also lack that path.
- the build output has only [names that a build tool makes](build-folders.md), also with `--discard`. Else the line names the other files. Move them out, then run the command again.

If a process works in the checkout, the command reports `<path> kept: a process works in the checkout: <program> (pid N) in <folder>`.
If the name is unavailable, it says `a program`.
It reports your session first as `your own session (<program>, pid N) in <folder>`.
It adds `, and N more` for other processes.

Only the finish command waits for the move lock. It releases the lock before it repeats all checks.
The command prints `<path>: waits for another worktree command, at most 600 seconds` once.
In `lint.conf`, `disk_cleanup.lock_wait_seconds` sets one limit for the command. `disk_cleanup.lock_retry_seconds` sets the retry interval.
At the limit, the command reports `<path> kept: another worktree command held the move lock for 600 seconds`.
If only the output removal is blocked, the reason starts with `the checkout is removed; its build output stays: `.

Under the checkout lock and before removal, `finish` releases the checkout's Berth reservations and checks the phase records of the owners with open runs.
This includes reservations that only the Berth board lists.
A release error keeps the checkout and its branches. The refusal names the reservation and gives the Berth message.

For a fixed lease, `finish` reports `<folder>: cannot remove a fixed build folder: lease <file> holds machine <machine>, repository <repository>`.
For a configured folder, `finish` reports `<folder>: cannot remove a fixed build folder: the build folder rules configure it`.
If a process holds a lease lock, `finish` reports `the folder or a child holds a lease`.
When both conditions apply, `finish` reports the first refusal that it finds.
In each case, `finish` exits with code 1 and keeps the checkout and its output.

After the checks pass, `finish` takes the checkout publication names and the checkout lock, and releases the reservations.
Then it takes the move lock and checks the ignored files again.
A manual `finish` without `--discard` checks all lint copies again and locks each copy before it removes any.
It verifies each folder identity and removes the copies before it runs `git worktree remove` under all three locks.
A removal error keeps the checkout. The command waits for no lock while it holds another lock.
When the checkout is gone, it deletes `<checkout>.lease.json` and `<checkout>.lock` before it removes the build output.
If the checkout stays, the record names its first branch again.
`finished_output.remove_finished_output` removes the build output.
`make` accepts a unit name that no staff unit has, for example the name of a showrunner. The removal guard approves only the names of staff units.
So the command approves the unit name for one exact folder: the output that the record names, if that output belongs to the path of the ended worktree (`finished_worktrees.unit_name_approval`). All other checks of the guard stay.
The record approves no reserved name (`main`, `ci`, `scratch`) and no machine name with a `per-repository` build folder.
If a record has the unit name `scratch`, or a machine name that no staff unit has, and its build folder exists, `finish` removes the checkout. It exits with code 1 and keeps the build folder, the record and the branches.
`worktrees.py make` asks the guard the same question before it writes anything (`finished_worktrees.checked_paths`). So it refuses each name that `finish` can never end, with the refusal text of the guard.
`make_worktree.sh` uses the same check without the record approval. It accepts only the names of staff units.
The sweep gives no such approval. A folder without a worktree record gets none.
`RecordedUnitNameProofTests` proves these rules in bubblewrap.
`finish_absent_record` checks the branch again and deletes the origin branch, the local branch and its config.
A rerun after a stop continues from the first part that is still present.
If output removal fails, retry `worktrees.py finish <checkout-path>` after you correct the cause.

### Equal changes on main

A cherry-pick or a new merge can put the changes of a branch on main in other commits. Then no tip of the branch is on main, but its work is.
"On main" means "in the history of main", as for a commit that main contains. A change that main took and reverted later is on main.
`equal_changes.on_main` accepts such a tip when each commit of the tip outside main has one of these proofs:

- A commit with one parent: a commit on main outside the history of the tip has the exact same change. The files, the modes, the removed and added lines, 10 context lines, the spaces and the binary content are equal.
  Main has at least as many commits with a change as the branch has. So a branch that makes a change, reverts it and makes it again needs that change two times on main.
  In both commits, the lines that each hunk replaces are at only one place in the old file. If not, the same lines can be a change at another place.
- A merge commit with two parents: Git makes the merge again without folder renames, finds no conflict and gets the same tree. `git show --remerge-diff` makes it, and its new objects go to a temporary folder.
  With folder renames, Git can move a new file or report a conflict about its folder. If the merge has the file in its first folder, the proof accepts the merge.

The proof does not compare the messages of the commits. It does not see a difference that is more than 10 lines away from the change, for example another heading.

All other cases keep the worktree: an empty commit, a commit without a parent, a merge of more than two parents, a shallow repository, a graft file, an `info/attributes` file that is not empty, a `diff` or `merge` setting in the repository config, a Git message or error, and the time limit.
One proof takes at most `git_timeout_seconds` in `copies.conf`. It does not read the Git config of the machine or the user, and it ignores replace refs.
It reads no `.gitattributes` file and no file of the checkout, so each checkout of the repository gives the same answer. A missing object gives no proof.
The proof runs only for a tip outside main. The sweep uses it for its list and for each check before the removal, and such a worktree has its own removal kind `finished-worktree-equal`. `finish` without `--discard` uses it for each branch tip.
If HEAD is on main and another tip has only equal changes, the sweep keeps the worktree. `worktrees.py finish` by hand can end it.
`end_landed`, unit retirement, numbered copies and `make_worktree.sh` do not use it.

### Settings template copy

An ignored `.claude/settings.local.json` does not keep a finished worktree when all of these are true:

- Git reports exactly that path as ignored;
- the file is a regular file and `.claude` is a real folder. A link in either place keeps the worktree;
- the Git blob id of its bytes is the id of a version of `templates/settings_local.json` in the HEAD history of the `~/.claude` checkout.

`settings_template.template_copies` makes this check. It reads the template versions one time for each run.
If the history is shallow or Git cannot read it, the file keeps the worktree.
The rule applies to the sweep and to `worktrees.py finish` without `--discard`, because both end the same finished worktree with the same function.
`finish` takes a branch other than the recorded one only if the checkout has no ignored file that keeps it. There a copy of the template counts as such a file, with and without `--discard`.
Numbered copies, unused outputs and the refusal of a new worktree do not use it.

### Partial ends and exit codes

If the record is gone, run `worktrees.py finish <output-path>` to remove only the remaining build output.
The command checks the output form, checkout absence, removal guard, locks and current use.
It refuses other paths without a record.

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | The command finished the worktree or removed only the requested output. | None. |
| 1 | The command stopped for the printed reason. | Fix the cause, then run finish again. |
| 3 | A pushed branch is not on main. | The line names the holder of the `kept-branches` staff duty. Send the line to that holder through the showrunner. With no holder, the line says so and gives the `agents duty move` command. |
| 4 | The checkout has uncommitted work or ignored files that only it holds. | The producer and the showrunner decide. To drop the work, run `finish --discard`. |

`worktrees.py finish --discard <path>` drops the work: it skips the check of uncommitted files and the check that the branch is on main.
Before it removes anything, it saves the local tip and the origin tip as [Saved commits](#saved-commits) describes. If a tip is not saved, the command stops and removes nothing.
Before it deletes a branch, it writes one line to `discarded.log` in the worktrees state folder: the time, the branch, the local commit and the origin commit.
It prints the hidden ref and the restore command of each saved tip.
It removes the checkout with `git worktree remove --force`, then the build output, the origin branch and the local branch.
All other checks stay: staff use, processes, output locks and other worktrees on the branch.
Only the producer and the showrunner decide to drop work.
`finish --discard` first requests a normal release.
Berth must report the reservation open, with pending paths or with the evidence `not_integrated`, before `finish` requests abandonment.
If the first release only saves the commit and names no pending path, or cannot list them, `finish` requests one more release to get that evidence.
If the branch does not contain the protected commit of the reservation, for example after a rebase, `finish` saves that commit as [Saved commits](#saved-commits) describes and prints its name before it requests abandonment.
If the commit cannot be saved, the reservation stays open, the checkout stays and the message names the commit.
An uncovered target, an unread target, a rewritten target and an unknown Git object keep the checkout.
Berth records the same line as `discarded.log` for its reason. Other release errors keep the checkout.

A clean checkout can be on a branch other than its recorded branch.
Without `--discard`, `finish` adopts that branch only when its tips are on main or have [equal changes](#equal-changes-on-main) there.
With `--discard`, `finish` adopts a branch named `<recorded branch>-<suffix>`.
This checkout's HEAD reflog must show `checkout: moving from <recorded branch> to <branch>`.
If the local tip does not hold the origin tip, the origin branch stays and the command says so.
Open case: a direct switch in this checkout to another worker's published round branch passes these checks.
The exact-path approval for each discard and the `discarded.log` line cover this case.

### Discard a branch without a work folder

Get approval from the producer and the showrunner for each branch. The command does not check these approvals.

Run `worktrees.py finish --discard --repo <word> --branch <name> --tip <commit>`.
Give the full commit ID. Repeat `--tip` when the local branch and the origin branch have different tips.
Give no path. The command refuses an unapproved tip.

The following branches stay in the repository.

- `main` and the default branch of origin.
- A branch that a registered worktree, a worktree record or a Git operation holds.
- A present or parked branch of a unit or test unit on either machine.
- A protected production branch.
- A branch that a rebase reserves with `--update-refs`.
- A branch of a unit in an unfinished merge group.
- A branch whose local or origin tip matches a commit in an unfinished merge group.

A worktree record holds the branch in any of these cases.

- Something exists at the recorded path, including a broken symbolic link.
- Git still registers the path in this repository, even on another branch or with a detached HEAD.
- The record has the stage `MAKING`.

An old record for a missing folder does not hold the branch if Git no longer registers the path and the stage is `DONE`.
The command leaves the record unchanged.

The command stops if it cannot check staff or the merge group.
It saves each approved tip as [Saved commits](#saved-commits) describes, then writes the tips to `discarded.log`.
It deletes the origin branch with a lease. It then deletes the local branch and its settings.
If the local branch appears again, the command keeps its settings.
After an interruption, repeat the command with the same tips.
If both branches are absent, the command requires a verified rescue ref for each approved tip in this repository.

### Saved commits

Each command that deletes a branch saves its commits in Git first, or proves that they are on main. `worktrees.py finish` by hand and the sweep kind `finished-worktree-equal` also accept [equal changes](#equal-changes-on-main) on main.
A saved tip is a hidden ref in the main repository on this machine: `refs/rescue/discarded/<branch>/<first 12 characters of the commit ID>`.
Before the first removal, the command fetches a missing commit by ID, writes the ref and reads the ref and all its objects back.
If this fails, the command stops and keeps the branch and the checkout.
It also stops in a shallow repository or a repository that uses an alternate object store.
To restore a tip, run the printed command in the main repository: `git push origin <id>:refs/heads/<branch>`.
If the origin branch stays with other commits, the printed command is `git branch <branch> <id>`.

| Command | Commits |
| --- | --- |
| `finish <path>`, `tips.py landed`, the merge checkpoint, production wrap, the page of finished branches | On main. The command proves it before the deletion. |
| `finish --discard`, with or without a path | Saved. |
| `delete-branch-only` | Saved. |
| `tips.py push`, for an older round, a replaced tip or a waiting tip | Saved, unless the new commit contains the older one. |
| `delete_origin_branch.py`, for the pull request, release and CI steps | Saved, unless the local `origin/main` history contains them. |
| Unit retirement | Saved, unless the local `origin/main` history contains them. The merge branch alone is no proof. |
| `rename-branch` | The kept tip contains the old tips. |

`worktrees.py make` and `make_worktree.sh` refuse a new worktree while the unit has an idle worktree.
An idle worktree is on the local `origin/main` history, clean and free of processes. A settings file, also an unchanged copy of the template, makes it not idle.
The refusal prints one finish command for each idle worktree.

## Remove

`worktrees.py remove <path>` reports the checkout and its assigned output.
Before the report, `remove` and `remove_named` request normal release for every checkout layout.
A refusal stops the report. Neither command abandons work.
Use `--repo WORD` to select the repository. The command uses the checkout at `<path>` by default.
Give the checkout root. The command refuses main checkouts, including submodule main checkouts.
If the checkout is missing, the command uses its recorded repository by default.
If the checkout and its record are missing, use `--repo WORD` to name the repository where Git registered it.
The command keeps the record while Git registers the worktree, including a detached worktree.
Agent shutdown uses the same review helper for a unit checkout.

A change review row's try folder is the worktree `worktrees.py make <repo> <team> try-C<n>`.
The row's verdict or withdraw calls `remove_named(<team>, "try-C<n>")`.
An empty Producer cell names the list's showrunner. Only a filled cell reads staff, through `change_routing.producer_row`.
It finds the try folder through the worktree records on the local machine and sends it to the same review helper.
A try folder on another machine stays, and its team removes it there.
It keeps a checkout with uncommitted changes or with commits that are on no remote.
For a kept checkout it returns one line with the path, the reason and the `worktrees.py remove` command.
For an error it returns `<path> not removed: <first line of the error>`.
The removal by hand of a try folder also deletes its branch `<team>-try-C<n>`.
Use `worktrees.py finish` for that removal: it proves that the branch, or each of its changes, is on main. With `--discard` and its approvals, it saves the commits first.
`worktrees.py retire <unit>` reports each build folder for the unit.

The removal helper releases the source pair after the checkout is absent.
Production cleanup can also release a pair after removal.
The release requires an absent folder path and a free lock.
A symbolic link in the parent path prevents release.
A held lock leaves both files in place and reports the cause.
The release reports when it removes only part of the pair.
The route continues after a pair release warning.

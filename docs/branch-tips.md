# Pushed tips

Run `scripts/lib/py scripts/worktree/tips.py push <commit>` in a recorded phase worktree.
In a clone without a worktree record, add `--item <short-name>`.
Add `--run <id>` or `--batch <id>` when the tip belongs to that run or batch.
The command prints the new branch, such as `resources-disk-r1`.

Each record gives the branch, commit, unit, staff ID, item, use, time, and origin key.
The records live in `~/.local/state/pushed-tips/` by default.
The SHA-256 hash of the origin key names the ledger file.
Aliases of the same origin use the same file.

The design gives a tip three possible end events.

1. The unit pushes a newer round of the same item.
2. The commit lands on main.
3. The named run or batch ends.

This command handles the first event. It keeps a branch if its origin tip changed or a live use may need it.
If the new commit does not contain the older tip, the command first saves the older tip under a hidden ref and prints the restore command.
[Saved commits](as-built/worktrees.md#saved-commits) describes the ref. If the save fails, the branch stays.
Queue steps of the same unit and steps with no recorded unit can keep a tip.
The command checks saved batch records in the common Git directory and the Git directories of its worktrees.
It keeps the tip if a record names its commit or cannot be read.
The scan protects saved records only in this clone.
A batch that starts after the scan can find its branch gone and refuse that item.
A held copy with the same commit keeps the tip.
If the command cannot read the lease of a held copy, it keeps every tip.
It skips the lock and lease files if the lock is free and the copy folder is absent.
A numbered copy that starts after the use check still runs because deletion removes the origin branch name and the copy holds the commit locally.
`tips.py landed` handles the second event. Each push to main and each retirement start it beside the unused-folder sweep.
It ends each recorded tip whose commit is on origin main, a waiting tip too, by its recorded commit.
A live worktree, a held copy, a running or queued checkpoint, or a batch record keeps the branch.
The queue check does not apply: main holds the commit, so a queue run can still read it.
The deletions run outside the ledger lock, so a unit push does not wait for them.
The same command handles the third event after the second. It reads the record of each run that a recorded tip names.
When the run ended and main does not hold the commit, the branch stays and the command deletes and saves nothing.
It sends one message to the producer of the unit, with the unit, item, run end and number of commits of each branch.
If the unit has no live producer, the holder of the kept-branches duty gets the message.
The producer and the showrunner decide: bring the commits to main, or give up the branch.
The `.reported` file beside the ledger holds the reported branches, so a later check does not report them again.
The next check repeats a send with a failed or uncertain result. After an uncertain result, a producer can get a branch two times.
A live run, an unreadable or absent run record, and a branch that moved at origin give no report.
A run record stays for about one day after the run ends. A branch with no check in that time gets no report.
A tip of a batch gets no report.

## List finished branches

Run `scripts/lib/py scripts/worktree/tips.py landed --list` in the repository.
The command reads all branches at the push URL of origin, including branches without a tip record.
It fetches the objects for origin main without changing refs or the ledger.
A branch qualifies when the history of origin main contains its exact tip commit.
The total includes main. The finished count excludes main.

The list groups branches by answer and sorts each group by branch name.
Each row gives the answer, branch, commit, UTC commit date and reason, separated by tabs.

- `can go` means that no check found a reason to keep the branch.
- `release` identifies a branch whose name starts with `release-`. These branches stay.
- `stays` gives the reason. The checks cover production branches, staff, worktrees on both machines, copies, checkpoints and saved batches.

If the other machine cannot report its worktrees, the list keeps each remaining branch.
The command refuses an unreadable origin or incomplete main history.
Plain `tips.py landed` still processes only recorded tips.

## Record replacements

Use `tips.py name --replaced <branch>...` to record old branches for the unit's next push.
This command records their current origin tips. Protected branches stay outside the replacement list.

Set the record folder with `root` in `config/branch_tips.conf`.
The `deleted_days` setting keeps deleted records for 30 days by default.
The next write drops records past that age.

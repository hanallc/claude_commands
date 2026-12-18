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
The run end will handle the third event in a later phase.

Use `tips.py name --replaced <branch>...` to record old branches for the unit's next push.
This command records their current origin tips. Protected branches stay outside the replacement list.

Set the record folder with `root` in `config/branch_tips.conf`.
The `deleted_days` setting keeps deleted records for 30 days by default.
The next write drops records past that age.

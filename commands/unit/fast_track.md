---
description: Send a small unit fix from its worktree.
---

# Fast-track a small fix

<FastTrack>
A unit director may write and send a small fix from its own `~/.claude`
worktree with:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/fast_track.py --unit <unit> --production <showrunner name> --why "<one line>" <path>...
```

Use the parent showrunner row's `name` for `--production`.
Start the first item reference in `--why` with `List` or `Item`, as in `List 123: Keep the panel open`.
A bare `L753` at the start names no item.
The commit subject is `fast-track(<unit>): <why>`. The commit has a `Fast-Track: <unit>` trailer.
Fast-track adds one `Change-Review-Item: L123` trailer when the reason names one item.
It omits that trailer when the reason names no item or several items.
A fast track commit has no `Change-Review` line.
One List item carries all changes to its work. Publication creates a separate item when no work item resolves.
Read the doc from that row's `doc.path`. Its `Promote:` field names the installation targets.
Name only the fix's files, including new files.
The command takes their changes against HEAD and refuses paths outside the repo, empty patches, and conflicts with main.
The command refuses changed paths that match `refused_paths` in `config/fast_track.conf`.

That file sets `max_changed_lines`, `max_files`, `check_time_limit_seconds`,
`max_push_attempts`, `fetch_lock_attempts`, and `fetch_lock_wait_seconds`.
The command refuses a request if a key is missing or invalid.
Use the normal phase path when a limit is exceeded.

The command applies and commits the patch in a shared clone of origin/main.
It submits the matching test modules and changed Python imports in one `copies.py run` on that commit.
The queue selects an eligible machine.
The tests and imports share the `check_time_limit_seconds` limit for each attempt. The wait in the build line does not count.
The wait in the build line has no limit, so run the command in the background.
The AWS run uses the standard test time limits and cost records.
A failed check leaves the worktree edits in place and publishes nothing.
The nightly run checks types.
The command pushes main fast-forward only and installs that commit through the production's promotion targets. A moved
main causes a new apply and check before another push attempt. The command keeps
the code that it started with, also when another merge installs new code during the wait.
Each check is a new process, so a second check uses the code that is installed at that time.
When a merge moves the installed code during the start of the command, the command starts again with the new code.
After three new starts it stops with exit 2 and pushes nothing. An error during the start does the same. A fetch of
origin main that fails with `cannot lock ref`, for example during a checkpoint
merge, waits `fetch_lock_wait_seconds` and fetches again.

After push, the named worktree paths return to HEAD; new files are removed.
The next merge of the merge branch brings the fix back. A promotion failure
keeps the push and reports exit 1. Each attempt retains its own publication,
restore and promotion state. Repeat the command to finish safely; later edits
are kept. An empty request after recovery prints `already on main at <commit>`;
new edits still run the fast check and push. HEAD containing the pushed commit
closes its restore. Paths overlap when equal or when one contains the other;
any overlap validates the attempt's whole original snapshot. Unrelated restore
or promotion failures print a warning and leave that attempt pending.

For an unsafe restore, run `fast_track.py --unit <unit> --close-restore <attempt>`
with the attempt ID from the refusal. This permanently retires automatic
restore, including after a cherry-pick or squash, without changing files,
the index, publication, promotion or pending review. Repeating it is safe.
Review discovery recovers pushed commits even without a command retry; unpublished attempts
whose base moved are closed.

Each push stays pending in `~/.local/state/fast-track/records.jsonl`;
`fast_track.py --pending --unit <unit>` prints the pending diffs. The unit's
next broad blind review receives its diff automatically and marks it reviewed
with that pass. Findings use the normal ledger and repair path. The next merge
gate takes main and tests the fix through the standard process. Neither
follow-up is optional. The nightly full suite also tests it: on natedev,
`claude-nightly.timer` runs `claude-nightly.service` on origin/main at
03:00, and a red run messages the showrunner of the `~/.claude` repository.
</FastTrack>

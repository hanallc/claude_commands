# Removal by hand (item 152)

This procedure removes a kept folder by hand. A kept folder is one that a tool kept and listed with this line:

```
kept for a manual removal list: <path> (<tool>, <reason>)
```

Examples: a lint copy under `<target>/package/verify-lint-copy*`, a gate checkout, a scratch folder.

This procedure does not apply to a numbered copy (`/build/<repo>/<unit>/<N>`) or to its lock and lease files.
Remove those only with `copies.py remove --copy <path>` (see [Repository copies](copies.md)).

## Pass-end lists

At each worker pass close and at each phase end, `pass_end.list_pass_end_folders` writes a `pass_end-<token>.jsonl` list in `~/.local/state/removal-lists`.
The list names the unit's idle numbered copies and the scratch folders of its run folder. It removes nothing.
A copy that a lease owner, a busy mark or a borrower holds stays off the list. A waiting run holds its lease.
A scratch folder that a live process works in stays off the list. When the process scan fails, the list has no scratch folder.
The list also omits scratch folders that contain or lie inside a folder that a sealed program mounts at another path.
A sealed List copy (`list-copy-*`) never goes on this list or on the temporary-folder list, because no record proves that its run ended.
A copy that a killed run leaves goes with the whole folder of the ended work.
Each row is for review only: `removal_guard` never removes a `pass_end` row.

## When it applies

This procedure applies when nate or a showrunner gives the yes. A showrunner approves a written list of exact paths. Each path on the list must lose no work: it has no uncommitted change, and each commit in it is on main. A path that fails this check goes to nate for review.

The unit that owns a path confirms its removal before the removal. The owner is the unit in the path, as in `/build/<repo>/<unit>/...`, or the unit of the worktree that made it.
With no yes from the owning unit, the path stays.

## The five checks

Do all five checks for each path. If one check fails, keep the folder and tell the showrunner.

1. **Typed path.** A session types the exact path in one command. Use no pattern, no glob, no variable, no script and no background job.
2. **Real path.** `realpath <path>` prints the same path. No part of the path is a link.
3. **Ended run.** The run that made the folder has ended. For a lint copy, the process in its `owner` file is not running.
4. **Nothing only in the folder.** The folder holds no work that is in no other place.
   - For a lint copy, this check passes only in one of three cases:
     - the `return-copy` of that copy ended with success, and the run log has no `verify.sh: not written:` line (such a fix stays only in the copy);
     - the run log proves that no fix step ran on the copy;
     - the owner of the worktree says that the worktree does not need the content of the copy.
   - When `return-copy` failed, refused or withheld a fix, the folder stays until the third case applies.
5. **Sweep checks.** For a path under the build root, run `~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py hand-check <path>`.
   The command runs the sweep's checks and removes nothing. Exit 0 lets the path go. Exit 1 prints why the path stays.
   - An output stays while its worktree exists, because the next phase of the unit builds there.
     Only the sweep removes the unused output of an open worktree. That rule has its own approval ([Build folders](build-folders.md)).
   - A path stays while a waiting or running build step builds in it, in a child or in a parent (item 2795).
     The check reads the steps from the queue's published view, `admission/<view>.json` in the build queue store.
     It matches the path against the output names recorded for each step's folder, and against the build folder that contains that folder, such as a numbered copy.
     An absent, unreadable or old view keeps the path. A view is old after its `fresh_until` time.
   - A path stays while a lease, a Cargo lock, a build hold or a live process uses it.
   - An output with a lint copy stays. A person removes the lint copy first, with its own yes.
   - A kept target folder also lists the parts that no later build reads (List 2798). The owner confirms each part.
     - Kind 1: `deps/` and `.fingerprint/` of a profile folder, when its newest entry is older than the newest `build/<package>/<hash>/` unit. The newest build then used the new Cargo layout. `examples/` stays, because Cargo still copies example binaries there.
     - Kind 2: a finished incremental session that is older than the newest finished session of its crate folder.
     - Kind 3: an incremental crate folder or a `build/<package>/<hash>/` unit unused for `folders.unused_days`. The newest of each crate name and package stays. A unit goes only when one of its dependencies is gone, so Cargo must build it again (List 6129).
   - A typed kind 1, 2 or 3 part may go while its worktree exists. It stays while the folder is in use, a Cargo lock of its profile is held, or the list does not name it.

## The yes

One yes names one path. A yes for one path does not cover another path, a parent folder or a pattern.

Get the yes for the exact path before you write the record line and before you remove the folder.

## The record

Each removal adds one line to `~/.local/state/removal-lists/by-hand.log` on the machine of the folder. The line has these fields, separated by tabs:

1. the time, in ISO 8601 with its zone;
2. the path;
3. the result of check 1 (`typed`);
4. the result of check 2 (`realpath same`);
5. the result of check 3 (`owner <pid> ended`, or the run id that ended);
6. the result of check 4 (`return-copy ok`, `no fix step: <log path>`, or `owner said not needed: <who, when>`);
7. the result of check 5 (`hand-check ok`, or `outside the build root`);
8. who typed the removal (the session name);
9. who gave the yes, and when.

Write the line in its own command, before the removal command. Remove the folder only when all five results pass.

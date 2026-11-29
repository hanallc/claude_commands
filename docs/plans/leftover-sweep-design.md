# Leftover sweep after a unit folder move

## Candidates

1. An old-path link must match a finished move journal. The journal must
   identify the exact link, its destination, and the current destination inode.
   Keep links that another recorded old path still needs.
2. A saved target must be a real directory that the move saved beside the
   checkout. Its record must identify the source target, assigned output,
   saved directory, and its device and inode.
3. Record provenance when the move saves a target. A name match is sufficient
   for reporting. It gives no authority to delete. This applies to legacy
   names such as `.saved-target-worktree-eh4a4dua` under `claude/resources`.

Keep a candidate while move publication or member recovery is pending.
Keep folders with tracked, unique, or unverified content. Verify that a
saved target contains only replaceable Cargo output before proposing removal.

## Where the sweep runs

Assess the candidates for this move after publication and member recovery
succeed. Release the move's locks before the assessment. Keep the move
result if the assessment cannot finish.

Use the same assessment for an explicit retry. This lets the operator
retry after a shell exits or a build ends. Use no timer. Batch the process
and record reads for the report, and skip the scan when there are no candidates.

## Proof of idle state

1. Check the original path, its aliases, and the saved target's current path.
   Match complete path components and check file identities where available.
   For a link, a cwd or an open file under its resolved destination can hide
   use of the alias. Keep the link if the scan cannot distinguish that use.
2. Use the strict process scan for cwd, open files, and mapped files. Check
   arguments that refer to the old path, including relative paths from the
   process cwd. Include the caller and retained pane shells. A watcher can
   still need the old path even when it has no file open.
3. Take the move lock and the applicable build output and copy leases in
   the existing order, without waiting. Hold the Cargo target locks for
   the saved tree and check the original target and assigned output.
   A held lock or a process waiting on a lock keeps the candidate.
4. Check staff rows, session and pane paths, open unit runs, dispatches,
   detached runs, and build claims. Check the path fields in the records
   as well as the location of each record. Keep any candidate that an
   active or recoverable record needs.
5. Treat missing evidence, an unreadable process or record, and a changed
   identity as reasons to keep the candidate. Report its path and the
   first reason. Recheck all evidence at removal time.

A scan is a snapshot. Managed locks block new managed use while the sweep
removes a candidate. They do not block an ordinary shell or an unmanaged
build. Require a maintenance window that excludes those users before
removal. If the operator cannot establish that condition, keep the path.

## Removal and rule 19

Move completion and explicit assessment report candidates only. Keep
the existing `kept for a manual removal list` line for unresolved paths.
Keep the hold in `docs/as-built/removal-by-hand.md`. Rule 19 applies
to this sweep. A report gives no permission to remove a path.

Enable scripted removal only when rule 19 permits it. Require separate
authorization for the exact path. Establish the maintenance window
before the final scan. Remove only a proven-idle candidate with unchanged
provenance. Pin the parent descriptor and recheck identity and mount boundaries.
Unlink an old link itself. For a saved target, refuse linked ancestors,
mounts, unexpected entries, and paths outside its recorded parent.
Walk the tree without following links. Keep and report any refusal.
Record authorization and evidence before removal. Log the result.
An absent entry needs no action.

Prove the removal boundary in bubblewrap with private copies before the
delete code goes live. Mount live paths read-only or hide them. Run the
real entry point and prove that it removes both approved idle forms.
Verify canaries at the destination, in adjacent folders, and outside
the fixture. Prove that a changed path, bind mount, or busy candidate stays.
Keep removal disabled if the sandbox proof fails or cannot run.

## Files and functions

1. `scripts/production/unit_move.py` — `move_folder` calls
   `report_move_leftovers` after successful recovery. Reuse `folder_move_runs`
   for record discovery.
2. `scripts/worktree/worktrees.py` — `_finish_worktree_move` records the
   identity that `_save_target_and_link` returns. `main` exposes explicit
   assessment and approved removal. Route `_old_worktree_links` and its
   removal callers through the rule 19 boundary.
3. `scripts/worktree/leftover_sweep.py` — add `report_move_leftovers`,
   `prove_idle`, and `remove_approved_leftover`. Reuse the strict process
   reader and existing lease helpers.
4. `scripts/lib/removal_guard.py` — add `check_move_leftover` for the exact
   recorded parent and entry. Keep the existing build-root rules for
   other removal callers.

## Tests

- `scripts/production/test_unit_move.py`
  `test_move_folder_reports_leftovers_only_after_recovery`.
- `scripts/worktree/test_worktrees.py`
  `test_leftover_sweep_keeps_cwd_open_files_and_path_arguments`.
- `scripts/worktree/test_worktrees.py`
  `test_leftover_sweep_keeps_held_locks_and_active_run_records`.
- `scripts/worktree/test_worktrees.py`
  `test_leftover_sweep_keeps_unreadable_or_unrecorded_candidates`.
- `scripts/lint/test_removal_bwrap.py`
  `test_leftover_removal_removes_only_approved_idle_entries`.
- `scripts/lint/test_removal_bwrap.py`
  `test_leftover_removal_refuses_replaced_entries_and_mounts`.

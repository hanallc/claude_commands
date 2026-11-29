# Remove finished worktrees and their build output

## For nate

1. When a unit's commits reach `origin/main`, or the unit is retired, its worktree and its build output are removed. Nobody does it by hand.
2. Work that is not safe on main stops the removal: edits, new files, or commits that are not on `origin/main`.
3. Then nothing is removed for that worktree. bob (the producer) gets one message: what is unsaved and how to save it.
4. Safe worktrees beside it are still removed. After the work is saved, the next check removes the worktree.
5. Build output that is idle while its worktree stays is not removed (ruling 5).
6. Before any removal is switched on, tests prove it in a sealed test box on natedev and on the Mac. They use real git and real folders.
7. The tests prove that edits, new files and commits not on main always stay.
8. You review the test results. Then removal is switched on. Until then the code only reports what it would remove.
9. Today 654 GiB of old build output sits on natedev. At most 39 GiB goes at the first check: only worktrees with a recorded end. The rest goes as each unit ends its work.
10. Times: on main with removal off about Nov 30 22:00 EST; switched on after your review.

## Rulings (builds, Nov 29 17:35 EST)

These rulings apply nate's limits to this plan. Where the text below differs, these rulings win.

1. **Safe folder (nate, Nov 29 17:18 EST).** A folder is safe when no work is lost and its commits are on main.
   Every commit of the checkout must be reachable from `origin/main`. A commit that is only on another remote branch is not safe.
2. **End event.** Publication of a checkpoint on the merge branch only writes a pending record.
   Removal happens when the commits reach `origin/main`: at the merge-to-main push.
   The existing nightly sweep (`scripts/production/gate.py:4099`) retries pending records. Add no timer.
3. **Folders that are not safe go to bob.** Committed work not on main, staged or unstaged edits, untracked files:
   the folder stays, and one message goes to bob (the producer) with the reason. It does not stop the removal of safe folders.
   This replaces the unit message and the 2-day List item in "What Nate sees".
4. **Off switch (bob, 17:47 EST).** Removal is off on main until nate reviews the test proof (nate, Nov 20).
   The switch is one config key, read at one place: `folders.purge_finished_worktrees` in `config/build_folders.conf`,
   start value `false`. nate picks the final name; the code does not wait. `false` only reports what it would remove.
5. **Idle build output: out.** Removal works without it, so this plan does not build it. Skip the
   "Idle build output (nate decides)" section and its bubblewrap cases.
6. **Mac proof.** Run every phase 1 case that applies on macOS in the `sandbox-exec` fixture, not only five.
   bubblewrap is Linux only.
7. **Enable.** Removal is switched on only after nate reviews the proof results, not when the proof passes.

## Cause and inventory (natest, List 621 parts 1 and 2)

1. Cause: the cleanup of the cables worktrees was a hand `rm -rf`. The Claude Code auto-mode classifier refused 6 of 9 of these calls (cables, Nov 27 10:24 EST). Nobody put the decision on nate's List.
2. Inventory: /tmp/claude/unit/2113de4f-9913-485a-9a51-61558bfd81db/phases/list621/inventory621.md. On natedev, hana has 122 entries (467.0 GiB), cargo-liner 30 (104.8 GiB), no staff row 91 (66.0 GiB), spacetime 11 (15.7 GiB). The Mac has one checkout (52 MB, no build output).
3. What the plan changes for this cause:
   - Removal is a lifecycle step in code, not a hand `rm`. No classifier judges it.
   - A blocked removal makes one List item, so a stop always reaches nate.
   - Many inventory entries have uncommitted edits. Phase 3 reconciles them in report mode first, and each one gets a List item, not a removal.

## What main does today

Source references in this plan use main at `91e8996250`.
The incident report counted seven idle cables worktrees and 201 GiB of build output.
The live records below show the retention mechanisms. They do not identify the exact seven from the incident.

| Mechanism | Current behavior and effect on cables |
| --- | --- |
| Nov 24 removal proof | `scripts/lib/test_build_folders_bwrap.py:260` and `scripts/lib/test_build_folders_bwrap_mounts.py:469` contain the current tool-folder cases. See the eleven cases below. They test removal during a tool-folder claim. They never connect a production event to a cables worktree. |
| Two-day rule | `config/build_folders.conf:92` sets `folders.unused_days=2`. The nightly gate calls the sweep at `scripts/production/gate.py:4099`. `scripts/lint/sweep.py:6041` lists expired output for manual review. `scripts/lib/build_folders.py:3126` checks the use stamp under a lock. A worktree output without a stamp cannot qualify. The recorded cables outputs I inspected had no stamp. Even an expired output would only enter the list. |
| `worktrees.py retire` | `scripts/worktree/worktrees.py:464` lists the named unit's build folders for manual review. `scripts/agents/shutdown.py:1430` calls it after requesting a manual removal report for the primary checkout. Neither call removes the unit's extra worktrees or their output. |
| Worktree output link | `scripts/worktree/worktrees.py:973` installs the `target` link. `scripts/lib/build_folders.py:565` gives the output path. `config/build_folders.conf:13` sets natedev's root to `/build`. The record stores the assigned output. Removing a checkout removes its link and leaves the separate output. |
| Checkpoint completion | `scripts/production/merge_checkpoint.py:200` calls `end_landed`. `scripts/worktree/worktrees.py:829` selects records for the repository and destination branch. A landed checkout that still exists goes to manual review at `scripts/worktree/worktrees.py:796`. Many cables records name `main` while the unit also uses `init/catalyst`. The `ui-cables` record has no destination branch. A push for a different destination does not select those records. |
| Production wrap | `scripts/production/production_lifecycle.py:1154` iterates the unit rows. It runs `git worktree remove` on the primary checkout at line 1167. It does not remove the associated output or enumerate the unit's extra worktrees. |

The eleven Nov 24 cases are in `079a9d733e:scripts/lib/test_build_folders_bwrap.py`.
That revision also has a separate test for Mac image attach.

| Case | Line at `079a9d733e` | Proof |
| --- | --- | --- |
| `test_removes_only_the_leftover` | 261 | The guard removes the exact unused tool folder. |
| `test_keeps_a_symlink_at_the_tool_name` | 285 | A tool name that is a link stays. |
| `test_does_not_follow_a_symlink_inside_the_leftover` | 298 | The linked target stays. |
| `test_does_not_follow_a_bind_mount_inside_the_leftover` | 392 | The mounted data stays. |
| `test_keeps_a_bind_mount_after_the_removal_parent_moves` | 401 | A move of the checked parent stops removal. |
| `test_second_claim_keeps_the_first_claim_live_owner` | 412 | A second claim preserves the live first claim. |
| `test_keeps_a_replacement_at_the_checked_staging_name` | 419 | A replacement folder stays. |
| `test_keeps_a_folder_with_an_unreadable_lease` | 438 | An unreadable lease stops removal. |
| `test_keeps_a_folder_with_a_live_lease_owner` | 441 | A live lease owner stops removal. |
| `test_keeps_a_folder_with_a_foreign_lease_owner` | 444 | A foreign lease owner stops removal. |
| `test_keeps_a_folder_with_a_held_lock` | 477 | A held lock stops removal. |

## End events and one removal path

1. **Checkpoint on origin.** Use the successful publication of the checkpoint on the production merge branch.
   `push_git` and `push_validate` report success at `scripts/production/merge_checkpoint.py:1172` and `:1446`.
   Both call `end_pushed_worktrees`. The confirmed `PushedTip` path also calls it at line 2118.
   The batch uses `publish_checkpoint` at line 2419. Pass the published checkpoints for all rows in that batch.
   Resume from the same origin proof after an interruption, including a batch whose publication already completed.
   A push to the unit's source branch alone does not end the worktree.
2. **Unit retirement.** Use `retirement_clear_worktree` after the members stop and the last safety checks pass.
   Its current call to `retirement_remove` is at `scripts/agents/shutdown.py:1812`.
   The local path reaches it at line 1876. The remote retirement reaches it on the owner machine at line 1634.
   Use the same retirement operation in `production_lifecycle.wrap` after worker checks and configuration parking at lines 1157–1162.
   Save the retirement state with the checked unit identity. Publish `RemovedWorktree` only after the primary checkout is absent.
3. **One place removes files.** Add `worktrees.purge_finished_worktree` in `scripts/worktree/worktrees.py`.
   Accept either a `PublishedCheckpoint` or a `UnitRetirement` as the reason.
   Use the same function on the machine that owns the worktree. Use the existing remote retirement route for that event.
   For checkpoints with a remote worktree owner, carry the publication proof to the owner machine through the checkpoint completion path.
   If the owner machine is unavailable, keep the pending record for the next lifecycle resume.
   Use the exact removal primitives in `scripts/lib/removal_guard.py:525` for both paths. Give the guard typed proof from the lifecycle.
   Keep the manual list command and its approval rule. A lifecycle event does not approve an entry from a manual list.

Use the saved repository, checkout, branch, and output identity for each candidate.
Match the checkpoint to a managed checkout through its Git history and the confirmed destination tip.
Use the current production destination for that checkpoint if a legacy record names a different destination. Verify that the unit owns the record.
Never use the recorded destination alone to prove completion. A different branch with the same unit name does not qualify.
For retirement, include every recorded editable worktree of that unit in the repository, including the primary checkout.
Confirm the unit identity through the staff row and the exact managed layout. Keep records with ambiguous ownership.
Keep numbered copies and shared build folders under their existing lifecycle rules.
Use retirement to end a clean tree with no commits of its own. Keep such a tree during unrelated checkpoint publication.

## Checks and results

1. Verify the linked checkout, exact Git registration, and branch. Refuse a main checkout, detached HEAD, or a protected production path.
   Reuse `require_removable_checkout` at `scripts/production/production_doc.py:585`.
   Verify the assigned output with `checked_output`. Match its repository, unit, and short name.
   Verify the `target` link against that assignment, even when the output is absent.
   Keep an unassigned or changed output for review. Never infer a removal path from a link.
2. Take the existing checkout and output locks, including child leases. Use the same lock order as worktree moves.
   Recheck staff ownership, Git lock state, leases, active processes, and path identity with the locks held.
   Keep a checkout that staff still holds. Retirement can clear its own hold after it proves that the members stopped.
   Keep both paths if any check is incomplete.
3. Check staged changes, unstaged changes, and all untracked files. Check for a stash and any unfinished Git operation.
   Require fresh evidence that every commit at risk is reachable from `origin/main` (ruling 1).
   For checkpoint completion, also require the checkpoint and worktree changes to be on the confirmed production destination.
   A squash or cherry-pick alone does not prove that the original commits are on a remote.
   A recorder-only exception in the retirement precheck does not grant permission to delete changed files.
4. Check both trees and the exact registration before the first removal. Record the checked identities before changing either tree.
   Remove only the checkout, its assigned output, and their exact registration and side files.
   Remove the `target` link without following it. Preserve other outputs, repositories, and parent folders.
   Keep the record until both paths and the registration are absent. Leave existing branch retention rules in effect.
5. Return `PurgedWorktree`, `WorktreeInUse`, `WorktreeNeedsReview`, or `WorktreePurgePending`.
   Save interrupted work in the existing worktree state directory. Resume only from the recorded identities.
   Recheck the surviving paths on replay. Keep replacements or paths that the prior attempt cannot identify.
   Keep checkpoint publication successful if removal stops. Resume on the existing checkpoint or retirement path.
   When the last managed lease releases, retry eligible pending work through the same removal function.
   Do not add a timer, a cleanup command, or a configuration key.

### What Nate sees

Decision of bob, 17:09 EST: the stop goes to the unit first. nate sees only what no unit can settle.

1. The checkout has a live owner unit: the end event sends that unit director one message. It says what is unsaved and how to save it. No List item.
2. The checkout has no live owner (a retired unit, or no staff row), or the work is still unsaved `folders.unused_days` after the message: one List item under the producer of that unit.
   The existing nightly sweep call (`scripts/production/gate.py:4099`) makes this check. Add no timer and no key.
3. The pending record stays in both cases, so nothing is lost from view.
4. Risk: a unit that does not act on the message keeps its folder for 2 more days.

One item holds all dirty files, untracked files, and commits that are on no remote for that checkout.
Include the machine, unit, checkout, output, exact cause, and the action to save the work.
Use the existing List store in `scripts/production/the_list.py:2097`.
Use the stable worktree record identity to find and update the same item on retry.
Recover an interrupted item write without allocating a second item for that identity.
Close the item after a later check confirms the removal. Print the item ID in the checkpoint or retirement result.
For a live lease, report a pending removal. Do not ask Nate to remove an active checkout.

### Mac guard

Use the local Mac mount table from `scripts/lib/removal_guard.py:672`. Refuse removal if the mount table cannot be read.
Open the checked parents by descriptor. Require the same device and inode at each step.
Reject path aliases, a linked parent, and a mount at or below the candidate. Never traverse a link in either tree.
Check the exact Git registration and the protected paths before taking a removal lease.
Reuse the strict Mac `lsof` check in `scripts/disks/cleanup_old_folders.py:2086`.
Keep both trees if a process uses either tree or its registration, or if the scan is incomplete.
Limit automatic removal to folders under the managed account.
Keep the pair if another account can use it and its use cannot be checked.
Keep all relevant leases held through the final process check and every removal.
Run the Mac proof through the existing `sandbox-exec` fixture at `scripts/lib/removal_bwrap_test_support.py:41`.
The test profile permits writes only inside the fixture and to `/dev/null`. The production guard must enforce the path and use checks itself.

### Idle build output (nate decides)

If Nate approves, remove a worktree's build output after `folders.unused_days` without use.
Keep the checkout, all edits, and its `target` link. The next build recreates the output and starts cold.
Use the same removal guard and proof for the output's identity, path, leases, and process use.
Dirty files do not prevent output removal because the checkout stays.

1. Reuse the `.lint-sweep-used` stamp in each assigned worktree output.
   Today `mark_folder_use` in `scripts/lib/build_folders.py:1273` updates the numbered copy's stamp before release.
   Checked Cargo writes the assigned output's stamp in `scripts/build_hold/cargo_folder.py:241`.
   The Cargo fast path updates that stamp at `scripts/build_hold/cargo:242`.
   Checked hand-made Cargo commands use the same writer through `scripts/production/hand_made_limit.py:97`.
   The inspected cables outputs had no stamp. A build that bypasses those writers records no use.
2. Record use for each `verify.sh` step that uses the assigned output, including steps that bypass the Cargo wrapper.
   Record use for direct Cargo through the worktree's `target` link, on both the fast and checked paths.
   Record use for hand-made commands that use the assigned output, including commands that launch Cargo indirectly.
   Reuse the writer and update the stamp before releasing the output lease. Count each use once.
3. Keep outputs with missing or invalid stamps. The first checked use after the change creates any missing stamp.
   Later uses refresh it. When the rule is enabled, the first sweep writes a stamp on each unstamped output.
   So an old output expires `folders.unused_days` after the enable, and no output stays for ever.
   An output whose worktree is gone (no checkout uses it) takes the same rule under the same guard.
4. Run this check from the existing nightly sweep call in `scripts/production/gate.py:4099`.
   Recheck the stamp under the exclusive removal lease before removing the exact assigned output.
   Keep the output if the identity, lease, or process proof is incomplete. Add no timer.
   Enable this rule only after the bubblewrap and Mac proof passes and Nate approves.

Estimate 40–80 lines for stamp writers, 30–60 for the sweep call and guarded removal, and 120–200 for tests.
Reuse the existing output lease. Budget one small metadata update per build or step, plus stamp creation on first use.
Add no per-build scan, subprocess, or extra stamp update on paths that already record the completed use.
Measure the cost in the proof run.

| Added bubblewrap case | Required result |
| --- | --- |
| Expired output with staged edits and untracked files | The nightly sweep removes only the output. The checkout, link, and Git state stay. |
| Fresh or missing stamp | Keep the output. First use creates a missing stamp and postpones removal. |
| Each supported build entry point | Verify that a verify step, direct Cargo, and a hand-made command each refresh the assigned output's stamp. |
| Live build or use after candidate selection | Keep the output in both cases. Prove the final check reads the new stamp under the lease. |
| Changed link, replacement path, or mounted output | Refuse removal and keep the other paths. Repeat the applicable guard cases in the Mac fixture. |
| Build after removal | Recreate the same assigned output through the existing link and start cold. |

The risk is a cold build when a worktree returns after `folders.unused_days`. The next build must rebuild its output.

## Gaps to close

1. The publication event can find a landed record. It cannot remove a checkout that still exists.
2. Retirement reports the build folder. It does not enumerate and remove the unit's editable worktrees with their exact outputs.
3. Production wrap removes a primary checkout through a separate path. It leaves the linked output.
4. A record can name an old destination branch or have no owner. The code needs positive identity and lifecycle evidence for such records.
5. The current report leaves no durable pending removal and no single List item for unsaved work.
6. The guard proof covers tool folders and manually reviewed paths. It does not exercise real Git worktrees from either lifecycle.
7. Claim lock files stay after their build folder ends. `build_folder_claim_lock` (scripts/lib/build_folders.py:656) keeps `<build root>/.build-claim-locks/<path>.lock` outside the folder by design (docs/as-built/build-folders.md:242, 258). No code removes it later. On natedev 42 of 376 unit-level lock files have no build folder. The removal function also removes the lock file of a removed folder, under the exclusive claim lock, and a lock file whose folder is gone. No removal now; the 25 lock folders in the inventory stay.

## Phases and tests

Use `RemovalSandbox` at `scripts/lib/removal_bwrap_test_support.py:64` on natedev.
Mount the source read-only. Bind a fake home, private `/build`, and private temporary roots. Isolate the network and process namespace.
Use real Git, a bare fixture origin, real worktrees, real output files, and sentinel files outside each allowed path.
Run the actual removal function in the namespace. Make missing or failed bubblewrap a failed proof.

### Phase 1. Implement and prove the shared guard

Keep production callers in report mode. Run these cases inside bubblewrap.

| Case | Required result |
| --- | --- |
| Clean landed worktree | Remove the checkout, its output, and its exact Git registration. Keep the origin ref, main checkout, and sibling output. |
| Clean retired unit | Remove its primary and extra managed worktrees and their outputs. Keep another unit's folders and any unrelated numbered copy. |
| Staged edits | Keep both paths and all Git refs. Report staged edits. |
| Unstaged edits | Keep both paths and all Git refs. Report unstaged edits. |
| Untracked files | Keep both paths. Report the untracked paths. |
| Commit on no remote | Keep both paths and the local branch. Report the commit. |
| Commit on a remote branch but not on `origin/main` | Keep both paths and the local branch. Report the commit (ruling 1). |
| Work published to a different source branch | Keep the checkout after an unrelated production push. |
| Stash, rebase, Git lock, or detached HEAD | Keep both paths in each case. Preserve the Git state. |
| Staff-owned checkout or active checkout process | Keep both paths. Check current directory and open-file use. |
| Live output lease, held child lock, or incomplete process scan | Keep both paths in each case. |
| Main checkout, protected production path, or mismatched Git registration | Refuse each candidate before removal. |
| Unassigned output, replaced output, or `target` link to another checkout | Keep both paths. Preserve the target and the unrelated checkout. |
| Linked parent, path alias, or mount | Refuse each case and preserve sentinel files. Test a mount inside the output as well. |
| Concurrent checkout edit or path replacement | Stop under the checked parent. Preserve the new work and the replacement. |
| Interrupted removal and replay | Interrupt before the first removal and between the two paths. Complete once on replay when identities still match. |
| Interruption within a tree | Keep any new entries on replay. Report the known removals and keep the pending record. |
| One path already absent | Remove the remaining path only with the exact saved assignment and current end proof. Preserve a replacement. |
| Both paths already absent | Complete idempotently only when the saved registration and record can be reconciled safely. |
| Claim lock file with no build folder | Remove it under the exclusive claim lock. Keep a lock that another process holds, or whose folder exists again. |

On the Mac, prove the clean pair, live process, held lease, symlink escape, and nested mount cases in the private fixture.
Use a private disk image for the mount. Test that incomplete mount or process evidence preserves both paths.

### Phase 2. Prove the lifecycle wiring and List item

Run these additional tests in bubblewrap with the shared guard and the real fixture origin.
Keep the production path report-only until this phase passes.

| Case | Required result |
| --- | --- |
| Successful direct, validated, and batch publication | Invoke the shared function after origin contains the checkpoint. Check every eligible batch row. |
| Failed push or unpushed merge | Preserve all checkouts and outputs. |
| Already published checkpoint or batch | Resume after interruption without pushing again or creating a second result. |
| Wrong legacy destination or blank owner | Remove only with positive proof of the worktree and its published checkpoint. Keep ambiguous records. |
| Local retirement, remote retirement, and production wrap | Invoke the same function after the unit stops. Check the primary and the extra worktrees. |
| Owner machine unavailable or output held | Preserve the pair. Retry through lifecycle resume or managed lease release. |
| Three unsaved-work causes in one checkout | Produce one List item with all reasons. Repeat the event and interrupt the item write to test deduplication. |
| Work saved and lifecycle resumes | Remove the pair and close the same item. |
| One blocked checkout beside a clean checkout | Keep the blocked pair. Remove the clean pair. Keep the published checkpoint successful. |

### Phase 3. Enable the proven lifecycle

1. Review the removal design and all proof results before enabling production removal.
2. Run the named lifecycle and guard tests again on the release candidate.
3. Check the existing cables records in report mode against real origin and staff evidence.
4. Enable removal at the two lifecycle events after the proof passes.
5. Reconcile eligible older records through their existing checkpoint or retirement resume.

This meets the Nov 21 request for a designed implementation with bubblewrap tests.
Production removal remains disabled until the full bubblewrap proof and the Mac guard tests pass.

## Times

Start: after L365 is on main and nate approves this plan, about Nov 29 10:00 EST.
Basis: the L365 folder guard was of similar size. Its review rounds took about 4 days. This plan reuses that guard and the Nov 24 bubblewrap fixture, so I count about half. A full test run waits about 2 to 3 h in the queue (about 4 starts each hour) and takes about 1 h.

| Phase | Code ready | Proof green | On main | Removal enabled |
| --- | --- | --- | --- | --- |
| 1. Shared guard | Nov 29 18:00 | Nov 30 10:00 | with phase 2 | no (report mode) |
| 2. Lifecycle wiring and List item | Nov 30 14:00 | Nov 30 20:00 | Dec 1 12:00 | no (report mode) |
| 3. Enable | — | Dec 1 16:00 (report run on real records) | Dec 1 18:00 | after nate reviews the proof |
| Idle build output (if nate takes it) | +6 h | +6 h | with phase 2 | with phase 3 |

All times are EST. Each review round with a P1 adds about 4 h.

## What the 654 GiB of today become in Phase 3

From the natest inventory, natedev:

| Entries | Build output | State | Phase 3 result |
| --- | ---: | --- | --- |
| 252 | 39.1 GiB | Clean, HEAD on main | Upper limit. Removed only with a recorded end event (a checkpoint on origin or a retired unit). A clean tree of a live unit with no commits of its own stays until the unit retires (for example a fresh queue worker, idle 0.0 days). |
| 50 | 372.3 GiB | Clean, HEAD not on main | Removed where the commits are on a remote and an end event exists. Else one List item each. |
| 72 | 94.7 GiB | Uncommitted edits | Checkout and output stay. One List item each. With the idle part: the output is removed and the checkout stays. |
| 286 | 147.9 GiB | Build folder with no worktree | Kept for review. With the idle part: removed, because no checkout uses it. |

So without the idle part, at most 39 GiB goes at the first check and up to 411 GiB goes as end events are proven. With the idle part, up to 654 GiB goes, and only checkouts with work stay.

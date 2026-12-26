# Repository copies

`scripts/copies/copies.py` owns repository copies for builds.
The guard permits only original worktrees, the external upstream clone, and this implementation.

`CommittedSource` selects a revision.
`WorktreeSource` applies staged, unstaged, and untracked changes to a revision.
`StagedSource` selects only index content.
`NoMerge` keeps that source.
`MergeRevision` adds a merge after source preparation.
The CLI converts its flags into these policies.

Staged copies use a private source index and a synthetic commit without changing source refs.
Local gates take a detached numbered copy through `build_copies.take_copy()`.
The repo word and unit select the parent folder under the host's build root.
`copies.standing()` uses the caller's staff unit name when it finds the staff row.
The maker takes the lowest free existing number or creates the smallest missing number.
An identical nested committed proof can reuse its held copy.
A run can still wait for normal build admission.

`copies.py run` detaches a run that a Claude staff session types in its shell (List 1079).
`detach_run` starts the same call under `detached_runs.py start` and returns its status at once.
The run keeps its queue place through a stop of the session, and its result arrives as a message.
`session_call.typed_by_session` reads the call's parent processes: only shells can stand between the call and `claude`.
These calls run attached: a call from another program, a Codex call, a call with `UNIT_DETACHED_RUN`, and a call from a session without a staff row.
A director with no open run keeps its detached records in its staff folder (`unit_runs.staff_run_folder`).
List 1112 gives the source checkout a shared lock during snapshot preparation.
A unit rename takes the exclusive lock before it moves the checkout.
The run releases the source claims and leaves the source directory when its snapshot is ready.
At the end, a removal service deletes the snapshot folder (build-folders.md, Detached stage removal).
The detached run records this release before it waits for admission or starts the command.
The rename keeps the run ID, the queue place, and the numbered copy paths.
A remote Verify step finds the current checkout through the linked Git admin directory.
It checks that directory against the identity saved with the snapshot.

The caller holds the copy lease through preparation and execution.
The lease records the source checkout, commit, Git directory identities, and holder.
Python callers pass the lock descriptor and its environment setting to build and test children.
The lease gives the child a `COPIES_KEEP_FILE` path beside the copy.
A nonempty file keeps the copy after the kernel lock is free.
The file contains the reason. The collector and copy allocator skip kept copies.
Remove the keep file only after a manual check confirms that the copy is clear.
The Mac smoke run uses this lease and keeps the copy if its process check fails.
The smoke run passes its owner to the Mac with `copies.py run --owner`.
A lease release failure after use raises `PostUseError` and retains the caller error.

The maker rescues source work before Git resets the copy to the requested commit.
Git retains the file times of unchanged files.
The copy keeps a real `target/` folder and excludes it from Git status.
The lease environment sets both `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR` to that folder.
A nested copy uses its own Cargo output.
The maker keeps Cargo output for the next use.
A failed rescue retains the source and output.
Recovery moves a damaged index to `.rescue-index-*` while it rebuilds the index and rescues source edits.
Recovery restores the damaged index if the rescue fails.
The maker removes a stale worktree index lock under the copy lock.
Rust release trials retain Cargo mend output under `target/mend-target`.
Copy preparation failures report the command details.

Use `worktrees.py make <repo> <unit> <short-name>` for a new editable checkout.
`workspace()` can resume an existing legacy editable copy and hold its lease.
The resumed workspace retains its edits and branch between uses.
Removal rescues work under the removal lease and retains the rescue in the source repository.
The rescue includes clean local branches, tags, and every stash reflog entry.
When no local source remains, removal exports the rescue into a sibling bare repository named `<workspace-root>-rescues.git`.
Removal verifies the exported rescue before it deletes the workspace.
`copies.py clone` creates a task folder at `<roots.build>/<repo>/<unit>/<name>-<suffix>` and returns its path (see the forms in `build-folders.md`).
The clone record and registration use the source repository name from `copies.repository_name`, as `remove --repo` does.
The command follows local origins to the upstream repository. It uses the main checkout name if the repository has no origin.
An explicit `--repository` sets the name directly.
If the command cannot identify the repository, it stops before it creates the folder.
The `--name` option controls only the first part of the folder name. Its default is `hana`.
The command refuses a folder name that a worktree of the same repo and unit has.
The clone and its `target/` stay together, even when the caller has a session folder.
The maker uses the `scratch` pattern. Each clone has one task hold.
`scratch.py end` records the end in the hold and the task record. It keeps the folder for the manual removal list.
`scratch.py new` still uses the session folder when the caller has one.
Its Git children inherit the destination lease and busy lock.
A Git child that only reads the source checkout takes no exclusive hold on it.
A Git child that changes a checkout waits up to `locks.probe_wait_seconds` for a short hold of another run.
Before `copies.py clone` creates a checkout, it selects the owner's clones in the unit folders by the owner in the task record.
It selects older clones by the owner's prefix in the folder name.
The task record ties each clone path to its owner, repository, and session.
The guard checks that identity against the local mirror record and any readable registry record for that path.
A clone without `--owner` uses the caller's owner when available and needs no remote registry write.
The maker marks its setup lease as released when setup completes.
The clone record stays for later leases.
The guard probes the folder lock without delay.
It refuses only when the folder lease proves that the holder ended or the PID was reused.
The refusal lists each path and gives one `copies.py mirror-remove` command for it.
The scratch coordinator handles removal of build clones and older clones in the scratch root or session folders.
A Mac test claim keeps a local task clone when its work folder is the clone or a folder inside it.
Cleanup checks all claims and lost Mac fences across all repositories.
It keeps the clone if it cannot determine the work folders or if a claim covers all repositories.
A repository claim keeps every Mac mirror of that repository. The same rule applies to remote hosts and other mirrors.
The lease, process, busy lock and Git publication checks still apply.
The saved-work check trusts cached remote-tracking refs when they cover all local commits.
Otherwise, removal runs `git ls-remote` in the clone once per named remote.
Git uses the named remote's configured transport.
Git resolves URL rewrites before the publication check reads a remote.
The check keeps the clone if a local remote uses Git directories or alternate object directories inside the removal tree.
It keeps the clone if it cannot verify that the local remote's Git storage is independent.
The check trusts the configured transport programs to use the named remote.
Only advertised IDs that exist locally can cover commits in the second check.
This check reads current HEAD, branches, and tags after the remote commands.
Peeled tag IDs can cover commits.
Removal keeps the clone if the check cannot prove publication of every commit.
Terminal workspace cleanup can remove an unpublished workspace after it verifies a rescue outside the workspace.
A newer remote tip that is absent locally cannot supply ancestry evidence.
The remote evidence applies at the time of the advertisement.
The `removal_remote_timeout_seconds` setting gives all remote queries for one repository the same deadline.
The caller stops reading output at the deadline.
The portable runner stops the Git process group when the command completes or reaches the deadline.
The runner stops the group even if the direct command or the removal caller has exited.
The query disables credential prompts.
The Git reads discard inherited trace settings and disable configured Trace2 targets.
The query leaves the clone's objects, refs, and `FETCH_HEAD` unchanged.
Cargo recovery reuses advertised IDs for the same repository only while the removal locks remain held.
It checks current local work again when recovery requires revalidation.
Dry runs, lifetime scans, and linked worktree checks use local Git evidence.
Actual removal of a landed clone can query the remotes under the removal locks.
When a task lists a folder and holds it, one removal attempt supplies the result for both.
Removal retries take the busy lock again, even if an earlier attempt removed the mark.
Recovery ignores the timestamps of busy marks that the current attempt creates.
A removal retry checks `.git`, `commondir`, and `HEAD` at the removal path and in descendant checkouts.
An external `HEAD` must exist. An interrupted removal can leave an internal `HEAD` absent.
Both scans check the types of present Git metadata, including `index`, `packed-refs`, and loose refs.
One walker reports each entry's path, type, device, inode, and ctime before the scan applies its checks.
The walker opens the removal root directly and opens each child directory through its parent descriptor.
The walker checks each directory's identity before it reads the entries and again before it closes the descriptor.
Checkout inspection supplies the expected identities of the Git directories.
The scan reads a symbolic ref's target without following the link.
The scan accepts the link only if the target names a valid `refs/` path.
The retry checks work again if a regular file or link has a ctime newer than the intent.
Equal timestamps count as unchanged.
The retry checks directories by type and recorded evidence.
It keeps a checkout if a directory occupies the recorded path of a loose ref.
For a legacy intent, it keeps an empty ref directory outside `refs`, `refs/heads`, `refs/tags`, and `refs/remotes`.
At those paths, it keeps an empty directory if a regular reflog or `packed-refs` names the exact ref.
Without that evidence, a legacy intent cannot distinguish an empty standard namespace from a loose ref that a directory replaced.
The retry accepts the empty standard namespace in that case.
Writers must honor the removal locks through deletion, including during the remote queries.
`save_cargo_outputs` reads Cargo metadata with `--locked` to preserve source lockfiles.
`clean_cargo_outputs` deletes only build output outside the source tree.
A retry with Cargo work validates the source again after these helpers.
A first removal records source evidence after these helpers.
Linked checkout creation refuses a source with a removal mark.
Recursive removal checks the busy locks and recorded borrowers of existing descendant clones.
Busy marks and copy records must be regular files.
Explicit removal clears the clone and the removal marks first. It then tries to remove the lease file and lock file.
Cleanup holds the lock and checks the identities of those two files before it removes either file.
Recovery leaves the files if the clone is already absent when recovery starts.

The borrow check keeps sources with recorded borrowers or unreadable copy records.
It checks the copy folders in the registry and the adopted copies in the holds file.
It also checks numbered copy source records before it removes a Git source.
A clone can have no copy record, and an old record can omit the source. So the check also searches the temporary roots:
the session root, the former session root and the scratch root. `scratch.temporary_repositories` finds each repository
there at any depth that can use objects of another folder. The search runs only if the source can hold Git objects and
no record names a borrower.
One command uses one search for all its folders. The search repeats when it is older than `repository_git_timeout`,
which is also its time limit. The check reads the recorded copies again for each folder. It does not see a clone without
a record that somebody makes after the search. A search that passes the limit or cannot read a folder keeps the source.
An unreadable folder does not count if its link count proves that it has no child folder.
A `.git` entry that Git cannot open does not count. The search does not read `/build` or the worktrees.
If a repository or unit folder disappears, the scan skips it only if a second check confirms its absence.
If a numbered folder is missing, its pending removal or its held lock still protects its Git source.
The borrow check skips an unregistered folder if the folder's parent is directly under the copies root and contains `.git`.
This exception applies only if the folder contains none of `.git`, `HEAD`, `objects`, or `commondir`.
The check inspects these entries without following symbolic links.
An object store anywhere inside the source keeps the source, even if the store is absent.
Before deleting a staged source, removal checks each alternate that the scan found absent.
Each path must still be absent and outside the original source.
Each existing ancestor must be a real folder.
If a path fails a check, removal restores the source.
A retry takes the source, stage and child locks before it scans for borrowers and checks missing alternates.
If a borrower uses the source, the retry leaves the stage and removal record in place.
Style lint holds the Git registration until it deletes the linked checkout.
The stage keeps an incomplete checkout recoverable if Git registration cleanup fails.

`copies.py list` reads numbered copy leases and remote mirror rows.
It checks the numbered copy lock before it looks for a holder.
A free copy can appear as idle with an unprepared source record.
`copies.py remove` removes owned legacy editable copies and remote mirrors.
It also releases the caller unit's idle numbered copies in each repository, or only in the `--repo` repository (List 1091).
The command prints `selected <path>` for each copy it selects and `removed <path>` for each copy it removes.
For a remote mirror, the command uses `<host>:<path>`.
An empty selection exits with status 0 and prints `No copies selected. Use copies.py remove --copy PATH to request a specific copy.`
Each copy is checked under its claim lock with `build_copies.claim_unused_build_folder`.
A held copy, a copy with a keep file, or a copy with a live borrower stays, and the command prints `kept <path>: <reason>`.
A copy also stays when its checkout has work that only it holds (List 6506). The checkout check below gives the reasons.
The command exits with status 0 when a numbered copy stays, so a kept copy does not fail the caller's step.
A released copy loses its folder, its `.lease.json` and `.lock` files, and its `.git/worktrees` entry.
The lease records the removal before the delete, so a later `remove` finishes an interrupted release.
The remover saves the registration stage and the identity of its `worktrees` directory before unlink.
Recovery uses the held common Git directory to verify the stage and the absence of the original registration.
Each completed release writes a `sweep_trim` row with the `copy release` cause and the `whole` extent.

Both commands use the checkout check of the disk cleanup, `finished_output.check_numbered_checkout` (List 6506).
The remover does the check under the claim lock and the lease lock, directly before it moves and deletes the folder.
Ordinary removal keeps the copy for any of these reasons.

- The checkout has a changed tracked file or an untracked file.
- A tracked file has the `assume-unchanged` or `skip-worktree` flag. Git status can omit edits to that file.
- The Git directory of the worktree contains `MERGE_AUTOSTASH`, `rebase-merge` or `rebase-apply`. It can hold the only record of saved edits.
- A commit from HEAD, its reflog or their ancestors fails the check below.
- Git cannot check ancestry, or HEAD changes during the check.
- The checkout has an ignored file that no build or tool makes again.
- The checkout holds a lint copy that must stay.
- The `target/` folder contains a file or a Git repository that no build tool makes.
  The check reads the top folder and one level of `tmp`, `test-runs` and each Cargo profile, as for other build outputs.
- The HEAD reflog is absent, empty or damaged, or Git cannot read an existing commit.
- Git cannot report the status, the process scan fails, or a process works in the checkout.

After an interrupted delete, the checkout at its staging path can lack files. The next command checks only the processes and finishes the delete.
After an OSError, the remover returns the partly deleted checkout to its own path. The full check then finds the deleted files and keeps the copy.

Removal deletes HEAD and its reflog.
It also deletes the Git registration of the copy and its `cloud-gates` records of old AWS test runs.
The sweep and the hand commands check HEAD, each new commit in `logs/HEAD` and all their ancestors.
The check includes the first entry, checkout entries and entries without a message.
It skips a reflog commit if the repository no longer contains its object.

A commit permits removal if any of these conditions applies.

- `origin/main` contains the commit or Git proves equal changes on `origin/main`.
- A ref under `refs/heads`, `refs/tags`, `refs/remotes/origin` or `refs/rescue` holds the commit.
  No other ref counts because the tools that create those refs can delete them.
- The owner names the commit with `copies.py remove --copy <path> --not-needed <full hash> ...`.
  The hash of a commit does not discard its ancestors. The sweep supplies no hashes.

The proof covers the commit and all its ancestors outside `origin/main`.
Git must reproduce each merge without a conflict and with the same tree.
If the proof fails or exceeds the time limit, the commit still needs a hash.
The check lists its unshared ancestors without a separate proof unless another proof covers them.
When the owner names a commit, the check tries a proof for its ancestors.

`--not-needed` requires `--copy` and accepts only full commit hashes.
It accepts HEAD outside `origin/main` even if a branch holds HEAD or main has equal changes.
It also accepts an unshared commit with equal changes.
It refuses HEAD on `origin/main` and names any unknown hash in the refusal.
The command prints `only in <path>: <hash> <date> <subject>` for each commit that still keeps the copy.
The refusal lists the short hashes and the unit that owns the copy unless the owner gives an unknown hash.
The owner can save these commits on a branch instead. All other checks still apply.
The sweep also checks the reflog before it rescues HEAD for a retired unit.
Git status and the file list check use `--no-optional-locks` to keep the index unchanged.
The sweep of finished worktrees reads the HEAD reflog to identify worktrees where work has not started.
`worktrees.py finish --discard` can read the HEAD reflog to verify a switch from the recorded branch to another branch.
Neither operation uses the numbered copy check for commits in the reflog.
The Hana guest has no module for the check, so a copy there stays.

`copies.py remove --copy <path>` removes one numbered copy of the caller's unit, or of a unit that the caller runs as showrunner.
An active staff row keeps access to its former unit names after promotion.
Its showrunner shares that access.
A former name grants access only if no other active row uses it as its current name.
A showrunner can also remove a copy whose unit name no active row holds as a current or former name.
This includes an empty unit name (List 969).
When removed staff rows name that unit, only the showrunner that the unit reported to can remove the copy.
It removes the copy and its Git worktree entry under the claim lock, and it refuses a busy, kept or borrowed copy, and a copy that the checkout check keeps.
A refusal prints `copies: kept <path>: <reason>` on stderr, and the command exits with status 2.
It reads the Git link files through the held directories and removes only this copy's Git worktree entry.
When a saved removal exists, it checks the Git worktree entry and its borrowers before it clears the copy lease.
When the copy folder is gone without a saved removal, it removes the lock and lease pair under the free lock.
Before each sidecar unlink, it checks that the requested path still names the held parent.
The command also accepts a direct test run at `/build/<repo>/<unit>/<short>/test-runs/<name>` or its remaining lock and lease pair.
It removes the direct test run only when the lease proves that the owner process has ended.
The command accepts a named gate parent at `/build/test-runs/<repo>/<unit>/<name>` when the name identifies a worktree output.
It prunes a named gate parent only when it is empty and its worktree output is absent.
A symbolic link at the output path counts as present.
The output claim lock prevents output creation during pruning.
After pruning, it removes the unit parent if it is empty.
It also checks those parents after it removes an ended gate test run or its remaining lock and lease pair.
The command accepts an empty build unit folder at `/build/<repo>/<unit>`.
It holds the unit allocation lock during removal.
The shared remover resolves the root alias and opens the root.
It opens each component below the root with `O_NOFOLLOW`.
It checks the current ancestry of the held build root before staging.
The remover protects against concurrent parent moves, renames, permanent replacements, and symbolic links that replace a parent.
It checks owner evidence through the open lease record.
It uses `AuthorizedRemovalParent` to stage, delete, and recover a checked tree.
The remover checks mounts present when it opens the authority, including Bubblewrap bind mounts.
The guest gate passes the root identity and guest mount ID to each module process.
Each removal authority holds one mount snapshot.
Startup and saved-intent recovery scope the snapshot to the staged target.
Parent pruning checks mount IDs through the removal authority.
Mac smoke upload cleanup uses the same authority and records the staged bundle for recovery.
The worker resolves the configured upload root before it creates the episode directory.
Recovery uses that authority to remove the original upload lock after the bundle is gone.
The worker saves the smoke result with the status removal intent before it stages the status folder.
The worker flushes the smoke result to stdout before it removes the saved result or its intent.
On Linux, the scan probes directories, entries on another device, and entries below a target with a listed mount.
A mount beside the target does not add probes to the scan.
The remover probes each sidecar before use.
On Linux, Git children use the inherited worktree and metadata directories through `/proc/self/fd`.
On macOS, `F_GETPATH` gives the pathname of each held directory.
The remover opens each path with `O_NOFOLLOW` and checks its device and inode before and after each Git or Cargo child.
A mismatch keeps the source or its removal intent.

Removal limits

- Root identity protection starts when the root descriptor opens. Keep the root configuration stable during that step.
- Keep mounts stable for the lifetime of the authority, including mounts moved into the target. On macOS, the exit check can detect a change after deletion.
- On macOS, Git prune reopens the pathname from `F_GETPATH` after the first identity check. A replacement can redirect Git prune before the final check detects it.
- Participating writers must honor the removal locks through deletion. A transient swap of the index, HEAD, or refs can change Git evidence.

Native macOS verification must cover these operations.

- Linked Git review and rescue
- Cargo directory identity checks
- Path lookup after a mirror moves
- Mount table change detection
- Permission repair and restoration through a directory descriptor
- Staging with `renameatx_np`

The command syncs a removal intent before it deletes a numbered copy or an ended test run.
It also syncs a removal intent before it releases a remaining lock and lease pair.
A prune intent reports zero freed bytes. If the prune fails, the command syncs a failure row.
Cargo paths outside the checkout identify retained output for the removal report.

The command removes finished worktree output at `/build/<repo>/<unit>/<short>` in either sweep mode.
The command and the sweep share the checks in `scripts/lib/finished_output.py`.
Removal checks that the worktree is absent and holds the move lock, output claim, and output lease.
The output must pass the process use and removal guard checks.
The guard recognizes `claude` as a build repository and checks its output against the configured path templates.
The guard reserves the unit name `scratch` and refuses legacy `claude/scratch` paths.
The command records finished output removal in the build log.
In remove mode, the sweep also removes idle numbered copies that still meet the expiry cutoff under the claim. It needs the approval and the proof record of the kind `idle-copy`.
The numbered copy check and removal use the same held parent and checkout identity.
The command releases the remaining lock and lease through the mount-checked walk.
The second prune uses the unit identity from the first prune.

The retired unit's showrunner can remove its claim locks and allocation lock once the build unit folder is absent.
Any showrunner can remove the locks if the staff record has no row for the unit.
An active unit's locks stay.
The command requires every existing lock to be free.
It checks the lock tree for links and mounts before removal.
It holds both coordination locks and all existing child locks during the check.
It creates either coordination lock if it is absent.
If the lock tree changes before removal, the command keeps the existing locks.
The command syncs the existing lock path and caller's staff name to the build log before each unlink.
If the sync or inode check fails, the command keeps the lock and stops.
It removes the allocation lock last.
The command removes temporary coordination locks without a build log row or removal line.

A lint retry uses the saved registration identity and file list when `gitdir` is absent.
A scratch retry keeps the intent if it cannot prove that the recorded Git registration was removed.

Numbered copies, their lock files and their lease files leave only through this command, never by hand.
`gates_root()` reads the configured build root without creating it.
In report mode, the two-day sweep lists idle numbered copies.
It checks the use stamp and the modification times of `target` and its direct entries.
See [Build folders](build-folders.md#numbered-copies-and-removal) for the lock and removal rules.

`RemoteMirror` records the owner, repository, host, mirror path, and holder session.
The `remote_registry` key in `config/copies.conf` selects the remote registry.
Cutover moves the old `.remote-mirrors` folder and its lock files to that path before new commands run.
Mac, Linux, and AWS copies use the same kind.
The Mac path uses the validated `MacMirrorRoot` setting.

The mirror lease covers the claim read and the copy-record lock.
The claim reader releases each admission lock before it returns its snapshot.
`mirror_metadata_locks` holds only the copy-record lock.
An outside mirror lease protects task parent removal.
After acquisition, it rejects a missing or replaced lease path as busy.
It deletes the outside lease file after parent removal, while both leases remain held.
The existing sibling lease still protects a live lease from the old code.
The receiver keeps `.copy-record.json`, `.copy-session`, and `.mac-test-mirror` during rsync deletion.
Remote commands inherit the mirror lease.
Process inspection also keeps mirrors with a working directory, a mapped file, or a file open for writing.
A file open only for reading does not make a mirror busy.
Unreadable process state prevents removal.

The Mac floor sweep acquires idle mirror leases before it reads claims.
It retains these leases through removal.
It reads claims again before each removal group outside the acquired leases.
The Linux floor sweep holds mirror leases while it checks and removes idle output.
Admission takes available mirror leases before it selects a claim.
It releases unused mirror leases after claim selection.
It skips busy mirrors and preserves their records.
Cancellation closes its acquired descriptors.
The lock files retain their inodes.

`copies.py remove` takes the owner from the caller's staff row and includes that owner's remote mirrors within the repository scope.
Retirement and production cleanup use the same removal path.
Removal of a retired staff record starts copy cleanup after the authority publishes its receipt.
A pre-check reads the staff owner before copy creation or transfer.
Publication holds the mirror lease, enters admission, then takes `records.lock`. Retirement holds the staff slots and tries the mirror leases without waiting.
Active unit retirement checks the mirrors registered on the worktree host. Checkout cleanup uses that registry.
The check contacts the host of each selected mirror. A usage error tells the user to update `copies.py` on that host.
If a mirror check cannot reach its host, retirement reports incomplete checks before it changes the staff record.
A caller can request a read-only mirror check on the peer.
After staff removal, retirement exits with status 0 and keeps the cleanup journal if a live process or mirror blocks cleanup.
Publication waits for the staff slot up to `staff.operation_lock_seconds` or the caller's remaining deadline, whichever is shorter.
After the wait, publication reads the staff owner again even if the slot remains busy.
Publication refuses a pending cleanup receipt or an absent owner.
A live owner can publish from either workstation.
Publication prints one warning if it cannot read the staff authority and proceeds.
Publication without the slot can race retirement.
The copyintent follow-up adds a durable creation record so retirement can find the copy.
Transfers and clone setup use their copy leases.
When admission refuses publication, the creator leaves the copy and reports its host and path.
Scratch hand-over keeps the source record when admission refuses the destination owner.
Admission, discovery, and cleanup treat equivalent UUID spellings as one owner.
An implicit clone has a local task record.
The sender saves the mirror lease path before publication.
If a marker remains after interruption, cleanup checks the host, path, and task in the registry while it holds the mirror lease.
Busy removal names the holder session and mirror path.
A host connection failure marks the local mirror record for deferred removal.
When a staff receipt authorizes cleanup, the mirror record keeps its token and the staff receipt stays pending.
Run `agents retire ID` again to retry a mirror that has a receipt token.
For active unit retirement, the authority receipt directs the retry to the worktree host and its cleanup journal.
Removal tries an unreachable host only once per call.
`register_remote` retries ordinary deferred removals after the next successful copy or remote clone on that host.
Registration replaces the current path's record first, so reuse clears its removal mark.
A failed retry keeps the mark and prints one anomaly without failing the copy.
A successful retry removes the record.
Removal requires a zero status marker from the remote command before it deletes the local record.
The caller uses `git_timeout_seconds` for the removal SSH command.
It reserves time for SSH startup, child termination, and the reply.
It passes the remaining allowance in `COPIES_REMOVAL_DEADLINE_SECONDS`.
The receiver starts one monotonic deadline from that allowance.
Older receivers ignore the environment value.
The receiver uses its configured timeout when the environment value is absent.
Both claim readers, the record lock, and the receipt read use the time left.
An expired deadline keeps the mirror and any pending receipt.
Authentication failures and remote removal refusals raise `RemoteMirrorKept`.
Receipt-based mirror removal checks the current authority receipt while it holds the mirror lease.
A mirror removal measures the tree with `du -sk` first.
When the tree is gone and the size was not zero, it writes one `sweep_trim` build-log row.
The row has the `mirror removal` cause and the `whole` extent. A failed write prints one line.
Mirror hosts that do not own the staff record read it from natedev over SSH.
A kept local tree prints one line, and retirement continues.
The tmp sweep lists eligible local trees for vetted manual removal.
Another owner's records remain.

Local mirror rows display the machine name while their records retain `localhost`.
List and sweep reads unregister local mirrors whose checkout is gone.
A lease with `create=False` creates no parent folder.
Clone metadata staging uses a temporary context inside the checkout and disappears after a failure.

## Shell scan limits

In `config/copies.conf`, `max_shell_work` limits the work per shell scan and defaults to 131,072.
The scan charges for input and processing.
`max_syntax_depth` limits nesting and defaults to 32.

# One build folder lease and use check

List 969, part 3. This design covers `/build` on natedev and `~/build` on the Mac.
The code references use `origin/main` at `403d6771d07ce13072d0b3eeb6410a40b6cee115`.
The configured roots are in `config/build_folders.conf:11–20`.
The existing sweep mode is `report` (`config/build_folders.conf:26–33`).

## 1. Problem

**F043.** The receive command takes its mirror path from the request. The parent lease uses the resolved mirror path.
The receive check rejects a mirror that contains the build root. It does not confine the path to a trusted root.
Mac offload uses the configured `MacMirrorRoot` for the repository mirror. Its default is `~/.local/state/mac-test/mirror` (`config/mac_test.conf:20–21`).
A normal Mac source transfer uses the fixed holder's checkout path.
The coordinator mirrors use a separate path under `MacMirrorRoot`.
See `scripts/mac_test/offload.py:3471–3482,5709–5729,5852–5868`.
Removal opens the requested mirror's parent as its boundary when the caller supplies no descriptor.
The helper resolves that parent before its walk. An ancestor alias can thus select an outside boundary.
The metadata path can recover a stage and clear contents before `mirror_run` checks whether the command exists.
The receiver receives lock descriptors and its original command.
See `scripts/mac_test/floor_claims.py:80–104` and `scripts/copies/copies.py:3045–3087,4002–4033,4080–4113`.
See also `scripts/lib/build_folders.py:4499–4505` and `scripts/lib/build_folder_lock.py:24–41`.
The current parent check compares inodes at one instant (`scripts/lib/build_folder_lock.py:133–139`).
The review identifies a second race. A mover can rename an ancestor on the same filesystem after that check.

**F013.** `copies.py remove --copy` checks caller authority and calls `remove_numbered_copy` with its default age rule.
A fresh copy on this route skips the staff and process checks used for expiry.
See `scripts/copies/copies.py:2171–2189` and `scripts/lib/build_copies.py:595–607,778–808`.
The caller's removal authority and the folder's use are separate facts.

**F014.** The expiry check reads staff before the final child lease scan. The callback before the rename checks staff only for saved removal.
An adoption in that interval can leave the first removal with stale staff evidence.
`staff_home_outputs` reads `staff.local_snapshot()`. A remote owner can publish before the local record shows the adoption.
See `scripts/lib/build_folders.py:3565–3606,4598–4605` and `scripts/lib/build_copies.py:601–608,794–800`.
The staff owner can publish a worktree through a separate transaction (`scripts/production/staff.py:3441–3467`).

**F015.** The finished output check looks for the checkout at its expected worktree path. The staff check maps that layout and follows an existing `target` link.
An active legacy home outside the layout can have a valid output record with no `target` link.
Cargo uses that record, but the staff check misses it.
The current output validator compares unit and short name. It can accept the same form under another repo word.
See `scripts/lib/build_folders.py:1297–1303`, `scripts/lib/finished_output.py:1074–1109,1208–1221`, and `scripts/build_hold/cargo_folder.py:119–123`.

**List 182.** Bob reported that the sweep kept `/build/nixos/resources/l182` with a template refusal.
The configured short-name template has the correct path shape. Its repo and unit words must also pass `KnownNames`.
The removal guard derives repo words from staff checkouts. The allocator can use a configured main checkout.
See `config/build_folders.conf:26–28,118–121`, `scripts/lib/removal_guard.py:80–144,241–263`, and `scripts/worktree/worktree_records.py:330–368`.
The saved record identifies the worktree tool as the maker of the output assignment. Section 4 gives the evidence.

## 2. Present model

The table separates lock files from records. A lock shows an open hold. A record describes a folder, a holder, or pending work.

| File or record | Holder and lock kind | Take and release | Readers and code |
| --- | --- | --- | --- |
| `.build-claim-locks/<relative path>.lock` under the build root | A user or maker normally takes a shared flock. A collector takes an exclusive flock. A deep claim can take a shared unit claim. Mirror receive can reserve a top-level repository exclusively. | Open before use, creation, or the removal claim. Close after the context and any inherited uses end. | Copy users, the allocator, and collectors. `scripts/buildlog/repository.py:153`, `scripts/lib/build_folders.py:1175–1257`, `scripts/lib/build_folder_lock.py:150–180`, `scripts/copies/copies.py:3053–3055`. |
| `.build-claim-locks/<parent>/.nested-claims.lock` | The parent maker takes an exclusive flock. A collector of a nested temporary folder takes a shared flock. | Hold during lease publication or during the nested removal claim. | The allocator and collector. `scripts/lib/build_folders.py:1165–1171,1186–1188,1253–1257`. |
| `.unit-locks/<repo>/<unit>.lock` under the build root | A numbered copy allocator takes a shared flock. Unit lock cleanup takes an exclusive lock. | Reserve the unit before selecting a copy. `take_copy` closes the allocation hold during output setup. Cleanup checks authority again under its locks. | The numbered copy allocator and gone-unit lock cleanup. `scripts/buildlog/repository.py:152`, `scripts/lib/build_folders.py:1125–1146,4990–5028`, `scripts/lib/build_copies.py:307–342`. |
| Sibling `<name>.lock` | The allocator holds an exclusive flock for a numbered copy. Stable output can use a shared flock. The collector takes an exclusive flock. | Check the current lock inode. For a copy, keep the descriptor in `LeasedCopy.pass_fds`. Close it at release. | Allocators, Cargo, copy readers, and collectors. `scripts/lib/build_folders.py:1537–1581,2642–2672,3204–3229,3828–3877`, `scripts/lib/build_copies.py:258–269,331–358`, `scripts/build_hold/cargo_folder.py:155–188`. |
| Sibling `<name>.lease.json` | The maker writes a record under its folder lock. The record has no independent flock. | Publish allocation and copy state. A reader opens a regular file without following links. The reader can require an ended owner or an accepted release. | Status, numbered copy claims, and recovery. `scripts/lib/build_folders.py:1958–2003,3040–3099,5234–5253`, `scripts/lib/build_copies.py:496–526`. |
| Numbered copy removal fields and `.removing-*` sibling lock and record | The remover takes exclusive holds on the original and stage names. The record identifies the stage by name, device, and inode. | Publish the stage identity before rename. Recover or restore with the saved identity. Retain authority when cleanup is incomplete. | Copy removal and the finished sweep. `scripts/lib/build_folders.py:3505–3532,3593–3641`, `scripts/lib/build_copies.py:601–619,642–686`, `scripts/lib/finished_output.py:1194–1205,1241–1251`. |
| `.claude-busy` in a Git directory or folder | The checkout user or collector takes an exclusive flock. `claim_tree` checks the directory identity around acquisition. | Hold during checkout use or the removal check. A child can inherit the hold. | Standing checkouts, clone setup, and whole-folder removal. `scripts/lib/scratch.py:295–305,470–532`, `scripts/copies/copies.py:583–608,772–784`, `scripts/lib/finished_output.py:840–870`. |
| Clone setup record in `<name>.lease.json` | The clone maker uses the allocator's existing folder flock. Setup adds the maker's process start to the record. | Start before Git setup. The clone code marks an owned setup as released before the allocator closes its descriptor. | Clone checks and copy teardown. `scripts/copies/copies.py:754–784,808–810,2578–2600,2641–2695`, `scripts/lib/build_folders.py:4146–4153`. |
| Mac `.<mirror>.copy-lease.floor-group` and `.floor-waiters` | A mirror user takes a shared group flock. A remover takes an exclusive group flock. The waiter file gives waiting work a say before removal. | A user holds the group through work. A remover tests the waiter lock before proceeding. Certain callers upgrade an inherited group hold. | Mirror use, receiver, numbered copies on the Mac, and Mac floor sweep. `scripts/lib/build_folders.py:1584–1683,1740–1787`, `scripts/lint/sweep.py:4496–4510`. |
| Mac floor record with suffix `.lock` | The sweep takes an exclusive flock for the pass. | Take before the sweep reads mirror leases. Close when the sweep releases the context. | The Mac floor sweep. `scripts/lint/sweep.py:3632–3640,6077`. |
| Mirror `.<mirror>.copy-lease` and `.copy-parent-lease-<hash>` | The local mirror caller takes exclusive flocks. The parent lock is outside the task parent. | Take before metadata and process checks. Pass descriptors to the child. Some exit paths unlink the parent lock after the mirror and sibling lock disappear. | Mirror use, remove, and receive. The floor batch takes sibling locks and checks processes. `scripts/mac_test/floor_claims.py:87–96`, `scripts/copies/copies.py:3045–3120,4087–4113`. |
| Mirror `.<mirror>.copy-record.lock`, `<mirror>/.copy-record.json`, and `.<mirror>.copy-removing.json` | The mirror command takes the record flock under the mirror lease. The JSON files record owner and repo, or removal authority and stage identity. | Read floor claims before taking the record lock. Keep removal authority across interrupted cleanup. The receive path releases the record lock before it starts rsync. | Mirror receive, remove, and recovery. `scripts/mac_test/floor_claims.py:48–51,99–104`, `scripts/copies/copies.py:3222–3235,3297–3331,3434–3442,4002–4033,4091–4113`. |
| Sender registry `<host hash>.host-lease`, `<host and path hash>.lease`, and matching `.json` | The sender takes a shared host flock for one mirror, or an exclusive host flock for the host. Per-mirror use takes an exclusive flock. | Take before admission and record work. Release on context exit. The receiver takes its own local locks. | Shell and Python mirror callers and status. `scripts/copies/copies.py:2296–2318,2764–2789,2816–2852,4087–4091`. |
| Worktree state `moves/move.lock` and per-move journal | The worktree tool takes an exclusive flock. The journal records source and destination identities, stage, and backup. | Hold through make or move. The finished output remover takes the same lock before reserving the output name. | Worktree creation, moves, and finished output removal. `scripts/worktree/worktree_records.py:125–155`, `scripts/worktree/worktrees.py:1071–1085,1677–1693,2168–2224`, `scripts/lib/finished_output.py:964–971`. |
| Staff record and sibling `.lock` | The staff owner takes an exclusive flock for record changes. A staff snapshot read has no folder hold. | Lock while validating and publishing the updated record. A non-owner writer routes to the owner. | Staff home writers and sweep readers. `scripts/production/staff.py:1291–1296,2320–2341,2416–2428,2641–2687,3441–3467`. |
| Cargo and rustdoc locks inside the output | Whole-folder assessment tries Cargo locks, the rustdoc `doc/.lock`, and scratch busy marks. | Hold for the guarded assessment or removal. Release before the function returns. | Whole-folder assessment and removal. `scripts/lib/finished_output.py:521–554,840–870,922–960,988–1007`. |

The claim in `claim_unused_build_folder` holds the outside name lock across removal.
Its first probe checks the folder lock, child leases, keep file, mounts, and Git borrowers.
The probe closes its own descriptors before the removal opens the folder lock again.
See `scripts/lib/build_copies.py:496–563,616–619`.

The worktree tool holds exact output names during a unit rename. It checks the output and child leases before moving the output.
Managed worktree moves also hold former names. For a destination outside the managed layout, the unit move tool uses the same checked rename and Git repair, without a move journal.
See `scripts/worktree/worktrees.py:1392–1429,1506–1543,2168–2189` and `relocate_linked_checkout` in both `scripts/worktree/worktrees.py` and `scripts/production/unit_move.py`.
The generic removal code stages and restores names. Mirror recovery uses that code and also creates a replacement directory.
See `scripts/lib/build_folders.py:3469–3476,3593–3641` and `scripts/copies/copies.py:3297–3313`.
These are distinct move paths. They must use the same move lease before the design can rely on it.

The sweep groups process and staff reads for candidate discovery.
On Linux the removal scan reads process paths. On macOS it reads `lsof` and the finished output check also reads process arguments.
It keeps the batch when the scan cannot verify use.
The removal list uses a hash and a per-row fingerprint. Removal reads current evidence again.
See `scripts/lint/tmp_sweep.py:1019–1049`, `scripts/lib/finished_output.py:1112–1153,979–1007`, and `scripts/lib/removal_guard.py:828–840,936–978`.

## 3. Proposed model

### Lock namespace and record ownership

Keep stable prefix lock files in protected host-local state outside the movable roots and the legacy gone-unit lock tree.
Key each lock by the host, the verified root, and a relative prefix that follows the target volume's naming rules.
Reject root aliases and overlapping root selections that would give one directory two lock keys.
Treat a root identity change as a refusal until maintenance verifies the new root and the old holders drain.
Read the naming rules from the verified target volume. For a missing component, use its nearest verified existing ancestor on that volume.
On a case-insensitive volume, map equivalent spellings to the same prefix key before checking contention or creating a leaf.
Preserve distinct names on a case-sensitive volume. Refuse the operation if the naming rules cannot give a stable key.
Recheck the volume and prefix keys after acquisition. Keep the original path for alias and identity checks.
The fixed path check already reads the parent volume's case rule (`scripts/lib/build_folders.py:709–725`).

| Type | Values or data |
| --- | --- |
| `ManagedBuildRoot` | A root from host policy with its verified path, device, inode, mount, and naming rules. |
| `BuildFolderKind` | `NumberedCopy`, `WorktreeOutput`, `MainOutput`, `CiOutput`, `Mirror`, or an approved service kind. A stage belongs to its source kind. |
| `LeaseMode` | `SharedUse` or `ExclusiveChange`. The open lock descriptor gives the hold. |
| `LockOrigin` | `ExistingLock` or `CreatedTransientLock`. A transient lock carries its verified parent, name, and inode. |
| `UseEvidence` | `IdleUnderLease`, `InUse`, or `UseUnverified`. The last two carry a reason. Closing the lease ends the idle proof. |
| `AgeRule` | `AnyAge` or `UnusedBefore(cutoff)`. Age selects candidates. |
| `ReceiveContext` | The checked command and destination, root and parent descriptors, leases, recovery authority, and final checkout descriptor. |

Use the existing records and extend each recovery record at its current writer. Add fields only for a named reader that must recover work.
The first release requires no new persistent `BuildFolderLeaseRecord` or `LeaseState`.

| Transition | Record and writer |
| --- | --- |
| Numbered copy allocation, setup, and last use | The copy allocator keeps ownership of the existing lease sidecar. Existing use stamp writers keep their current age rules. |
| Worktree output assignment | The worktree tool publishes the existing worktree record. Validate that assignment before Cargo uses it or a remover accepts it as evidence. |
| Numbered copy removal and recovery | The remover extends the existing removal fields in the source sidecar. Keep the original and stage identities until recovery and Git cleanup finish. |
| Worktree and unit moves | The mover extends its existing journal with verified endpoints and the recovery step. Keep it until the move and dependent record writes are durable. |
| Staff home publication | The publisher records the reservation with its recovery state. The staff owner records the outcome in the staff transaction. |
| Mirror receive and removal | The receiver writes its intent in the existing mirror record. The existing removal authority names the stage and authorizes its recovery. |

Publish readers before writers that add fields. Preserve legacy authority until the operation completes.
A live lease guards each update. An incomplete or conflicting record keeps the affected names for recovery.

### Trusted roots and move lease

1. Select roots from host policy. On the Mac, read `MacMirrorRoot` from local configuration independently of the request.
2. Use the configured build root for fixed checkouts. Match the requested checkout and claim to the confirmed local holder receipt.
3. Select the Linux mirror root from host policy. Select a separate checked root for an authorized scratch mirror.
4. Check the original path spelling. Refuse a root itself, an alias, an escaped path, or an unapproved mount.
5. Take the Mac group hold first when it applies. Then acquire the stable prefix locks.
6. Hold ancestors shared. Hold each name that an operation can change exclusively.
7. Reserve both move endpoints. Reserve a saved stage with its original name.
8. Order locks by host, root, path depth, and prefix key. Use the strongest requested hold for each key.
9. Open each component without following links. Check the parent, mount, checkout, and lock identities.
10. Take the subject locks and child leases under the prefix locks. Keep the current outer operation locks.
11. Pass or borrow existing holds.
12. Keep the leases through the last name change, record update, and child process exit.

Use descriptor-relative mutations. A unit or repo move conflicts with a hold below it.
A retry releases partial holds before it acquires the full set again.
A mover needs authority to carry its own staff home. It must preserve that home and its assignment.
Use the same ordering for setup, stage restore, move rollback, and sweeps.
The normal Linux mirror root comes from `linux_mirror_root()` (`scripts/mac_test/offload.py:2468–2469,2501–2510`).
P1 uses the current removal leases and leaves `scripts/lib/build_folder_lock.py` unchanged.

### Mac group and waiter order

The launcher, receiver, numbered copies, and floor sweep use the same order.
Use the same repo group for a mirror, its fixed source checkout, and its Mac build outputs.
Derive the group from the checked repo identity and configured `MacMirrorRoot`. A requested path alone cannot select the group.

1. Check the action and destination before opening any path-derived lock.
2. Register a waiting run when it must wait for the group. Keep the registration until the run holds the group.
3. Take the Mac group hold. Borrow an inherited hold only after a checked handoff verifies its identity and mode.
4. Acquire the stable prefix locks. Then acquire legacy subject locks, record locks, and child leases.
5. Release lower holds before changing group mode. Revalidate the destination and pending authority on retry.

At activation, place the group and waiter files in the stable namespace. Verify that the old group users and movers have drained first.
Until activation, take the legacy Mac group hold before new prefix holds on any participating route.
Reject mixed group namespaces after activation. A file descriptor listed in the environment alone cannot prove a hold.
The offload launcher passes its shared group hold through exec. A numbered copy shares that hold or obtains its own before allocation.
The receiver borrows a verified hold. If stage recovery needs exclusive access, acquire that mode before taking any prefix lock.
If the launcher passed a shared hold, release that hold and retry at the launcher in exclusive mode. Repeat the identity and authority checks.
If a separate caller still holds the group, defer recovery. Keep the pending stage and original in that case.
A floor remover tries the exclusive group hold without waiting. It checks for waiters and releases the group when any run is waiting.
When a floor action needs several groups, sort their keys first. Release all holds if any group, waiter check, or lower hold prevents the action.
Keep the current deadlines. Rescan the output after a retry.

### Legacy lock retirement

Preserve stable lock inodes. Normal release closes legacy lock descriptors.
A setup failure can unlink a transient lock that it created exclusively. Verify the parent, inode, and absence of dependent state first.
For legacy locks, require the stable name or parent hold, the current exclusive legacy descriptor, and the recovery evidence in the table.
Recheck names and identities through the pinned parent before unlinking. Keep the records and report a refusal if evidence changes.

| Legacy lock kind | Retirement condition |
| --- | --- |
| Moved output sidecars | The move journal confirms the destination and the old output is absent. Retire the old lease record before its matching lock. |
| Original or stage sidecars from saved removal | The recovery authority verifies source and stage identity. Finish removal and verify absence before retiring each matching pair. |
| Gone unit allocation and claim locks | Keep the gone-unit authority check and locked scan. Verify that the unit stays absent and retire the allocation lock last. |
| Mirror sibling and parent locks | Finish confirmed mirror removal. Retire the matching sibling lock first. Retire the parent lock only after the mirror, sibling, and pending authority are absent. |
| Claim, busy, group, waiter, and record locks in other live paths | Close them on ordinary release. Remove an in-tree lock only as part of its guarded tree removal. Keep the old group namespace until conversion finishes. |

See `scripts/lib/build_folders.py:3778–3785,3798–3818,4990–5033,5163–5167` and `scripts/copies/copies.py:3083–3087`.

### Use evidence and action scope

1. For whole folders, assess the original name, saved stage, and affected descendants under the removal lease.
2. Check staff homes, borrowers, keep files, runtime locks, and process use after the child lease walk.
3. Share the final assessment across explicit copy removal, expiry, and unit release. Include their paths for an already absent original.
4. Verify an active staff home's exact worktree record and Git registration. Match its worktree path and common Git directory.
5. Derive the repo word from that Git identity. Check the record's stage, repo, unit, short name, and exact output path.
6. Protect a verified output assignment without a `target` link. Share assignment validation with Cargo.
7. Keep each affected output when records or links disagree. Keep the affected scope if evidence cannot identify a safe subset.
8. Ignore only verified descriptors opened for the check. Preserve Linux fd link scans and the Mac `lsof` and process checks.
9. Keep the original and stage when use is unverified. Hold the lease through record and Git cleanup.

Check every worktree path in Git's registration list, including detached entries. Compare the checkout's common Git directory with the recorded repository.
Keep branch validation in operations that require a branch. Cargo and staff use checks accept registered detached checkouts with verified assignments.
The branch-specific `registered_checkout` omits detached entries (`scripts/worktree/worktree_records.py:300–324`).
Cargo currently uses the output record without that branch check (`scripts/build_hold/cargo_folder.py:119–123`).
Migration supports detached checkouts (`docs/as-built/worktrees.md:15–19`).
Use the same origin and alias rules as allocation (`scripts/lib/build_folders.py:1073–1075`).
A stale record alone cannot identify the current checkout.
Keep discovery batched and within the selected repo. Check current evidence again before acting on a list.
Keep current caller authority, Git checks, mount guards, fixed folder protections, and removal mode.

The Mac floor uses a separate assessment for artifact groups inside retained outputs.
Share the process and lease evidence. Keep the group's existing output locks, protections, and per-group identity checks.
A staff home or a retained output remains protected from whole-folder removal. Its otherwise eligible artifact groups can still qualify for trimming.
An in-use or unverified group stays in place. Keep current whole-folder checks on both hosts.

### Staff publication

Reserve the old and new affected names before a writer changes the worktree record, target link, or staff row.
Require this reservation at every publication boundary. Include admission, adoption, unit moves, and output reassignment.
Verify the exact checkout and output under the reservation. Keep the staff record flock inside that reservation.

The final removal check calls `staff.authority_snapshot()` after holding child leases and while the removal lease excludes publication.
Use this check for both original and staged paths. Restrict the local snapshot to discovery.
Keep affected names if the staff owner is unavailable or the snapshot is incomplete.
See `scripts/production/staff.py:2320–2347,2641–2687` and `scripts/lib/finished_output.py:1074–1109`.

For a remote home, the destination host durably records the reservation before it sends the publication request.
Record the operation ID, affected names, and verified destination identity in the publisher's recovery journal.
Index unresolved entries by the affected names for checks under the removal lease. Rebuild that index before enabling removal after restart.
Check ancestor and descendant overlap. Keep the root if unreadable recovery state prevents that check.
If an entry is unresolved or unreadable, keep the affected folder and stage even after its process exits.
The staff owner commits with the matching operation ID and records the outcome in the same transaction.
After a lost reply, query that outcome. Clear the entry only after a confirmed commit or a confirmed cancellation that rejects a late commit.
For a confirmed commit, verify the assignment in the authority snapshot before clearing the entry.
Keep the reservation through that verification. Acquire the name lease before replaying or clearing a reservation.
Do not wait for a build folder lease while holding the staff record flock.

### Receive and recovery

1. Validate the receiver command and original destination against the selected root. Use a read-only, no-link walk of existing components.
2. Require the expected rsync receiver mode and one destination that matches the verified request.
3. Run this preflight in the offload launcher before it takes a group hold. Enforce it in the direct receiver too.
4. Acquire leases in the specified order. Recheck the validated path under those leases before making changes.
5. Use one `ReceiveContext` for the record, pinned parent, and saved stage. Assess use before recovery or content replacement.
6. Keep fixed checkout protections and pending authority. Open and verify the final checkout from the pinned parent.
7. Record receiver intent before launch. Pass the checkout descriptor and lease holds to the launcher.
8. Set the receiver's working directory with `fchdir`. Use a fixed relative destination within that directory.
9. Hold the leases through receiver group exit and disconnect cleanup. Confirm the group ended before clearing intent.
10. Retain the journal and conflicting names if identity or completion is uncertain.

Reject unsupported arguments in preflight. An invalid receiver keeps the original, its saved stage, and its recovery authority intact.
For a fixed receive, compare the destination with the path in the host's confirmed holder receipt before taking path-derived locks.
Require the matching claim and check the checkout identity under the lease before making changes.
Refuse a mismatched receipt even when the requested path is a valid fixed checkout under the build root.
The descriptor identifies the checkout. The move lease prevents cooperating movers from relocating it or a parent during the receive.
An administrative process with direct write access can ignore a flock.

### Make-time validation

Use a common matcher for make and removal. Separate path form from repo and unit authority.
Report distinct reasons for an unapproved repo, an unapproved unit, and an unmatched form.
Check planned paths before creating a parent, lease, checkout, or output. Allow a missing leaf and verify each existing parent.
Check move destinations before changing the source. Give stages and protected service directories explicit forms.
A stage must prove its source and operation. A generic short name grants no authority for services or stages.
Keep existing reports and removal guards. Matching a form permits allocation after the caller checks its own authority.

Set the repo authority before enforcing the matcher in makers.
Use verified configured main checkouts in both checks (nate, Dec 5 00:58 EST). Staff checkouts give no names.
Verify each configured checkout against Git registration and its origin word. A configuration key alone gives no authority.

`admit_unit` calls `ensure_worktree` before publishing the first staff row (`scripts/production/add_unit.py:1234–1252`).
`publish_unit` writes the Git directory's admission `.base` file later (`scripts/production/add_unit.py:1255–1277`).
That file records the base commit for recovery. The removal reader needs a reservation before the output exists.
After admission checks, take the affected name leases. Write the first-unit reservation before `admit_unit` calls `ensure_worktree`.
Write it under `add-unit-admissions/<output-key>.json` in the protected host-local lease state.
Use the stable output key. Bind the record to the authorized production, repo, unit, exact paths, and operation ID.
Commit the reservation to disk before allocation. Refuse a conflicting reservation under the same name leases.
The P2 removal reader loads these records during restart recovery. It checks for overlapping names before it permits removal.
Use the reservation only for that admission. Preserve it until staff publication or guarded rollback settles the operation.

## 4. Closure for each input

| Input | Closure and proof to require |
| --- | --- |
| F043 | Test the configured Mac mirror and alias refusal under its root. Require a successful receive through the fixed holder's path and refusal for a mismatched receipt. Test an invalid receiver with pending removal authority. Verify that the original, stage, authority, and existing lock inode stay intact. Force an ancestor move after the final check and after rsync starts. Check the outside canary after both attempts. |
| F013 | Use one final assessment for `remove_numbered_copy`, unit release through `_release_copy`, and `_finish_saved_removal`. Test a live process during unit release and in the saved stage of an absent original. Test an explicit fresh removal with active use and successful idle removal on both routes. |
| F014 | Read authority after child leases and hold the reservation through action. Test adoption during the child walk and after the final read. Test a lost reply with a stale local staff record. Restart with the pending entry and verify that removal keeps the output until the owner confirms the outcome. |
| F015 | Protect the verified assignment without a link. Validate Git registration and the derived repo word. Test stale and wrong-repo records and a detached build. Keep conflicting outputs at discovery and action time. |
| List 182 | With staff-only names, require the exact refusal `repo name is not approved: nixos` before creating output in the fixture. With approved verified configured repos, accept the fixture path in both checks. Test the distinct unit and form reasons. Verify that removal keeps a reserved first-unit output after restart and before staff publication. |

The saved record is `~/.local/state/worktrees/made/595871ade024bfac6891cdb70d9811bf690fc4ca96cda0dd1dc9b67349a7e6a8.json`.
It records `/home/natepiano/worktrees/nixos/resources/l182`, branch `resources-l182`, repo `/etc/nixos`, and stage `done`.
It names `/build/nixos/resources/l182` as output and dates the make to Dec 2 at 19:24 UTC.
The worktree tool writes that record. Its make path assigns the output and creates it when absent.
See `scripts/worktree/worktree_records.py:71–76` and `scripts/worktree/worktrees.py:194–205,268–270,316–326,452–473,1169–1191,1258–1278`.
The Cargo wrapper can recreate the output (`scripts/build_hold/cargo_folder.py:155–188`).
Keep the existing folder on Nate's hand removal list.

## 5. Dispatch order

Merge the core in order P1 → P2 → P3 → P4. Start P5 beside P1 with its matcher and tests.
Apply P5 to the makers after the repo authority decision. Reconcile its integration with the current core before merging.
Activate reservation writers and their final removal readers together. Verify that both hosts use compatible movers and that old actors have drained before P4 activation.
Keep current locks and recovery readers while supported callers need them. Refuse destructive work if a required participant cannot prove compatibility.
Use private roots. Add the named tests before enabling each change. Use barriers at each specified race point.

### P1. Shared evidence and copy checks

Change `finished_output.py`, `build_copies.py`, `build_folders.py`, `cargo_folder.py`, and `worktree_records.py`.
Share the checked assignment and late use assessment. Apply it to explicit, expiry, unit release, and saved removal.
Use the current leases. P2 closes the publication race.

1. In `test_sweep_finished.py`, test `test_legacy_home_without_target_keeps_recorded_output`, `test_stale_assignment_keeps_output`, and `test_wrong_repo_assignment_keeps_both_outputs`.
2. In `test_build_copies.py`, test `test_explicit_remove_keeps_fresh_copy_with_live_process` and `test_explicit_remove_keeps_fresh_staff_home`.
3. Test `test_unit_release_keeps_copy_with_live_process` and `test_saved_removal_keeps_stage_with_live_process`.
4. Test `test_explicit_remove_releases_idle_copy` and `test_unit_release_removes_idle_copy_and_recovers_saved_stage`.
5. Run the Cargo assignment tests in `test_cargo_wrapper.py`.
6. In `test_cargo_wrapper.py`, test `test_detached_worktree_build_uses_recorded_output` with a registered detached worktree.

### P2. Staff publication fence

Change `finished_output.py`, `build_copies.py`, `build_folders.py`, `staff.py`, `add_unit.py`, `unit_move.py`, and `worktrees.py`.
Add the stable prefix namespace, current authority reader, and durable reservation checks.
Audit every publication path. Require the reservation at the write boundary.
Keep the legacy Mac group order on paths that start to take prefix holds in this phase.

1. In `test_sweep_finished.py`, test `test_adoption_during_child_lease_scan_keeps_copy` and `test_adoption_after_final_read_waits_for_removal_lease`.
2. In `test_unit_move.py`, test `test_lost_reply_keeps_output_after_restart_with_stale_local_staff`.
3. Test confirmation of a committed write and refusal of a late commit after confirmed cancellation.
4. In `test_build_folders.py`, test `test_case_variants_share_existing_ancestor_lock` on a case-insensitive volume.
5. Test `test_case_variants_contend_before_leaf_creation` on that volume.

### P2 audit additions (Dec 4, review7 audit /tmp/claude/unit/20523639-3e08-48d6-9277-73e052bca297/phases/leasep2a/review7_reply_1.txt)

The audit found seven gaps. Each is decided here. The showrunner can overrule any of them.

1. The checkout sweep is in P2. Fence `sweep.py` and `finished_worktrees.py` with the same reservation as the output sweep. Test adoption between the final read and `git worktree remove`. The fence adds no automatic deletion (nate, Nov 19): found folders still go to the manual removal lists. The showrunner accepted decisions 1–7 on Dec 4.
2. P2 changes each publisher at its caller, before the caller changes a checkout or link: Cargo repair, Verify restore, producer adoption and clone, director role changes, shutdown retirement and production wrap. A check only in `write_record` or `_staff_transaction` is too late.
3. Every staff-published location protects its managed output: unit homes, producer worktrees and root-session launch folders. Publication and removal use the same rule. Reason: fail closed; a kept folder costs disk, a removed one costs work.
4. A `set-worktree` across two hosts needs a verified reservation on both hosts. Without both, it refuses.
5. `staff.authority_snapshot()` returns a completeness result. An unknown row kind makes it incomplete, and removal then keeps the original and the stage. Test both.
6. A full-record rewrite (Cargo-liner retarget and its reversal, `worktrees.py:248–256`) checks the record revision under the publication hold.
7. Lock order: the prefix hold comes first, then the staff row lock, then allocation and output locks. A nested writer borrows the outer hold and never takes a second one. The record transaction takes no lease.

### P3. Mover coverage
- From P5 (F011, Dec 4): the worktrees.py allocator reopens the build root by path for claim locks and parent creation. Use the verified root descriptor. Test a root replacement after the allocator's last root check: the operation refuses and the replacement root stays empty.

Change `worktrees.py`, `unit_move.py`, `build_folders.py`, `removal_guard.py`, `sweep.py`, and `tmp_sweep.py`.
Apply the prefix holds to unit rename, migration, Git moves, staged rename, rollback, and cleanup.
Check other raw name mutations under the roots. Include link replacement and recursive removal.
Preserve established outer holds before adding prefix holds to any active Mac grouped route.
Require checked authority and legacy lock retirement during recovery.

1. In `test_worktrees.py`, test `test_unit_move_refuses_when_descendant_holds_move_lease` and `test_moved_output_retires_legacy_sidecars`.
2. In `test_build_folders.py`, test `test_legacy_stage_recovers_under_current_lease` and `test_recovery_keeps_changed_legacy_lock`.
3. Keep the mount and alias canaries in `test_removal_bwrap.py`.

### P4. Mirror receive

Change `copies.py`, `floor_claims.py`, `offload.py`, `mac_queue_run.py`, `build_folders.py`, `build_copies.py`, and `sweep.py`.
Enforce validation before locks or recovery. Pin the receiver to the checked directory.
Enable the common Mac lock order at the launcher and all participating paths together.
Keep whole-folder and artifact-group assessments separate. Preserve their existing protections.

1. In `test_offload.py`, test `test_mac_coordinator_uses_configured_mirror_root`.
2. In `test_remote_copies.py`, test `test_receive_refuses_alias_under_configured_mac_root` and `test_invalid_receiver_keeps_original_and_saved_stage`.
3. Test `test_ancestor_move_after_last_check_is_refused` and `test_ancestor_move_after_receiver_start_is_refused`.
4. Test `test_receiver_disconnect_holds_move_lease_until_group_ends` and `test_receive_failure_keeps_existing_lease_inode`.
5. Test `test_inherited_group_hold_is_reused`, `test_contended_recovery_retries_in_group_order`, and `test_receive_refuses_unfenced_mover_version`.
6. In `test_floor_sweep.py`, test `test_waiting_run_precedes_floor_removal`, `test_floor_trims_eligible_artifact_group`, and `test_floor_keeps_busy_artifact_group`.
7. In `test_offload.py`, test `test_fixed_offload_receives_into_holder_path` through source transfer. Verify the received file in that checkout.
8. In `test_remote_copies.py`, test `test_fixed_receive_refuses_mismatched_holder_receipt` with two valid checkout paths.
9. Verify that the mismatched receipt changes neither checkout and preserves the pending recovery authority.

### P5. Make-time validation

Start with the matcher in `removal_guard.py` and its tests. Cover named outputs, numbered copies, and mirrors first.
Integrate with `build_folders.py`, `worktrees.py`, `cargo_folder.py`, `copies.py`, and `add_unit.py`.
Start the service form inventory in parallel. Enable each additional maker after its form and name authority are approved.

P5 part 2 (nate, Dec 5 00:58 EST): the maker and the removal check read repo names only from the configured main checkouts. Verify each checkout against Git registration and its origin word. Remove the staff checkout source of names.

1. In `test_removal_guard.py`, test `test_make_and_removal_agree_on_repo_unit_and_form`. Check the three refusal messages.
2. In `test_make_worktree.py`, test the selected List 182 disposition against a private root.
3. In `test_add_unit.py`, test `test_first_unit_creates_output_under_checked_name_reservation`.
4. In `test_build_folders.py`, test `test_partial_make_keeps_bound_stage_authority`.
5. In `test_add_unit.py`, test `test_removal_keeps_first_unit_output_after_restart`.
6. Stop admission after allocation and before staff publication. Run removal in a fresh process after recovery reads the reservation.

### Shared files and guest checks

P1 and P2 share `finished_output.py` and `build_copies.py`. P1 through P4 share `build_folders.py`.
P2 and P3 share `worktrees.py` and `unit_move.py`. P3 and P4 share `sweep.py`.
P5 shares `cargo_folder.py` with P1 and `add_unit.py` with P2. It shares `removal_guard.py` with P3 and `copies.py` with P4.
P5 also shares `build_folders.py` and `worktrees.py` with the core. Keep parallel matcher work separate from those integrations.

For each merge that changes guest code, update `scripts/aws_target/hana_runtime.files` for the import closure and refresh `scripts/aws_target/hana_image.sha256`.
Bump `hana_protocol.RUNTIME_ABI` when the guest receiver changes what it accepts or does.
For other image source changes, refresh the hash without an ABI change. See `scripts/aws_target/test_hana_render.py:120–125`.
Run the render checks and exercise numbered-copy removal and recovery from the rendered guest on a private root.
Check mixed-version refusal before enabling any changed receiver.

## 6. Decisions for the showrunner

Answered by bob through builds, 2026-12-04 12:41 EST:
1. Repo authority: nate decided "yes" (bob tab, Dec 5 00:58 EST) to one list in the config for both tools. The build folder maker and the removal check both read the repo names from the configured main checkouts. Each checkout passes the Git registration and origin checks. No names come from staff checkouts. P5 part 2 does this work.
2. Service and stage forms: send the list to builds for bob after the P5 inventory. A form that needs a config key change goes to nate.
3. P4 drain window: a hold needs nate's explicit request. When P3 is at its tip, send the window length and the work that stops on each host.
4. OS boundary for direct admin moves: not in this item. The line stays in section 7.

End times accepted: Dec 6 12:00 EST for P1, P2 and the P5 matcher; Dec 7 18:00 EST for P3 and P4.

## 7. Not proved

- The saved List 182 record shows the assignment. The original shell command and the first creator of the current output inode remain unverified.
- The live template settings and the missing name at the time of Bob's report remain unverified.
- The pinned code shows the F043 paths. The live race and an outside deletion remain unverified.
- Direct and indirect mover coverage requires the P3 audit. Descriptor use and disconnect behavior on both hosts require the P4 tests.
- Existing service forms require the P5 inventory. The design has no measurements for a Dec 6 noon completion time.
- This revision used code and record reads. The implementation and race tests remain unverified.
